import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.channels.base import InboundMessage
from app.db.models.message import Conversation, Message
from app.db.models.user import User

CONVERSATION_IDLE_DAYS = 7

# Set on an outbound message's `meta` when it carried a health record, the home
# address or a medication reminder. ai/context.py then leaves its text out of
# later prompts, so the model looks it up again rather than quoting history.
PRIVATE_ANSWER_KEY = "private_answer"


async def get_or_create_user(
    session: AsyncSession, *, wa_id: str, phone_e164: str, display_name: str | None
) -> tuple[User, bool]:
    """Returns `(user, is_new)`. `is_new` is what app/api/webhooks.py uses to
    decide whether to run the DEMO_MODE auto-provision/clone step - it must
    only ever fire once, on the number's genuinely first message."""
    result = await session.execute(select(User).where(User.wa_id == wa_id))
    user = result.scalar_one_or_none()
    is_new = user is None
    if user is None:
        user = User(wa_id=wa_id, phone_e164=phone_e164, display_name=display_name)
        session.add(user)
        await session.flush()
    elif display_name and user.display_name != display_name:
        user.display_name = display_name
    return user, is_new


async def get_or_create_open_conversation(session: AsyncSession, user: User) -> Conversation:
    result = await session.execute(
        select(Conversation)
        .where(Conversation.user_id == user.id, Conversation.is_open.is_(True))
        .order_by(Conversation.last_message_at.desc())
    )
    conversation = result.scalars().first()

    if conversation is not None:
        idle_for = datetime.now(UTC) - conversation.last_message_at
        if idle_for > timedelta(days=CONVERSATION_IDLE_DAYS):
            conversation.is_open = False
            conversation = None

    if conversation is None:
        conversation = Conversation(user_id=user.id)
        session.add(conversation)
        await session.flush()

    return conversation


async def record_inbound_message(
    session: AsyncSession, *, user: User, conversation: Conversation, inbound: InboundMessage
) -> Message:
    message = Message(
        conversation_id=conversation.id,
        user_id=user.id,
        direction="inbound",
        channel_sid=inbound.message_sid,
        kind=inbound.kind,
        body=inbound.text,
        status="received",
    )
    session.add(message)
    user.last_inbound_at = inbound.received_at
    conversation.last_message_at = inbound.received_at
    await session.flush()
    return message


async def record_outbound_message(
    session: AsyncSession,
    *,
    user: User,
    conversation_id: uuid.UUID,
    channel_sid: str,
    body: str,
    kind: str = "text",
    meta: dict | None = None,
) -> Message:
    """`meta` (M9): used to correlate a follow-up yes/no reply with the
    question that prompted it - e.g. {"pending_emergency_contact_id": "..."}
    on the "should I call them in an emergency?" message - without adding a
    schema-wide conversation-state table for one short-lived flag."""
    message = Message(
        conversation_id=conversation_id,
        user_id=user.id,
        direction="outbound",
        channel_sid=channel_sid,
        kind=kind,
        body=body,
        status="sent",
        meta=meta or {},
    )
    session.add(message)
    await session.flush()
    return message


async def get_recent_messages(
    session: AsyncSession,
    *,
    conversation_id: uuid.UUID,
    limit: int = 6,
    exclude_message_id: uuid.UUID | None = None,
) -> list[Message]:
    """The last few turns, for the prompt. A voice reply is stored as a text row
    plus an audio row with the same words (CHANNEL-2); the audio one is left
    out, or it would use up history and carry text its twin marks private."""
    query = select(Message).where(
        Message.conversation_id == conversation_id,
        or_(Message.direction == "inbound", Message.kind != "audio"),
    )
    if exclude_message_id is not None:
        query = query.where(Message.id != exclude_message_id)
    query = query.order_by(Message.created_at.desc()).limit(limit)
    result = await session.execute(query)
    messages = list(result.scalars().all())
    messages.reverse()  # chronological order for the prompt
    return messages


async def get_last_outbound_message(session: AsyncSession, user_id: uuid.UUID) -> Message | None:
    """The most recent *logical* reply, for resolving a pending multi-turn
    flow (§07 §7.11, §17) against the meta it carries.

    A voice reply is two rows (CHANNEL-2: text then audio, never combined)
    written in the same transaction, so `send_audio()` and `send_text()`
    can land on the exact same `created_at` - Postgres `now()` is
    transaction-scoped. `ORDER BY created_at DESC LIMIT 1` is then an
    undefined tie between them, and the audio row never carries `meta`
    (only the text send does), so a caregiver mid-flow via voice could
    silently lose their pending state depending on which plan the query
    planner picks. Excluding `kind == 'audio'` makes "the last message I
    sent" mean the text row - the one query callers actually care about -
    rather than depending on row-insertion order.
    """
    result = await session.execute(
        select(Message)
        .where(
            Message.user_id == user_id,
            Message.direction == "outbound",
            Message.kind != "audio",
        )
        .order_by(Message.created_at.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()
