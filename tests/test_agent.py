"""The tool-calling agent (app/agent/), driven through the real text pipeline
against real Postgres. Gemini is faked at the SDK client, so what gets asserted
is the actual request the app would have sent it.

Whether the model picks the RIGHT tool is not something these can tell you -
that needs the model. See scripts/eval_routing.py.
"""

import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from google.genai import errors, types
from sqlalchemy import text as sql

import app.db.session as db_session_module
from app.agent import loop, tools
from app.agent.tools import TOOLS, Tool, ToolResult
from app.ai import gemini_client
from app.channels import outbound
from app.db.models.calendar import CalendarEvent
from app.db.models.contact import Contact
from app.db.models.document import Document
from app.db.models.location import SafeZone
from app.db.models.medication import Medication
from app.db.models.reminder import Reminder
from app.db.models.user import User
from app.jobs.reminders import fire_one
from app.pipelines import text as text_pipeline
from app.services import conversation as conversation_service
from tests.conftest import unique_wa_id

SIGNATURE = b"opaque-signature-from-gemini"


def call(name: str, /, **args) -> types.Part:
    """A tool request, signed the way Gemini 3 signs them."""
    return types.Part(
        function_call=types.FunctionCall(id=f"id-{name}", name=name, args=args),
        thought_signature=SIGNATURE,
    )


@dataclass
class FakeGemini:
    """`replies` is what it says next: a string, tool calls, or an exception.
    `requests` is everything the app sent it."""

    replies: list = field(default_factory=list)
    requests: list[dict] = field(default_factory=list)

    async def generate_content(self, *, model, contents, config):
        self.requests.append({"contents": list(contents), "config": config})
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        parts = [types.Part(text=reply)] if isinstance(reply, str) else reply
        return types.GenerateContentResponse(
            candidates=[
                types.Candidate(
                    content=types.Content(role="model", parts=parts), finish_reason="STOP"
                )
            ]
        )

    def sent(self, index: int = -1) -> str:
        """One request as text: every prompt and tool result in it."""
        return "\n".join(c.model_dump_json() for c in self.requests[index]["contents"])

    def tools_offered(self) -> set[str]:
        return {d.name for d in self.requests[-1]["config"].tools[0].function_declarations}


@pytest.fixture(autouse=True)
def gemini(monkeypatch):
    fake = FakeGemini()

    class _Client:
        class aio:  # noqa: N801 - mirrors the SDK's attribute name
            models = fake

    monkeypatch.setattr(gemini_client, "_client", _Client)
    monkeypatch.setattr(gemini_client, "async_session", db_session_module.async_session)
    monkeypatch.setattr(
        gemini_client, "_rate_limiter", gemini_client._TokenBucket(gemini_client.RATE_LIMIT_RPM)
    )
    return fake


OUTAGE = errors.ClientError(400, {"error": {"message": "unavailable"}})


@pytest_asyncio.fixture
async def people(stub_twilio_send):
    """Mary, with a full record, and her daughter Mei Ling, her caregiver."""
    phones = {name: f"+65{uuid.uuid4().int % 10**10:010d}" for name in ("mary", "mei")}
    ids = {}
    now = datetime.now(UTC)
    async with db_session_module.async_session() as session:
        for name, role in (("mary", "patient"), ("mei", "caregiver")):
            user = User(
                wa_id=unique_wa_id(name),
                phone_e164=phones[name],
                display_name={"mary": "Mary", "mei": "Mei Ling"}[name],
                role=role,
                last_inbound_at=now,
            )
            session.add(user)
            await session.flush()
            conversation = await conversation_service.get_or_create_open_conversation(session, user)
            ids[name] = (user.id, conversation.id)
        mary_id, mei_id = ids["mary"][0], ids["mei"][0]
        medication = Medication(
            patient_id=mary_id,
            name="Donepezil",
            dose_text="1 tablet",
            schedule_rrule="FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
            instruction_en="Take one tablet after breakfast.",
            instruction_zh="早餐后服用一片。",
            verified_by=mei_id,
            verified_at=now,
            active=True,
        )
        start = now + timedelta(days=3)
        session.add_all(
            [
                medication,
                Contact(
                    user_id=mary_id,
                    display_name="Mei Ling",
                    phone_e164=phones["mei"],
                    relationship="caregiver",
                    is_emergency=True,
                    priority=1,
                    source="manual",
                ),
                CalendarEvent(
                    user_id=mary_id,
                    google_event_id=f"local:{uuid.uuid4()}",
                    summary="Cardiology review",
                    location="Clinic 4B",
                    start_at=start,
                    end_at=start + timedelta(hours=1),
                    is_all_day=False,
                    content_hash="x",
                    synced_at=now,
                ),
                Document(
                    patient_id=mary_id,
                    doc_kind="blood_work",
                    extracted_text="Blood Type AB+. Hemoglobin 13.2 g/dL.",
                    was_scanned=False,
                ),
                SafeZone(
                    user_id=mary_id,
                    name="Home",
                    kind="home",
                    address="12 Toa Payoh Lorong 3",
                    active=True,
                ),
            ]
        )
        await session.commit()
        ids["medication"] = medication.id

    async def say(text: str, *, who: str = "mary", audio: bool = False) -> str:
        """Send a message, return the reply they get."""
        stub_twilio_send.clear()
        user_id, conversation_id = ids[who]
        message_id = uuid.uuid4()
        await text_pipeline.handle(
            user_id=user_id,
            conversation_id=conversation_id,
            message_id=message_id,
            text=text,
            reply_with_audio=audio,
        )
        [(to, body)] = stub_twilio_send
        assert to == phones[who]
        return body

    say.ids = ids
    say.visit_date = start
    return say


# --- the model chooses, code answers ---------------------------------------


async def test_the_model_picks_the_tool_and_code_writes_the_answer(people, gemini):
    """No phrase list covers this wording. It costs one request, and the model
    never sees what was sent."""
    gemini.replies = [[call("show_next_appointment")]]
    reply = await people("am I seeing anyone about my heart soon?")
    assert reply.startswith("Your next appointment is Cardiology review, on ")
    assert reply.endswith("It is at Clinic 4B.")
    assert len(gemini.requests) == 1


async def test_a_question_that_needs_wording_goes_back_to_the_model(people, gemini):
    day = f"{people.visit_date:%Y-%m-%d}"
    gemini.replies = [
        [call("get_schedule", start_date=day, days=2)],
        "You are seeing the heart doctor. All is well.",
    ]
    reply = await people("is anything happening later this week?")
    assert reply == "You are seeing the heart doctor. All is well."
    assert "Cardiology review" in gemini.sent()

    _question, model_turn, results = gemini.requests[1]["contents"]
    assert model_turn.role == "model"
    # Gemini 3 answers 400 if this doesn't come back exactly as it was sent.
    assert model_turn.parts[0].thought_signature == SIGNATURE
    [response] = [part.function_response for part in results.parts]
    assert (response.id, response.name) == ("id-get_schedule", "get_schedule")


async def test_two_questions_in_one_message_get_both_answers(people, gemini):
    gemini.replies = [[call("show_medications"), call("show_next_appointment")]]
    reply = await people("remind me about my tablets and when I see the doctor")
    assert "Donepezil: Take one tablet after breakfast." in reply
    assert "Cardiology review" in reply
    assert len(gemini.requests) == 1


async def test_ordinary_conversation_needs_no_tool(people, gemini):
    gemini.replies = ["That sounds lovely."]
    assert await people("I had a nice walk this morning") == "That sounds lovely."


async def test_invalid_arguments_go_back_to_the_model_to_correct(people, gemini):
    gemini.replies = [
        [call("get_schedule", start_date="Friday")],
        [call("get_schedule", start_date=f"{people.visit_date:%Y-%m-%d}")],
        "You are seeing the heart doctor.",
    ]
    assert await people("what is on Friday?") == "You are seeing the heart doctor."
    assert "must be YYYY-MM-DD" in gemini.sent(1)


# --- where being wrong is not acceptable -----------------------------------


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("what medicine do I take?", "Donepezil: Take one tablet after breakfast."),
        ("我要吃什么药", "Donepezil: 早餐后服用一片。"),
        ("what's my blood type from the bloodwork", "AB+"),
        ("show me my bloodwork", "Hemoglobin 13.2"),
        ("where is my home?", "12 Toa Payoh Lorong 3"),
    ],
)
async def test_pinned_questions_never_reach_the_model(people, gemini, question, expected):
    gemini.replies = [AssertionError("the model was asked")]
    assert expected in await people(question)
    assert gemini.requests == []


async def test_say_that_again_repeats_word_for_word(people, gemini):
    gemini.replies = ["The sky is clear today."]
    first = await people("how is the weather")
    assert await people("say that again") == first
    assert len(gemini.requests) == 1


async def test_health_facts_are_never_put_in_front_of_the_model(people, gemini, monkeypatch):
    """However they reached the person - pinned, chosen by the model, spoken
    aloud, or in a reminder - and including the turns that come after."""

    async def _no_tts(*_args, **_kwargs):
        return "clip.ogg"

    async def _fake_media(*_args, **_kwargs):
        return f"SM{uuid.uuid4().hex}"

    monkeypatch.setattr(text_pipeline.tts, "synthesize", _no_tts)
    monkeypatch.setattr(outbound.provider, "send_media", _fake_media)

    await people("what medicine do I take?")
    gemini.replies = [[call("show_medications")]]
    await people("which of the little white ones is mine?", audio=True)
    async with db_session_module.async_session() as session:
        reminder = Reminder(
            user_id=people.ids["mary"][0],
            kind="medication",
            source="medication",
            source_id=people.ids["medication"],
            title_en="medicine",
            title_zh="吃药",
            rrule="FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
            next_fire_at=datetime.now(UTC),
            active=True,
        )
        session.add(reminder)
        await session.flush()
        assert await fire_one(session, reminder)
        await session.commit()

    gemini.replies = ["You're welcome."]
    await people("thank you dear")

    for index in range(len(gemini.requests)):
        assert "Donepezil" not in gemini.sent(index)
        assert "breakfast" not in gemini.sent(index)
    assert "[sent them the answer from show_medications]" in gemini.sent()
    assert "[sent them the answer from a medication reminder]" in gemini.sent()


async def test_a_mixed_question_keeps_the_health_part_away_from_the_model(people, gemini):
    gemini.replies = [[call("show_medications"), call("get_schedule")], "It is a quiet day."]
    reply = await people("what should I do today?")
    assert reply == "Donepezil: Take one tablet after breakfast.\n\nIt is a quiet day."
    assert "Donepezil" not in gemini.sent()


@pytest.mark.parametrize(
    "model_says", ["Yes, take Panadol for that.", "You can skip your Donepezil today."]
)
async def test_blocked_medicine_talk_never_reads_as_time_for_medicine(people, gemini, model_says):
    """It used to send the reminder's fallback: "It is time for your medicine"."""
    gemini.replies = [model_says]
    reply = await people("my head hurts, what can I do?")
    assert (
        reply
        == "I can't answer questions about medicines. Please ask your caregiver or your doctor."
    )


async def test_a_blocked_addition_does_not_cost_them_the_correct_answer(people, gemini):
    gemini.replies = [
        [call("show_medications"), call("get_schedule")],
        "You can skip your Donepezil today.",
    ]
    reply = await people("what should I do today?")
    assert reply == "Donepezil: Take one tablet after breakfast."


def test_health_tools_are_pinned_verbatim_and_private():
    policy = {t.name: (t.pinned, t.verbatim, t.private) for t in TOOLS}
    for name in ("show_medications", "show_blood_type", "show_bloodwork", "show_home_address"):
        assert policy[name] == (True, True, True), name


def test_a_health_tool_cannot_be_declared_rewordable():
    with pytest.raises(ValueError, match="verbatim"):
        Tool(name="x", description="", run=None, private=True, verbatim=False)


# --- when things go wrong ---------------------------------------------------


async def test_with_gemini_down_a_recognisable_question_is_still_answered(people, gemini):
    gemini.replies = [OUTAGE]
    reply = await people("when is my appointment?")
    assert "Cardiology review" in reply


async def test_with_gemini_down_anything_else_gets_an_apology(people, gemini):
    gemini.replies = [OUTAGE]
    assert "send the message again" in await people("tell me a story")


async def test_an_outage_after_a_lookup_still_sends_what_was_found(people, gemini):
    gemini.replies = [[call("show_next_appointment"), call("get_schedule")], OUTAGE]
    assert "Cardiology review" in await people("tell me everything coming up")


async def test_a_model_that_only_calls_tools_is_made_to_answer(people, gemini):
    gemini.replies = [
        [call("get_schedule", days=1)],
        [call("get_schedule", days=2)],
        "You have a visit this week.",
    ]
    assert await people("what is going on?") == "You have a visit this week."
    modes = [r["config"].tool_config.function_calling_config.mode.value for r in gemini.requests]
    assert modes == ["AUTO"] * (loop.MAX_STEPS - 1) + ["NONE"]


async def test_a_tool_that_does_not_exist_is_refused(people, gemini):
    gemini.replies = [[call("delete_medication", name="Donepezil")], "I can't do that."]
    assert await people("remove my tablets") == "I can't do that."
    assert "There is no such tool" in gemini.sent()


async def test_a_failing_tool_does_not_take_the_reply_down_with_it(people, gemini, monkeypatch):
    """A failed query aborts the Postgres transaction, so without a savepoint
    saving the reply would fail as well."""

    async def _broken(ctx, _args):
        await ctx.session.execute(sql("SELECT * FROM no_such_table"))
        return ToolResult("unreachable")

    broken = Tool(name="get_schedule", description="", run=_broken, verbatim=False)
    monkeypatch.setattr(tools, "TOOLS", (broken,))
    gemini.replies = [[call("get_schedule")], "I couldn't check just now."]
    assert await people("what is on today?") == "I couldn't check just now."


# --- caregivers -------------------------------------------------------------


async def test_a_caregiver_asks_about_the_patient_in_the_third_person(people, gemini):
    gemini.replies = [[call("show_next_appointment")]]
    reply = await people("does mum have anything booked?", who="mei")
    assert reply.startswith("Mary's next appointment is Cardiology review")
    assert "The caregiver just said" in gemini.sent()
    assert "speaking to the caregiver" in gemini.requests[0]["config"].system_instruction


async def test_tools_are_offered_by_role(people, gemini):
    gemini.replies = ["Hello."]
    await people("hello there", who="mei")
    offered_to_caregiver = gemini.tools_offered()
    gemini.replies = ["Hello."]
    await people("hello there")
    assert gemini.tools_offered() - offered_to_caregiver == {
        "show_google_link",
        "repeat_last_reply",
    }
