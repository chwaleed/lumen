"""The LangGraph loop: `plan -> act -> observe -> plan`, exiting at `finalise`.

`act` loops back to itself while calls are pending, which is what makes the
one-call-per-execution rule work: `plan` emits N tool calls, `act` runs one per
execution and buffers each result, and only when the buffer is complete does
`plan` flush it as a single user turn. Three calls therefore cost one model
call, and every `tool_use` id is answered in one message -- the 400 that no
stub can catch (C1b).

Two independent limits stop a run that will not stop itself, and they are not
the same thing:

- `RemainingSteps` is the GRACEFUL exit. Every looping node checks it first and
  halts with a reason instead of running, so the run lands in a terminal status
  with something a user can read.
- `recursion_limit` is the FUSE. Reaching it raises GraphRecursionError out of
  the graph, which is a traceback rather than a halt reason. It sits ABOVE the
  step budget so the graceful exit always wins, and it is set as a TOP-LEVEL
  config key -- under `configurable` LangGraph ignores it silently and runs to
  its own default of 25.
"""
from __future__ import annotations

import dataclasses
from collections.abc import Callable
from datetime import timedelta

from langgraph.graph import END, START, StateGraph
from sqlalchemy import func
from sqlmodel import select

from src.agent.graph import nodes
from src.agent.graph.conversation import append_messages, load_messages
from src.agent.graph.model import content_blocks
from src.agent.graph.state import AgentState
from src.agent.models import (
    TASK_FAILED,
    TASK_RUNNING,
    TASK_TERMINAL_STATUSES,
    AgentStep,
    AgentTask,
)
from src.agent.tools.base import ToolContext, ToolError
from src.core.config import Settings
from src.core.security import utc_now

# What one iteration can cost in graph steps: `plan`, up to six `act`
# executions -- one tool call each -- and `observe`. A generous per-iteration
# figure only raises the fuse, and the fuse is not the brake: `max_iterations`
# and the step budget both stop a run long before it, and a fuse set too LOW
# would turn a legitimate long run into a traceback.
STEPS_PER_ITERATION = 8

# Steps the graceful exit leaves unspent. One is the step the halting node
# itself consumed noticing, the other is `finalise`'s. Below two the fuse and
# the exit race, and the fuse raises.
STEP_BUDGET_RESERVE = 2

# Leads with the name of the brake that fired, like every other halt reason in
# this package: Phase 5 branches on the prefix without parsing prose.
HALT_STEP_BUDGET = ("step_budget: stopped after running out of graph steps "
                    "without finishing.")
HALT_ERROR = "error: the run stopped unexpectedly ({error})"

# `AgentTask.halt_reason` is String(500), and an exception's message is not
# something this code controls.
_HALT_REASON_MAX = 500


def run_config(settings: Settings) -> dict:
    """The invoke config, with `recursion_limit` where LangGraph reads it.

    TOP-LEVEL, not under `configurable`. Nested there it is accepted without
    complaint, arrives at the nodes as an ordinary configurable value, and the
    graph runs to LangGraph's default of 25 -- so the fuse the caller thinks it
    set does not exist, and `RemainingSteps` counts down against a limit nobody
    chose. There is no error and no warning.
    """
    return {
        "recursion_limit": (settings.agent_max_iterations * STEPS_PER_ITERATION
                            + STEP_BUDGET_RESERVE + 1),
    }


def _at_iteration(ctx: ToolContext, state: AgentState) -> ToolContext:
    """`ctx` carrying this pass's iteration. Frozen, so replaced not mutated.

    A `ctx.iteration` stuck at zero is silent and expensive: `act`'s replay
    guard keys on `(iteration, tool_name, args_sha256)` and so does the
    no-progress deduplication, so a run that never advances it collapses four
    real repeats into one and the stall detector never fires.
    """
    if ctx.iteration == state["iteration"]:
        return ctx
    return dataclasses.replace(ctx, iteration=state["iteration"])


def _looping(node: Callable, ctx: ToolContext, **kwargs) -> Callable:
    """Bind `ctx` to a looping node, behind the step-budget check.

    The check is on EVERY looping node rather than only on `observe`, because
    the steps are not spent evenly: one iteration is `plan`, as many `act`
    executions as the model asked for tools, and `observe`. Checking once per
    iteration would let a tool-heavy pass run the budget down past the reserve
    between two checks, and the next thing after that is the fuse.

    Halting from inside a node and not from a router: a conditional edge can
    read state but cannot write `halt_reason`, and a run that stops without one
    is a run `finalise` reports as merely finished.
    """
    def run(state: AgentState) -> dict:
        if state["remaining_steps"] <= STEP_BUDGET_RESERVE:
            return {"halt_reason": HALT_STEP_BUDGET}
        return node(state, _at_iteration(ctx, state), **kwargs)

    return run


def _after_plan(state: AgentState) -> str:
    """To `act` only if the model asked for a tool.

    A refusal or a brake sets `halt_reason` and exits; a turn with text and no
    tool call is the model saying it is done.
    """
    if state.get("halt_reason") or not state.get("pending_tool_calls"):
        return "finalise"
    return "act"


def _after_act(state: AgentState) -> str:
    """Back to `act` until the buffer answers every pending call.

    Not to `plan` with calls still pending: `plan` flushes the buffer, and a
    flush that answers one of three `tool_use` ids is the 400.
    """
    if state.get("halt_reason"):
        return "finalise"
    return "act" if state.get("pending_tool_calls") else "observe"


def _after_observe(state: AgentState) -> str:
    """Round again, unless a ceiling or a stall said otherwise."""
    return "finalise" if state.get("halt_reason") else "plan"


def build_graph(ctx: ToolContext, client):
    """The compiled graph for one run, with `ctx` and `client` bound in.

    Bound rather than passed through `configurable`: a `ToolContext` holds a
    session factory and a `Settings`, and LangGraph's config is meant to be
    serialisable. No checkpointer either -- Phase 4 owns recovery, and adding
    one here would persist a state whose shape Phase 4 has not settled.
    """
    graph = StateGraph(AgentState)
    graph.add_node("plan", _looping(nodes.plan, ctx, client=client))
    graph.add_node("act", _looping(nodes.act, ctx))
    graph.add_node("observe", _looping(nodes.observe, ctx))
    # Unguarded, on purpose: it is the exit, and the reserve exists so that it
    # always has a step to run in.
    graph.add_node(
        "finalise", lambda state: nodes.finalise(state, _at_iteration(ctx, state)))

    graph.add_edge(START, "plan")
    graph.add_conditional_edges("plan", _after_plan, ["act", "finalise"])
    graph.add_conditional_edges("act", _after_act, ["act", "observe", "finalise"])
    graph.add_conditional_edges("observe", _after_observe, ["plan", "finalise"])
    graph.add_edge("finalise", END)
    return graph.compile()


def _resume_iteration(session, task_id: int) -> int:
    """Where this run's transcript leaves off, so a resume does not land on it.

    `record_step` upserts on `(task_id, iteration, node, tool_name,
    tool_args_sha256)`, which is right and is Phase 4's D14: an iteration
    LangGraph re-executes from the top must leave one row per step, not four.
    But a crashed-and-recovered run is not that. There is no checkpointer, so
    the recovered run does not replay the iteration it died in -- it starts a
    fresh conversation from the task's prompt, and its turns are NEW turns.
    Numbering them from zero therefore upserts them over the pre-crash ones,
    and the prices go with the rows: observed live as 8 model calls leaving 5
    priced rows and a task row 35% under its real spend, which is the figure
    §6.1's daily cap is summed from.

    So the next iteration, not the one that looks incomplete. Continuing it
    would be correct only if the work were being replayed, and the thing that
    replays within an iteration is LangGraph, in-process, where `iteration` is
    the same number already. §7 says a resume rebuilds its position from
    `agent_tasks` and `agent_steps`; this is that, for the one field that was
    being reset instead.

    A fresh run has no rows and starts at 0.
    """
    highest = session.exec(
        select(func.max(AgentStep.iteration)).where(AgentStep.task_id == task_id)
    ).one()
    return 0 if highest is None else highest + 1


def _start(task_id: int, ctx: ToolContext) -> tuple[str, int, int | None]:
    """Mark the run started and return the prompt, the resume iteration and the
    conversation this run continues (None for an unthreaded task).

    `deadline_at` is derived HERE when it is NULL, because nothing else sets
    it: the column is snapshotted at submit, which is Phase 5, so in a Phase 4
    run it is NULL and `observe`'s wall-clock brake compares against None and
    never fires. A value that is already there is left alone -- it is the limit
    the run started under, and re-deriving it on every start would give a
    crashed-and-recovered task a fresh half hour each time.
    """
    with ctx.session() as session:
        task = session.get(AgentTask, task_id)
        if task is None:
            raise ToolError("This agent task no longer exists.")
        if task.status not in TASK_TERMINAL_STATUSES:
            # A task cancelled before the worker picked it up keeps its status,
            # so `observe` can still halt on seeing it.
            task.status = TASK_RUNNING
        if task.started_at is None:
            task.started_at = utc_now()
        if task.deadline_at is None:
            task.deadline_at = utc_now() + timedelta(
                seconds=ctx.settings.agent_max_wall_seconds)
        prompt = task.prompt
        conversation_id = task.conversation_id
        iteration = _resume_iteration(session, task_id)
        session.add(task)
        session.commit()
    return prompt, iteration, conversation_id


def _seed_messages(
    ctx: ToolContext, conversation_id: int | None, prompt: str
) -> list[dict]:
    """The conversation this run starts from: what is stored, plus this prompt.

    An unthreaded task returns `[{"role": "user", "content": prompt}]` -- which
    is exactly what this function replaced, so a run with no conversation
    behaves as it always has.

    A threaded one loads the stored turns and appends the new question, and
    STORES it: the prompt passes through neither of `plan`'s writes -- it is
    not a flush and it is not an answer -- so a seed that only sent it would
    leave the next run replaying a reply with no question in front of it.

    The append is skipped when the prompt is already the tail, because
    `run_task` is re-entered for the same task after a crash. There is no
    checkpointer, so recovery restarts the run from this function with the same
    prompt the dead attempt already stored; appending again would re-ask the
    question, bill for it, and grow the thread on every crash.
    """
    turn = {"role": "user", "content": prompt}
    if conversation_id is None:
        return [turn]
    with ctx.session() as session:
        stored = load_messages(session, conversation_id)
        if _tail_is(stored, turn):
            return stored
        append_messages(session, conversation_id, [turn])
        session.commit()
    return [*stored, turn]


def _tail_is(stored: list[dict], turn: dict) -> bool:
    """Whether `turn` is already the last message of `stored`.

    Compared as BLOCKS, through the same serialiser the store writes, because
    the prompt arrives as a bare string and comes back as a text block. A
    string-to-block comparison would never match and the guard would never
    fire.
    """
    return bool(stored) and (
        stored[-1]["role"] == turn["role"]
        and stored[-1]["content"] == content_blocks(turn)
    )


def _fail(task_id: int, ctx: ToolContext, halt_reason: str) -> None:
    """Close a run whose graph never reached `finalise`.

    Guarded on `finished_at` rather than on the status, because `finalise`
    stamps it on every exit it takes -- including `awaiting_review`, which is
    an ACTIVE status. Checking the status instead would overwrite a finished
    review with `failed`.
    """
    with ctx.session() as session:
        task = session.get(AgentTask, task_id)
        if task is None or task.finished_at is not None:
            return
        task.status = TASK_FAILED
        task.halt_reason = halt_reason[:_HALT_REASON_MAX]
        task.finished_at = utc_now()
        session.add(task)
        session.commit()


def run_task(task_id: int, client, ctx: ToolContext) -> AgentTask:
    """Run one task to a terminal status. Phase 4's worker calls exactly this.

    A plain function, deliberately: DBOS, recovery and the sweeper are Phase
    4, and wrapping a plain function is easy where unpicking a half-built
    workflow decorator is not.

    It returns a finished task row on EVERY path. An exception that escaped the
    graph does not just lose this run: the partial unique index allows one
    active task per project, so a row left `running` locks the project out of
    submitting another until a human edits the database.
    """
    prompt, iteration, conversation_id = _start(task_id, ctx)
    state: AgentState = {
        "task_id": task_id,
        # Where `agent_steps` leaves off, NOT zero: a recovered run that
        # re-enters an iteration the transcript already holds upserts its own
        # history away, cost included. See `_resume_iteration`.
        "iteration": iteration,
        # The stored conversation, with this task's prompt as the new user
        # turn -- NOT a fresh conversation from the prompt alone, which is what
        # this line used to be and is why compaction state could never survive
        # a run. An unthreaded task still seeds from the prompt alone.
        #
        # SYSTEM_PROMPT is deliberately NOT a message: `plan` sends it as the
        # `system` parameter, where it renders ahead of every turn and carries
        # its own cache breakpoint. A copy in messages[0] would be paid for
        # twice.
        "messages": _seed_messages(ctx, conversation_id, prompt),
        "pending_tool_calls": [],
        "tool_results": [],
        "halt_reason": None,
        "summary": None,
        "stalls": 0,
        "nudge": None,
    }
    try:
        build_graph(ctx, client).invoke(state, config=run_config(ctx.settings))
    except Exception as error:  # noqa: BLE001 -- see the docstring
        _fail(task_id, ctx, HALT_ERROR.format(
            error=f"{type(error).__name__}: {error}"))

    with ctx.session() as session:
        # Loaded and handed back detached: nothing commits after this, so every
        # column a caller reads is already in __dict__ and cannot expire.
        return session.get(AgentTask, task_id)
