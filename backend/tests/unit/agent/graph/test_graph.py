"""The assembled graph: `run_task`, the step budget, and the fuse above it.

Everything here goes through `run_task`, which is the point: the four nodes
each passed their own tests while wired to nothing, and the failures this file
exists to catch -- a model call built without the tool results that answer it,
a `ctx.iteration` stuck at zero, a `deadline_at` that is NULL for the whole run
-- are all invisible until the loop actually runs.
"""
from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

from sqlmodel import Session

from src.agent.graph import (
    HALT_ERROR,
    HALT_STEP_BUDGET,
    STEP_BUDGET_RESERVE,
    run_config,
    run_task,
)
from src.agent.graph.envelope import UNTRUSTED_OPEN
from src.agent.models import TASK_RUNNING, TASK_TERMINAL_STATUSES, AgentTask
from src.core.security import ensure_utc, utc_now
from tests.unit.agent.graph.conftest import (
    StubModel,
    never_stops,
    run_graph,
    steps_for,
    stub_response,
    task_with,
    tool_steps_for,
)


def _tightened(ctx, **overrides):
    """`ctx` with a few Settings fields changed, nothing else.

    `ToolContext` is frozen and `Settings` is a pydantic model, so both are
    copied rather than mutated. A process-wide monkeypatch would not reach
    `get_settings` anyway -- it is lru_cached, and this ctx carries its own.
    """
    import dataclasses

    return dataclasses.replace(ctx, settings=ctx.settings.model_copy(update=overrides))


# ---------------------------------------------------------------------------
# C8: the step budget and the fuse above it.
# ---------------------------------------------------------------------------

def test_the_recursion_limit_is_a_top_level_config_key(graph_ctx):
    """Under `configurable` it is silently ignored.

    LangGraph reads `recursion_limit` off the config ROOT. Nested inside
    `configurable` it is accepted without complaint, passed through to the
    nodes as an ordinary configurable value, and the graph runs to LangGraph's
    default of 25 -- so the fuse the caller thinks it set does not exist, and
    `RemainingSteps` counts down against a limit nobody chose. There is no
    error and no warning; the only symptom is a GraphRecursionError at step 25
    of a run that was supposed to have hundreds.
    """
    ctx, _engine, _task_id = graph_ctx
    config = run_config(ctx.settings)

    assert config["recursion_limit"] > 0
    assert "recursion_limit" not in config.get("configurable", {})


def test_the_fuse_sits_above_the_remaining_steps_budget(graph_ctx):
    """The graceful exit must win, which means it must fire with steps left.

    A reserve of one would leave `finalise` to run as the very last permitted
    step; two leaves it the step it needs plus the step the halting node spent
    noticing. Below that the fuse and the exit race, and the fuse raises.
    """
    ctx, _engine, _task_id = graph_ctx

    assert STEP_BUDGET_RESERVE >= 2
    assert run_config(ctx.settings)["recursion_limit"] > STEP_BUDGET_RESERVE


def test_remaining_steps_exits_before_a_recursion_error_can(graph_ctx):
    """`RemainingSteps` is the graceful exit; recursion_limit is the fuse.

    Reaching the fuse raises GraphRecursionError out of run_task, which gives
    the user a traceback instead of a halt_reason and leaves the task row
    `running` forever -- the overlay held by a task no sweeper will finish.

    No context manager: `pytest.does_not_raise` is not an API, and
    contextlib.nullcontext asserts nothing. An escaping GraphRecursionError
    fails this test by propagating, which is the real mechanism -- so say so
    rather than dressing it up as an assertion.

    The halt reason is asserted to be the step budget's own, not merely
    non-None: `run_task` turns any escaping exception into a halt too, so
    `halt_reason is not None` alone would pass on the crash this test exists
    to rule out.

    `agent_max_iterations` is tightened on the SETTINGS only, so the derived
    step budget runs out while the task ROW's own iteration ceiling (copied
    from the untightened default when the fixture inserted it) is still far
    away. That is what leaves the step budget as the brake that fires.
    """
    ctx, engine, task_id = graph_ctx
    ctx = _tightened(ctx, agent_max_iterations=3)

    result = run_task(task_id, StubModel(never_stops()), ctx)

    assert result.halt_reason == HALT_STEP_BUDGET
    assert result.status in TASK_TERMINAL_STATUSES
    with Session(engine) as session:
        # The run really did loop; a graph that exited on its first pass would
        # satisfy the assertions above for the wrong reason.
        assert len(tool_steps_for(session, task_id)) > 1


# ---------------------------------------------------------------------------
# C23: the wall-clock brake needs a source.
# ---------------------------------------------------------------------------

def test_run_task_sets_a_deadline_when_the_row_has_none(graph_ctx):
    """Without this, the deadline brake is None and never fires.

    `deadline_at` is nullable and snapshotted at submit, which is Phase 5 --
    so C7's deadline row passes only because its fixture sets the column by
    hand. In a real Phase 4 run the column is NULL, and a comparison against
    NULL is not a brake.
    """
    ctx, engine, task_id = graph_ctx
    with Session(engine) as session:
        assert task_with(session, deadline_at=None).deadline_at is None

    before = utc_now()
    result = run_graph(StubModel([stub_response(text="done")]), ctx)

    assert result.deadline_at is not None
    expected = before + timedelta(seconds=ctx.settings.agent_max_wall_seconds)
    # Close to the derivation rather than equal to it: the run takes time, and
    # SQLite hands the column back naive -- the same `ensure_utc` the brake in
    # `observe` applies before comparing it.
    assert abs((ensure_utc(result.deadline_at) - expected).total_seconds()) < 60


def test_run_task_leaves_a_deadline_the_row_already_had(graph_ctx):
    """A submit-time snapshot is the limit the run started under.

    Re-deriving it on every start would give a task that crashed and was
    recovered a fresh half hour each time, so a stuck run could outlive its
    wall clock indefinitely.
    """
    ctx, engine, task_id = graph_ctx
    snapshot = utc_now() + timedelta(hours=9)
    with Session(engine) as session:
        task_with(session, deadline_at=snapshot)

    result = run_graph(StubModel([stub_response(text="done")]), ctx)

    assert abs((ensure_utc(result.deadline_at) - snapshot).total_seconds()) < 1


# ---------------------------------------------------------------------------
# Every path ends terminal.
# ---------------------------------------------------------------------------

class _ExplodingModel:
    """A client whose call raises, which is what a dropped connection is.

    The model and not a tool, because `act` already answers every failing tool
    call by design -- a raising tool cannot reach `run_task`'s catch-all, so
    using one would test nothing. See the test below for that half.
    """

    def __init__(self) -> None:
        self.beta = SimpleNamespace(messages=self)

    def create(self, **kwargs):
        raise RuntimeError("the model call blew up")


def test_an_unexpected_exception_still_leaves_a_terminal_task(graph_ctx):
    """A task left `running` holds the project's only active slot for ever.

    The partial unique index allows one active task per project, and nothing
    in Phase 3 sweeps a crashed row -- so an exception that escapes `run_task`
    does not just lose this run, it locks the project out of submitting
    another until a human edits the database.
    """
    ctx, _engine, task_id = graph_ctx

    result = run_task(task_id, _ExplodingModel(), ctx)

    assert result.status in TASK_TERMINAL_STATUSES
    assert result.status != TASK_RUNNING
    assert result.halt_reason.startswith(HALT_ERROR.split("{")[0])
    assert "RuntimeError" in result.halt_reason
    assert result.finished_at is not None


def test_a_tool_that_raises_does_not_leave_the_task_running(graph_ctx, monkeypatch):
    """The other half: a RuntimeError from inside a tool.

    It never reaches the catch-all, because `act` answers the `tool_use` id
    with the error rather than letting the result go missing -- a dropped
    result is the 400 that `act` exists to prevent. So the run carries on and
    ends normally, and what this asserts is that it ends at all.
    """
    from src.agent.graph.act import TOOL_REGISTRY

    def boom(ctx, **kwargs):
        raise RuntimeError("the tool blew up")

    monkeypatch.setitem(TOOL_REGISTRY, "read_file", boom)

    ctx, _engine, _task_id = graph_ctx
    result = run_graph(StubModel([
        stub_response(tool_calls=[("read_file", {"path": "main.tex"})]),
        stub_response(text="done"),
    ]), ctx)

    assert result.status in TASK_TERMINAL_STATUSES
    assert result.finished_at is not None


# ---------------------------------------------------------------------------
# What the loop hands the model.
# ---------------------------------------------------------------------------

def test_the_first_user_turn_is_the_tasks_prompt(graph_ctx):
    """Nothing but `run_task` seeds it, and a run with no prompt asks nothing.

    The system prompt is deliberately NOT a message: `plan` sends it as the
    `system` parameter, where it carries its own cache breakpoint ahead of
    every turn. Duplicating it into `messages[0]` would pay for it twice and
    push it behind the tool definitions, where it no longer caches.
    """
    ctx, engine, task_id = graph_ctx
    with Session(engine) as session:
        prompt = session.get(AgentTask, task_id).prompt

    stub = StubModel([stub_response(text="done")])
    run_graph(stub, ctx)

    first = stub.calls[0]["messages"][0]
    assert first["role"] == "user"
    assert prompt in str(first["content"])
    assert not any(m["role"] == "system" for m in stub.calls[0]["messages"])


def test_a_tool_result_reaches_the_model_inside_the_envelope(graph_ctx):
    """C17's integration half -- end to end, because both halves passed alone.

    `wrap_tool_result` and `act` were each tested and each green while
    disconnected: the envelope existed, nothing called it, and C17's claim was
    true of a function the graph never reached. Asserting on the request the
    stub received is the only place that proves the model saw the envelope
    rather than raw tool output.
    """
    ctx, _engine, _task_id = graph_ctx
    stub = StubModel([
        stub_response(tool_calls=[("read_file", {"path": "main.tex"})]),
        stub_response(text="done"),
    ])
    run_graph(stub, ctx)

    results = [b for m in stub.calls[-1]["messages"] if m["role"] == "user"
               for b in m["content"] if b.get("type") == "tool_result"]
    assert results
    assert all(UNTRUSTED_OPEN in str(r["content"]) for r in results)


def test_the_iteration_advances_with_the_loop(graph_ctx):
    """`ToolContext` is frozen, so a node that forgets to replace it stays at 0.

    Which is silent and expensive: `act`'s replay guard keys on
    `(iteration, tool_name, args_sha256)` and so does the no-progress
    deduplication, so a run stuck at iteration zero collapses four real
    repeats into one and the stall detector never fires.
    """
    ctx, engine, task_id = graph_ctx
    run_graph(StubModel([
        stub_response(tool_calls=[("read_file", {"path": "main.tex"})]),
        stub_response(tool_calls=[("outline", {})]),
        stub_response(text="done"),
    ]), ctx)

    with Session(engine) as session:
        assert [s.iteration for s in tool_steps_for(session, task_id)] == [0, 1]


def test_every_node_kind_appears_in_the_transcript(graph_ctx):
    """§10: every node execution produces a row, so a run is reconstructable.

    Which is also why every step-count assertion in this phase filters on
    `tool_name is not None`: a bare `len(steps)` counts the model turns too.
    """
    ctx, engine, task_id = graph_ctx
    run_graph(StubModel([
        stub_response(tool_calls=[("read_file", {"path": "main.tex"})]),
        stub_response(text="done"),
    ]), ctx)

    with Session(engine) as session:
        nodes = {step.node for step in steps_for(session, task_id)}
    assert nodes == {"plan", "tool", "observe", "finalise"}


# ---------------------------------------------------------------------------
# B2: a recovered run must not re-enter an iteration the transcript already
# holds. `record_step` upserts on (task_id, iteration, node, tool_name,
# tool_args_sha256) -- deliberately, so a replayed iteration is one row and not
# four (D14) -- so resuming at iteration 0 OVERWRITES the pre-crash turns and
# their prices. Observed live on task 18: 8 model calls, 5 priced rows,
# 31,984 of ~49,355 real microdollars on the row `budget.py` sums for the
# daily cap.
# ---------------------------------------------------------------------------

# The live figures from task 18, so the arithmetic below is the one that was
# actually wrong rather than a round number chosen to make it work.
_PRE_CRASH_COSTS = (10_000, 7_000, 371)


def _crashed_transcript(engine, task_id: int) -> int:
    """Seed the rows a process death mid-iteration-2 would leave behind.

    Priced `plan` rows at iterations 0, 1 and 2, a tool row beside each, and
    an `observe` row for the two iterations that CLOSED -- iteration 2 has
    none, because the worker was killed inside it. That asymmetry is the shape
    `run_task` has to resume from, and the whole reason a resume cannot assume
    the transcript ends on an iteration boundary.

    Returns the total already spent.
    """
    from src.agent.tools.base import record_step

    with Session(engine) as session:
        task = session.get(AgentTask, task_id)
        for iteration, cost in enumerate(_PRE_CRASH_COSTS):
            record_step(session, task, node="plan", iteration=iteration,
                        output_tokens=100, cost_microdollars=cost)
            record_step(session, task, node="tool", iteration=iteration,
                        tool_name="read_file", tool_args_sha256=f"sha-{iteration}",
                        tool_input={"path": "main.tex"})
            if iteration < len(_PRE_CRASH_COSTS) - 1:
                record_step(session, task, node="observe", iteration=iteration)
        task.status = TASK_RUNNING
        task.started_at = utc_now()
        task.iterations_used = len(_PRE_CRASH_COSTS)
        task.cost_microdollars = sum(_PRE_CRASH_COSTS)
        session.add(task)
        session.commit()
    return sum(_PRE_CRASH_COSTS)


def _priced_plan_rows(session, task_id: int) -> list[tuple[int, int]]:
    """(seq, cost) for every `plan` row, which is one per model call."""
    return [(step.seq, step.cost_microdollars or 0)
            for step in steps_for(session, task_id) if step.node == "plan"]


def test_a_recovered_run_does_not_overwrite_the_pre_crash_transcript(graph_ctx):
    ctx, engine, task_id = graph_ctx
    _crashed_transcript(engine, task_id)
    with Session(engine) as session:
        before = _priced_plan_rows(session, task_id)

    run_graph(StubModel([stub_response(text="done", output_tokens=1200)]), ctx)

    with Session(engine) as session:
        after = _priced_plan_rows(session, task_id)
    # §10: `agent_steps` is the system of record and nothing removes a row from
    # it. A resumed iteration 0 upserting over seq 1 removes one in all but
    # name -- the row survives carrying the WRONG turn's price.
    assert after[:len(before)] == before
    assert len(after) == len(before) + 1


def test_a_recovered_run_charges_every_turn_it_made(graph_ctx):
    ctx, engine, task_id = graph_ctx
    spent_before = _crashed_transcript(engine, task_id)

    task = run_graph(
        StubModel([stub_response(text="done", output_tokens=1200)]), ctx)

    with Session(engine) as session:
        rows = _priced_plan_rows(session, task_id)
    resumed = rows[-1][1]
    assert resumed > 0, "the stub turn has to cost something to be countable"
    # `budget.spent_microdollars` sums this column for §6.1's daily cap, so an
    # under-report here lets a user spend past the cap.
    assert task.cost_microdollars == spent_before + resumed


def test_a_recovered_run_resumes_after_the_last_iteration(graph_ctx):
    """The next iteration, not the one it died in.

    There is no checkpointer, so a recovered run does not REPLAY iteration 2 --
    it starts a fresh conversation from the first user turn. Its turns are new
    turns, and giving them the crashed iteration's number would upsert them
    straight over it. Continuing an incomplete iteration is the right move
    only when the work is being replayed, which is the in-process case D14
    already covers.
    """
    ctx, engine, task_id = graph_ctx
    _crashed_transcript(engine, task_id)

    run_graph(StubModel([stub_response(text="done", output_tokens=1200)]), ctx)

    with Session(engine) as session:
        plans = [s for s in steps_for(session, task_id) if s.node == "plan"]
    assert plans[-1].iteration == len(_PRE_CRASH_COSTS)


def test_a_fresh_run_still_starts_at_iteration_zero(graph_ctx):
    # No transcript, nothing to resume from.
    ctx, engine, task_id = graph_ctx

    run_graph(StubModel([stub_response(text="done")]), ctx)

    with Session(engine) as session:
        assert steps_for(session, task_id)[0].iteration == 0
