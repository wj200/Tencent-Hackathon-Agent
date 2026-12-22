from datetime import datetime
from zoneinfo import ZoneInfo

from app.db.models.calendar import CalendarEvent
from app.db.models.message import Message
from app.db.models.user import User
from app.services import calendar as calendar_service
from app.services.conversation import PRIVATE_ANSWER_KEY

# Cap the history window here rather than by token-counting; at 6 short WhatsApp
# turns this stays well under the ~2000 token budget for the whole context
# block, so a real tokenizer pass isn't worth the dependency yet.
MAX_HISTORY_TURNS = 6


def build_context(*, user: User, history: list[Message], speaker_label: str = "patient") -> str:
    """Who, when, and the last few turns. Pure formatter: no DB access, so it's
    testable without a session.

    Deliberately no medications, schedule or emails: the model asks for what a
    question needs through a tool (app/agent/tools.py). So a chat about the
    weather sends no health data to Gemini, and the model has no drug name in
    front of it to misquote.

    `speaker_label` (§17): `user` is always the patient, whose data questions
    are about, but `history` is the speaker's own conversation. For a caregiver
    those differ, and labelling their words "patient" would misattribute them.
    """
    today = datetime.now(ZoneInfo(user.timezone)).strftime("%A, %d %B %Y (%Y-%m-%d)")

    lines = []
    for message in history[-MAX_HISTORY_TURNS:]:
        if not message.body:
            continue
        speaker = speaker_label if message.direction == "inbound" else "assistant"
        private = (message.meta or {}).get(PRIVATE_ANSWER_KEY)
        body = f"[sent them the answer from {private}]" if private else message.body
        lines.append(f"{speaker}: {body}")

    return "\n".join(
        [
            f"<patient>name: {user.display_name or 'the patient'}, "
            f"preferred language: {user.preferred_language}, timezone: {user.timezone}</patient>",
            f"<today>{today}</today>",
            "<conversation>\n" + "\n".join(lines) + "\n</conversation>",
        ]
    )


def format_event_line(event: CalendarEvent, tz_name: str) -> str:
    """`when` is pre-rendered in the persona's own register - "tomorrow at 2 in
    the afternoon", not "Wed 05 Aug 14:00". The model is forbidden to say
    clock times, so handing it only the clock form made it drop the day and
    time from the reply rather than convert them (§07 §7.6)."""
    when = calendar_service.render_when(
        event.start_at, is_all_day=event.is_all_day, tz_name=tz_name, language="en"
    )
    if event.is_all_day:
        when = f"{when} (all day)"
    else:
        until = calendar_service.render_time_of_day(event.end_at, tz_name=tz_name, language="en")
        when = f"{when}, until {until}"

    # Explicit marker rather than relying on the model to compare the
    # rendered time against "now" - it has no reliable clock, and reading
    # "earlier today at 1:45 in the afternoon" as past is exactly the
    # inference it silently got wrong before (stating a finished
    # appointment in the present tense). The persona rule keys off this
    # token, not off the phrasing.
    prefix = "[already happened] " if calendar_service.has_finished(event) else ""
    parts = [f"{prefix}{when}: {event.summary}"]
    if event.location:
        parts.append(f"at {event.location}")
    names = [
        a.get("display_name") or a.get("email")
        for a in (event.attendees or [])
        if a.get("display_name") or a.get("email")
    ]
    if names:
        parts.append(f"with {', '.join(names)}")
    return " ".join(parts)
