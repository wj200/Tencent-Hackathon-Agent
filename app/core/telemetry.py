"""Agent observability: traces and metrics over OpenTelemetry (docs/18).

THE ONLY MODULE THAT TOUCHES THE OPENTELEMETRY SDK. Everything else calls the
helpers below, for the same reason all Gemini calls go through gemini_client:
one place to enforce the rules that matter.

1. DATA-2 is enforced here, not left to callers. Span attributes are an
   ALLOWLIST - an unknown key is dropped, so leaking a message body takes an
   edit to `_ALLOWED_ATTRIBUTES`, not just a careless call site. Exceptions
   record their class name only: str(exc) routinely carries content (a
   SQLAlchemy error includes the bound parameters, i.e. the message text).
   This is also why no auto-instrumentation package is used - those capture
   URLs (OAuth `code`/`state`), SQL and prompts by default.
2. The provider is deliberately NOT registered as OpenTelemetry's global one,
   so a library that instruments itself cannot export through it.
3. Telemetry never breaks a reply. Recording helpers swallow their own errors
   and export happens on a background thread, so a dead collector costs
   nothing on the SOS path (SAFETY-2).

With no OTLP endpoint configured, spans are still created (so every log line
carries a trace_id) but nothing leaves the process.
"""

import asyncio
import functools
import time
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from opentelemetry import metrics as otel_metrics
from opentelemetry.context import Context
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import MetricReader, PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import Span, SpanKind, StatusCode
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from opentelemetry.util.re import parse_env_headers

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger(__name__)

AGENT_NAME = "dementia-assistant"
GEMINI_PROVIDER = "gcp.gemini"  # the GenAI convention's name for the AI Studio API

AttributeValue = str | bool | int | float | list[str]

# DATA-2 permits: message_sid, user_id, type, language, latency, outcome. Every
# key here is one of those, or a count. Before adding one, ask whether its
# value could ever contain something the patient said, received or takes.
_ALLOWED_ATTRIBUTES = frozenset(
    {
        # OpenTelemetry GenAI conventions - what LLM backends key on
        "gen_ai.operation.name",
        "gen_ai.agent.name",
        "gen_ai.provider.name",
        "gen_ai.conversation.id",
        "gen_ai.request.model",
        "gen_ai.response.model",
        "gen_ai.response.finish_reasons",
        "gen_ai.usage.input_tokens",
        "gen_ai.usage.output_tokens",
        "gen_ai.usage.reasoning.output_tokens",
        "gen_ai.tool.name",
        "gen_ai.tool.type",
        "user.id",
        "error.type",
        # The turn
        "app.webhook.outcome",
        "app.message.sid",
        "app.message.kind",
        "app.message.language",
        "app.turn.trigger",
        "app.turn.first_reply_ms",
        "app.route.intent",
        "app.route.decided_by",
        "app.degraded_reason",
        "app.sos.outcome",
        # The steps
        "app.pipeline",
        "app.gemini.attempt",
        "app.gemini.rate_limit_wait_ms",
        "app.agent.steps",
        "app.tool.outcome",
        "app.tool.result_count",
        "app.guardrail.name",
        "app.guardrail.outcome",
        "app.outbound.type",
        "app.outbound.throttle_wait_ms",
        "app.tts.cache_hit",
    }
)
_MAX_ATTRIBUTE_LEN = 200

# How long one export may keep retrying. Also what bounds shutdown when the
# collector is unreachable - a redeploy shouldn't hang on telemetry.
_EXPORT_TIMEOUT_SECONDS = 5

SOS_OUTCOMES = ("reached", "send_failed", "no_contacts", "demo")

# OpenTelemetry's default buckets assume milliseconds; these are seconds, with
# resolution where a chat reply starts to feel slow.
_SECONDS_BUCKETS = [0.1, 0.25, 0.5, 1, 2, 3, 5, 8, 12, 20, 30, 60]
_TOKEN_BUCKETS = [64, 256, 1024, 4096, 16384, 65536]

_resource = Resource.create(
    {
        "service.name": settings.otel_service_name,
        "service.version": settings.railway_git_commit_sha or "dev",
        "deployment.environment.name": settings.environment,
    }
)
_tracer_provider = TracerProvider(resource=_resource)
_tracer = _tracer_provider.get_tracer("app")
_meter_provider: MeterProvider | None = None
_propagator = TraceContextTextMapPropagator()


class _Instruments:
    """No user_id or message_sid on any metric: each distinct value is a new
    time series, and per-user questions are what traces are for."""

    def __init__(self, meter: otel_metrics.Meter) -> None:
        self.turn_duration = meter.create_histogram(
            "app.turn.duration",
            unit="s",
            description="One agent turn, by intent and how it was routed",
            explicit_bucket_boundaries_advisory=_SECONDS_BUCKETS,
        )
        self.llm_duration = meter.create_histogram(
            "gen_ai.client.operation.duration",
            unit="s",
            description="One Gemini request (each retry counts separately)",
            explicit_bucket_boundaries_advisory=_SECONDS_BUCKETS,
        )
        self.llm_tokens = meter.create_histogram(
            "gen_ai.client.token.usage",
            unit="{token}",
            description="Tokens per Gemini request",
            explicit_bucket_boundaries_advisory=_TOKEN_BUCKETS,
        )
        self.tool_calls = meter.create_counter(
            "app.tool.calls", description="Agent tool runs, by tool and outcome"
        )
        self.guardrail_checks = meter.create_counter(
            "app.guardrail.checks", description="Medication guard runs, by guard and outcome"
        )
        self.outbound_sends = meter.create_counter(
            "app.outbound.sends", description="Twilio sends, by type and outcome"
        )
        self.queue_depth = meter.create_gauge(
            "app.outbound.queue_depth", description="Messages parked awaiting the 24h window"
        )
        self.sos_triggers = meter.create_counter(
            "app.sos.triggers", description="SOS activations, by whether anyone was reached"
        )
        self.job_runs = meter.create_counter(
            "app.job.runs", description="Scheduler job runs, by job and outcome"
        )
        self.job_last_success = meter.create_gauge(
            "app.job.last_success",
            unit="s",
            description="Unix time each job last succeeded - goes stale if the scheduler dies",
        )


_instruments = _Instruments(otel_metrics.NoOpMeterProvider().get_meter("app"))


def _parse_headers(raw: str | None) -> dict[str, str]:
    # liberal: accepts "Authorization=Basic xyz" with a literal space, which is
    # how most vendors' docs show it, as well as the spec's URL-encoded form.
    return dict(parse_env_headers(raw, liberal=True)) if raw else {}


def configure() -> None:
    """Attach exporters. Called once, from app startup."""
    base = settings.otel_exporter_otlp_endpoint
    metrics_endpoint = settings.otel_exporter_otlp_metrics_endpoint
    headers = _parse_headers(settings.otel_exporter_otlp_headers)

    if base:
        exporter = OTLPSpanExporter(
            endpoint=f"{base.rstrip('/')}/v1/traces",
            headers=headers,
            timeout=_EXPORT_TIMEOUT_SECONDS,
        )
        _tracer_provider.add_span_processor(BatchSpanProcessor(exporter))
        metrics_endpoint = metrics_endpoint or f"{base.rstrip('/')}/v1/metrics"

    if metrics_endpoint:
        raw_metrics_headers = settings.otel_exporter_otlp_metrics_headers
        # Trace credentials are only reused for the shared endpoint - never
        # sent to a separately configured metrics host.
        if raw_metrics_headers or settings.otel_exporter_otlp_metrics_endpoint:
            headers = _parse_headers(raw_metrics_headers)
        configure_metrics(
            PeriodicExportingMetricReader(
                OTLPMetricExporter(
                    endpoint=metrics_endpoint, headers=headers, timeout=_EXPORT_TIMEOUT_SECONDS
                )
            )
        )

    logger.info("telemetry_configured", traces=bool(base), metrics=bool(metrics_endpoint))


def configure_metrics(reader: MetricReader) -> None:
    global _meter_provider, _instruments
    _meter_provider = MeterProvider(resource=_resource, metric_readers=[reader])
    _instruments = _Instruments(_meter_provider.get_meter("app"))
    # Publish the zeros. A counter whose first ever value is 1 looks to
    # Prometheus like no increase at all, so an alert on failed SOS would miss
    # the first one after every deploy.
    for outcome in SOS_OUTCOMES:
        _instruments.sos_triggers.add(0, {"app.sos.outcome": outcome})


async def shutdown() -> None:
    """Flush what's buffered. In threads, because it does network I/O."""
    providers = [p for p in (_tracer_provider, _meter_provider) if p is not None]
    results = await asyncio.gather(
        *(asyncio.to_thread(provider.shutdown) for provider in providers), return_exceptions=True
    )
    if any(isinstance(result, Exception) for result in results):
        logger.warning("telemetry_shutdown_failed")


def _never_raises(func):
    """Rule 3: a bug in here must not be able to swallow an SOS."""

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except Exception as exc:
            logger.warning(
                "telemetry_record_failed", helper=func.__name__, error_class=type(exc).__name__
            )
            return None

    return wrapper


def _error_type(exc: BaseException) -> str:
    """Class name plus a numeric code if there is one - "ClientError.429" and
    "TwilioRestException.63016" (window closed) are diagnoses, the bare class
    names aren't. Never str(exc); see rule 1."""
    code = getattr(exc, "code", None)
    name = type(exc).__name__
    return f"{name}.{code}" if isinstance(code, int) else name


# --- spans -----------------------------------------------------------------


@_never_raises
def set_attributes(span: Span, attributes: Mapping[str, AttributeValue | None]) -> None:
    """The only path by which an attribute reaches a span. None is skipped, so
    callers can pass optional values straight through."""
    for key, value in attributes.items():
        if value is None:
            continue
        if key not in _ALLOWED_ATTRIBUTES:
            logger.warning("telemetry_attribute_dropped", attribute=key)
            continue
        span.set_attribute(key, value[:_MAX_ATTRIBUTE_LEN] if isinstance(value, str) else value)


@contextmanager
def span(
    name: str,
    *,
    attributes: Mapping[str, AttributeValue | None] | None = None,
    kind: SpanKind = SpanKind.INTERNAL,
    context: Context | None = None,
) -> Iterator[Span]:
    """Time one step. An exception marks the span failed and propagates."""
    with _tracer.start_as_current_span(
        name,
        kind=kind,
        context=context,
        record_exception=False,  # would export str(exc) and a traceback
        set_status_on_exception=False,
    ) as current:
        turn = _current_turn.get()
        if turn is not None:
            # On every span, not just the root: backends that filter by user
            # or conversation do it per span.
            set_attributes(current, turn.identity)
        set_attributes(current, attributes or {})
        try:
            yield current
        except BaseException as exc:
            set_attributes(current, {"error.type": _error_type(exc)})
            current.set_status(StatusCode.ERROR)
            raise


def current_traceparent() -> str | None:
    """The current trace as a W3C string. Passed explicitly across the
    webhook -> worker handoff rather than relying on contextvars surviving it,
    so it keeps working if that handoff ever becomes a real queue."""
    carrier: dict[str, str] = {}
    _propagator.inject(carrier)
    return carrier.get("traceparent")


# --- the agent turn --------------------------------------------------------


@dataclass
class _Turn:
    span: Span
    user_id: str
    identity: dict[str, AttributeValue | None]
    started: float
    intent: str = "unrouted"
    decided_by: str = "none"
    degraded_reason: str | None = None
    replied: bool = False


_current_turn: ContextVar[_Turn | None] = ContextVar("current_turn", default=None)


@contextmanager
def agent_turn(
    *,
    user_id: object,
    conversation_id: object | None = None,
    kind: str,
    trigger: str,
    traceparent: str | None = None,
) -> Iterator[None]:
    """One perceive -> route -> act cycle: a patient's message, or a reminder
    the agent sends by itself (`trigger`)."""
    parent = _propagator.extract({"traceparent": traceparent}) if traceparent else Context()
    identity = {
        "user.id": str(user_id),
        "gen_ai.conversation.id": str(conversation_id) if conversation_id else None,
    }
    attributes = {
        **identity,
        "gen_ai.operation.name": "invoke_agent",
        "gen_ai.agent.name": AGENT_NAME,
        "app.message.kind": kind,
        "app.turn.trigger": trigger,
    }
    with span(f"invoke_agent {AGENT_NAME}", attributes=attributes, context=parent) as turn_span:
        turn = _Turn(turn_span, str(user_id), identity, time.monotonic())
        token = _current_turn.set(turn)
        error_type = None
        try:
            yield
        except BaseException as exc:
            error_type = _error_type(exc)
            raise
        finally:
            _current_turn.reset(token)
            _finish_turn(turn, kind=kind, trigger=trigger, error_type=error_type)


@_never_raises
def _finish_turn(turn: _Turn, *, kind: str, trigger: str, error_type: str | None) -> None:
    set_attributes(
        turn.span, {"app.route.intent": turn.intent, "app.route.decided_by": turn.decided_by}
    )
    labels = {
        "app.message.kind": kind,
        "app.turn.trigger": trigger,
        "app.route.intent": turn.intent,
        "app.route.decided_by": turn.decided_by,
        "app.degraded_reason": turn.degraded_reason or "none",
    }
    if error_type:
        labels["error.type"] = error_type
    _instruments.turn_duration.record(time.monotonic() - turn.started, labels)


@_never_raises
def record_intent(intent: str, *, decided_by: str = "rule") -> None:
    """What the router chose, and how:
    rule      code decided: SOS, pending state, or a pinned phrase
    modality  the message type alone decided it (pin, contact card)
    model     Gemini decided: which tool to call, or what a photo or PDF is
    fallback  Gemini was unavailable, so a keyword picked the tool instead
    """
    turn = _current_turn.get()
    if turn is not None:
        turn.intent, turn.decided_by = intent, decided_by


@_never_raises
def record_language(language: str) -> None:
    turn = _current_turn.get()
    if turn is not None:
        set_attributes(turn.span, {"app.message.language": language})


@_never_raises
def record_degraded(reason: str) -> None:
    """The user got a fallback instead of a real answer. Nothing raised, so
    without this the trace would look healthy. First reason wins - it's the
    cause, anything later is a consequence."""
    turn = _current_turn.get()
    if turn is not None and turn.degraded_reason is None:
        turn.degraded_reason = reason
        set_attributes(turn.span, {"app.degraded_reason": reason})


# --- the steps -------------------------------------------------------------


@contextmanager
def llm_request(*, model: str, pipeline: str, attempt: int) -> Iterator[Span]:
    """One HTTP request to Gemini. Retries each get their own."""
    started = time.monotonic()
    labels = {
        "gen_ai.operation.name": "generate_content",
        "gen_ai.provider.name": GEMINI_PROVIDER,
        "gen_ai.request.model": model,
    }
    try:
        with span(
            f"generate_content {model}",
            kind=SpanKind.CLIENT,
            attributes={**labels, "app.pipeline": pipeline, "app.gemini.attempt": attempt},
        ) as current:
            yield current
    except BaseException as exc:
        labels["error.type"] = _error_type(exc)
        raise
    finally:
        _instruments.llm_duration.record(
            time.monotonic() - started, {**labels, "app.pipeline": pipeline}
        )


@_never_raises
def record_llm_response(current: Span, response: object, *, model: str, pipeline: str) -> None:
    """Model actually served, finish reason, tokens. Never the text.

    Thinking tokens are billed and waited for as output, but Gemini leaves
    them out of candidates_token_count (and the pinned SDK doesn't surface
    them), so they're derived from the total. The GenAI convention wants them
    included in output_tokens.
    """
    usage = getattr(response, "usage_metadata", None)
    prompt = getattr(usage, "prompt_token_count", None)
    visible = getattr(usage, "candidates_token_count", None)
    total = getattr(usage, "total_token_count", None)
    output = total - prompt if total is not None and prompt is not None else visible
    reasoning = output - (visible or 0) if output is not None else None

    candidates = getattr(response, "candidates", None) or []
    finish_reasons = [
        getattr(c.finish_reason, "name", str(c.finish_reason))
        for c in candidates
        if getattr(c, "finish_reason", None)
    ]
    set_attributes(
        current,
        {
            "gen_ai.response.model": getattr(response, "model_version", None),
            "gen_ai.response.finish_reasons": finish_reasons or None,
            "gen_ai.usage.input_tokens": prompt,
            "gen_ai.usage.output_tokens": output,
            "gen_ai.usage.reasoning.output_tokens": reasoning,
        },
    )
    for token_type, count in (("input", prompt), ("output", output)):
        if count is not None:
            _instruments.llm_tokens.record(
                count,
                {
                    "gen_ai.operation.name": "generate_content",
                    "gen_ai.provider.name": GEMINI_PROVIDER,
                    "gen_ai.request.model": model,
                    "gen_ai.token.type": token_type,
                    "app.pipeline": pipeline,
                },
            )


class _ToolCall:
    def __init__(self) -> None:
        self.outcome = "error"
        self.count: int | None = None
        self.error_type: str | None = None

    def finished(self, *, verbatim: bool, count: int | None) -> None:
        """verbatim: the text went to the user as rendered, the model never
        saw it. returned: it went to the model to put into words."""
        self.outcome = "verbatim" if verbatim else "returned"
        self.count = count

    def failed(self, exc: Exception) -> None:
        self.error_type = _error_type(exc)


@contextmanager
def tool_call(name: str) -> Iterator[_ToolCall]:
    """One tool run. Never its arguments or result - only how many records it
    found: a vague answer with 0 is missing data, not a model problem."""
    call = _ToolCall()
    attributes = {
        "gen_ai.operation.name": "execute_tool",
        "gen_ai.tool.name": name,
        "gen_ai.tool.type": "function",
    }
    with span(f"execute_tool {name}", attributes=attributes) as current:
        try:
            yield call
        finally:
            _finish_tool_call(current, name, call)


@_never_raises
def _finish_tool_call(current: Span, name: str, call: _ToolCall) -> None:
    set_attributes(
        current,
        {
            "app.tool.outcome": call.outcome,
            "app.tool.result_count": call.count,
            "error.type": call.error_type,
        },
    )
    if call.outcome == "error":
        current.set_status(StatusCode.ERROR)
    _instruments.tool_calls.add(1, {"gen_ai.tool.name": name, "app.tool.outcome": call.outcome})


@_never_raises
def record_unknown_tool() -> None:
    """The model asked for a tool that doesn't exist. Its name isn't recorded:
    it is model output, so it could be anything."""
    _instruments.tool_calls.add(1, {"gen_ai.tool.name": "unknown", "app.tool.outcome": "error"})


@_never_raises
def record_agent_steps(steps: int) -> None:
    turn = _current_turn.get()
    if turn is not None:
        set_attributes(turn.span, {"app.agent.steps": steps})


@_never_raises
def record_guardrail(name: str, *, blocked: bool) -> None:
    """Never which drug was involved - that's the patient's medical data."""
    outcome = "blocked" if blocked else "passed"
    attributes = {"app.guardrail.name": name, "app.guardrail.outcome": outcome}
    with span(f"guardrail {name}", attributes=attributes):
        pass
    _instruments.guardrail_checks.add(1, attributes)
    if blocked:
        record_degraded(f"guardrail_{name}")


@_never_raises
def record_outbound(send_type: str, outcome: str, *, user_id: object | None = None) -> None:
    """`user_id` is the recipient. Only a send to the person whose turn this
    is counts as the reply - an SOS alerts someone else first."""
    _instruments.outbound_sends.add(
        1, {"app.outbound.type": send_type, "app.outbound.outcome": outcome}
    )
    turn = _current_turn.get()
    if turn is None or turn.replied or outcome != "sent" or str(user_id) != turn.user_id:
        return
    turn.replied = True
    elapsed_ms = int((time.monotonic() - turn.started) * 1000)
    set_attributes(turn.span, {"app.turn.first_reply_ms": elapsed_ms})


@_never_raises
def record_queue_depth(depth: int) -> None:
    _instruments.queue_depth.set(depth)


@_never_raises
def record_sos(outcome: str) -> None:
    turn = _current_turn.get()
    if turn is not None:
        set_attributes(turn.span, {"app.sos.outcome": outcome})
    _instruments.sos_triggers.add(1, {"app.sos.outcome": outcome})


# --- scheduler jobs --------------------------------------------------------


@_never_raises
def _record_job(job: str, outcome: str) -> None:
    _instruments.job_runs.add(1, {"app.job.name": job, "app.job.outcome": outcome})
    if outcome == "success":
        _instruments.job_last_success.set(time.time(), {"app.job.name": job})


def observed_job[**P, R](
    job: str,
) -> Callable[[Callable[P, Awaitable[R]]], Callable[P, Awaitable[R]]]:
    """Count runs and failures of a scheduler job. Metrics only, no span:
    flush_outbound_queue alone runs ~518,000 times a month and almost always
    finds nothing, which would bury the real traces (and exhaust a free tier
    that bills per span). Work a job actually does - a reminder, a Gemini
    call - still gets its own trace.

    functools.wraps matters: APScheduler's Postgres job store saves a job as
    its "module:qualname", which must resolve back to this same object.
    """

    def decorate(func: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
        @functools.wraps(func)
        async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            try:
                result = await func(*args, **kwargs)
            except Exception as exc:
                _record_job(job, "error")
                logger.error("job_failed", job=job, error_class=type(exc).__name__)
                raise
            _record_job(job, "success")
            return result

        return wrapper

    return decorate
