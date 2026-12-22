import asyncio
import json
import random
import re
import time
import uuid
from dataclasses import dataclass, field

from google import genai
from google.genai import types

from app.core import telemetry
from app.core.config import settings
from app.core.logging import get_logger
from app.db.models.ai_usage import AIUsage
from app.db.session import async_session

logger = get_logger(__name__)

TEXT_TIMEOUT_SECONDS = 15
MEDIA_TIMEOUT_SECONDS = 45
BATCH_TIMEOUT_SECONDS = 30  # text-only, but up to 25 items in and a JSON array out
MAX_ATTEMPTS = 3
RATE_LIMIT_RPM = 8  # comfortably under the ~10-15 RPM free-tier ceiling

_client = genai.Client(api_key=settings.gemini_api_key)


class _TokenBucket:
    """Local rate limiter so we fail slow (queue here) rather than get 429'd mid-demo."""

    def __init__(self, rate_per_minute: int) -> None:
        self._capacity = float(rate_per_minute)
        self._tokens = float(rate_per_minute)
        self._rate_per_second = rate_per_minute / 60.0
        self._last_refill = time.monotonic()
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        async with self._lock:
            now = time.monotonic()
            self._tokens = min(
                self._capacity, self._tokens + (now - self._last_refill) * self._rate_per_second
            )
            self._last_refill = now
            if self._tokens < 1:
                wait = (1 - self._tokens) / self._rate_per_second
                await asyncio.sleep(wait)
                self._tokens = 0
                self._last_refill = time.monotonic()
            else:
                self._tokens -= 1


_rate_limiter = _TokenBucket(RATE_LIMIT_RPM)


def _is_retryable(exc: Exception) -> bool:
    status = getattr(exc, "code", None)
    if isinstance(status, int):
        return status == 429 or 500 <= status < 600
    return exc.__class__.__name__ == "ServerError"


async def _log_usage(
    *,
    user_id: uuid.UUID | None,
    pipeline: str,
    model: str,
    input_tokens: int | None,
    output_tokens: int | None,
    latency_ms: int,
    outcome: str,
) -> None:
    try:
        async with async_session() as session:
            session.add(
                AIUsage(
                    user_id=user_id,
                    pipeline=pipeline,
                    model=model,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    latency_ms=latency_ms,
                    outcome=outcome,
                )
            )
            await session.commit()
    except Exception:
        logger.exception("ai_usage_log_failed")


def _visible_text(response) -> str:
    """The words meant for the user. Not `response.text`, which logs a warning
    whenever a function call is also present."""
    candidates = response.candidates or []
    content = candidates[0].content if candidates else None
    parts = (content.parts if content else None) or []
    return "".join(part.text for part in parts if part.text and not part.thought)


async def _call_model(
    *,
    system_prompt: str,
    contents,
    pipeline: str,
    model: str,
    user_id: uuid.UUID | None,
    timeout_seconds: int,
    tool_config: dict | None = None,
):
    """Shared retry/timeout/rate-limit/usage-logging core - the only place
    that actually calls the Gemini SDK (§12: THE ONLY MODULE THAT CALLS
    GEMINI). Returns the raw response on success, None on any failure;
    callers extract .text themselves since text vs audio-transcription
    callers parse it differently.

    The span covers the whole wait the user experiences: our own rate limiter,
    every retry, and the backoff between them."""
    with telemetry.span("gemini.call", attributes={"app.pipeline": pipeline}) as span:
        queued_at = time.monotonic()
        await _rate_limiter.acquire()
        waited_ms = int((time.monotonic() - queued_at) * 1000)
        telemetry.set_attributes(span, {"app.gemini.rate_limit_wait_ms": waited_ms})
        return await _request_with_retries(
            system_prompt=system_prompt,
            contents=contents,
            pipeline=pipeline,
            model=model,
            user_id=user_id,
            timeout_seconds=timeout_seconds,
            tool_config=tool_config,
        )


async def _request_with_retries(
    *,
    system_prompt: str,
    contents,
    pipeline: str,
    model: str,
    user_id: uuid.UUID | None,
    timeout_seconds: int,
    tool_config: dict | None,
):
    config = types.GenerateContentConfig(system_instruction=system_prompt, **(tool_config or {}))
    for attempt in range(1, MAX_ATTEMPTS + 1):
        start = time.monotonic()
        try:
            with telemetry.llm_request(model=model, pipeline=pipeline, attempt=attempt) as span:
                response = await asyncio.wait_for(
                    _client.aio.models.generate_content(
                        model=model,
                        contents=contents,
                        config=config,
                    ),
                    timeout=timeout_seconds,
                )
                telemetry.record_llm_response(span, response, model=model, pipeline=pipeline)
        except TimeoutError:
            latency_ms = int((time.monotonic() - start) * 1000)
            logger.warning("gemini_timeout", pipeline=pipeline, attempt=attempt)
            await _log_usage(
                user_id=user_id,
                pipeline=pipeline,
                model=model,
                input_tokens=None,
                output_tokens=None,
                latency_ms=latency_ms,
                outcome="timeout",
            )
            telemetry.record_degraded("gemini_timeout")
            return None
        except Exception as exc:
            latency_ms = int((time.monotonic() - start) * 1000)
            if _is_retryable(exc) and attempt < MAX_ATTEMPTS:
                backoff = (2 ** (attempt - 1)) + random.uniform(0, 1)
                logger.warning(
                    "gemini_retry",
                    pipeline=pipeline,
                    attempt=attempt,
                    backoff_s=round(backoff, 2),
                    error_class=exc.__class__.__name__,
                )
                await asyncio.sleep(backoff)
                continue
            logger.error(
                "gemini_call_failed",
                pipeline=pipeline,
                attempt=attempt,
                error_class=exc.__class__.__name__,
            )
            await _log_usage(
                user_id=user_id,
                pipeline=pipeline,
                model=model,
                input_tokens=None,
                output_tokens=None,
                latency_ms=latency_ms,
                outcome="failed",
            )
            telemetry.record_degraded("gemini_failed")
            return None
        else:
            latency_ms = int((time.monotonic() - start) * 1000)
            usage = getattr(response, "usage_metadata", None)
            await _log_usage(
                user_id=user_id,
                pipeline=pipeline,
                model=model,
                input_tokens=getattr(usage, "prompt_token_count", None) if usage else None,
                output_tokens=getattr(usage, "candidates_token_count", None) if usage else None,
                latency_ms=latency_ms,
                outcome="success",
            )
            if not _visible_text(response) and not response.function_calls:
                # A "successful" call with nothing in it, e.g. blocked by
                # Gemini's own safety filter - finish_reasons says which.
                telemetry.record_degraded("gemini_empty")
            return response

    return None


# --- tool calling -----------------------------------------------------------
#
# The agent loop (app/agent/loop.py) works in these types, so this stays the
# only module that knows what a Gemini message looks like.


@dataclass(frozen=True)
class ToolDeclaration:
    name: str
    description: str
    parameters: dict | None  # JSON Schema


@dataclass(frozen=True)
class ToolCall:
    name: str
    args: dict
    id: str | None = None


@dataclass(frozen=True)
class ModelTurn:
    text: str
    calls: list[ToolCall] = field(default_factory=list)
    # Exactly what the model sent, to hand straight back on the next step.
    # Gemini 3 signs its function calls and rejects the follow-up with a 400 if
    # a signature is missing, so never rebuild this from `calls`.
    content: types.Content | None = None


def user_message(text: str) -> types.Content:
    return types.Content(role="user", parts=[types.Part(text=text)])


def tool_results_message(results: list[tuple[ToolCall, dict]]) -> types.Content:
    """Every result for one ModelTurn, together: Gemini wants all of a step's
    calls followed by all of its responses, never interleaved."""
    return types.Content(
        role="user",
        parts=[
            types.Part(
                function_response=types.FunctionResponse(
                    id=call.id, name=call.name, response=response
                )
            )
            for call, response in results
        ],
    )


async def generate_turn(
    *,
    system_prompt: str,
    messages: list[types.Content],
    tools: list[ToolDeclaration],
    allow_tool_calls: bool,
    pipeline: str,
    model: str | None = None,
    user_id: uuid.UUID | None = None,
) -> ModelTurn | None:
    """One step of a conversation: the model either answers or asks for tools.
    It never runs one - that's the caller's decision.

    Returns None on any failure after retries/timeout — callers must have a
    degraded-mode fallback (every external call has a timeout and a fallback).
    """
    mode = types.FunctionCallingConfigMode.AUTO
    if not allow_tool_calls:
        mode = types.FunctionCallingConfigMode.NONE
    response = await _call_model(
        system_prompt=system_prompt,
        contents=messages,
        pipeline=pipeline,
        model=model or settings.gemini_model_main,
        user_id=user_id,
        timeout_seconds=TEXT_TIMEOUT_SECONDS,
        tool_config={
            "tools": [
                types.Tool(
                    function_declarations=[
                        types.FunctionDeclaration(
                            name=tool.name,
                            description=tool.description,
                            parameters=(
                                types.Schema.model_validate(tool.parameters)
                                if tool.parameters
                                else None
                            ),
                        )
                        for tool in tools
                    ]
                )
            ],
            "tool_config": types.ToolConfig(
                function_calling_config=types.FunctionCallingConfig(mode=mode)
            ),
            "automatic_function_calling": types.AutomaticFunctionCallingConfig(disable=True),
        },
    )
    if response is None:
        return None
    text = _visible_text(response).strip()
    calls = [
        ToolCall(name=call.name or "", args=dict(call.args or {}), id=call.id)
        for call in response.function_calls or []
    ]
    if not allow_tool_calls:
        calls = []
    if not text and not calls:
        return None
    return ModelTurn(text=text, calls=calls, content=response.candidates[0].content)


_TRANSCRIBE_PROMPT = (
    "Transcribe this voice message verbatim, keeping any mixed English/Mandarin "
    "words exactly as spoken - do not force it into one language. Respond with "
    "raw JSON only, no markdown fences, in exactly this shape: "
    '{"transcript": "...", "language": "en|zh-Hans|mixed", "confidence": 0.0-1.0}'
)


def _parse_transcription_json(raw: str) -> dict | None:
    cleaned = raw.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`").removeprefix("json").strip()
    try:
        data = json.loads(cleaned)
        return {
            "transcript": str(data.get("transcript", "")).strip(),
            "language": data.get("language"),
            "confidence": float(data.get("confidence", 0.0)),
        }
    except (json.JSONDecodeError, ValueError, TypeError, AttributeError):
        logger.warning("gemini_transcription_parse_failed")
        telemetry.record_degraded("gemini_unparseable")
        return None


async def transcribe_audio(
    *,
    audio_bytes: bytes,
    mime_type: str,
    pipeline: str,
    model: str | None = None,
    user_id: uuid.UUID | None = None,
) -> dict | None:
    """§06 §6.1: one call transcribes AND detects language (en|zh-Hans|mixed)
    in the same pass - Gemini reads mixed-script speech in context instead of
    forcing single-language identification the way Whisper would.

    Returns {"transcript", "language", "confidence"} or None on failure/
    unparseable output - same degrade-with-fallback contract as generate_turn.
    """
    audio_part = types.Part.from_bytes(data=audio_bytes, mime_type=mime_type)
    response = await _call_model(
        system_prompt="You are a precise speech transcription assistant.",
        contents=[_TRANSCRIBE_PROMPT, audio_part],
        pipeline=pipeline,
        model=model or settings.gemini_model_main,
        user_id=user_id,
        timeout_seconds=MEDIA_TIMEOUT_SECONDS,
    )
    if response is None or not response.text:
        return None
    return _parse_transcription_json(response.text)


_CLASSIFY_PROMPT = """Classify each email below for an elderly dementia patient's inbox. \
For each one decide:
- category: one of medical, family, appointment, admin, other. Use "medical" for hospitals, \
clinics, doctors, lab results, pharmacies.
- priority: 1-5. Use 5 only for something time-sensitive in the next 48 hours.
- needs_action: true if the patient or their caregiver needs to do something about it.
- summary_en: one plain-language sentence, no jargon. If the email is about an appointment, \
visit, or deadline, that sentence must state its date and time, e.g. "Your eye check-up is on \
5 August at 10 in the morning." Never leave the date or time out to keep the sentence short - \
this summary is the only record the patient is ever shown.
- summary_zh: the same sentence in Simplified Chinese.

Each email includes "received", the date it arrived. If the email gives a date relatively \
("next Tuesday", "tomorrow"), work out the actual date from "received" and use that instead. If \
the email states no date or time at all, say so plainly - never invent one.

Never state a medication name or dose in a summary, even if the email mentions one - medication \
information only ever comes from a caregiver-verified record, never from an email.

Respond with raw JSON only, no markdown fences, as a JSON array in exactly this shape:
[{"id": "...", "category": "...", "priority": 1-5, "needs_action": true, \
"summary_en": "...", "summary_zh": "..."}]

Emails:
"""


def _parse_classification_json(raw: str) -> list[dict] | None:
    cleaned = raw.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`").removeprefix("json").strip()
    try:
        data = json.loads(cleaned)
        if not isinstance(data, list):
            return None
        return [
            {
                "id": str(item.get("id", "")),
                "category": item.get("category") or "other",
                "priority": max(1, min(5, int(item.get("priority", 1)))),
                "needs_action": bool(item.get("needs_action", False)),
                "summary_en": str(item.get("summary_en", "")).strip(),
                "summary_zh": str(item.get("summary_zh", "")).strip(),
            }
            for item in data
        ]
    except (json.JSONDecodeError, ValueError, TypeError, AttributeError):
        logger.warning("gemini_classification_parse_failed")
        telemetry.record_degraded("gemini_unparseable")
        return None


_VISION_PROMPT = """Look at this photo for an elderly dementia patient's WhatsApp assistant. \
Classify it and extract what's useful, in one pass.

First decide "kind":
- "pill_bottle": a medicine bottle, blister pack, or pill box label.
- "prescription": a prescription slip, lab report, appointment letter, or discharge note.
- "document": any other printed or handwritten document, form, or letter.
- "scene": a place, street, room, or object - not a document, not a person.
- "person": a photo of one or more people.
- "other": anything that doesn't fit above.

If it is a pill_bottle or prescription, also extract the printed text VERBATIM in its original \
script - never translate or paraphrase it in that field, and never add anything that isn't \
printed on the label or page. Never state a dose, frequency, or instruction as advice to take -\
 only report what is printed as text.

For "person" images, describe generically ("two people smiling in a garden") - never attempt to \
identify anyone, even if they might be a known contact. For "scene" images, describe simply and \
concretely, e.g. what kind of place this looks like.

Respond with raw JSON only, no markdown fences, in exactly this shape:
{"kind": "pill_bottle|prescription|document|scene|person|other",
 "text_verbatim": "verbatim printed text, original script, empty string if none",
 "script": "han|latin|mixed|none",
 "structured": {"drug_name": null, "dose": null, "frequency": null},
 "description_en": "two or three simple, short sentences in English",
 "description_zh": "the same meaning, in Simplified Chinese",
 "confidence": 0.0-1.0}
"""


def _parse_vision_json(raw: str) -> dict | None:
    cleaned = raw.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`").removeprefix("json").strip()
    try:
        data = json.loads(cleaned)
        structured = data.get("structured") or {}
        return {
            "kind": data.get("kind") or "other",
            "text_verbatim": str(data.get("text_verbatim", "")).strip(),
            "script": data.get("script") or "none",
            "structured": {
                "drug_name": structured.get("drug_name"),
                "dose": structured.get("dose"),
                "frequency": structured.get("frequency"),
            },
            "description_en": str(data.get("description_en", "")).strip(),
            "description_zh": str(data.get("description_zh", "")).strip(),
            "confidence": float(data.get("confidence", 0.0)),
        }
    except (json.JSONDecodeError, ValueError, TypeError, AttributeError):
        logger.warning("gemini_vision_parse_failed")
        telemetry.record_degraded("gemini_unparseable")
        return None


async def analyze_image(
    *,
    image_bytes: bytes,
    mime_type: str,
    location_hint: str | None = None,
    pipeline: str,
    model: str | None = None,
    user_id: uuid.UUID | None = None,
) -> dict | None:
    """§05 §5.3 + §06 §6.3/§6.4: one call classifies AND extracts - never a
    second call for OCR, per the one-AI-call-per-message rule (§05 §5.7).
    `location_hint` folds in the most recent location_ping (if <1h old) as
    optional scene context, rather than a separate call after the fact.

    Returns the parsed dict or None on failure/unparseable output - callers
    must have a degraded-mode fallback.
    """
    prompt = _VISION_PROMPT
    if location_hint:
        prompt += (
            f'\nThe patient\'s last known location (within the past hour): "{location_hint}". '
            "Only use this if the photo looks like it could be taken there; ignore it otherwise."
        )
    image_part = types.Part.from_bytes(data=image_bytes, mime_type=mime_type)
    response = await _call_model(
        system_prompt=(
            "You are a careful vision assistant for an elderly dementia patient. You never "
            "diagnose, never confirm a photographed medicine as the patient's own prescribed "
            "medication, and never identify people from photos."
        ),
        contents=[prompt, image_part],
        pipeline=pipeline,
        model=model or settings.gemini_model_main,
        user_id=user_id,
        timeout_seconds=MEDIA_TIMEOUT_SECONDS,
    )
    if response is None or not response.text:
        return None
    return _parse_vision_json(response.text)


_DOCUMENT_PROMPT = """This PDF was sent by an elderly dementia patient over WhatsApp. Summarise \
it for the patient and their caregiver.

Identify what kind of document this is, who it is from, and any key dates. Write the summary at \
a logistics level only - what the document is and what the patient is being asked to do (e.g. \
"this is a prescription from Dr Tan dated 12 July - please check with your caregiver"). If the \
document gives an appointment or a deadline, the summary must state its date and time and where \
to go; a summary that mentions an appointment without saying when it is has failed. Never \
extract medication names, doses, or instructions as actionable advice to take; if the document \
mentions medicine, say only that it mentions medicine and that a caregiver should check it.

Respond with raw JSON only, no markdown fences, in exactly this shape:
{"doc_kind": "prescription|lab_report|appointment_letter|discharge_note|other",
 "extracted_text": "the document's text content, verbatim, truncated if very long",
 "summary_en": "three to five short, simple sentences in English",
 "summary_zh": "the same meaning, in Simplified Chinese"}
"""


def _parse_document_json(raw: str) -> dict | None:
    cleaned = raw.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`").removeprefix("json").strip()
    try:
        data = json.loads(cleaned)
        return {
            "doc_kind": data.get("doc_kind") or "other",
            "extracted_text": str(data.get("extracted_text", "")).strip(),
            "summary_en": str(data.get("summary_en", "")).strip(),
            "summary_zh": str(data.get("summary_zh", "")).strip(),
        }
    except (json.JSONDecodeError, ValueError, TypeError, AttributeError):
        logger.warning("gemini_document_parse_failed")
        telemetry.record_degraded("gemini_unparseable")
        return None


async def summarize_document(
    *,
    pdf_bytes: bytes,
    pipeline: str,
    model: str | None = None,
    user_id: uuid.UUID | None = None,
) -> dict | None:
    """§05 §5.4: sends the PDF bytes directly as a document part - Gemini
    reads scanned pages as images in the same call, so there's no separate
    OCR step. Returns None on failure; callers fall back to a pypdf text
    extract (app/vision/pdf.py) per the degraded-mode contract.
    """
    pdf_part = types.Part.from_bytes(data=pdf_bytes, mime_type="application/pdf")
    response = await _call_model(
        system_prompt=(
            "You are a careful document-summarising assistant for an elderly dementia "
            "patient's caregiver-monitored WhatsApp assistant."
        ),
        contents=[_DOCUMENT_PROMPT, pdf_part],
        pipeline=pipeline,
        model=model or settings.gemini_model_main,
        user_id=user_id,
        timeout_seconds=MEDIA_TIMEOUT_SECONDS,
    )
    if response is None or not response.text:
        return None
    return _parse_document_json(response.text)


async def classify_emails(
    *,
    emails: list[dict],
    pipeline: str,
    model: str | None = None,
    user_id: uuid.UUID | None = None,
) -> list[dict] | None:
    """§04 §4.2: one call classifies up to 25 emails at once, not one call
    per email - this is what keeps email summaries pre-computed at sync
    time so 'any important emails?' costs zero AI calls at read time.

    `emails` items: {"id", "from", "subject", "snippet", "received"} - the
    local-time "received" is what lets a relative date in the snippet ("next
    Tuesday") be resolved into the summary instead of lost. Returns a list of
    {"id","category","priority","needs_action","summary_en","summary_zh"}
    or None on failure - callers must have a degraded-mode fallback.
    """
    if not emails:
        return []

    prompt = _CLASSIFY_PROMPT + json.dumps(emails, ensure_ascii=False)
    response = await _call_model(
        system_prompt=(
            "You are a careful email triage assistant for an elderly dementia "
            "patient's caregiver-monitored inbox."
        ),
        contents=prompt,
        pipeline=pipeline,
        model=model or settings.gemini_model_main,
        user_id=user_id,
        timeout_seconds=BATCH_TIMEOUT_SECONDS,
    )
    if response is None or not response.text:
        return None
    return _parse_classification_json(response.text)


# §17 set medication: the caregiver describes the schedule in their own
# words instead of picking from a fixed menu - see the comment this
# replaces in i18n/strings.py for the original concern (a misread schedule
# drives real reminder timing). The mitigation is NOT trusting this parse -
# it's the caller (caregiver.py) echoing rrule/label back in plain language
# and writing only on an explicit yes, same "parse -> confirm -> write"
# discipline as every other free-text field in that flow (name, dose).
# BYHOUR/BYMINUTE only ever encode the clock time; a meal-relation phrase
# ("before meals", "empty stomach") is descriptive text in the label, never
# something that shifts the hour on its own - RRULE has no concept of meal
# timing, so inventing an hour for it would be exactly the silent-drift
# risk this whole design is trying to avoid.
_MEDICATION_SCHEDULE_PROMPT = """A caregiver just described, in their own words, when a \
dementia patient should take a medicine. Turn this into a daily recurrence rule.

Canonical clock times, unless the caregiver states an exact time themselves: morning = 8:00, \
midday/with lunch = 13:00, evening = 20:00. If the caregiver gives an exact time \
("7am", "9:30pm"), use that exact hour and minute instead of the canonical one.

Produce one BYHOUR entry per time of day mentioned (comma-separated for more than one, e.g. \
"8,20" for twice a day). Every entry must share the same BYMINUTE unless the caregiver gave \
different exact minutes for different times.

A meal-relation phrase ("before meals", "empty stomach", "with food", "after dinner") is never \
itself a clock time - fold it into the label text only, and if the caregiver gave no separate \
time-of-day information at all beyond a meal reference, use the canonical time for whichever \
meal is implied (breakfast/morning meal -> 8:00, lunch -> 13:00, dinner/evening meal -> 20:00).

If the text does not describe a recurring daily schedule at all (nonsense, or something \
unrelated), set "parseable" to false and leave the other fields empty.

Respond with raw JSON only, no markdown fences, in exactly this shape:
{"parseable": true|false,
 "rrule": "FREQ=DAILY;BYHOUR=<one or more comma-separated hours>;BYMINUTE=<minute>",
 "label_en": "short plain-language description a caregiver would recognise as correct, \
e.g. 'once a day, in the morning, before food'",
 "label_zh": "the same meaning, in Simplified Chinese"}
"""

# The only shape allowed to reach a caller - anchors FREQ=DAILY, one or more
# 0-23 hours, and a 0-59 minute, so a malformed or out-of-range value from
# the model can never reach the reminder scheduler. This is the deterministic
# backstop on the machine-readable side; the confirm-echo is the backstop on
# the human-readable side - together they're what makes this safe to leave
# free-text at all (see the module comment above).
_SCHEDULE_RRULE_RE = re.compile(
    r"^FREQ=DAILY;BYHOUR=(?:[01]?\d|2[0-3])(?:,(?:[01]?\d|2[0-3]))*;BYMINUTE=[0-5]?\d$"
)


def _parse_medication_schedule_json(raw: str) -> dict | None:
    cleaned = raw.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`").removeprefix("json").strip()
    try:
        data = json.loads(cleaned)
        if not data.get("parseable"):
            return None
        rrule = str(data.get("rrule", "")).strip()
        label_en = str(data.get("label_en", "")).strip()
        label_zh = str(data.get("label_zh", "")).strip()
        if not _SCHEDULE_RRULE_RE.match(rrule) or not label_en or not label_zh:
            logger.warning("gemini_medication_schedule_invalid_shape")
            telemetry.record_degraded("gemini_unparseable")
            return None
        return {"rrule": rrule, "label_en": label_en, "label_zh": label_zh}
    except (json.JSONDecodeError, ValueError, TypeError, AttributeError):
        logger.warning("gemini_medication_schedule_parse_failed")
        telemetry.record_degraded("gemini_unparseable")
        return None


async def parse_medication_schedule(
    text: str,
    *,
    pipeline: str,
    model: str | None = None,
    user_id: uuid.UUID | None = None,
) -> dict | None:
    """§17 set medication, schedule step. Returns {"rrule", "label_en",
    "label_zh"} or None on failure/unparseable/invalid shape - callers
    (caregiver.py) must re-prompt the caregiver in that case, never fall
    back to guessing a schedule (SAFETY-1).
    """
    response = await _call_model(
        system_prompt=(
            "You are a careful scheduling assistant for an elderly dementia patient's "
            "caregiver-monitored medication reminders."
        ),
        contents=_MEDICATION_SCHEDULE_PROMPT + f'\n\nCaregiver said: "{text}"',
        pipeline=pipeline,
        model=model or settings.gemini_model_main,
        user_id=user_id,
        timeout_seconds=TEXT_TIMEOUT_SECONDS,
    )
    if response is None or not response.text:
        return None
    return _parse_medication_schedule_json(response.text)
