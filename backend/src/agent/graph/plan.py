"""The `plan` node: one model turn, and everything between it and the state.

It owns three things that are each a silent failure if got wrong:

1. The FLUSH. `act` buffers every tool result into `state["tool_results"]`
   and emits nothing. The API rejects a follow-up where any `tool_use` id
   lacks a matching `tool_result`, and parallel results must arrive in ONE
   user message -- so this node sends the whole buffer as a single user turn
   and then clears it. Emitting one result per `act` is a 400 at runtime that
   no stub can catch, because a stub accepts any shape. C1b.

2. The WHOLE content. `response.content` goes into the transcript verbatim,
   including a thinking block whose text is empty -- `thinking.display`
   defaults to "omitted" on Opus 5, so that is the shape production returns.
   A filter like `[b for b in content if b.text]` passes every other test in
   the phase and loses compaction state here, with no error. C5.

3. The COUNTERS, under the ROW's names. The API returns
   `cache_creation_input_tokens` / `cache_read_input_tokens`; the columns are
   `cache_creation_tokens` / `cache_read_tokens`. The names differ by
   `_input`, and the wrong mapping reads as zero cache activity for ever. C18.

It does NOT increment `iterations_used` -- `observe` does, so a `plan` that
was interrupted cannot charge an iteration it never completed -- and it does
not total the task row, which is also `observe`'s (one writer per counter).
"""
from __future__ import annotations

import time

from sqlmodel import select

from src.agent.graph.model import ModelResult, build_client, call_model
from src.agent.graph.prompts import stall_nudge
from src.agent.graph.state import AgentState
from src.agent.models import AgentStep, AgentTask
from src.agent.tools.base import ToolContext, ToolError, canonical_json, record_step

# Leads with the name of the brake that fired, like `observe`'s reasons:
# Phase 5 branches on the prefix without parsing prose, and the sentence after
# it is what a human reads. A refusal is not an error -- the call returned 200
# -- so it halts readably rather than raising.
HALT_REFUSAL = (
    "refusal: the model declined to continue with this request, so the run "
    "was stopped."
)


def plan(state: AgentState, ctx: ToolContext, client=None,
         tools: list | None = None) -> AgentState:
    """Flush the buffer, call the model once, and write the turn down.

    `client` is passed in rather than built here: the graph builds one per run
    and a test hands in a stub, so nothing in the suite needs a key. It
    defaults to `build_client`, which raises naming ANTHROPIC_API_KEY, so the
    documented `plan(state, ctx)` call still works in production.

    `tools` is passed in for the same reason it is passed to `call_model`:
    this node decides WHEN to call the model, not what the model may call.

    Returns only the keys it changes. Returning the whole state would re-append
    `messages` through `add_messages_whole`, duplicating the transcript on
    every pass.
    """
    if client is None:
        client = build_client(ctx.settings)

    flushed = _flush(state, ctx)
    started = time.monotonic()
    result = call_model(client, [*state["messages"], *flushed], tools or [],
                        ctx.settings)
    duration_ms = int((time.monotonic() - started) * 1000)

    halt_reason = HALT_REFUSAL if result.refused else None
    _record(state, ctx, result, halt_reason, duration_ms)

    out = {
        # The flushed turn is appended too, not only sent: the next request is
        # rebuilt from `messages`, so a turn that was sent but not recorded
        # would leave the following request's tool_use ids unanswered.
        "messages": [*flushed, {"role": "assistant", "content": result.content}],
        "tool_results": [],
        "pending_tool_calls": result.tool_calls,
        "halt_reason": halt_reason,
    }
    if result.text is not None:
        # Only when this turn carried text. `summary` has no appending reducer,
        # so returning None on a tool_use turn would blank the report the model
        # already wrote; `finalise` reads it at the end (design.md:539).
        out["summary"] = result.text
    return out


def _flush(state: AgentState, ctx: ToolContext) -> list[dict]:
    """The buffered results and any nudge, as AT MOST ONE user turn.

    One turn and not two: the tool results have to travel together, and a
    second user message would be a second turn to no purpose -- the API
    combines consecutive same-role turns anyway.
    """
    content = list(state.get("tool_results") or ())
    if state.get("stalls"):
        # The node decides WHEN to nudge; `prompts.stall_nudge` decides what it
        # says, so there is exactly one wording of it. `observe` owns the
        # counting and the reset -- a non-zero `stalls` means "still stuck".
        content.append({"type": "text", "text": stall_nudge(_tried(state, ctx))})
    return [{"role": "user", "content": content}] if content else []


def _tried(state: AgentState, ctx: ToolContext) -> list[str]:
    """What the run has already tried, newest last, for the nudge.

    Read off `agent_steps` rather than the transcript: the rows carry the
    arguments as JSON already, while the transcript holds SDK block objects
    whose shape this node would otherwise have to know. Repeats are collapsed
    -- naming the same call four times is noise in a message whose whole point
    is "stop doing this one thing".
    """
    with ctx.session() as session:
        rows = session.exec(
            select(AgentStep.tool_name, AgentStep.tool_input)
            .where(
                AgentStep.task_id == state["task_id"],
                AgentStep.tool_name.is_not(None),
            )
            .order_by(AgentStep.seq.desc())
            .limit(ctx.settings.agent_repeat_limit)
        ).all()

    tried: list[str] = []
    for name, arguments in reversed(rows):
        attempt = f"{name}({canonical_json(arguments or {})})"
        if attempt not in tried:
            tried.append(attempt)
    return tried


def _record(state: AgentState, ctx: ToolContext, result: ModelResult,
            halt_reason: str | None, duration_ms: int) -> None:
    """One `node="plan"` row per model turn. §10: a run is replayable from here.

    The counters cross from the API's names to the ROW's names in this one
    place -- `ModelResult` already did the `_input` rename, so the mapping is
    a straight copy and cannot drift a second time.
    """
    with ctx.session() as session:
        task = session.get(AgentTask, state["task_id"])
        if task is None:
            raise ToolError("This agent task no longer exists.")
        record_step(
            session, task, node="plan", iteration=state["iteration"],
            message=halt_reason or result.text,
            input_tokens=result.input_tokens,
            cache_creation_tokens=result.cache_creation_tokens,
            cache_read_tokens=result.cache_read_tokens,
            output_tokens=result.output_tokens,
            cost_microdollars=result.cost_microdollars,
            duration_ms=duration_ms,
        )
        session.commit()
