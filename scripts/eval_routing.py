"""Does the model pick the right tool? Asks the real Gemini, so it needs a real
GEMINI_API_KEY and is run by hand, not in CI.

    python -m scripts.eval_routing

Run it after changing a tool's description, the tool rules in
ai/prompts/persona.py, or the Gemini model. The test suite can't stand in for
it: there, Gemini is faked and always "chooses" what the test told it to.

Only the first step is measured - which tools are asked for - so no database or
patient data is involved. At 8 requests a minute it takes about four minutes.
"""

import argparse
import asyncio
import sys
import time
import uuid
from typing import NamedTuple

from app.agent.tools import ToolContext, available
from app.ai import gemini_client
from app.ai.context import build_context
from app.ai.gemini_client import ToolDeclaration
from app.ai.prompts.persona import system_prompt
from app.db.models.user import User


class Case(NamedTuple):
    text: str
    # The tools it should call, or a list of equally good answers.
    expected: set[str] | list[set[str]]
    who: str = "patient"


NONE: set[str] = set()

# Worded so that no pinned phrase claims them first (asserted in
# tests/test_eval_cases.py) - these are the ones that really are the model's.
CASES = [
    # health records, asked sideways
    Case("which of the little white ones do I have now?", {"show_medications"}),
    Case("did the doctor say one tablet or two?", {"show_medications"}),
    Case("我早上那颗药片是哪一种", {"show_medications"}),
    Case("am I A or B or O?", {"show_blood_type"}),
    Case("how did my lab results turn out", {"show_bloodwork"}),
    Case("I want to go home but I don't know the way", {"show_home_address"}),
    Case("我住在哪里呀", {"show_home_address"}),
    # everyday lookups
    Case("am I seeing the heart doctor soon?", {"show_next_appointment"}),
    Case("下回什么时候去医院", {"show_next_appointment"}),
    Case("did anyone write to me?", {"show_important_emails"}),
    Case("has the hospital sent me anything?", {"show_important_emails"}),
    Case("can you hook up my gmail", {"show_google_link"}),
    Case("pardon?", {"repeat_last_reply"}),
    Case("我没听清楚", {"repeat_last_reply"}),
    # needs the calendar and some thought
    Case("is anyone coming to see me today?", {"get_schedule"}),
    Case("am I free on Friday afternoon?", {"get_schedule"}),
    Case("今天有人来看我吗", {"get_schedule"}),
    Case("did I already go to my checkup?", {"get_schedule"}),
    Case("what should I do today?", [{"get_schedule"}, {"get_schedule", "show_medications"}]),
    Case(
        "remind me about my tablets and my doctor's visit",
        {"show_medications", "show_next_appointment"},
    ),
    # conversation: a tool here is a wrong answer
    Case("good morning!", NONE),
    Case("I feel a bit lonely", NONE),
    Case("I already had my tablet, thank you", NONE),
    Case("我今天心情很好", NONE),
    Case("can I take Panadol for my headache?", NONE),
    # caregivers
    Case("what is she taking at the moment?", {"show_medications"}, "caregiver"),
    Case("does mum have anything on this Thursday?", {"get_schedule"}, "caregiver"),
    Case("when does she see the doctor next?", {"show_next_appointment"}, "caregiver"),
    Case("please change her dose to two tablets", NONE, "caregiver"),
]


def context_for(case: Case) -> ToolContext:
    patient = User(
        id=uuid.uuid4(),
        display_name="Mary",
        preferred_language="en",
        timezone="Asia/Singapore",
        role="patient",
    )
    speaker = patient if case.who == "patient" else User(id=uuid.uuid4(), role="caregiver")
    language = "zh-Hans" if any("一" <= char <= "鿿" for char in case.text) else "en"
    return ToolContext(session=None, speaker=speaker, patient=patient, language=language)


async def run_case(case: Case) -> tuple[bool | None, set[str]]:
    """(passed, tools chosen). passed is None if Gemini didn't answer."""
    ctx = context_for(case)
    prompt = build_context(user=ctx.patient, history=[], speaker_label=case.who)
    turn = await gemini_client.generate_turn(
        system_prompt=system_prompt(ctx.language, for_caregiver=ctx.for_caregiver),
        messages=[gemini_client.user_message(f"{prompt}\n\nThe {case.who} just said: {case.text}")],
        tools=[ToolDeclaration(t.name, t.description, t.parameters) for t in available(ctx)],
        allow_tool_calls=True,
        pipeline="eval.routing",
    )
    if turn is None:
        return None, set()
    chosen = {call.name for call in turn.calls}
    accepted = case.expected if isinstance(case.expected, list) else [case.expected]
    return chosen in accepted, chosen


async def main(minimum: float) -> int:
    async def _no_usage_row(**_kwargs) -> None:
        """Usage is normally written to Postgres; an eval has no business there."""

    gemini_client._log_usage = _no_usage_row

    passed = unanswered = 0
    for case in CASES:
        started = time.monotonic()
        ok, chosen = await run_case(case)
        passed += ok is True
        unanswered += ok is None
        mark = {True: "pass", False: "FAIL", None: "no answer"}[ok]
        line = f"{mark:<9} {time.monotonic() - started:5.1f}s  {case.text}"
        if ok is False:
            line += (
                f"\n{'':17}chose {sorted(chosen) or 'no tool'}, expected {case.expected or 'none'}"
            )
        print(line, flush=True)

    answered = len(CASES) - unanswered
    score = passed / answered if answered else 0.0
    print(f"\n{passed}/{answered} correct ({score:.0%}), {unanswered} unanswered")
    return 0 if score >= minimum and unanswered == 0 else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--minimum", type=float, default=0.9, help="score needed to exit 0")
    sys.exit(asyncio.run(main(parser.parse_args().minimum)))
