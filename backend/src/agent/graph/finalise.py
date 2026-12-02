"""The `finalise` node: the graph's single exit."""
from __future__ import annotations

from datetime import timedelta

from sqlmodel import Session, select

from src.agent.apply import accept_task
from src.agent.graph.observe import accumulate
from src.agent.graph.state import AgentState
from src.agent.models import (
    EDIT_PENDING,
    MODE_AUTO,
    TASK_AWAITING_REVIEW,
    TASK_CANCELLED,
    TASK_COMPLETED,
    TASK_FAILED,
    AgentFileEdit,
    AgentTask,
)
from src.agent.tools.base import ToolContext, ToolError, record_step
from src.core.security import utc_now


def _has_pending_edits(session: Session, task_id: int) -> bool:
    """Whether this run staged anything a human could still accept.

    Pending only. An applied row is already in the project and a rejected one
    was discarded, so counting either would send a run whose overlay is entirely
    settled back into review with nothing in it.
    """
    return session.exec(
        select(AgentFileEdit.id).where(
            AgentFileEdit.task_id == task_id,
            AgentFileEdit.status == EDIT_PENDING,
        )
    ).first() is not None


def finalise(state: AgentState, ctx: ToolContext) -> AgentState:
    """The only way out of the graph. Sets status, halt_reason, finished_at.

    A brake is not a failure. A run that hit a ceiling with pending edits
    lands in `awaiting_review` with its `halt_reason` recorded, because the
    overlay holds real work a human can still accept -- throwing it away
    because the agent ran out of iterations punishes the user for our limit.
    `failed` is for a run with nothing to show.

    So the overlay decides the status and `halt_reason` only explains it. That
    is also why an empty overlay with a `halt_reason` is `failed` rather than
    review: `awaiting_review` holds the project's one active slot until the
    sweeper's TTL expires it, and holding it for nothing is the worse error.

    `mode` is the one thing that overrides the overlay: an `auto` run applies
    its own edits here and finishes `completed`, because the user said at
    submit that they did not want to be asked. It still goes through the
    overlay to get there, so `undo` and the diff are unaffected -- and it is
    still subject to every ceiling, since those are budget limits rather than
    review ones and no mode may bypass them.
    """
    with ctx.session() as session:
        task = session.get(AgentTask, state["task_id"])
        if task is None:
            raise ToolError("This agent task no longer exists.")

        # The LAST model turn never passed through `observe`: a plan that
        # returns no tool calls routes straight here, so its tokens, its cost
        # and the iteration it spent were never totalled onto the row. Every
        # run therefore under-reported by its final turn -- the turn that
        # writes the summary -- and `cost_microdollars` is the figure Phase 5's
        # spend cap reads. Re-totalling is idempotent (it sums `agent_steps`,
        # which is append-only), so doing it in both places is safe and is the
        # only way the last turn is ever counted.

        accumulate(session, task)

        halt_reason = state.get("halt_reason")
        if task.status == TASK_CANCELLED:
            # A cancelled run keeps its status. `observe` halts on seeing the
            # row cancelled, but the status was already written by whoever
            # cancelled it, and deciding status off the overlay from here
            # would overwrite it -- telling the user who pressed cancel that
            # their run failed. `cancelled` is already terminal, so there is
            # nothing to decide; only the closing columns are still ours.
            #
            # Pending edits are deliberately left pending rather than promoted
            # to `awaiting_review`: review holds the project's one active slot,
            # and claiming it for a run the user just stopped is the opposite
            # of what they asked for. The overlay rows stay for the sweeper.
            pass
        elif _has_pending_edits(session, task.id) and task.mode == MODE_AUTO:
            # Auto applies the overlay itself. `mode` had been written at
            # submit, returned by the route and read by NOBODY -- the status
            # below was chosen purely on whether edits were staged -- so the
            # panel's Auto button behaved exactly like Review.
            #
            # Through `accept_task`, not by writing files directly, and that is
            # the whole design: the overlay rows still exist and still move to
            # EDIT_APPLIED with their snapshot ids, so `undo` works on an auto
            # run exactly as on an accepted one and the diff is still there to
            # read afterwards. Auto removes the human gate, not the safety net.
            #
            # It applies even when a brake fired. A ceiling leaves real work in
            # the overlay, and a mode whose entire promise is "no approval"
            # cannot answer a stall by asking for approval -- that would also
            # leave the project's one active slot held by a run the user
            # expected to be finished. `undo` is the recourse.
            #
            # `accept_task` settles the status to `completed` and stamps
            # `finished_at` for us; the lines below overwrite `finished_at`
            # with the same clock and leave the status alone.
            accept_task(session, task, settings=ctx.settings)
        elif _has_pending_edits(session, task.id):
            task.status = TASK_AWAITING_REVIEW
            # Stamped here because this is the ONLY code that enters
            # `awaiting_review` (design.md:142, "set when entering
            # awaiting_review"). Left NULL, the Phase 4 sweeper has no expiry
            # to compare against, so the run holds the project's one active
            # slot for ever -- the same shape as `deadline_at`, whose only
            # writer was also still unbuilt.
            task.review_expires_at = utc_now() + timedelta(
                hours=ctx.settings.agent_review_ttl_hours)
        else:
            task.status = TASK_FAILED if halt_reason else TASK_COMPLETED
        task.halt_reason = halt_reason
        # design.md:539 gives the closing report to this node. `plan` carries
        # the model's last text into state; a run that never got one (an
        # immediate refusal, a ceiling on iteration zero) leaves it None
        # rather than inventing a summary.
        task.summary = state.get("summary")
        # Every exit sets one: a terminal task without `finished_at` is
        # indistinguishable from a crashed one, and the sweeper would have to
        # guess.
        task.finished_at = utc_now()
        session.add(task)

        # §10 -- every node execution produces a row, because a run has to be
        # reconstructable from `agent_steps` alone, and why it ended is the
        # part a user asks about.
        record_step(session, task, node="finalise", iteration=state["iteration"],
                    message=halt_reason)
        session.commit()

    return state
