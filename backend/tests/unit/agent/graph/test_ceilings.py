"""C7 and C22: the four hard ceilings, and cancellation, read off the task row.

Every assertion here goes through `observe` directly rather than through
`run_graph`, because the counters and the brakes are `observe`'s alone: driving
them through a stub model would also exercise `plan`, `act` and the routing,
and a failure would then not say which node broke. The handoff to `finalise` is
asserted once, since `halt_reason` in state is the whole of the contract
between them.
"""
from __future__ import annotations

from datetime import timedelta

import pytest
from sqlmodel import Session

from src.agent.graph.finalise import finalise
from src.agent.graph.observe import observe
from src.agent.models import TASK_CANCELLED, TASK_TERMINAL_STATUSES, AgentTask
from src.agent.tools.base import record_step
from src.core.security import utc_now
from tests.unit.agent.graph.conftest import task_with

# Already gone by the time any test reads it, so the deadline case never
# depends on how long the suite takes to get here.
PAST = utc_now() - timedelta(minutes=1)


def _state(task_id: int, **overrides) -> dict:
    """A state as `plan`/`act` hand it to `observe`, nothing spent in memory."""
    state = {
        "task_id": task_id,
        "iteration": 0,
        "messages": [],
        "pending_tool_calls": [],
        "tool_results": [],
        "halt_reason": None,
        "summary": None,
        "stalls": 0,
        "remaining_steps": 8,
    }
    state.update(overrides)
    return state


def _reload(engine, task_id: int) -> AgentTask:
    with Session(engine) as session:
        return session.get(AgentTask, task_id)


class TestC7:
    @pytest.mark.parametrize("ceiling,tighten,expected", [
        ("iterations", {"max_iterations": 2}, "max_iterations"),
        # `compiles_used` is spent by `run_compile`, never by `observe`, so the
        # row is seeded rather than compiled for: the brake under test is the
        # comparison, not the tool that moved the counter.
        ("compiles", {"max_compiles": 1, "compiles_used": 1}, "max_compiles"),
        ("tokens", {"max_tokens": 10}, "max_tokens"),
        ("deadline", {"deadline_at": PAST}, "deadline"),
    ])
    def test_each_ceiling_halts_with_its_own_reason(
            self, ceiling, tighten, expected, graph_ctx) -> None:
        # Four separate reasons because "the agent stopped" is not something a
        # user can act on -- "it ran out of compiles" is, and so is "it ran out
        # of time".
        ctx, engine, task_id = graph_ctx
        with Session(engine) as session:
            task = task_with(session, **tighten)
            if ceiling == "tokens":
                # Tokens reach the row only as the sum of the transcript, so
                # this case needs a step to sum.
                record_step(session, task, node="plan", iteration=0,
                            input_tokens=100)
                session.commit()

        state = _state(task_id)
        # A stand-in for a model that never stops: `observe` is called once per
        # iteration until something brakes, and the ceiling is what ends it.
        for _ in range(tighten.get("max_iterations", 25)):
            state = {**state, **observe(state, ctx)}
            if state["halt_reason"] is not None:
                break

        assert state["halt_reason"].startswith(expected)

        finalise(state, ctx)
        task = _reload(engine, task_id)
        assert task.halt_reason.startswith(expected)
        assert task.status in TASK_TERMINAL_STATUSES

    def test_a_ceiling_fires_from_the_row_not_from_memory(self, graph_ctx) -> None:
        """A resumed run must not reset its own ceilings.

        The state dict is rebuilt on resume; the row is not. So the comparison
        reads `task.iterations_used`, and this test sets the row to one under
        the limit with a FRESH state dict whose in-memory counter is zero. An
        implementation counting in state passes every other ceiling test and
        gives a resumed run its whole budget again -- once per crash,
        unbounded.
        """
        ctx, engine, task_id = graph_ctx
        with Session(engine) as session:
            task = task_with(session)
            spent = task.max_iterations - 1
            task_with(session, iterations_used=spent)

        out = observe(_state(task_id, iteration=0), ctx)

        assert out["halt_reason"] is not None
        assert out["halt_reason"].startswith("max_iterations")
        # And the iteration it just closed was charged to the row, so the next
        # resume starts from a budget that is still spent.
        assert _reload(engine, task_id).iterations_used == spent + 1

    def test_counters_are_summed_onto_the_row(self, graph_ctx) -> None:
        # `observe` is the only writer of these, and the four token names
        # differ from the API's by `_input`: mapping the wrong pair reads as
        # zero cache activity for ever, with no error.
        ctx, engine, task_id = graph_ctx
        with Session(engine) as session:
            task = task_with(session)
            record_step(session, task, node="plan", iteration=0,
                        input_tokens=11, cache_creation_tokens=22,
                        cache_read_tokens=33, output_tokens=44,
                        cost_microdollars=55)
            record_step(session, task, node="tool", iteration=0,
                        tool_name="read_file", tool_input={"path": "main.tex"},
                        tool_output={"lines": 2, "result_bytes": 300})
            record_step(session, task, node="tool", iteration=0,
                        tool_name="search", tool_input={"pattern": "x"},
                        tool_output={"hits": 1, "result_bytes": 40})
            session.commit()

        observe(_state(task_id), ctx)

        task = _reload(engine, task_id)
        assert (task.input_tokens, task.cache_creation_tokens,
                task.cache_read_tokens, task.output_tokens,
                task.cost_microdollars) == (11, 22, 33, 44, 55)
        # Every retrieving tool's `result_bytes`, summed -- the instrument
        # behind the cost/benefit rule.
        assert task.retrieval_tokens == 340

    def test_summing_twice_does_not_double_the_row(self, graph_ctx) -> None:
        # Phase 4 replays an interrupted node from the top, so a second
        # `observe` over the same transcript has to leave the same totals.
        # `+=` per call would charge the same tokens once per crash.
        ctx, engine, task_id = graph_ctx
        with Session(engine) as session:
            task = task_with(session)
            record_step(session, task, node="plan", iteration=0,
                        input_tokens=7, output_tokens=9, cost_microdollars=3)
            session.commit()

        observe(_state(task_id), ctx)
        observe(_state(task_id, iteration=1), ctx)

        task = _reload(engine, task_id)
        assert (task.input_tokens, task.output_tokens,
                task.cost_microdollars) == (7, 9, 3)

    def test_a_run_inside_every_ceiling_does_not_halt(self, graph_ctx) -> None:
        # The brakes have to be silent in the ordinary case: a ceiling that
        # fires on iteration one makes every other test here pass for the
        # wrong reason.
        ctx, engine, task_id = graph_ctx
        out = observe(_state(task_id), ctx)

        assert out["halt_reason"] is None
        assert out["iteration"] == 1


class TestC22:
    def test_a_cancelled_task_halts_on_the_next_observe(self, graph_ctx) -> None:
        """§5 gives observe cancellation alongside the counters; §11 says it
        sees the status on its next pass.

        The route that SETS cancelled is Phase 5, but the graph side that
        notices is this phase -- without it the cancel button does nothing and
        the run continues to its ceiling, which is the whole cost the button
        exists to avoid.
        """
        ctx, engine, task_id = graph_ctx
        with Session(engine) as session:
            task_with(session, status=TASK_CANCELLED)

        # The state dict was built before the cancellation was written, which
        # is why the status is re-read from the row and not taken from here.
        out = observe(_state(task_id), ctx)

        assert out["halt_reason"] is not None
        assert "cancel" in out["halt_reason"].lower()

    def test_cancellation_wins_over_a_ceiling(self, graph_ctx) -> None:
        # Both fire on the same pass. The user asked for the stop, so the
        # reason they are shown has to be theirs, not a limit of ours.
        ctx, engine, task_id = graph_ctx
        with Session(engine) as session:
            task_with(session, status=TASK_CANCELLED, max_iterations=1)

        out = observe(_state(task_id), ctx)

        assert "cancel" in out["halt_reason"].lower()
