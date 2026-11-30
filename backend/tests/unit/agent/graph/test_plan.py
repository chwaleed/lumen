"""The `plan` node: the model call, the flush, and what lands on the row.

Nothing here constructs a real client -- `plan` is handed `StubModel` from the
harness, and the Settings it is priced with carry no key.

Four of these cover a failure that is SILENT in production: a dropped
thinking block (compaction state lost, noticed many turns later as a
conversation that will not compact), a counter mapped onto the wrong column
(zero cache activity for ever), a refusal read as an answer, and a buffered
tool result that never reaches the model (a 400 no stub can see).
"""
from __future__ import annotations

import dataclasses

from sqlmodel import Session

from src.agent.graph.observe import observe
from src.agent.graph.plan import HALT_REFUSAL, plan
from src.agent.models import AgentTask
from tests.unit.agent.graph.conftest import (
    StubModel,
    keyless_settings,
    steps_for,
    stub_response,
)


def _state(**overrides) -> dict:
    """The state a run starts from, with `overrides` applied."""
    return {
        "task_id": overrides.pop("task_id", None),
        "iteration": 0,
        "messages": [{"role": "user", "content": "Fix the error."}],
        "pending_tool_calls": [],
        "tool_results": [],
        "halt_reason": None,
        "summary": None,
        "stalls": 0,
        **overrides,
    }


def _priced_ctx(ctx):
    """`ctx` with NON-DEFAULT prices, so an ignored settings argument fails.

    `dataclasses.replace` and not a fresh ToolContext: the session factory is
    bound to this test's engine, and only the priced fields change. The row
    work still goes through `ctx.session()`, which `keyless_settings` never
    touches -- its database_url is irrelevant here.
    """
    return dataclasses.replace(ctx, settings=keyless_settings(
        agent_input_cost_per_mtok=7.0, agent_output_cost_per_mtok=31.0,
        agent_cache_write_multiplier=2.0, agent_cache_read_multiplier=0.5))


class TestTranscript:
    def test_plan_appends_the_response_whole_including_empty_thinking(
            self, graph_ctx) -> None:
        """C5, on the transcript rather than on the dataclass.

        Task 3 asserts this on ModelResult; this asserts it on the messages
        the NEXT request is built from. A filter that drops the empty-text
        thinking block loses compaction state silently -- no error, and the
        symptom is a conversation that will not compact many turns later.
        """
        ctx, _engine, task_id = graph_ctx
        stub = StubModel([stub_response(text="hi", thinking=True)])

        out = plan(_state(task_id=task_id), ctx, stub)

        appended = out["messages"][-1]
        assert appended["role"] == "assistant"
        assert [block.type for block in appended["content"]] == ["thinking", "text"]

    def test_the_closing_text_becomes_the_summary(self, graph_ctx) -> None:
        """`finalise` writes `AgentTask.summary` from state (design.md:539).

        Nobody else sets it, so without this the column is NULL on every run
        and the user is told nothing about what the agent did.
        """
        ctx, _engine, task_id = graph_ctx
        stub = StubModel([stub_response(text="Fixed the brace in intro.tex.")])

        out = plan(_state(task_id=task_id), ctx, stub)

        assert out["summary"] == "Fixed the brace in intro.tex."

    def test_a_tool_use_turn_does_not_erase_an_earlier_summary(
            self, graph_ctx) -> None:
        """A turn that carried no text must not overwrite the last one that did.

        `summary` has no appending reducer, so returning None would blank a
        report the model already wrote.
        """
        ctx, _engine, task_id = graph_ctx
        stub = StubModel([stub_response(tool_calls=[("outline", {})])])

        out = plan(_state(task_id=task_id, summary="said earlier"), ctx, stub)

        assert out.get("summary", "said earlier") == "said earlier"


class TestRequest:
    def test_the_request_we_build_is_the_request_we_meant(self, graph_ctx) -> None:
        """C21. Four shapes an implementer reproduces from memory, each a 400.

        The cheapest test in the phase: the stub accepts any kwargs, so none
        of these would surface anywhere else in the suite.
        """
        ctx, _engine, task_id = graph_ctx
        stub = StubModel([stub_response(text="ok")])

        plan(_state(task_id=task_id), ctx, stub)

        sent = stub.calls[-1]
        assert sent["model"] == "claude-opus-5"
        assert sent["thinking"]["type"] == "adaptive"
        assert sent["output_config"]["effort"]
        for absent in ("budget_tokens", "temperature", "top_p", "top_k"):
            assert absent not in sent

    def test_buffered_results_flush_as_one_user_turn_and_are_cleared(
            self, graph_ctx) -> None:
        """C1b's other half, without the graph.

        `act` buffers one result per execution. The API rejects a follow-up
        where any `tool_use` id lacks a matching `tool_result`, and parallel
        results must arrive in ONE user message -- so the flush is a single
        turn, and it has to be cleared or the next request sends it twice.
        """
        ctx, _engine, task_id = graph_ctx
        stub = StubModel([stub_response(text="done")])
        buffered = [
            {"type": "tool_result", "tool_use_id": "toolu_a", "content": "a"},
            {"type": "tool_result", "tool_use_id": "toolu_b", "content": "b"},
        ]

        out = plan(_state(task_id=task_id, tool_results=buffered), ctx, stub)

        sent = stub.calls[-1]["messages"]
        results = [turn for turn in sent if turn["role"] == "user" and any(
            block.get("type") == "tool_result" for block in turn["content"])]
        assert len(results) == 1
        assert [block["tool_use_id"] for block in results[0]["content"]] == [
            "toolu_a", "toolu_b"]
        assert out["tool_results"] == []
        # And the flushed turn is in the transcript, not only in the request:
        # the next request is rebuilt from `messages`.
        assert out["messages"][0]["role"] == "user"

    def test_a_stall_injects_the_shared_nudge(self, graph_ctx) -> None:
        """C16's half: the nudge text comes from `prompts.stall_nudge`.

        Asserted on the literal "already tried" rather than on the whole
        sentence, so rewording the prompt does not fail this -- but writing a
        second nudge in the node does.
        """
        ctx, _engine, task_id = graph_ctx
        stub = StubModel([stub_response(text="ok")])

        plan(_state(task_id=task_id, stalls=1), ctx, stub)

        sent = "".join(
            block.get("text", "")
            for turn in stub.calls[-1]["messages"] if turn["role"] == "user"
            for block in turn["content"] if isinstance(block, dict)
        )
        assert "already tried" in sent


class TestCounters:
    def test_plan_records_four_counters_and_a_cost_from_settings(
            self, graph_ctx) -> None:
        """C18, priced with NON-DEFAULT settings.

        The defaults would pass against an implementation that ignores its
        settings argument and reads module constants, which is the one mistake
        Task 3 forbids. The row's names differ from the API's by `_input`, and
        the wrong mapping reads as zero cache activity for ever with no error.
        """
        ctx, engine, task_id = graph_ctx
        stub = StubModel([stub_response(
            text="ok", input_tokens=1000, cache_creation_input_tokens=2000,
            cache_read_input_tokens=3000, output_tokens=400)])

        state = _state(task_id=task_id)
        plan(state, _priced_ctx(ctx), stub)

        with Session(engine) as session:
            step = steps_for(session, task_id)[-1]
        assert step.node == "plan"
        assert (step.input_tokens, step.cache_creation_tokens,
                step.cache_read_tokens, step.output_tokens) == (1000, 2000, 3000, 400)
        assert step.cost_microdollars == round(
            1000 * 7.0 + 2000 * 7.0 * 2.0 + 3000 * 7.0 * 0.5 + 400 * 31.0)

        # The task row's totals are the sum, which no earlier test covered.
        # `observe` owns the accumulation, so this asserts the two halves
        # agree rather than duplicating the sum in `plan`.
        observe(state, ctx)
        with Session(engine) as session:
            task = session.get(AgentTask, task_id)
            assert (task.input_tokens, task.cache_creation_tokens,
                    task.cache_read_tokens, task.output_tokens) == (
                        1000, 2000, 3000, 400)


class TestRouting:
    def test_a_refusal_halts_without_reading_content(self, graph_ctx) -> None:
        """C4. Opus 5 refuses with HTTP 200 and empty or partial content.

        `stop_details` is None in this fixture on purpose: it is populated
        only on a refusal and may be null even then, so code that detects a
        refusal by testing `stop_details` truthiness passes a happier fixture
        and fails this one. Nothing may read `content[0]` unconditionally.
        """
        ctx, engine, task_id = graph_ctx
        stub = StubModel([stub_response(stop_reason="refusal", stop_details=None)])

        out = plan(_state(task_id=task_id), ctx, stub)

        assert out["halt_reason"] == HALT_REFUSAL
        assert out["pending_tool_calls"] == []
        with Session(engine) as session:
            assert steps_for(session, task_id)[-1].message == HALT_REFUSAL

    def test_tool_calls_become_pending_tool_calls(self, graph_ctx) -> None:
        """`act` executes the first and leaves the rest, so order matters."""
        ctx, _engine, task_id = graph_ctx
        stub = StubModel([stub_response(tool_calls=[
            ("read_file", {"path": "main.tex"}), ("outline", {})])])

        out = plan(_state(task_id=task_id), ctx, stub)

        assert [call["name"] for call in out["pending_tool_calls"]] == [
            "read_file", "outline"]
        assert out["pending_tool_calls"][0]["input"] == {"path": "main.tex"}
        assert out["halt_reason"] is None
