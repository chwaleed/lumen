"""C7 and C22: the four hard ceilings, and cancellation, read off the task row.

Every assertion here goes through `observe` directly rather than through
`run_graph`, because the counters and the brakes are `observe`'s alone: driving
them through a stub model would also exercise `plan`, `act` and the routing,
and a failure would then not say which node broke. The handoff to `finalise` is
asserted once, since `halt_reason` in state is the whole of the contract
between them.
"""
from __future__ import annotations

import dataclasses
from datetime import timedelta

import pytest
from sqlmodel import Session

from src.agent.graph.act import act
from src.agent.graph.finalise import finalise
from src.agent.graph.observe import observe
from src.agent.models import TASK_CANCELLED, TASK_TERMINAL_STATUSES, AgentTask
from src.agent.tools.base import record_step
from src.core.security import utc_now
from tests.unit.agent.graph.conftest import (
    StubModel,
    run_graph,
    stub_response,
    task_with,
)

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


class TestC16TheSoftBrake:
    """The first stall nudges and the run continues; the second halts.

    `no_progress` was built, mutation-tested, and called by nothing -- the
    detectors were correct and unwired, so C16 was a property of a function
    the graph never reached. Same shape as the envelope's missing caller.
    """

    def _four_identical_failures(self, ctx, engine, task_id):
        """A real stall, through the real path: four failing calls now leave
        four rows with an error, which is what `repeated_errors` reads.

        One per ITERATION, which is what a real run does -- plan, act, observe
        is one round trip, so a repeated call is repeated across iterations.
        Four in a single iteration would be collapsed by `_without_replays`,
        and correctly: within one iteration an identical triple is a
        crash-resume duplicate, not the agent trying the same thing again.
        """
        call = {"id": "t", "name": "read_file", "input": {"path": "no/such.tex"}}
        for iteration in range(4):
            act({"pending_tool_calls": [call], "tool_results": []},
                dataclasses.replace(ctx, iteration=iteration))

    def test_the_first_stall_nudges_and_does_not_halt(self, graph_ctx) -> None:
        ctx, engine, task_id = graph_ctx
        self._four_identical_failures(ctx, engine, task_id)

        out = observe(_state(task_id, stalls=0), ctx)

        assert out["halt_reason"] is None     # the run continues
        assert out["stalls"] == 1
        # And the agent is told what it already tried, per C16. Handed over as
        # `nudge` for `plan` to send inside the flushed turn, not appended to
        # `messages` here -- see TestB4 below.
        assert "already tried" in out["nudge"]
        assert "read_file" in out["nudge"]

    def test_the_second_stall_halts(self, graph_ctx) -> None:
        ctx, engine, task_id = graph_ctx
        self._four_identical_failures(ctx, engine, task_id)

        out = observe(_state(task_id, stalls=1), ctx)

        assert out["halt_reason"] is not None
        assert out["halt_reason"].startswith("stall:")
        assert out["nudge"] is None           # nothing to nudge, it is over

    def test_progress_resets_the_counter(self, graph_ctx) -> None:
        # Reset and not decrement: one recovered stall must not leave a run
        # half a strike from being killed for an unrelated one later.
        ctx, _engine, task_id = graph_ctx

        out = observe(_state(task_id, stalls=1), ctx)

        assert out["stalls"] == 0
        assert out["halt_reason"] is None

    def test_a_hard_ceiling_reports_itself_not_the_stall(self, graph_ctx) -> None:
        # Both tripped. A ceiling is a fact about the budget; a stall is an
        # inference about behaviour. Blaming the last four calls for a run
        # that is simply out of iterations tells the user the wrong thing.
        ctx, engine, task_id = graph_ctx
        self._four_identical_failures(ctx, engine, task_id)
        with Session(engine) as session:
            task = session.get(AgentTask, task_id)
            task.iterations_used = task.max_iterations
            session.add(task)
            session.commit()

        out = observe(_state(task_id, stalls=1), ctx)

        assert out["halt_reason"].startswith("max_iterations:")


def _unanswered_tool_uses(stub) -> list[str]:
    """Every `tool_use` id in a BUILT request the next turn fails to answer.

    Read off `StubModel.calls` and not off state, because that is the only
    place the defect exists. The API rejects a conversation where a `tool_use`
    id has no `tool_result` in the message immediately after it; `messages`
    may hold any shape at all and the stub will take it. B4 slipped past 908
    tests because every one of them asserted on state.
    """
    def blocks(message) -> list[dict]:
        content = message.get("content")
        return [b for b in content if isinstance(b, dict)] if isinstance(
            content, list) else []

    unanswered = []
    for index, call in enumerate(stub.calls):
        messages = call["messages"]
        for position, message in enumerate(messages):
            if message.get("role") != "assistant":
                continue
            ids = [b["id"] for b in blocks(message) if b.get("type") == "tool_use"]
            if not ids:
                continue
            following = (messages[position + 1]
                         if position + 1 < len(messages) else None)
            answered = set()
            if following is not None and following.get("role") == "user":
                answered = {b.get("tool_use_id") for b in blocks(following)}
            unanswered += [
                f"call {index}, messages.{position}: {tool_id}"
                for tool_id in ids if tool_id not in answered
            ]
    return unanswered


class TestB4TheNudgeDoesNotBreakTheToolPairing:
    """The nudge cannot be its own user turn while results are still buffered.

    `act` buffers results and `plan` flushes them as ONE user turn precisely so
    every `tool_use` id is answered immediately (C1b). `observe` appending the
    nudge straight into `messages` put a text-only user turn BETWEEN the
    assistant turn and its results, which is a guaranteed 400 -- so the soft
    brake killed the run it exists to rescue, and the second strike became
    unreachable in production.
    """

    def _stalling_run(self, graph_ctx):
        """A real run that trips the stall with results still in the buffer.

        `agent_repeat_error_limit` is tightened to 2 so the trip costs two
        iterations rather than four: the request shape under test is the same
        either way, and the shorter script is the one a reader can follow.
        """
        ctx, _engine, _task_id = graph_ctx
        ctx = dataclasses.replace(ctx, settings=ctx.settings.model_copy(
            update={"agent_repeat_error_limit": 2}))
        failing = [("read_file", {"path": "no/such.tex"})]
        stub = StubModel([
            stub_response(tool_calls=failing),   # iteration 0
            stub_response(tool_calls=failing),   # iteration 1 -- stalls here
            stub_response(text="done"),          # iteration 2, with the nudge
        ])
        return stub, run_graph(stub, ctx)

    def test_every_tool_use_is_answered_in_the_next_turn(self, graph_ctx) -> None:
        stub, _task = self._stalling_run(graph_ctx)

        assert _unanswered_tool_uses(stub) == []

    def test_the_nudge_still_reaches_the_model(self, graph_ctx) -> None:
        # The pairing assertion above also passes if the nudge is simply
        # dropped, which would silently disable C16 instead of 400ing it.
        stub, _task = self._stalling_run(graph_ctx)

        assert any("already tried" in str(call["messages"]) for call in stub.calls)

    def test_the_nudged_run_reaches_a_clean_finish(self, graph_ctx) -> None:
        # Live, this run failed with `error: ... BadRequestError 400`.
        _stub, task = self._stalling_run(graph_ctx)

        assert task.halt_reason is None
        assert task.status in TASK_TERMINAL_STATUSES

    def test_the_nudge_is_said_once(self, graph_ctx) -> None:
        # `stalls` stays up until progress resets it, so a nudge emitted from
        # a non-zero counter would repeat on every later turn.
        stub, _task = self._stalling_run(graph_ctx)

        said = sum(str(call["messages"]).count("already tried")
                   for call in stub.calls[-1:])
        assert said == 1
