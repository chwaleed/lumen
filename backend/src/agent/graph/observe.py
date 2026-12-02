"""The `observe` node: counters onto the row, then the brakes that read them.

One node owns both halves on purpose. A ceiling is a comparison between a
counter and a limit, and if the counter is written in one place and compared in
another the two drift -- the comparison then reads a figure nobody updated,
which is a brake that never fires and nothing that fails.
"""
from __future__ import annotations

from collections.abc import Sequence

from sqlmodel import Session, select

from src.agent.graph.progress import no_progress
from src.agent.graph.prompts import stall_nudge
from src.agent.graph.state import AgentState
from src.agent.models import TASK_CANCELLED, AgentStep, AgentTask
from src.agent.tools.base import (
    ToolContext,
    ToolError,
    canonical_json,
    record_step,
)
from src.core.security import ensure_utc, utc_now

# Each brake gets its OWN reason, and each reason LEADS with the name of the
# ceiling that fired. "The agent stopped" is not something a user can act on;
# "it ran out of compiles" is, and so is "it ran out of time". The prefix is
# what Phase 5 can branch on without parsing prose, and the sentence after it
# is what a human reads.
HALT_CANCELLED = "cancelled: this run was cancelled."
HALT_DEADLINE = "deadline: ran out of time before finishing."
HALT_MAX_ITERATIONS = "max_iterations: stopped after {used} iterations without finishing."
HALT_MAX_COMPILES = "max_compiles: stopped after {used} compiles without finishing."
HALT_MAX_TOKENS = "max_tokens: stopped after {used} tokens without finishing."


def accumulate(session: Session, task: AgentTask) -> None:
    """Re-total the transcript onto the task row.

    SUMMED from `agent_steps` rather than added per call, because Phase 4
    replays an interrupted node from the top: `+=` would charge the same step's
    tokens once per crash, and an over-reported total trips a ceiling that was
    never actually reached. Recomputing is idempotent, and `agent_steps` is
    append-only, so it is also the same answer every time.

    The rows are summed in Python, not SQL: `result_bytes` lives inside the
    `tool_output` JSON column and summing that portably across SQLite and
    Postgres is more code than the loop. A run is bounded by `max_iterations`
    at a handful of steps each, so the scan is small.
    """
    rows = session.exec(
        select(
            AgentStep.input_tokens,
            AgentStep.cache_creation_tokens,
            AgentStep.cache_read_tokens,
            AgentStep.output_tokens,
            AgentStep.cost_microdollars,
            AgentStep.tool_output,
        ).where(AgentStep.task_id == task.id)
    ).all()

    task.input_tokens = sum(row[0] or 0 for row in rows)
    task.cache_creation_tokens = sum(row[1] or 0 for row in rows)
    task.cache_read_tokens = sum(row[2] or 0 for row in rows)
    task.output_tokens = sum(row[3] or 0 for row in rows)
    task.cost_microdollars = sum(row[4] or 0 for row in rows)
    # §1.1's instrument: what retrieval put into context, so the cost/benefit
    # rule has a number. Only retrieving tools record `result_bytes`, so
    # everything else contributes nothing without having to be filtered out.
    task.retrieval_tokens = sum(
        (row[5] or {}).get("result_bytes", 0) for row in rows
    )


def _tokens_used(task: AgentTask) -> int:
    """All four counters. Cache reads are a tenth of the price, not free.

    `max_tokens` is a budget on what the model processed, which is the sum of
    the three input fields plus output -- `input_tokens` from the API is the
    uncached remainder only. Weighting them differently is
    `cost_microdollars`'s job, and conflating the two would let a
    heavily-cached run grow its context without limit.
    """
    return (task.input_tokens + task.cache_creation_tokens
            + task.cache_read_tokens + task.output_tokens)


def _halt_reason(task: AgentTask) -> str | None:
    """The first brake that has tripped, or None to keep going.

    Cancellation is checked first because the user asked for the stop: a run
    that is both cancelled and out of iterations must report theirs, not ours.
    The status is re-read from the row, for the same reason the counters are --
    the state dict was built before the cancellation was written, so it cannot
    know about it.
    """
    if task.status == TASK_CANCELLED:
        return HALT_CANCELLED
    # Time first among the ceilings: it is the only one the run cannot stop
    # spending by doing less.
    if task.deadline_at is not None and utc_now() >= ensure_utc(task.deadline_at):
        return HALT_DEADLINE
    if task.iterations_used >= task.max_iterations:
        return HALT_MAX_ITERATIONS.format(used=task.iterations_used)
    if task.compiles_used >= task.max_compiles:
        return HALT_MAX_COMPILES.format(used=task.compiles_used)
    if _tokens_used(task) >= task.max_tokens:
        return HALT_MAX_TOKENS.format(used=_tokens_used(task))
    return None


def _transcript(session: Session, task_id: int) -> list[AgentStep]:
    """This task's steps in order, for the detectors to read.

    Ordered by `seq` and not by `id`: `seq` is the position in the transcript
    and the thing the unique index protects, while `id` is insertion order --
    they agree today and the detectors are all about CONSECUTIVE calls, so
    reading the one that is defined to be the order costs nothing and cannot
    drift.
    """
    return list(session.exec(
        select(AgentStep)
        .where(AgentStep.task_id == task_id)
        .order_by(AgentStep.seq)
    ).all())


def _recent_attempts(steps: Sequence[AgentStep], limit: int) -> list[str]:
    """What the agent has just been doing, for the nudge to quote back.

    Deduplicated in order, because the whole reason we are here is that the
    same call repeated -- listing it four times would pad the prompt with the
    repetition instead of describing it. Arguments included: "read_file" tells
    the agent nothing it does not know, while the path it keeps re-reading is
    the actual finding.
    """
    attempts: list[str] = []
    for step in steps[-limit:]:
        if step.tool_name is None:
            continue
        rendered = f"{step.tool_name}({canonical_json(step.tool_input or {})})"
        if step.error:
            rendered += f" -> {step.error}"
        if rendered not in attempts:
            attempts.append(rendered)
    return attempts


def observe(state: AgentState, ctx: ToolContext) -> dict:
    """Close one iteration: write the counters, then decide whether to stop.

    Returns only the keys it changes, not the whole state: `messages` carries
    an appending reducer, so a node handing the transcript back would duplicate
    every turn in it.

    `iterations_used` increments HERE rather than in `plan`, so a `plan` that
    was interrupted cannot charge an iteration it never completed -- the
    iteration is only spent once the loop has come all the way round.
    """
    with ctx.session() as session:
        task = session.get(AgentTask, state["task_id"])
        if task is None:
            raise ToolError("This agent task no longer exists.")

        accumulate(session, task)
        task.iterations_used += 1
        halt_reason = _halt_reason(task)

        # The soft brake, after the hard ones and only if they let the run
        # live. Deliberately second: a ceiling is a fact about the budget and
        # a stall is an inference about behaviour, so a run that is out of
        # iterations should say so rather than blaming its last four calls.
        stalls = state.get("stalls") or 0
        nudge = None
        if halt_reason is None:
            transcript = _transcript(session, task.id)
            stalled = no_progress(transcript, ctx.settings)
            if stalled is None:
                # Reset, not decrement. One recovered stall should not leave a
                # run half a strike from being killed for an unrelated one
                # fifteen iterations later.
                stalls = 0
            else:
                stalls += 1
                if stalls >= ctx.settings.agent_stall_limit:
                    halt_reason = stalled
                else:
                    # C16: the first trip nudges and the run CONTINUES. A stuck
                    # agent with budget left is usually one changed approach
                    # away, and halting here throws the overlay away too.
                    nudge = stall_nudge(
                        [stalled, *_recent_attempts(
                            transcript, ctx.settings.agent_repeat_limit)])

        if halt_reason is not None:
            # Written to the row by `finalise`, which owns the terminal status;
            # this node only decides that the run is over and why.
            task.halt_reason = halt_reason
        session.add(task)

        # §10 -- every node execution produces a row, because a run has to be
        # reconstructable from `agent_steps` alone.
        record_step(session, task, node="observe", iteration=state["iteration"],
                    message=halt_reason or nudge)
        session.commit()

    return {
        "iteration": state["iteration"] + 1,
        "halt_reason": halt_reason,
        "stalls": stalls,
        # Handed to `plan` rather than appended to `messages` here. `plan` has
        # `tool_results` still buffered at this point and flushes them as ONE
        # user turn, so a nudge appended here becomes a text-only user turn
        # sitting BETWEEN the assistant turn's `tool_use` blocks and the
        # `tool_result` that answers them -- which the API rejects outright.
        # Written on every pass, including None: `nudge` has no appending
        # reducer, so clearing it is how a nudge gets said once rather than
        # once per remaining turn. B4.
        "nudge": nudge,
    }
