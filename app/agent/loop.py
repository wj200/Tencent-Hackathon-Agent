"""Answer one message: pinned phrase, then model with tools, then keywords.

There is no separate intent classifier. The call that would write the reply is
the call that picks the tool, so understanding a question and routing it are
one step (docs/05 §5.1). Everything that must not depend on a model - SOS, a
pending yes/no, a reminder acknowledgement, a caregiver command - has already
been handled by the time this runs (pipelines/text.py).
"""

import json
import uuid

from app.agent.tools import (
    Tool,
    ToolContext,
    ToolResult,
    available,
    match_phrase,
    medication_fallback,
)
from app.ai import gemini_client
from app.ai.context import build_context
from app.ai.gemini_client import ToolCall, ToolDeclaration
from app.ai.prompts.persona import system_prompt
from app.core import telemetry
from app.core.config import settings
from app.core.logging import get_logger
from app.i18n.strings import GEMINI_DEGRADED
from app.pipelines.reply import Reply
from app.safety import medication_guard
from app.safety.simplifier import simplify
from app.services import conversation as conversation_service
from app.services import medications as medications_service

logger = get_logger(__name__)

# Look something up, maybe one more thing, then answer. Tools are withdrawn on
# the last step, so it has to end in words rather than another lookup.
MAX_STEPS = 3


async def answer(
    ctx: ToolContext, *, conversation_id: uuid.UUID, message_id: uuid.UUID, text: str
) -> Reply:
    pinned = match_phrase(ctx, text, pinned_only=True)
    if pinned is not None:
        result = await _execute(ctx, pinned, {})
        if result is not None:
            telemetry.record_intent(pinned.name)
            return _reply([(pinned, result)])

    reply = await _ask_model(ctx, conversation_id=conversation_id, message_id=message_id, text=text)
    if reply is not None:
        return reply

    # The model is down, not the database. The same tools, chosen by keyword.
    keyword = match_phrase(ctx, text, pinned_only=False)
    if keyword is not None:
        result = await _execute(ctx, keyword, {})
        if result is not None:
            telemetry.record_intent(keyword.name, decided_by="fallback")
            return _reply([(keyword, result)])

    return Reply(GEMINI_DEGRADED.get(ctx.language, GEMINI_DEGRADED["en"]))


async def _ask_model(
    ctx: ToolContext, *, conversation_id: uuid.UUID, message_id: uuid.UUID, text: str
) -> Reply | None:
    """None if the model gave nothing usable."""
    # Before the call, so a failure is still attributed to something.
    telemetry.record_intent("conversation", decided_by="model")

    history = await conversation_service.get_recent_messages(
        ctx.session, conversation_id=conversation_id, exclude_message_id=message_id
    )
    speaker = "caregiver" if ctx.for_caregiver else "patient"
    prompt = build_context(user=ctx.patient, history=history, speaker_label=speaker)
    messages = [gemini_client.user_message(f"{prompt}\n\nThe {speaker} just said: {text}")]

    tools = {tool.name: tool for tool in available(ctx)}
    declarations = [ToolDeclaration(t.name, t.description, t.parameters) for t in tools.values()]
    shown: list[tuple[Tool, ToolResult]] = []
    already_run: set[str] = set()

    for step in range(1, MAX_STEPS + 1):
        turn = await gemini_client.generate_turn(
            system_prompt=system_prompt(ctx.language, for_caregiver=ctx.for_caregiver),
            messages=messages,
            tools=declarations,
            allow_tool_calls=step < MAX_STEPS,
            pipeline="text.agent",
            model=settings.gemini_model_main,
            user_id=ctx.speaker.id,
        )
        telemetry.record_agent_steps(step)
        if turn is None:
            break
        if not turn.calls:
            return await _compose(ctx, shown, turn.text)

        needs_model = False
        responses: list[tuple[ToolCall, dict]] = []
        for call in turn.calls:
            response, is_final = await _handle_call(ctx, tools, call, shown, already_run)
            responses.append((call, response))
            needs_model = needs_model or not is_final

        if shown:
            telemetry.record_intent(_intent(shown), decided_by="model")
        elif turn.calls[0].name in tools:
            telemetry.record_intent(turn.calls[0].name, decided_by="model")

        if not needs_model:
            return _reply(shown)
        messages += [turn.content, gemini_client.tool_results_message(responses)]

    # Out of steps, or the model failed part-way. What was already looked up is
    # still true, so send it rather than an apology.
    return _reply(shown) if shown else None


async def _handle_call(
    ctx: ToolContext,
    tools: dict[str, Tool],
    call: ToolCall,
    shown: list[tuple[Tool, ToolResult]],
    already_run: set[str],
) -> tuple[dict, bool]:
    """Run one requested tool. Returns what to tell the model, and whether that
    call is finished with - a verbatim answer is, so the model never sees it."""
    tool = tools.get(call.name)
    if tool is None:
        telemetry.record_unknown_tool()
        return {"error": "There is no such tool."}, False

    signature = f"{call.name}:{json.dumps(call.args, sort_keys=True, default=str)}"
    if signature in already_run:
        return {"error": "Already called. Use the earlier result."}, tool.verbatim
    already_run.add(signature)

    result = await _execute(ctx, tool, call.args)
    if result is None:
        return {"error": "Nothing available."}, False
    if not tool.verbatim:
        return {"result": result.text}, False
    shown.append((tool, result))
    return {"result": "Already sent to them. Do not repeat or describe it."}, True


async def _execute(ctx: ToolContext, tool: Tool, args: dict) -> ToolResult | None:
    """None if the tool failed or had nothing to say."""
    with telemetry.tool_call(tool.name) as call:
        try:
            # A savepoint: after a failed query Postgres rejects everything
            # else in the transaction, which would lose the whole reply.
            async with ctx.session.begin_nested():
                result = await tool.run(ctx, args)
        except Exception as exc:
            call.failed(exc)
            logger.error("tool_failed", tool=tool.name, error_class=type(exc).__name__)
            return None
        call.finished(verbatim=tool.verbatim, count=result.count if result else 0)
        return result


async def _compose(
    ctx: ToolContext, shown: list[tuple[Tool, ToolResult]], text: str
) -> Reply | None:
    """The model's own words, checked, after anything that was shown verbatim."""
    if not text:
        return _reply(shown) if shown else None
    medications = await medications_service.get_active_medications(ctx.session, ctx.patient.id)
    fallback = medication_fallback(ctx)
    text = simplify(text)
    text = medication_guard.screen_for_unlisted_medication(text, medications, fallback=fallback)
    text = medication_guard.screen_for_dosage_advice(text, medications, fallback=fallback)
    if text == fallback and shown:
        return _reply(shown)  # they already have a correct answer; drop the bad addition
    return _reply(shown, text)


def _intent(shown: list[tuple[Tool, ToolResult]]) -> str:
    names = {tool.name for tool, _result in shown}
    return names.pop() if len(names) == 1 else "multiple_tools"


def _reply(shown: list[tuple[Tool, ToolResult]], text: str = "") -> Reply:
    parts = [result.text for _tool, result in shown] + ([text] if text else [])
    private = next((tool.name for tool, _result in shown if tool.private), None)
    return Reply(
        "\n\n".join(parts), {conversation_service.PRIVATE_ANSWER_KEY: private} if private else None
    )
