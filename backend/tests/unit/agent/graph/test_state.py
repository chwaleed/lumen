"""The graph's state, and the one decision in it: how messages accumulate.

`add_messages_whole` is the whole point of `state.py`, so it gets most of the
tests. The rest pin the field names, because nine later tasks are written
against them and a rename is a silent divergence rather than an error.
"""
from __future__ import annotations

from types import SimpleNamespace
from typing import get_type_hints

from langgraph.managed import RemainingSteps

from src.agent.graph.state import AgentState, add_messages_whole


class TestAddMessagesWhole:
    def test_a_block_it_does_not_recognise_survives_verbatim(self) -> None:
        """C5. The reducer must not rebuild a message from its parts.

        Compaction state rides in content blocks that are neither text nor
        tool_use, so a reducer that reconstructs a message from the kinds it
        knows drops them -- silently, with no error, and the symptom appears
        many turns later as a conversation that will not compact. The block
        here is deliberately of an unknown type: anything that round-trips it
        by field would lose it.
        """
        compaction = SimpleNamespace(type="compaction_boundary", payload=object())
        turn = {"role": "assistant", "content": [compaction]}

        merged = add_messages_whole([], [turn])

        assert merged[0] is turn
        # Identity, not equality: a copy would pass an `==` written over
        # SimpleNamespace and still be a rebuilt message.
        assert merged[0]["content"][0] is compaction

    def test_turns_append_in_order(self) -> None:
        # Catches a reducer that merges by id or replaces the list, either of
        # which reorders a transcript the API requires in order.
        assert add_messages_whole(["a", "b"], ["c"]) == ["a", "b", "c"]

    def test_neither_input_is_mutated(self) -> None:
        # LangGraph may hand the same `left` to a reducer more than once when a
        # super-step retries, so an in-place extend duplicates the appended
        # turn instead of being a no-op.
        left, right = ["a"], ["b"]
        add_messages_whole(left, right)
        assert (left, right) == (["a"], ["b"])

    def test_two_turns_carrying_the_same_content_both_survive(self) -> None:
        """A repeated turn is a transcript, not a duplicate to collapse.

        LangGraph's own `add_messages` dedupes on message id. The model
        legitimately repeats itself -- the same tool call twice is what §8's
        repeat detector exists to notice -- and a reducer that swallowed the
        second would hide the loop from the brake meant to catch it.
        """
        turn = {"role": "assistant", "content": "again"}
        assert add_messages_whole([turn], [turn]) == [turn, turn]


class TestAgentState:
    def test_messages_carry_the_whole_append_reducer(self) -> None:
        # The field is `Annotated[list, add_messages_whole]`, and this is what
        # catches someone reaching for langgraph's `add_messages` instead --
        # which type-checks, runs, and loses compaction blocks.
        hints = get_type_hints(AgentState, include_extras=True)
        assert add_messages_whole in hints["messages"].__metadata__

    def test_it_carries_the_names_the_spec_uses(self) -> None:
        # design.md:552 says `pending_tool_calls`, and nine later tasks are
        # written against these names. Not `pending_calls`: an inherited name
        # is not redefined.
        assert set(AgentState.__annotations__) == {
            "task_id", "iteration", "messages", "pending_tool_calls",
            "tool_results", "halt_reason", "summary", "stalls",
            "remaining_steps",
            # Not in the spec's list: `observe` hands the stall nudge to
            # `plan` through state so it rides inside the flushed user turn
            # instead of splitting a tool_use/tool_result pair. B4.
            "nudge",
        }

    def test_remaining_steps_is_langgraphs_managed_value(self) -> None:
        # Not a plain int the graph decrements: the managed value is what lets
        # the graph route to `finalise` with steps left rather than letting a
        # GraphRecursionError escape.
        assert get_type_hints(AgentState, include_extras=True)[
            "remaining_steps"] == RemainingSteps
