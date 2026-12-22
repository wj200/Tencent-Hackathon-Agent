"""Keeps scripts/eval_routing.py honest without calling Gemini: a case that a
deterministic layer would have claimed first measures nothing."""

from app.agent.tools import TOOLS, match_phrase
from app.safety import sos
from scripts.eval_routing import CASES, context_for


def test_every_case_is_really_the_models_to_decide():
    for case in CASES:
        assert match_phrase(context_for(case), case.text, pinned_only=True) is None, case.text
        assert not sos.is_sos_trigger(case.text), case.text


def test_cases_name_real_tools_and_cover_all_of_them():
    named = set()
    for case in CASES:
        accepted = case.expected if isinstance(case.expected, list) else [case.expected]
        named |= set().union(*accepted)
    assert named == {tool.name for tool in TOOLS}
