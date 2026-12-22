"""The "typing..." bubble is cosmetic, so nothing may wait for it - least of
all an SOS (SAFETY-2). It is a call to a Twilio beta API with a 5s timeout,
made at the start of every message."""

import asyncio
import gc
import uuid
from datetime import UTC, datetime

import pytest_asyncio

import app.db.session as db_session_module
from app.channels.base import InboundMessage
from app.channels.twilio_whatsapp import provider
from app.db.models.contact import Contact
from app.pipelines.router import route_inbound
from app.services import conversation as conversation_service
from tests.conftest import unique_wa_id


def _phone() -> str:
    return f"+65{uuid.uuid4().int % 10**10:010d}"


@pytest_asyncio.fixture
async def patient():
    """A committed patient with one emergency contact, mid-conversation."""
    phone, contact_phone = _phone(), _phone()
    async with db_session_module.async_session() as session:
        user, _ = await conversation_service.get_or_create_user(
            session, wa_id=unique_wa_id("typing"), phone_e164=phone, display_name="Mary"
        )
        user.last_inbound_at = datetime.now(UTC)
        conversation = await conversation_service.get_or_create_open_conversation(session, user)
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

    async def _say(text: str) -> None:
        inbound = InboundMessage(
            wa_id=user.wa_id,
            phone_e164=phone,
            display_name="Mary",
            message_sid=f"SM{uuid.uuid4().hex}",
            kind="text",
            text=text,
            media=None,
            coords=None,
            received_at=datetime.now(UTC),
        )
        await route_inbound(
            user_id=user.id,
            conversation_id=conversation.id,
            message_id=uuid.uuid4(),
            inbound=inbound,
        )

    return _say, phone, contact_phone


async def test_sos_goes_out_while_the_typing_indicator_is_stuck(
    patient, stub_twilio_send, monkeypatch
):
    say, phone, contact_phone = patient
    started, release = asyncio.Event(), asyncio.Event()

    async def _stuck(_message_sid):
        started.set()
        await release.wait()

    monkeypatch.setattr(provider, "send_typing_indicator", _stuck)
    try:
        await asyncio.wait_for(say("help"), timeout=3)
        assert started.is_set(), "the indicator should still be shown"
        assert [to for to, _body in stub_twilio_send] == [contact_phone, phone]
    finally:
        release.set()


async def test_a_failing_typing_indicator_is_contained(patient, stub_twilio_send, monkeypatch):
    say, phone, contact_phone = patient
    unhandled = []
    asyncio.get_running_loop().set_exception_handler(lambda _loop, ctx: unhandled.append(ctx))

    async def _broken(_message_sid):
        raise RuntimeError("beta API changed")

    monkeypatch.setattr(provider, "send_typing_indicator", _broken)
    await say("help")
    await asyncio.sleep(0)
    gc.collect()  # asyncio reports an ignored task exception on collection

    assert [to for to, _body in stub_twilio_send] == [contact_phone, phone]
    assert unhandled == []
