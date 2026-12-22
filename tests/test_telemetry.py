"""Agent observability (docs/18).

Most of these drive a real signed webhook POST through to the reply, against
real Postgres, faking only the two network edges (Gemini, Twilio). What gets
asserted is the exported trace - the thing someone will actually be reading
when a reply was slow or wrong.
"""

import json
import logging
import uuid
from datetime import UTC, datetime

import httpx
import pytest
import pytest_asyncio
from apscheduler.util import obj_to_ref, ref_to_obj
from google.genai import errors, types
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sqlalchemy import select
from twilio.request_validator import RequestValidator

import app.db.session as db_session_module
from app.ai import gemini_client
from app.channels import outbound
from app.channels.twilio_whatsapp import provider
from app.core import telemetry
from app.core.config import settings
from app.db.models.contact import Contact
from app.db.models.medication import Medication
from app.db.models.reminder import Reminder
from app.db.models.user import User
from app.jobs import scheduler as scheduler_module
from app.jobs.reminders import fire_one
from app.main import app

_exporter = InMemorySpanExporter()
telemetry._tracer_provider.add_span_processor(SimpleSpanProcessor(_exporter))


@pytest.fixture(autouse=True)
def spans():
    _exporter.clear()
    return _exporter.get_finished_spans


@pytest_asyncio.fixture(autouse=True)
async def network_edges(monkeypatch):
    async def _no_typing_indicator(_message_sid):
        return None

    monkeypatch.setattr(provider, "send_typing_indicator", _no_typing_indicator)
    monkeypatch.setattr(outbound, "THROTTLE_SECONDS", 0.0)
    # A full bucket each time: 8 requests/minute is shared by the whole process,
    # so later tests would otherwise queue ~7s behind earlier ones.
    monkeypatch.setattr(
        gemini_client, "_rate_limiter", gemini_client._TokenBucket(gemini_client.RATE_LIMIT_RPM)
    )
    # conftest swaps the engine after gemini_client has already bound the
    # original sessionmaker, so its usage logging needs pointing at the
    # per-test one too.
    monkeypatch.setattr(gemini_client, "async_session", db_session_module.async_session)


@pytest.fixture
def gemini(monkeypatch):
    """Queue what Gemini returns next: a string for a reply, a FunctionCall to
    ask for a tool, or an exception."""
    queue: list = []

    class _Models:
        async def generate_content(self, **_kwargs):
            item = queue.pop(0)
            if isinstance(item, Exception):
                raise item
            return types.GenerateContentResponse(
                model_version="gemini-served-version",
                candidates=[
                    types.Candidate(
                        content=types.Content(role="model", parts=[_part(item)]),
                        finish_reason="STOP",
                    )
                ],
                usage_metadata=types.GenerateContentResponseUsageMetadata(
                    prompt_token_count=100, candidates_token_count=20, total_token_count=170
                ),
            )

    class _Client:
        class aio:  # noqa: N801 - mirrors the SDK's attribute name
            models = _Models()

    monkeypatch.setattr(gemini_client, "_client", _Client)
    return queue


def _part(item: str | types.FunctionCall) -> types.Part:
    return types.Part(text=item) if isinstance(item, str) else types.Part(function_call=item)


def _gemini_error(status: int) -> errors.ClientError:
    return errors.ClientError(status, {"error": {"code": status, "message": "CanaryError"}})


@pytest.fixture
def phone():
    return f"+65{uuid.uuid4().int % 10**10:010d}"


async def _whatsapp(phone: str, body: str, *, sid: str | None = None, signature=None):
    url = f"{settings.public_base_url}/webhooks/twilio"
    form = {
        "MessageSid": sid or f"SM{uuid.uuid4().hex}",
        "AccountSid": settings.twilio_account_sid,
        "From": f"whatsapp:{phone}",
        "To": settings.twilio_whatsapp_from,
        "WaId": phone.lstrip("+"),
        "ProfileName": "CanaryName",
        "Body": body,
        "NumMedia": "0",
    }
    if signature is None:
        signature = RequestValidator(settings.twilio_auth_token).compute_signature(url, form)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # Returns once the background task has finished, not just the response.
        return await client.post(
            "/webhooks/twilio", data=form, headers={"X-Twilio-Signature": signature}
        )


async def _get_user(session, phone: str) -> User:
    result = await session.execute(select(User).where(User.phone_e164 == phone))
    return result.scalar_one()


async def _give_medication(session, user: User, name: str) -> Medication:
    medication = Medication(
        patient_id=user.id,
        name=name,
        dose_text="1 tablet",
        schedule_rrule="FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
        instruction_en="Take one tablet after breakfast.",
        instruction_zh="早餐后服用一片。",
        verified_by=user.id,
        verified_at=datetime.now(UTC),
        active=True,
    )
    session.add(medication)
    await session.commit()
    return medication


def _named(finished, prefix: str) -> list:
    return [s for s in finished if s.name.startswith(prefix)]


def _turn(finished):
    [turn] = _named(finished, "invoke_agent")
    return turn


def _exported(finished) -> str:
    """Everything a backend would receive, as one searchable string."""
    return "\n".join(span.to_json() for span in finished)


# --- the trace -------------------------------------------------------------


async def test_a_message_is_one_connected_trace_from_webhook_to_reply(phone, gemini, spans):
    gemini.append("It is a lovely day.")
    response = await _whatsapp(phone, "tell me something nice")
    assert response.status_code == 200

    finished = spans()
    assert len({s.context.trace_id for s in finished}) == 1

    [webhook] = _named(finished, "webhook")
    turn = _turn(finished)
    assert turn.parent.span_id == webhook.context.span_id
    assert webhook.attributes["app.webhook.outcome"] == "accepted"
    for step in ("outbound.typing_indicator", "gemini.call", "outbound.send"):
        [span] = _named(finished, step)
        assert span.parent.span_id == turn.context.span_id, step

    assert turn.attributes["app.route.intent"] == "conversation"
    assert turn.attributes["app.route.decided_by"] == "model"
    assert turn.attributes["app.agent.steps"] == 1
    assert turn.attributes["app.message.language"] == "en"
    assert turn.attributes["app.turn.first_reply_ms"] >= 0
    assert "app.degraded_reason" not in turn.attributes


async def test_llm_span_has_what_an_llm_backend_needs(phone, gemini, spans):
    gemini.append("Hello there.")
    await _whatsapp(phone, "good morning")

    [request] = _named(spans(), "generate_content")
    attributes = request.attributes
    assert attributes["gen_ai.provider.name"] == "gcp.gemini"
    assert attributes["gen_ai.request.model"] == settings.gemini_model_main
    # "-latest" is an alias; this is the model that actually answered.
    assert attributes["gen_ai.response.model"] == "gemini-served-version"
    assert attributes["gen_ai.response.finish_reasons"] == ("STOP",)
    assert attributes["gen_ai.usage.input_tokens"] == 100
    # 170 total - 100 prompt: 20 visible plus 50 of thinking, which Gemini
    # bills but leaves out of candidates_token_count.
    assert attributes["gen_ai.usage.output_tokens"] == 70
    assert attributes["gen_ai.usage.reasoning.output_tokens"] == 50


async def test_every_span_in_a_turn_is_filterable_by_user_and_conversation(phone, gemini, spans):
    gemini.append("Hello.")
    await _whatsapp(phone, "good morning")
    finished = spans()
    turn = _turn(finished)
    for span in finished:
        if span.name.startswith("webhook"):
            continue  # the user isn't known until it has been parsed
        for key in ("user.id", "gen_ai.conversation.id"):
            assert span.attributes[key] == turn.attributes[key], (span.name, key)


async def test_a_deterministic_answer_shows_no_llm_call(phone, gemini, spans):
    await _whatsapp(phone, "what medicine do I take")
    finished = spans()
    assert _turn(finished).attributes["app.route.intent"] == "show_medications"
    assert _turn(finished).attributes["app.route.decided_by"] == "rule"
    assert not _named(finished, "gemini.call")


async def test_a_tool_call_is_traced_without_its_arguments_or_result(phone, gemini, spans):
    gemini.append(types.FunctionCall(name="get_schedule", args={"start_date": "2031-01-01"}))
    gemini.append(types.FunctionCall(name="get_schedule", args={}))
    gemini.append("You have a quiet day.")
    await _whatsapp(phone, "is anyone coming to see me")

    finished = spans()
    turn = _turn(finished)
    assert turn.attributes["app.route.intent"] == "get_schedule"
    assert turn.attributes["app.route.decided_by"] == "model"
    assert turn.attributes["app.agent.steps"] == 3
    assert len(_named(finished, "gemini.call")) == 3
    tools = _named(finished, "execute_tool get_schedule")
    assert len(tools) == 2
    for tool in tools:
        assert tool.parent.span_id == turn.context.span_id
        assert tool.attributes["gen_ai.operation.name"] == "execute_tool"
        assert tool.attributes["app.tool.outcome"] == "returned"
    assert "2031" not in _exported(finished)


async def test_a_tool_name_the_model_invented_is_not_exported(phone, gemini, spans, metrics):
    gemini.append(types.FunctionCall(name="canary_tool", args={}))
    gemini.append("Sorry, I can't do that.")
    await _whatsapp(phone, "do something odd")
    assert "canary" not in _exported(spans()).lower()
    [point] = metrics()["app.tool.calls"]
    assert point.attributes["gen_ai.tool.name"] == "unknown"


async def test_a_scheduled_reminder_is_its_own_trace(phone, gemini, spans, db_session):
    gemini.append("Hello.")
    await _whatsapp(phone, "good morning")
    user = await _get_user(db_session, phone)
    medication = await _give_medication(db_session, user, "Donepezil")
    reminder = Reminder(
        user_id=user.id,
        kind="medication",
        source="medication",
        source_id=medication.id,
        title_en="medicine",
        title_zh="吃药",
        rrule="FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
        next_fire_at=datetime.now(UTC),
        active=True,
    )
    db_session.add(reminder)
    await db_session.flush()
    _exporter.clear()

    assert await fire_one(db_session, reminder)

    finished = spans()
    turn = _turn(finished)
    assert turn.parent is None
    assert turn.attributes["app.turn.trigger"] == "schedule"
    assert turn.attributes["app.route.intent"] == "medication_reminder"
    [guard] = _named(finished, "guardrail")
    assert guard.attributes["app.guardrail.outcome"] == "passed"


# --- failures --------------------------------------------------------------


async def test_a_retry_is_visible_but_not_called_degraded(phone, gemini, spans):
    gemini.append(_gemini_error(429))
    gemini.append("Hello.")
    await _whatsapp(phone, "good morning")

    finished = spans()
    first, second = sorted(
        _named(finished, "generate_content"), key=lambda s: s.attributes["app.gemini.attempt"]
    )
    assert first.attributes["error.type"] == "ClientError.429"
    assert not first.status.is_ok
    assert "error.type" not in second.attributes
    assert "app.degraded_reason" not in _turn(finished).attributes


async def test_a_polite_fallback_does_not_look_healthy(phone, gemini, spans, stub_twilio_send):
    """The user gets a reply and nothing raises, so without the degraded
    marker this trace would be indistinguishable from a good one."""
    gemini.append(_gemini_error(400))
    await _whatsapp(phone, "good morning")
    assert len(stub_twilio_send) == 1
    assert _turn(spans()).attributes["app.degraded_reason"] == "gemini_failed"


async def test_a_blocked_reply_names_the_guard_but_not_the_drug(phone, gemini, spans, db_session):
    gemini.append("Hello.")
    await _whatsapp(phone, "good morning")
    await _give_medication(db_session, await _get_user(db_session, phone), "Donepezil")
    _exporter.clear()

    gemini.append("Please take your Aricept now.")
    await _whatsapp(phone, "tell me about my day")

    finished = spans()
    assert _turn(finished).attributes["app.degraded_reason"] == "guardrail_unlisted_medication"
    blocked = [s for s in finished if s.attributes.get("app.guardrail.outcome") == "blocked"]
    assert [s.attributes["app.guardrail.name"] for s in blocked] == ["unlisted_medication"]
    assert "aricept" not in _exported(finished).lower()
    assert "donepezil" not in _exported(finished).lower()


async def test_duplicate_delivery_is_marked_and_not_answered_twice(phone, gemini, spans):
    gemini.append("Hello.")
    sid = f"SM{uuid.uuid4().hex}"
    await _whatsapp(phone, "good morning", sid=sid)
    _exporter.clear()
    assert (await _whatsapp(phone, "good morning", sid=sid)).status_code == 200

    [webhook] = spans()
    assert webhook.attributes["app.webhook.outcome"] == "duplicate"


async def test_a_forged_webhook_creates_no_trace(phone, spans):
    assert (await _whatsapp(phone, "hi", signature="forged")).status_code == 403
    assert spans() == ()


# --- DATA-2 ----------------------------------------------------------------


async def test_no_private_content_reaches_the_exporter(phone, gemini, spans):
    gemini.append("CanaryReply for you.")
    await _whatsapp(phone, "CanaryQuestion about my day")
    exported = _exported(spans())
    assert "canary" not in exported.lower()
    assert phone.lstrip("+") not in exported


async def test_exception_text_is_not_exported(phone, gemini, spans, monkeypatch):
    """The usual leak: an exception whose message quotes the data."""

    async def _twilio_down(to, body):
        raise RuntimeError(f"could not deliver {body!r} to {to}")

    monkeypatch.setattr(provider, "send_text", _twilio_down)
    gemini.append("CanaryReply for you.")
    with pytest.raises(RuntimeError):
        await _whatsapp(phone, "good morning")

    finished = spans()
    assert _turn(finished).attributes["error.type"] == "RuntimeError"
    assert all(not span.events for span in finished)
    assert all(span.status.description is None for span in finished)
    assert "canary" not in _exported(finished).lower()
    assert phone.lstrip("+") not in _exported(finished)


def test_an_attribute_nobody_approved_is_dropped(spans):
    with telemetry.span("step", attributes={"app.pipeline": "ok", "message.body": "private"}):
        pass
    [span] = spans()
    assert dict(span.attributes) == {"app.pipeline": "ok"}


# --- SAFETY-2 --------------------------------------------------------------


async def _patient_with_emergency_contact(phone, gemini, session) -> str:
    gemini.append("Hello.")
    await _whatsapp(phone, "good morning")
    user = await _get_user(session, phone)
    contact_phone = f"+65{uuid.uuid4().int % 10**10:010d}"
    session.add(
        Contact(
            user_id=user.id,
            display_name="Mei Ling",
            phone_e164=contact_phone,
            relationship="daughter",
            is_emergency=True,
            priority=1,
            source="manual",
        )
    )
    await session.commit()
    _exporter.clear()
    return contact_phone


async def test_the_sos_trace_proves_no_llm_was_involved(phone, gemini, spans, db_session):
    await _patient_with_emergency_contact(phone, gemini, db_session)
    await _whatsapp(phone, "help")

    finished = spans()
    turn = _turn(finished)
    assert turn.attributes["app.route.intent"] == "sos"
    assert turn.attributes["app.sos.outcome"] == "reached"
    assert not _named(finished, "gemini.call")
    alert, reply = sorted(_named(finished, "outbound.send"), key=lambda s: s.start_time)
    assert alert.attributes["app.outbound.type"] == "urgent"
    assert reply.attributes["app.outbound.type"] == "text"


async def test_sos_still_works_when_telemetry_is_broken(
    phone, gemini, db_session, stub_twilio_send, monkeypatch
):
    contact_phone = await _patient_with_emergency_contact(phone, gemini, db_session)
    stub_twilio_send.clear()

    def _explode(*_args, **_kwargs):
        raise RuntimeError("telemetry bug")

    class _BrokenInstruments:
        def __getattr__(self, _name):
            _explode()

    monkeypatch.setattr(telemetry, "_instruments", _BrokenInstruments())
    monkeypatch.setattr(_exporter, "export", _explode)

    assert (await _whatsapp(phone, "help")).status_code == 200
    assert [to for to, _body in stub_twilio_send] == [contact_phone, phone]


# --- logs, metrics, jobs, config -------------------------------------------


async def test_log_lines_carry_the_trace_id(phone, gemini, spans, caplog):
    gemini.append("Hello.")
    with caplog.at_level(logging.INFO):
        await _whatsapp(phone, "good morning")
    sent = [json.loads(m) for m in caplog.messages if '"outbound_sent"' in m]
    trace_id = format(_turn(spans()).context.trace_id, "032x")
    assert [line["trace_id"] for line in sent] == [trace_id]


@pytest.fixture
def metrics(monkeypatch):
    monkeypatch.setattr(telemetry, "_instruments", telemetry._instruments)
    monkeypatch.setattr(telemetry, "_meter_provider", None)
    reader = InMemoryMetricReader()
    telemetry.configure_metrics(reader)

    def _collect() -> dict[str, list]:
        data = reader.get_metrics_data()
        return {
            metric.name: list(metric.data.data_points)
            for resource in data.resource_metrics
            for scope in resource.scope_metrics
            for metric in scope.metrics
        }

    return _collect


async def test_metrics_answer_the_router_question_without_user_ids(phone, gemini, metrics):
    gemini.append("Hello.")
    await _whatsapp(phone, "good morning")
    await _whatsapp(phone, "what medicine do I take")

    collected = metrics()
    turns = {
        point.attributes["app.route.decided_by"]: point.count
        for point in collected["app.turn.duration"]
    }
    assert turns == {"model": 1, "rule": 1}
    tokens = {
        point.attributes["gen_ai.token.type"]: point.sum
        for point in collected["gen_ai.client.token.usage"]
    }
    assert tokens == {"input": 100, "output": 70}
    for points in collected.values():
        for point in points:
            assert not {"user.id", "app.message.sid"} & set(point.attributes)


def test_sos_counters_exist_before_the_first_sos(metrics):
    """Otherwise an alert on increase() can't see the first failure."""
    points = metrics()["app.sos.triggers"]
    assert {p.attributes["app.sos.outcome"]: p.value for p in points} == dict.fromkeys(
        telemetry.SOS_OUTCOMES, 0
    )


async def test_job_outcomes_are_counted_and_failures_still_raise(metrics, spans):
    calls = []

    @telemetry.observed_job("demo_job")
    async def _job():
        calls.append(1)
        if len(calls) == 2:
            raise ValueError("boom")
        return "result"

    assert await _job() == "result"
    with pytest.raises(ValueError):
        await _job()

    collected = metrics()
    runs = {p.attributes["app.job.outcome"]: p.value for p in collected["app.job.runs"]}
    assert runs == {"success": 1, "error": 1}
    assert len(collected["app.job.last_success"]) == 1
    assert spans() == ()  # a poller ticking is not worth a trace


def test_every_scheduled_job_is_observed_and_survives_the_job_store(monkeypatch):
    """APScheduler persists a job as "module:qualname" and looks it up again
    after a redeploy - a wrapper that broke that would silently stop reminders."""
    added = {}

    class _FakeScheduler:
        def add_job(self, func, *_args, id, **_kwargs):  # noqa: A002 - APScheduler's name
            added[id] = func

        def start(self):
            pass

    monkeypatch.setattr(scheduler_module, "scheduler", _FakeScheduler())
    scheduler_module.start()

    assert len(added) == 10
    for job_id, func in added.items():
        assert hasattr(func, "__wrapped__"), f"{job_id} is missing @telemetry.observed_job"
        assert ref_to_obj(obj_to_ref(func)) is func, job_id


@pytest.mark.parametrize(
    ("metrics_endpoint", "expected_endpoint", "expected_headers"),
    [
        (None, "https://traces.example/otel/v1/metrics", {"authorization": "Basic abc=="}),
        # A different host must not be sent the trace vendor's credentials.
        ("https://metrics.example/v1/metrics", "https://metrics.example/v1/metrics", {}),
    ],
)
def test_endpoint_and_credential_wiring(
    monkeypatch, metrics_endpoint, expected_endpoint, expected_headers
):
    seen = {}

    class _FakeProvider:
        def add_span_processor(self, _processor):
            pass

    monkeypatch.setattr(telemetry, "_tracer_provider", _FakeProvider())
    monkeypatch.setattr(telemetry, "BatchSpanProcessor", lambda exporter: exporter)
    monkeypatch.setattr(telemetry, "OTLPSpanExporter", lambda **kw: seen.update(traces=kw))
    monkeypatch.setattr(telemetry, "OTLPMetricExporter", lambda **kw: seen.update(metrics=kw))
    monkeypatch.setattr(telemetry, "PeriodicExportingMetricReader", lambda exporter: exporter)
    monkeypatch.setattr(telemetry, "configure_metrics", lambda reader: None)
    monkeypatch.setattr(settings, "otel_exporter_otlp_endpoint", "https://traces.example/otel/")
    monkeypatch.setattr(settings, "otel_exporter_otlp_headers", "Authorization=Basic abc==")
    monkeypatch.setattr(settings, "otel_exporter_otlp_metrics_endpoint", metrics_endpoint)

    telemetry.configure()

    assert seen["traces"]["endpoint"] == "https://traces.example/otel/v1/traces"
    assert seen["traces"]["headers"] == {"authorization": "Basic abc=="}
    assert seen["metrics"]["endpoint"] == expected_endpoint
    assert seen["metrics"]["headers"] == expected_headers
