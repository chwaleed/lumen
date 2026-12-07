"""`output_config.task_budget`: the countdown the model paces itself against.

Advisory, and that is the whole point of it -- `max_tokens` stays the hard cap
and the model cannot see it, so a run that hits it is cut off mid-sentence.
A task budget is a number the model is told about, so it finishes gracefully
instead.

Every assertion here is on the BUILT REQUEST. The stub accepts any shape, so a
budget that is computed correctly and then never sent passes any state-level
check -- which is exactly the miss this phase has already had four times.
"""
from __future__ import annotations

import dataclasses

from sqlmodel import Session

from src.agent.graph import run_task
from src.agent.graph.model import TASK_BUDGET_BETA, call_model
from src.agent.graph.plan import plan
from src.agent.models import AgentTask
from tests.unit.agent.graph.conftest import (
    StubModel,
    keyless_settings,
    stub_response,
    task_with,
)


def _state(task_id: int) -> dict:
    return {
        "task_id": task_id,
        "iteration": 0,
        "messages": [{"role": "user", "content": "Fix the error."}],
        "pending_tool_calls": [],
        "tool_results": [],
        "halt_reason": None,
        "summary": None,
        "stalls": 0,
        "nudge": None,
    }


class TestRequestShape:
    def test_the_budget_travels_with_its_beta(self) -> None:
        """The edit and the flag have to go together or the server ignores it.

        Both betas, not one: dropping `compact-2026-01-12` to add this one
        would silently turn compaction off, which is the feature the rest of
        this work exists to preserve.
        """
        stub = StubModel([stub_response(text="ok")])

        call_model(stub, [], [], keyless_settings(), task_budget=64_000)

        sent = stub.calls[-1]
        assert set(sent["betas"]) == {"compact-2026-01-12", TASK_BUDGET_BETA}
        assert sent["output_config"]["task_budget"] == {
            "type": "tokens", "total": 64_000}

    def test_remaining_is_never_sent(self) -> None:
        """`remaining` is for callers who rewrite history themselves.

        We use server-side compaction and resend the full conversation, so the
        server tracks the countdown. Passing a client-computed `remaining`
        alongside full history under-reports the budget -- the model is told it
        has less left than it does and wraps up early, with nothing in the
        response to say why.
        """
        stub = StubModel([stub_response(text="ok")])

        call_model(stub, [], [], keyless_settings(), task_budget=20_000)

        assert "remaining" not in stub.calls[-1]["output_config"]["task_budget"]

    def test_effort_still_rides_in_the_same_output_config(self) -> None:
        """Added BESIDE `effort`, not instead of it.

        `output_config` carries both; replacing the dict would drop the depth
        setting and leave the run at the API default with no error.
        """
        settings = keyless_settings(agent_effort="medium")
        stub = StubModel([stub_response(text="ok")])

        call_model(stub, [], [], settings, task_budget=20_000)

        assert stub.calls[-1]["output_config"]["effort"] == "medium"


class TestDerivedTotal:
    def test_the_total_is_the_run_s_own_affordable_ceiling(self, graph_ctx) -> None:
        """Derived from the clamped snapshot, not configured.

        `agent_tasks.max_tokens` is already what §6.1's clamp decided this user
        could afford at submit, so the budget the model paces against is the
        budget the user actually has. A separate setting would be a second
        number to keep in step with the cap.
        """
        ctx, engine, task_id = graph_ctx
        with Session(engine) as session:
            task_with(session, max_tokens=750_000)
        stub = StubModel([stub_response(text="ok")])

        plan(_state(task_id), ctx, stub, tools=[])

        assert stub.calls[-1]["output_config"]["task_budget"]["total"] == 750_000

    def test_a_clamped_run_still_gets_the_api_minimum(self, graph_ctx) -> None:
        """20,000 is the API's floor; below it the request is a 400.

        A user near their daily cap is admitted with a `max_tokens` under the
        floor -- submit refuses only below `agent_min_tokens`, which IS 20,000,
        so a run clamped to exactly that is legal and anything the clamp
        rounded below it must still be sent as the floor rather than as a
        number the API rejects.
        """
        ctx, engine, task_id = graph_ctx
        with Session(engine) as session:
            task_with(session, max_tokens=5_000)
        stub = StubModel([stub_response(text="ok")])

        plan(_state(task_id), ctx, stub, tools=[])

        assert stub.calls[-1]["output_config"]["task_budget"]["total"] == 20_000

    def test_the_floor_follows_the_configured_minimum(self, graph_ctx) -> None:
        """Read from `Settings`, so an ignored argument cannot pass.

        With the default 20,000 on both sides, a hard-coded constant and a
        settings read are indistinguishable.
        """
        ctx, engine, task_id = graph_ctx
        # `model_copy`, because Settings is a pydantic model and not a
        # dataclass; `dataclasses.replace` is right for the frozen ToolContext
        # around it and wrong for the Settings inside.
        ctx = dataclasses.replace(ctx, settings=ctx.settings.model_copy(
            update={"agent_min_tokens": 33_000}))
        with Session(engine) as session:
            task_with(session, max_tokens=5_000)
        stub = StubModel([stub_response(text="ok")])

        plan(_state(task_id), ctx, stub, tools=[])

        assert stub.calls[-1]["output_config"]["task_budget"]["total"] == 33_000


class TestSetOncePerTurn:
    def test_the_total_never_moves_between_requests_in_a_run(
            self, graph_ctx) -> None:
        """Load-bearing: the value is part of the rendered prompt.

        A budget decremented per request changes bytes the cached prefix sits
        behind, so every turn after the first would miss the cache -- silently,
        with `cache_read_input_tokens` at 0 and no error. Same hazard as a
        system prompt that interpolates the clock. The server tracks the
        countdown; we state the total once and leave it alone.
        """
        ctx, engine, task_id = graph_ctx
        with Session(engine) as session:
            task_with(session, max_tokens=500_000, max_iterations=4)
        # Every turn SPENDS, so the run's counters actually move between
        # requests. With a script that bills zero this test cannot tell a
        # constant total from one derived as `max_tokens - spent`: the
        # subtrahend stays zero and every call looks identical. Cycling three
        # tools so the no-progress detector does not stop the run before the
        # ceiling does.
        cycle = [("read_file", {"path": "main.tex"}), ("outline", {}),
                 ("list_files", {})]
        stub = StubModel([
            stub_response(tool_calls=[cycle[index % len(cycle)]],
                          input_tokens=2_000, output_tokens=1_500)
            for index in range(12)
        ])

        run_task(task_id, stub, ctx)

        with Session(engine) as session:
            spent = session.get(AgentTask, task_id).output_tokens
        totals = {call["output_config"]["task_budget"]["total"]
                  for call in stub.calls}
        assert len(stub.calls) > 1
        assert spent > 0, "the script has to bill, or this test proves nothing"
        assert totals == {500_000}
