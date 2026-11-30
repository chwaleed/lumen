"""C1, C1b, C2, C3 -- `act` runs one tool call per execution, replay-safe.

Every step assertion here counts rows whose `tool_name` is set, via
`tool_steps_for`, and never `len(steps)`. All nine tools write their own
`node="tool"` row from inside their own transaction, and `plan`, `observe` and
`finalise` write rows of their own per §10, so a bare `len(steps) == 1` fails
against a correct implementation -- which is the worse direction for an
assertion to fail in.
"""
from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest
from sqlmodel import Session

from src.agent.graph import act as act_module
from src.agent.graph.act import TOOL_REGISTRY, act
from src.agent.models import AgentTask
from src.agent.tools.base import ToolContext
from src.compiles.models import STATUS_SUCCESS
from tests.unit.agent.graph.conftest import (
    StubModel,
    count_compile_jobs,
    settle_next_job,
    stub_response,
    tool_steps_for,
)

# The graph's entrypoint is a later task in this phase. C1b asserts over the
# request the wrapper builds, so it cannot be written against `act` alone --
# it is skipped until `run_task` exists and activates itself the moment it
# does, rather than being left out of the file and forgotten.
try:
    from src.agent.graph import run_task  # noqa: F401

    GRAPH_LANDED = True
except ImportError:  # pragma: no cover -- true until the graph task lands
    GRAPH_LANDED = False

requires_graph = pytest.mark.skipif(
    not GRAPH_LANDED,
    reason="`run_task` lands with the graph; this activates when it does.",
)


def _call(name: str, arguments: dict | None = None, *, id: str) -> dict:
    """One `tool_use` block as `plan` carries it into `pending_tool_calls`.

    The Anthropic block's own shape -- `id`, `name`, `input` -- because the
    `id` has to survive into the `tool_result` that answers it and renaming the
    field on the way through would be one more place for the two to disagree.
    """
    return {"id": id, "name": name, "input": arguments or {}}


def _impatient(ctx: ToolContext) -> ToolContext:
    """The same ctx with a 2s compile wait instead of 120s.

    Only so a BROKEN replay guard fails in seconds: the second `run_compile`
    would queue a job nobody settles and block for the full timeout, and a
    two-minute hang reads as a stuck suite rather than as a failing assertion.
    """
    return dataclasses.replace(
        ctx,
        settings=ctx.settings.model_copy(
            update={"compile_queue_timeout_seconds": 2}),
    )


def _state(calls: list[dict]) -> dict:
    return {"pending_tool_calls": calls, "tool_results": []}


THREE = [
    _call("read_file", {"path": "main.tex"}, id="toolu_a"),
    _call("outline", {}, id="toolu_b"),
    _call("list_files", {}, id="toolu_c"),
]


class TestC1:
    def test_act_executes_exactly_one_call_and_queues_the_rest(
        self, graph_ctx
    ) -> None:
        # Three calls in ONE model response. LangGraph re-executes an
        # incomplete node from the top, so a node that ran all three and
        # crashed on the third would re-run the first two on resume. One call
        # per execution is the only shape where "re-run the node" is safe.
        ctx, engine, task_id = graph_ctx

        out = act(_state(THREE), ctx)

        assert len(out["pending_tool_calls"]) == 2
        # One TOOL step, counted on tool_name -- not len(steps).
        with Session(engine) as session:
            assert len(tool_steps_for(session, task_id)) == 1
        # The result is buffered, not sent: see the C1b tests below.
        assert len(out["tool_results"]) == 1
        assert out["tool_results"][0]["tool_use_id"] == "toolu_a"
        assert not out["tool_results"][0].get("is_error")

    def test_three_calls_take_three_executions_in_order(self, graph_ctx) -> None:
        ctx, engine, task_id = graph_ctx

        state = _state(THREE)
        for _ in range(3):
            state = {**state, **act(state, ctx)}

        assert state["pending_tool_calls"] == []
        with Session(engine) as session:
            steps = tool_steps_for(session, task_id)
        assert len({step.seq for step in steps}) == 3
        assert [step.tool_name for step in steps] == [
            "read_file", "outline", "list_files"]

    def test_results_accumulate_rather_than_being_emitted(self, graph_ctx) -> None:
        """The half of C1b that needs no graph: nothing leaves `act`.

        Every pending id ends up answered exactly once in `tool_results`, in
        call order, and `act` produces no message of its own -- which is what
        lets `plan` flush them as ONE user turn.
        """
        ctx, _, _ = graph_ctx

        state = _state(THREE)
        for _ in range(3):
            state = {**state, **act(state, ctx)}

        assert [r["tool_use_id"] for r in state["tool_results"]] == [
            "toolu_a", "toolu_b", "toolu_c"]
        assert all(r["type"] == "tool_result" for r in state["tool_results"])
        assert "messages" not in act(_state(THREE), ctx)

    @requires_graph
    def test_every_tool_use_is_answered_in_one_user_turn(self, graph_ctx) -> None:
        """C1b. The 400 that no stub can catch.

        The API rejects a follow-up where any tool_use id lacks a matching
        tool_result, and parallel results must arrive in ONE user message. So
        the second request must answer all three ids together -- emitting one
        tool_result per act() is a runtime 400 that a kwargs-accepting stub
        reports as success.
        """
        from tests.unit.agent.graph.conftest import run_graph

        stub = StubModel([
            stub_response(tool_calls=[("read_file", {"path": "main.tex"}),
                                      ("outline", {}),
                                      ("list_files", {})]),
            stub_response(text="done"),
        ])
        ctx, _, _ = graph_ctx
        run_graph(stub, ctx)

        sent = stub.calls[-1]["messages"]
        used = {b["id"] for m in sent if m["role"] == "assistant"
                for b in m["content"] if b.get("type") == "tool_use"}
        answered = {b["tool_use_id"] for m in sent if m["role"] == "user"
                    for b in m["content"] if b.get("type") == "tool_result"}
        assert used == answered
        # And in ONE turn, not three.
        assert sum(1 for m in sent if m["role"] == "user"
                   and any(b.get("type") == "tool_result"
                           for b in m["content"])) == 1

    @requires_graph
    def test_three_calls_cost_one_model_call(self, graph_ctx) -> None:
        from tests.unit.agent.graph.conftest import run_graph

        stub = StubModel([
            stub_response(tool_calls=[("read_file", {"path": "main.tex"}),
                                      ("outline", {}),
                                      ("list_files", {})]),
            stub_response(text="done"),
        ])
        ctx, engine, task_id = graph_ctx
        run_graph(stub, ctx)

        with Session(engine) as session:
            assert len({s.seq for s in tool_steps_for(session, task_id)}) == 3
        # The two carried calls must not have been re-requested from the model.
        assert len(stub.calls) == 2


class TestToolFailures:
    """A dropped result is a missing `tool_use_id`, and therefore a 400.

    So every way a call can go wrong still has to answer its id. The stub
    accepts any kwargs, so nothing downstream would catch it.
    """

    def test_a_tool_error_still_answers_its_id(self, graph_ctx) -> None:
        ctx, _, _ = graph_ctx

        out = act(_state([_call("read_file", {"path": "nope.tex"},
                                id="toolu_e")]), ctx)

        result = out["tool_results"][0]
        assert result["tool_use_id"] == "toolu_e"
        assert result["is_error"] is True
        assert "nope.tex" in result["content"]

    def test_an_unknown_tool_name_still_answers_its_id(self, graph_ctx) -> None:
        ctx, _, _ = graph_ctx

        out = act(_state([_call("rm_rf", {}, id="toolu_u")]), ctx)

        assert out["tool_results"][0]["tool_use_id"] == "toolu_u"
        assert out["tool_results"][0]["is_error"] is True
        assert out["pending_tool_calls"] == []

    def test_a_bad_argument_name_still_answers_its_id(self, graph_ctx) -> None:
        # The likeliest shape in practice: the model invents an argument name.
        # It raises TypeError rather than ToolError, so a handler catching only
        # ToolError loses the result and the next request is a 400.
        ctx, _, _ = graph_ctx

        out = act(_state([_call("read_file", {"pathh": "main.tex"},
                                id="toolu_t")]), ctx)

        assert out["tool_results"][0]["tool_use_id"] == "toolu_t"
        assert out["tool_results"][0]["is_error"] is True


class TestReplay:
    def test_a_replayed_compile_returns_the_recorded_result(
        self, graph_ctx
    ) -> None:
        # edit_file and write_file are idempotent because they upsert on
        # (task_id, path). compile is not: a replay enqueues a second job,
        # waits on it, and burns a compile against the ceiling for an answer we
        # already have.
        ctx, engine, task_id = graph_ctx
        ctx = _impatient(ctx)
        call = _call("compile", {}, id="toolu_c1")

        thread = settle_next_job(engine, STATUS_SUCCESS)
        first = act(_state([call]), ctx)
        thread.join()
        with Session(engine) as session:
            jobs_before = count_compile_jobs(session, task_id)
        assert jobs_before == 1

        again = act(_state([call]), ctx)

        with Session(engine) as session:
            assert count_compile_jobs(session, task_id) == jobs_before
            # And the ceiling was not spent a second time either.
            assert session.get(AgentTask, task_id).compiles_used == 1
        assert again["tool_results"][-1] == first["tool_results"][-1]

    def test_a_replayed_compile_answers_with_the_result_not_the_step_row(
        self, graph_ctx
    ) -> None:
        # `tool_output` is a transcript SUMMARY and a superset of the tool's
        # result: it also carries `diagnostic_sha256`, which exists for the
        # no-progress detector and which the model has never been shown.
        # Handing the row back whole would make a replay's answer differ from
        # the first answer, field for field, with nothing failing.
        ctx, engine, task_id = graph_ctx
        ctx = _impatient(ctx)
        call = _call("compile", {}, id="toolu_c2")

        thread = settle_next_job(engine, STATUS_SUCCESS)
        act(_state([call]), ctx)
        thread.join()
        with Session(engine) as session:
            recorded = tool_steps_for(session, task_id)[-1].tool_output
        assert "diagnostic_sha256" in recorded

        again = act(_state([call]), ctx)

        assert "diagnostic_sha256" not in again["tool_results"][-1]["content"]

    def test_a_resumed_node_does_not_re_run_the_call_it_finished(
        self, graph_ctx
    ) -> None:
        """C2. A node interrupted mid-tool re-runs at most one tool.

        LangGraph re-executes an incomplete node from the TOP, and the
        checkpoint it resumes from is the one `plan` wrote -- so `act` is handed
        the same three pending calls again, with no record in state that the
        first one ran. The replay guard is what stops the compile happening
        twice.

        Deliberately NOT asserted: that the transcript has no duplicate
        (iteration, tool_name, tool_args_sha256). It will -- `seq` is max+1, so
        a replayed step writes a second row, and the guard stops the side
        effect rather than the row.
        """
        ctx, engine, task_id = graph_ctx
        ctx = _impatient(ctx)
        state = _state([
            _call("compile", {}, id="toolu_a"),
            _call("read_file", {"path": "main.tex"}, id="toolu_b"),
            _call("list_files", {}, id="toolu_c"),
        ])

        thread = settle_next_job(engine, STATUS_SUCCESS)
        first = act(state, ctx)
        thread.join()

        resumed = act(state, ctx)

        with Session(engine) as session:
            assert count_compile_jobs(session, task_id) == 1
            assert session.get(AgentTask, task_id).compiles_used == 1
        assert len(resumed["pending_tool_calls"]) == 2
        assert resumed["tool_results"][-1] == first["tool_results"][-1]

    def test_a_replayed_read_file_is_simply_re_executed(self, graph_ctx) -> None:
        # The guard covers `compile` only, so a resumed read re-executes and
        # duplicates its row. That is a free identical triple for C10, and the
        # reason the no-progress detector has to dedupe on (iteration,
        # tool_name, tool_args_sha256) before counting consecutive repeats --
        # otherwise one crash-resume manufactures a stall out of ordinary work.
        ctx, engine, task_id = graph_ctx
        state = _state([_call("read_file", {"path": "main.tex"}, id="toolu_r")])

        act(state, ctx)
        act(state, ctx)

        with Session(engine) as session:
            steps = tool_steps_for(session, task_id)
        assert len(steps) == 2
        assert steps[0].tool_args_sha256 == steps[1].tool_args_sha256


class TestRegistry:
    def test_the_registry_maps_the_model_facing_names(self) -> None:
        # The model-facing name is `compile`; the Python name is `run_compile`,
        # because `compile` is a builtin.
        assert set(TOOL_REGISTRY) == {
            "list_files", "read_file", "outline", "locate", "search",
            "edit_file", "write_file", "read_log", "compile",
        }
        assert TOOL_REGISTRY["compile"].__name__ == "run_compile"


def test_act_never_runs_two_tools_concurrently() -> None:
    """read_log can answer from a stale log only if a compile runs beside it.

    `run_compile` blocks, so this was unreachable in Phase 2 -- and this node
    is where it would become reachable. The assertion is structural rather
    than behavioural because a race is not reliably observable in a test:
    `act` has one call site for the registry and it is not in a gather, a
    thread or a task group.
    """
    src = Path(act_module.__file__).read_text(encoding="utf-8")
    for concurrent in ("asyncio.gather", "ThreadPool", "TaskGroup",
                       "create_task"):
        assert concurrent not in src
