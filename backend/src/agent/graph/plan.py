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

from src.agent.graph.conversation import append_messages, prune_compacted
from src.agent.graph.model import ModelResult, build_client, call_model
from src.agent.graph.prompts import SYSTEM_PROMPT
from src.agent.graph.state import AgentState
from src.agent.graph.tool_specs import TOOL_SPECS
from src.agent.models import AgentTask
from src.agent.tools.base import ToolContext, ToolError, record_step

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
    this node decides WHEN to call the model, not what the model may call. It
    DEFAULTS to `TOOL_SPECS`, and the default is the point -- an earlier
    version defaulted to `[]`, so a production run reached a model that had
    never been told a tool existed while the whole suite stayed green. The
    same applies to `system`: `SYSTEM_PROMPT` was a frozen constant that
    nothing sent.

    Returns only the keys it changes. Returning the whole state would re-append
    `messages` through `add_messages_whole`, duplicating the transcript on
    every pass.
    """
    if client is None:
        client = build_client(ctx.settings)

    flushed = _flush(state)
    started = time.monotonic()
    result = call_model(
        client,
        [*state["messages"], *flushed],
        TOOL_SPECS if tools is None else tools,
        ctx.settings,
        system=SYSTEM_PROMPT,
        task_budget=_task_budget(state, ctx),
    )
    duration_ms = int((time.monotonic() - started) * 1000)

    halt_reason = HALT_REFUSAL if result.refused else None
    turn = [*flushed, {"role": "assistant", "content": result.content}]
    _record(state, ctx, result, halt_reason, duration_ms, turn)

    out = {
        # The flushed turn is appended too, not only sent: the next request is
        # rebuilt from `messages`, so a turn that was sent but not recorded
        # would leave the following request's tool_use ids unanswered.
        "messages": [*flushed, {"role": "assistant", "content": result.content}],
        "tool_results": [],
        # Consumed, so it is said once. Cleared here and not in `observe`
        # because this is the node that actually sent it.
        "nudge": None,
        "pending_tool_calls": result.tool_calls,
        "halt_reason": halt_reason,
    }
    if result.text is not None:
        # Only when this turn carried text. `summary` has no appending reducer,
        # so returning None on a tool_use turn would blank the report the model
        # already wrote; `finalise` reads it at the end (design.md:539).
        out["summary"] = result.text
    return out


def _task_budget(state: AgentState, ctx: ToolContext) -> int:
    """The token countdown for this run, derived rather than configured.

    `max(agent_min_tokens, task.max_tokens)`. `max_tokens` is the ceiling
    §6.1's clamp snapshotted at submit, so the budget the model paces against
    is the budget the user can actually afford -- no second setting to keep in
    step with the cap. `agent_min_tokens` is already 20,000, which is exactly
    the API's minimum, so the floor we refuse below is the smallest budget
    expressible and no new setting is needed.

    Read from the SNAPSHOT on every call, and that is what makes it stable:
    the column cannot move while the run is in flight, so every request in a
    turn carries the same total. It must. The value is part of the rendered
    prompt, so decrementing it per request would change the bytes the cached
    prefix sits behind and cost a cache hit on every turn after the first --
    silently, the same hazard as interpolating the clock into a frozen system
    prompt. The server tracks the countdown; we state the total and leave it.
    """
    with ctx.session() as session:
        task = session.get(AgentTask, state["task_id"])
        if task is None:
            raise ToolError("This agent task no longer exists.")
        return max(ctx.settings.agent_min_tokens, task.max_tokens)


def _flush(state: AgentState) -> list[dict]:
    """The buffered results and any pending nudge, as ONE user turn.

    One turn and not one per result: a `tool_use` id whose `tool_result`
    arrives in its own message is a 400, and splitting parallel results also
    teaches the model to stop making parallel calls.

    The stall nudge rides in that SAME turn, as a trailing text block after
    the results. `observe` used to append it to `messages` as a user turn of
    its own, which put it between the assistant turn's `tool_use` blocks and
    the results answering them -- the API requires the `tool_result` message
    immediately after, so every nudge was a guaranteed 400 and the soft brake
    killed the run it exists to rescue (B4). This node is the only one that
    knows when the user turn is complete, because it owns the flush.

    The nudge is still said exactly once: `observe` writes `nudge` on every
    pass, None included, so it is cleared the moment progress resumes rather
    than being re-derived from a `stalls` counter that stays up.
    """
    content = [*(state.get("tool_results") or ())]
    nudge = state.get("nudge")
    if nudge:
        # AFTER the results, not before: `tool_result` blocks lead their
        # message, and this is commentary on the results rather than a
        # preface to them.
        content.append({"type": "text", "text": nudge})
    return [{"role": "user", "content": content}] if content else []


def _record(state: AgentState, ctx: ToolContext, result: ModelResult,
            halt_reason: str | None, duration_ms: int,
            turn: list[dict]) -> None:
    """One `node="plan"` row per model turn, and the turn itself if the task is
    threaded. §10: a run is replayable from here.

    The counters cross from the API's names to the ROW's names in this one
    place -- `ModelResult` already did the `_input` rename, so the mapping is
    a straight copy and cannot drift a second time.

    `agent_steps` and `agent_messages` are written in ONE transaction and are
    still two different things: the step row is the HUMAN transcript the panel
    renders, the messages are the MODEL's conversation. Sharing the transaction
    only means a turn cannot be reported without being stored, which matters
    because the next run rebuilds its request from the stored copy.

    A task with no conversation stores nothing and behaves exactly as it did
    before threading existed.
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
        if task.conversation_id is not None:
            append_messages(session, task.conversation_id, turn)
            # Pruned here rather than by a sweep: this is the moment a
            # compaction block becomes stored, and from it the rows before it
            # are already being ignored by the API. `append_messages` has not
            # committed, so the insert and the delete land together -- the
            # conversation is never briefly missing the block that justifies
            # deleting its history.
            session.flush()
            prune_compacted(session, task.conversation_id)
        session.commit()
