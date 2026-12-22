import re
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.agent import loop as agent
from app.agent.tools import ToolContext
from app.channels import outbound
from app.core import telemetry
from app.core.logging import get_logger
from app.db.models.contact import Contact
from app.db.models.message import Message
from app.db.models.reminder import ReminderAck
from app.db.models.user import User
from app.db.session import async_session
from app.i18n.strings import (
    CAREGIVER_LINK_ACTIVATED_COMMANDS,
    CAREGIVER_LINK_ACTIVATED_GREETING,
    CONTACT_ASK_CAREGIVER,
    CONTACT_CAREGIVER_NO,
    CONTACT_CAREGIVER_YES,
    CONTACT_EMERGENCY_NO,
    MEDICATION_ACK_CONFIRMATION,
)
from app.pipelines import caregiver as caregiver_pipeline
from app.pipelines.reply import Reply
from app.safety import sos
from app.services import conversation as conversation_service
from app.services import medications as medications_service
from app.services.contacts import find_linked_patient, get_emergency_contacts
from app.speech import tts

logger = get_logger(__name__)

_CJK_RE = re.compile(r"[一-鿿㐀-䶿豈-﫿]")
_LATIN_RE = re.compile(r"[A-Za-z]")

# Anchored to the whole message (not .search()): "ok" as a substring appears
# too often in ordinary sentences to safely trigger on a partial match, and
# _ack_reminder only actually short-circuits when a reminder is pending
# anyway, so this stays narrow on both ends.
_ACK_PHRASES = ["ok", "okay", "done", "taken", "took it", "好", "好的", "吃了", "已服用"]
_ACK_RE = re.compile(
    r"^\s*(" + "|".join(re.escape(p) for p in _ACK_PHRASES) + r")\s*[.!。！]?\s*$", re.IGNORECASE
)

# §07 §7.11 contact-question yes/no confirmation. Deliberately overlaps with
# _ACK_PHRASES ("ok"/"好") - _confirm_contact_question is checked first and
# only actually short-circuits when a question is genuinely pending
# (message.meta), same narrow-both-ends reasoning as the ack regex above.
_YES_PHRASES = ["yes", "yeah", "yep", "sure", "ok", "okay", "是", "是的", "可以", "好", "好的"]
_NO_PHRASES = ["no", "nope", "not", "不", "不要", "不是"]
_YES_RE = re.compile(
    r"^\s*(" + "|".join(re.escape(p) for p in _YES_PHRASES) + r")\s*[.!。！]?\s*$", re.IGNORECASE
)
_NO_RE = re.compile(
    r"^\s*(" + "|".join(re.escape(p) for p in _NO_PHRASES) + r")\s*[.!。！]?\s*$", re.IGNORECASE
)
CONTACT_CONFIRM_WINDOW = timedelta(minutes=15)


def detect_language(text: str, *, fallback: str) -> tuple[str | None, str]:
    """Script-based detection (§05 §5.1) - beats a language-detection library on
    short WhatsApp messages.

    Returns (stored_label, reply_language):
      stored_label -> messages.detected_language: 'en'|'zh-Hans'|'mixed'|None
        (None only when the text has no script signal at all - digits/emoji/etc).
      reply_language -> always a concrete 'en' or 'zh-Hans' to actually reply in:
        the dominant script when mixed, or `fallback` (LANG-1: the user's
        preferred_language is the fallback only when detection is ambiguous).
    """
    cjk_count = len(_CJK_RE.findall(text))
    latin_count = len(_LATIN_RE.findall(text))

    if cjk_count == 0 and latin_count == 0:
        return None, fallback
    if cjk_count > 0 and latin_count > 0:
        dominant = "zh-Hans" if cjk_count >= latin_count else "en"
        return "mixed", dominant
    if cjk_count > 0:
        return "zh-Hans", "zh-Hans"
    return "en", "en"


async def _ack_reminder(
    session: AsyncSession, user: User, message_id: uuid.UUID, reply_language: str
) -> str | None:
    """§07 §7.7 step 7. Returns None (not a fallback string) when there is no
    pending reminder to ack, so the caller can fall through to the agent -
    'ok' is common enough in ordinary conversation that hijacking it when
    nothing is actually pending would be wrong."""
    reminder = await medications_service.find_unacked_reminder(session, user.id)
    if reminder is None:
        return None

    session.add(ReminderAck(reminder_id=reminder.id, user_id=user.id, via_message_id=message_id))
    await session.flush()
    logger.info("reminder_acked", reminder_id=str(reminder.id), user_id=str(user.id))
    return MEDICATION_ACK_CONFIRMATION.get(reply_language, MEDICATION_ACK_CONFIRMATION["en"])


async def _confirm_contact_question(
    session: AsyncSession, user: User, text: str, reply_language: str
) -> Reply | None:
    """§07 §7.11: resolves the yes/no answer to the two-step contact chain -
    'should I call them in an emergency?' (asked by app/pipelines/contact.py)
    and then, on a yes, 'caregiver as well?' (asked by this function). Both
    pending questions live on the last outbound message's `meta`, not a
    conversation-state table, and the two keys never co-exist on one message,
    so whichever key the newest outbound carries is the question being
    answered.

    Returns None - falling through to ack or the agent - when nothing is
    pending, it has expired, or the text is neither a yes nor a no; same
    narrow-both-ends shape as _ack_reminder.
    """
    last = await conversation_service.get_last_outbound_message(session, user.id)
    if last is None or not last.meta:
        return None
    # Caregiver first in both places, so the id resolved and the branch taken
    # below can never disagree if a future caller ever sets both keys at once.
    caregiver_pending_id = last.meta.get("pending_caregiver_contact_id")
    pending_id = caregiver_pending_id or last.meta.get("pending_emergency_contact_id")
    if not pending_id:
        return None
    if datetime.now(UTC) - last.created_at > CONTACT_CONFIRM_WINDOW:
        return None

    is_yes = bool(_YES_RE.match(text))
    if not is_yes and not _NO_RE.match(text):
        return None

    contact = await session.get(Contact, uuid.UUID(pending_id))
    if contact is None:
        return None

    if caregiver_pending_id:
        if is_yes:
            # Matches the value seed.py writes, so sos._contact_display renders
            # a seeded and a shared caregiver identically.
            contact.relationship = "caregiver"
            await session.flush()
            logger.info("caregiver_contact_confirmed", contact_id=str(contact.id))
            template = CONTACT_CAREGIVER_YES.get(reply_language, CONTACT_CAREGIVER_YES["en"])
        else:
            # Says the first answer still stands - a no here must not read as
            # having undone the emergency-contact grant.
            template = CONTACT_CAREGIVER_NO.get(reply_language, CONTACT_CAREGIVER_NO["en"])
        return Reply(template.format(name=contact.display_name))

    if not is_yes:
        template = CONTACT_EMERGENCY_NO.get(reply_language, CONTACT_EMERGENCY_NO["en"])
        return Reply(template.format(name=contact.display_name))

    existing = await get_emergency_contacts(session, user.id)
    contact.is_emergency = True
    contact.priority = len(existing) + 1
    await session.flush()
    logger.info("emergency_contact_confirmed", contact_id=str(contact.id))

    # A yes doesn't end the flow, it asks the second, larger question. The
    # smaller permission is deliberately asked for first: dropping out of a
    # chain mid-way is expected of someone with dementia, and an abandoned
    # chain should leave "call them in an emergency" stored rather than
    # "they may write to her records".
    template = CONTACT_ASK_CAREGIVER.get(reply_language, CONTACT_ASK_CAREGIVER["en"])
    return Reply(
        template.format(name=contact.display_name),
        {"pending_caregiver_contact_id": str(contact.id)},
    )


async def _resolve_pending(
    session: AsyncSession, user: User, message_id: uuid.UUID, text: str, reply_language: str
) -> Reply | None:
    """A bare "yes" or "ok" answering something that was actually asked. Both
    write to the patient's records, so neither is the model's to interpret;
    with nothing pending they are just conversation, and return None."""
    if _YES_RE.match(text) or _NO_RE.match(text):
        contact_reply = await _confirm_contact_question(session, user, text, reply_language)
        if contact_reply is not None:
            telemetry.record_intent("contact_confirmation")
            return contact_reply

    if _ACK_RE.match(text):
        ack_reply = await _ack_reminder(session, user, message_id, reply_language)
        if ack_reply is not None:
            telemetry.record_intent("reminder_ack")
            return Reply(ack_reply)

    return None


async def _send_audio_reply(
    session: AsyncSession, user: User, conversation_id: uuid.UUID, text: str, language: str
) -> None:
    """Best-effort: the text reply is already sent by the time this runs, so
    a TTS/ffmpeg failure degrades to text-only rather than losing the reply
    entirely (every external call has a timeout and a fallback)."""
    try:
        filename = await tts.synthesize(text, language=language)
        await outbound.send_audio(session, user, conversation_id, filename=filename, body_text=text)
    except Exception:
        logger.exception("tts_reply_failed", user_id=str(user.id))


async def handle(
    *,
    user_id: uuid.UUID,
    conversation_id: uuid.UUID,
    message_id: uuid.UUID,
    text: str,
    reply_with_audio: bool = False,
) -> None:
    async with async_session() as session:
        user = await session.get(User, user_id)
        if user is None:
            logger.warning("text_pipeline_user_missing", user_id=str(user_id))
            return

        stored_label, reply_language = detect_language(text, fallback=user.preferred_language)

        message = await session.get(Message, message_id)
        if message is not None:
            message.detected_language = stored_label
            await session.flush()
        telemetry.record_language(stored_label or "unknown")

        # §17 role detection: a role='patient' user (the server default,
        # app/db/models/user.py) whose phone now matches a contacts row with
        # relationship='caregiver' is a caregiver who just messaged for the
        # first time - there's no other trigger point for this, since nothing
        # pushes a message TO them at link time (§17 §4.1: the sandbox/Meta
        # 24h-window problem means we wait for them to speak first). Checked
        # before SOS deliberately: a first-time caregiver typing "help" as a
        # greeting should still get flipped to their real role, and SOS text
        # is vanishingly unlikely to double as someone's very first message.
        if user.role == "patient":
            linked_patient = await find_linked_patient(session, user.phone_e164)
            if linked_patient is not None:
                telemetry.record_intent("caregiver_activation")
                user.role = "caregiver"
                await session.flush()
                logger.info(
                    "caregiver_role_activated",
                    user_id=str(user.id),
                    patient_id=str(linked_patient.id),
                )
                name = linked_patient.display_name or "the patient"
                greeting = CAREGIVER_LINK_ACTIVATED_GREETING.get(
                    reply_language, CAREGIVER_LINK_ACTIVATED_GREETING["en"]
                ).format(patient_name=name)
                commands = CAREGIVER_LINK_ACTIVATED_COMMANDS.get(
                    reply_language, CAREGIVER_LINK_ACTIVATED_COMMANDS["en"]
                ).format(patient_name=name)
                # Two sends, not one message with a line break - matches the
                # two-bubble presentation this copy was designed for.
                # outbound.py's existing per-message throttle naturally
                # paces the second a few seconds after the first.
                await outbound.send_text(session, user, conversation_id, greeting)
                await outbound.send_text(session, user, conversation_id, commands)
                await session.commit()
                # The message that triggered activation is answered next time
                # they write, now that role/persona are correctly set up -
                # deliberately not also answered by the agent in the same
                # turn, so the first thing a caregiver ever reads is the
                # deterministic activation strings, never LLM-generated text.
                return

        if sos.is_sos_trigger(text):
            telemetry.record_intent("sos")
            # CLAUDE.md SAFETY-2: deterministic, checked before every other
            # intent and before any LLM call - an outage elsewhere in this
            # function must never be able to swallow an SOS. Applies to
            # whoever sent the message, patient or caregiver, unchanged from
            # before this file had a caregiver role at all.
            reply_text = await sos.trigger(
                session, user=user, trigger_text=text, reply_language=reply_language
            )
            await outbound.send_text(session, user, conversation_id, reply_text)
            await session.commit()
            return

        patient, reply = user, None
        if user.role == "caregiver":
            linked_patient = await find_linked_patient(session, user.phone_e164)
            if linked_patient is None:
                # Role was set on a previous message but the contacts row
                # backing the link is gone now (e.g. re-saved without the
                # caregiver flag). No product decision exists yet for this
                # edge case, so degrade to the ordinary patient path rather
                # than invent caregiver-specific error handling for it.
                logger.warning("caregiver_link_missing", user_id=str(user.id))
            else:
                patient = linked_patient

        if patient is user:
            reply = await _resolve_pending(session, user, message_id, text, reply_language)
        else:
            # §17: owns the set-X commands and any multi-turn flow already in
            # progress (pending state on messages.meta, same mechanism as the
            # contact chain above). Every one of them writes to the patient's
            # records, so they stay typed commands, never tools.
            reply = await caregiver_pipeline.handle_command(
                session, user, patient, message_id, text, reply_language
            )
            if reply is not None:
                telemetry.record_intent("caregiver_command")

        if reply is None:
            reply = await agent.answer(
                ToolContext(session, speaker=user, patient=patient, language=reply_language),
                conversation_id=conversation_id,
                message_id=message_id,
                text=text,
            )

        await outbound.send_text(session, user, conversation_id, reply.text, meta=reply.meta)
        if reply_with_audio:
            # CHANNEL-2: always a second, separate send after the text reply.
            await _send_audio_reply(session, user, conversation_id, reply.text, reply_language)
        await session.commit()
