"""What flows between the four nodes, and how the transcript accumulates."""
from __future__ import annotations

from typing import Annotated, TypedDict

from langgraph.managed import RemainingSteps


def add_messages_whole(left: list, right: list) -> list:
    """Append turns verbatim. Never rebuild a message from its parts.

    LangGraph's own `add_messages` is not used here: this transcript is
    Anthropic content blocks, and compaction state rides in blocks that are
    neither text nor tool_use. Reconstructing a message from the blocks we
    recognise drops the ones we do not -- silently, with no error, and the
    symptom appears many turns later as a conversation that will not compact.
    C5 is this function's test.
    """
    return [*left, *right]


class AgentState(TypedDict):
    """One run's working state. The task row, not this, is the system of record.

    Counters live on `agent_tasks` and the transcript on `agent_steps`, so a
    resumed run cannot reset a ceiling by starting with a fresh state dict.
    What is here is only what a node needs in order to decide the next step.
    """

    task_id: int
    iteration: int
    messages: Annotated[list, add_messages_whole]

    # The spec's name (design.md:552). Not `pending_calls` -- an inherited name
    # is not redefined.
    #
    # It exists so `act` can execute ONE call and leave the rest here, which is
    # what makes the replay argument hold: LangGraph re-executes an incomplete
    # node from the top, so a node that ran three tools and died on the fourth
    # re-runs all four on resume.
    pending_tool_calls: list[dict]

    # Results accumulate here and are flushed by `plan` as ONE user turn once
    # `pending_tool_calls` is empty. Emitting one per execution sends an
    # assistant turn with N tool_use blocks answered by a single tool_result,
    # which the API rejects -- and no stub can see it, because a stub accepts
    # any shape. C1b.
    tool_results: list[dict]

    # Set by whichever brake fired. `finalise` reads it to decide the terminal
    # status, and it is the one sentence the user gets about why a run stopped.
    halt_reason: str | None

    # The model's closing text, carried so `finalise` can write
    # `AgentTask.summary` (design.md:539). Distinct from `halt_reason`: the
    # summary is what the agent says it did, the halt reason is why we stopped
    # it, and a run can have either without the other.
    summary: str | None

    # No-progress trips so far. The first one re-plans; the second halts, so
    # this cannot collapse into a bool.
    stalls: int

    # The stall nudge `observe` wrote, waiting for `plan` to say it. Carried
    # here rather than appended to `messages` by `observe`, because at that
    # moment `tool_results` is still buffered: a nudge of its own lands between
    # the assistant turn's `tool_use` blocks and the `tool_result` that answers
    # them, which is a 400 no stub can see. `plan` owns the flush, so `plan` is
    # the only place that knows when the user turn is complete. B4.
    nudge: str | None

    # LangGraph's managed value, not a counter this graph keeps: it is what
    # lets the graph route to `finalise` while steps remain instead of letting
    # a GraphRecursionError escape.
    remaining_steps: RemainingSteps
