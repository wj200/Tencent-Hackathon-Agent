"""What the agent can look up, and who is trusted to say it (docs/05 §5.1).

The model chooses, code answers. A tool's `run` reads stored facts and renders
the reply from a template, so the model's only influence on most answers is
WHICH one is given - the worst it can do is answer a different question
truthfully. Two flags on `Tool` decide how far even that goes:

pinned    An unmistakable phrase runs the tool before the model is asked
          anything. For health records, the way home, and "say that again":
          being wrong, or being unavailable, is not acceptable there.
verbatim  The text goes to the person exactly as rendered and never back
          through the model. False only where composing an answer is the point.

Every tool is read-only. A calendar invite or email that talks the model into
something can, at most, make it show the patient their own data.
"""

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.context import format_event_line
from app.db.models.user import User
from app.google import oauth as google_oauth
from app.i18n.strings import (
    BLOOD_TYPE_RESULT,
    BLOOD_TYPE_RESULT_CAREGIVER,
    BLOODWORK_RESULT,
    BLOODWORK_RESULT_CAREGIVER,
    CONNECT_GOOGLE_LINK,
    HOME_ADDRESS_RESULT,
    HOME_ADDRESS_RESULT_CAREGIVER,
    MEDICATION_GUARD_FALLBACK_CAREGIVER,
    MEDICATION_QUESTION_FALLBACK,
    NEXT_APPOINTMENT,
    NEXT_APPOINTMENT_CAREGIVER,
    NEXT_APPOINTMENT_LOCATION,
    NO_BLOODWORK,
    NO_BLOODWORK_CAREGIVER,
    NO_HOME_ADDRESS,
    NO_HOME_ADDRESS_CAREGIVER,
    NO_IMPORTANT_EMAILS,
    NO_IMPORTANT_EMAILS_CAREGIVER,
    NO_MEDICATIONS,
    NO_MEDICATIONS_CAREGIVER,
    NO_UPCOMING_APPOINTMENTS,
    NO_UPCOMING_APPOINTMENTS_CAREGIVER,
)
from app.safety import medication_guard
from app.services import calendar as calendar_service
from app.services import caregiver as caregiver_service
from app.services import conversation as conversation_service
from app.services import documents as documents_service
from app.services import email as email_service
from app.services import medications as medications_service


@dataclass(frozen=True)
class ToolContext:
    session: AsyncSession
    speaker: User  # who is asking, and who receives the reply
    patient: User  # whose data it is - the same person unless a caregiver asks
    language: str

    @property
    def for_caregiver(self) -> bool:
        return self.speaker.id != self.patient.id


@dataclass(frozen=True)
class ToolResult:
    text: str
    count: int | None = None  # records behind it; 0 explains a "nothing on file"


@dataclass(frozen=True)
class Tool:
    name: str
    description: str  # all the model has to go on when choosing
    # None means "nothing to say", so a pinned phrase can fall through.
    run: Callable[[ToolContext, dict], Awaitable[ToolResult | None]]
    phrases: re.Pattern | None = None
    pinned: bool = False
    verbatim: bool = True
    # Kept out of the history later prompts are built from (ai/context.py), so
    # the model can't repeat a health fact from memory instead of looking it up.
    private: bool = False
    patient_only: bool = False
    parameters: dict | None = None  # JSON Schema

    def __post_init__(self) -> None:
        if (self.pinned or self.private) and not self.verbatim:
            raise ValueError(f"{self.name}: must be verbatim, or the model gets to reword it")


def _phrases(*phrases: str) -> re.Pattern:
    """Substrings, subject-agnostic on purpose: "what medicine" has to match a
    caregiver's "what medicine does she take" as well."""
    return re.compile("|".join(re.escape(p) for p in phrases), re.IGNORECASE)


def _fill(ctx: ToolContext, for_patient: dict, for_caregiver: dict, **values) -> str:
    template = for_caregiver if ctx.for_caregiver else for_patient
    return template.get(ctx.language, template["en"]).format(
        patient_name=ctx.patient.display_name or "the patient", **values
    )


def medication_fallback(ctx: ToolContext) -> str:
    """What to say when a medication guard blocks an answer to a question.
    Never MEDICATION_GUARD_FALLBACK, which opens "It is time for your
    medicine" - right for a reminder, an invitation to an extra dose here."""
    return _fill(ctx, MEDICATION_QUESTION_FALLBACK, MEDICATION_GUARD_FALLBACK_CAREGIVER)


# --- health records and the way home: pinned, verbatim, private -------------


async def _show_medications(ctx: ToolContext, _args: dict) -> ToolResult:
    medications = await medications_service.get_active_medications(ctx.session, ctx.patient.id)
    if not medications:
        return ToolResult(_fill(ctx, NO_MEDICATIONS, NO_MEDICATIONS_CAREGIVER), count=0)
    body = medications_service.render_medication_list(medications, ctx.language)
    body = medication_guard.enforce(body, medications, fallback=medication_fallback(ctx))
    return ToolResult(body, count=len(medications))


async def _show_blood_type(ctx: ToolContext, _args: dict) -> ToolResult:
    """Regex over the stored document, never the model: see
    documents_service.get_latest_bloodwork."""
    document = await documents_service.get_latest_bloodwork(ctx.session, ctx.patient.id)
    blood_type = documents_service.extract_blood_type(document)
    if blood_type is None:
        return ToolResult(_fill(ctx, NO_BLOODWORK, NO_BLOODWORK_CAREGIVER), count=0)
    return ToolResult(
        _fill(ctx, BLOOD_TYPE_RESULT, BLOOD_TYPE_RESULT_CAREGIVER, blood_type=blood_type), count=1
    )


async def _show_bloodwork(ctx: ToolContext, _args: dict) -> ToolResult:
    """Whichever of summary or extracted text the document has - a typed or
    photographed entry may carry no summary (pipelines/caregiver.py)."""
    document = await documents_service.get_latest_bloodwork(ctx.session, ctx.patient.id)
    if document is None:
        return ToolResult(_fill(ctx, NO_BLOODWORK, NO_BLOODWORK_CAREGIVER), count=0)
    summary = document.summary_zh if ctx.language == "zh-Hans" else document.summary_en
    return ToolResult(
        _fill(
            ctx,
            BLOODWORK_RESULT,
            BLOODWORK_RESULT_CAREGIVER,
            summary=summary or document.extracted_text or "",
        ),
        count=1,
    )


async def _show_home_address(ctx: ToolContext, _args: dict) -> ToolResult:
    zone = await caregiver_service.get_home_zone(ctx.session, ctx.patient.id)
    if zone is None or not zone.address:
        return ToolResult(_fill(ctx, NO_HOME_ADDRESS, NO_HOME_ADDRESS_CAREGIVER), count=0)
    return ToolResult(
        _fill(ctx, HOME_ADDRESS_RESULT, HOME_ADDRESS_RESULT_CAREGIVER, address=zone.address),
        count=1,
    )


async def _repeat_last_reply(ctx: ToolContext, _args: dict) -> ToolResult | None:
    last = await conversation_service.get_last_outbound_message(ctx.session, ctx.speaker.id)
    return ToolResult(last.body) if last is not None and last.body else None


# --- everyday lookups: the model chooses, code still answers ----------------


async def _show_next_appointment(ctx: ToolContext, _args: dict) -> ToolResult:
    events = await calendar_service.get_upcoming_events(ctx.session, ctx.patient.id)
    if not events:
        return ToolResult(
            _fill(ctx, NO_UPCOMING_APPOINTMENTS, NO_UPCOMING_APPOINTMENTS_CAREGIVER), count=0
        )
    event = events[0]
    when = calendar_service.render_when(
        event.start_at,
        is_all_day=event.is_all_day,
        tz_name=ctx.patient.timezone,
        language=ctx.language,
    )
    text = _fill(
        ctx, NEXT_APPOINTMENT, NEXT_APPOINTMENT_CAREGIVER, summary=event.summary, when=when
    )
    if event.location:
        text += _fill(
            ctx, NEXT_APPOINTMENT_LOCATION, NEXT_APPOINTMENT_LOCATION, location=event.location
        )
    return ToolResult(text, count=len(events))


async def _show_important_emails(ctx: ToolContext, _args: dict) -> ToolResult:
    """Summaries were written at sync time (§04 §4.2), so nothing an email
    says is in front of the model while it is choosing tools."""
    emails = await email_service.get_important_emails(ctx.session, ctx.patient.id)
    if not emails:
        return ToolResult(_fill(ctx, NO_IMPORTANT_EMAILS, NO_IMPORTANT_EMAILS_CAREGIVER), count=0)
    return ToolResult(
        email_service.render_important_emails(emails, ctx.language), count=len(emails)
    )


async def _show_google_link(ctx: ToolContext, _args: dict) -> ToolResult:
    link = await google_oauth.create_connect_link(ctx.session, ctx.speaker.id)
    return ToolResult(_fill(ctx, CONNECT_GOOGLE_LINK, CONNECT_GOOGLE_LINK, link=link))


# --- the one lookup the model puts into words itself ------------------------

MAX_SCHEDULE_DAYS = 7
MAX_SCHEDULE_OFFSET = timedelta(days=90)


async def _get_schedule(ctx: ToolContext, args: dict) -> ToolResult:
    today = datetime.now(ZoneInfo(ctx.patient.timezone)).date()
    try:
        start = date.fromisoformat(args["start_date"]) if args.get("start_date") else today
        days = int(args.get("days") or 1)
    except (TypeError, ValueError):
        # Goes back to the model, which can correct itself on its next step.
        return ToolResult("Invalid arguments. start_date must be YYYY-MM-DD and days a number.")
    if abs(start - today) > MAX_SCHEDULE_OFFSET:
        return ToolResult("Only dates within 90 days of today can be looked up.")
    days = max(1, min(days, MAX_SCHEDULE_DAYS))

    events = await calendar_service.get_schedule_window(
        ctx.session, ctx.patient.id, tz_name=ctx.patient.timezone, start=start, days=days
    )
    last = start + timedelta(days=days - 1)
    period = f"{start:%A %d %B}" + (f" to {last:%A %d %B}" if days > 1 else "")
    if not events:
        return ToolResult(f"Nothing is scheduled for {period}.", count=0)
    lines = [format_event_line(event, ctx.patient.timezone) for event in events]
    return ToolResult(f"Schedule for {period}:\n" + "\n".join(lines), count=len(events))


# Order matters for phrase matching: "what's my blood type from the bloodwork"
# contains both phrases and should get the more specific answer.
TOOLS: tuple[Tool, ...] = (
    Tool(
        name="show_medications",
        description=(
            "Shows the patient's own medicines and when to take them, from the record their "
            "caregiver verified. Use for any question about which medicines, tablets or pills "
            "they take, how many, or when, however it is worded. Do not use when they are only "
            "telling you they have already taken it."
        ),
        run=_show_medications,
        phrases=_phrases(
            "what medicine",
            "what medication",
            "my medicine",
            "my medication",
            "which medicine",
            "what pills",
            "what tablets",
            "吃什么药",
            "我的药",
            "什么药",
        ),
        pinned=True,
        private=True,
    ),
    Tool(
        name="show_blood_type",
        description="Shows the patient's blood type.",
        run=_show_blood_type,
        phrases=_phrases("blood type", "血型"),
        pinned=True,
        private=True,
    ),
    Tool(
        name="show_bloodwork",
        description="Shows the patient's latest blood test results.",
        run=_show_bloodwork,
        phrases=_phrases("my bloodwork", "blood test", "blood work", "验血", "血检"),
        pinned=True,
        private=True,
    ),
    Tool(
        name="show_home_address",
        description=(
            "Shows the patient's home address. Use when they ask where they live, or want to go "
            "home and do not know the way."
        ),
        run=_show_home_address,
        phrases=_phrases(
            "where's my home", "where is my home", "my home address", "我家在哪", "家庭地址"
        ),
        pinned=True,
        private=True,
    ),
    Tool(
        name="repeat_last_reply",
        description=(
            "Sends your previous message again, word for word. Use when they did not hear, did "
            "not follow, or want it said again."
        ),
        run=_repeat_last_reply,
        phrases=_phrases(
            "say that again",
            "repeat that",
            "repeat please",
            "what did you say",
            "come again",
            "再说一次",
            "你说什么",
            "再讲一遍",
            "重复一下",
        ),
        pinned=True,
        private=True,  # what it repeats may be
        patient_only=True,
    ),
    Tool(
        name="show_next_appointment",
        description=(
            "Shows the single next upcoming appointment, with its day, time and place. Use for "
            "'what is my next appointment'. For a particular day, or for who is coming, use "
            "get_schedule instead."
        ),
        run=_show_next_appointment,
        phrases=_phrases(
            "next appointment",
            "next visit",
            "upcoming appointment",
            "any appointments",
            "when is my appointment",
            "when's my appointment",
            "下一个预约",
            "下次预约",
            "接下来的预约",
            "什么时候看医生",
        ),
    ),
    Tool(
        name="show_important_emails",
        description="Shows short summaries of the patient's recent important emails.",
        run=_show_important_emails,
        phrases=_phrases(
            "important email",
            "any emails",
            "any important",
            "check my email",
            "check my mail",
            "my emails",
            "邮件",
            "有信吗",
        ),
    ),
    Tool(
        name="show_google_link",
        description=(
            "Sends the link for connecting a Google account, so email and calendar can be read. "
            "Use only when they ask to connect or reconnect Google, Gmail or their calendar."
        ),
        run=_show_google_link,
        phrases=_phrases("connect google", "连接谷歌"),
        patient_only=True,
    ),
    Tool(
        name="get_schedule",
        description=(
            "Returns the calendar entries for a day or a few days, including who is coming, for "
            "you to put into words. Use for what is happening on a given day, who is visiting, "
            "whether something already happened, or whether two things clash."
        ),
        run=_get_schedule,
        verbatim=False,
        parameters={
            "type": "object",
            "properties": {
                "start_date": {
                    "type": "string",
                    "description": "First day to look at, as YYYY-MM-DD. Leave out for today.",
                },
                "days": {
                    "type": "integer",
                    "description": "How many days to cover, from 1 to 7. Leave out for one day.",
                },
            },
        },
    ),
)


def available(ctx: ToolContext) -> list[Tool]:
    return [tool for tool in TOOLS if not (tool.patient_only and ctx.for_caregiver)]


def match_phrase(ctx: ToolContext, text: str, *, pinned_only: bool) -> Tool | None:
    for tool in available(ctx):
        if pinned_only and not tool.pinned:
            continue
        if tool.phrases is not None and tool.phrases.search(text):
            return tool
    return None
