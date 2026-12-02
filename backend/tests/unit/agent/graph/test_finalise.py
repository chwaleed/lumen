"""C9: a brake is not a failure.

`finalise` is the single exit from the graph, and its one real decision is what
a run that stopped early is worth. Both branches are tested, because the
failure mode is asymmetric: calling a halt with staged edits `failed` throws
away work a human would have accepted, and calling a halt with nothing staged
`awaiting_review` parks an empty overlay in the project's one active slot until
the sweeper times it out.
"""
from __future__ import annotations

from datetime import timedelta

from sqlmodel import Session, select

from src.agent.apply import undo_available
from src.agent.graph.finalise import finalise
from src.agent.models import (
    EDIT_APPLIED,
    EDIT_PENDING,
    EDIT_REJECTED,
    MODE_AUTO,
    TASK_AWAITING_REVIEW,
    TASK_CANCELLED,
    TASK_COMPLETED,
    TASK_FAILED,
    AgentFileEdit,
    AgentTask,
)
from src.agent.tools import edit_file
from src.file_entries.models import FileEntry
from src.file_snapshots.models import FileSnapshot
from tests.unit.agent.graph.conftest import steps_for

CEILING = "Stopped after 25 iterations without finishing."


def _state(task_id: int, **overrides) -> dict:
    """A state as `observe` would hand it over after a brake fired."""
    state = {
        "task_id": task_id,
        "iteration": 25,
        "messages": [],
        "pending_tool_calls": [],
        "tool_results": [],
        "halt_reason": CEILING,
        "summary": None,
        "stalls": 0,
        "remaining_steps": 2,
    }
    state.update(overrides)
    return state


def _reload(engine, task_id: int) -> AgentTask:
    with Session(engine) as session:
        return session.get(AgentTask, task_id)


class TestC9:
    def test_a_ceiling_with_pending_edits_lands_in_review(self, graph_ctx) -> None:
        # C9. The overlay holds real work a human can still accept, so ending
        # the run `failed` would punish the user for our limit.
        ctx, engine, task_id = graph_ctx
        edit_file(ctx, "main.tex", "opening", "first")

        finalise(_state(task_id), ctx)

        task = _reload(engine, task_id)
        assert task.status == TASK_AWAITING_REVIEW
        assert task.halt_reason == CEILING
        # A task with no `finished_at` is what Phase 4's sweeper would have to
        # guess at, so every exit sets one.
        assert task.finished_at is not None

    def test_entering_review_stamps_the_ttl_the_sweeper_compares_against(
        self, graph_ctx
    ) -> None:
        """design.md:142 -- set when entering `awaiting_review`.

        This node is the only code that enters that state, so a NULL here is
        a run holding the project's one active slot for ever: Phase 4's
        sweeper has nothing to compare against and never expires it. The same
        shape as `deadline_at`, whose only writer was also still unbuilt.
        """
        ctx, engine, task_id = graph_ctx
        edit_file(ctx, "main.tex", "opening", "first")

        finalise(_state(task_id), ctx)

        task = _reload(engine, task_id)
        assert task.review_expires_at is not None
        # Derived from the configured TTL, not a hardcoded 72 -- a test that
        # passes against a literal cannot tell the setting is being read.
        expected = task.finished_at + timedelta(
            hours=ctx.settings.agent_review_ttl_hours)
        assert abs((task.review_expires_at - expected).total_seconds()) < 2

    def test_a_failed_run_gets_no_review_deadline(self, graph_ctx) -> None:
        # Only `awaiting_review` holds the slot, so only it needs expiring.
        # Stamping every exit would have the sweeper reasoning about runs it
        # has no business touching.
        ctx, engine, task_id = graph_ctx

        finalise(_state(task_id), ctx)

        task = _reload(engine, task_id)
        assert task.status == TASK_FAILED
        assert task.review_expires_at is None

    def test_the_closing_report_reaches_the_row(self, graph_ctx) -> None:
        # design.md:539 gives the summary to this node. `plan` carries the
        # model's last text in state; nobody was writing the column.
        ctx, engine, task_id = graph_ctx

        finalise(_state(task_id, summary="Fixed the undefined citation."), ctx)

        assert _reload(engine, task_id).summary == "Fixed the undefined citation."

    def test_a_ceiling_with_an_empty_overlay_fails(self, graph_ctx) -> None:
        # The other half: `failed` is for a run with nothing to show. Parking
        # an empty overlay in `awaiting_review` holds the project's one active
        # slot for the review TTL and gives the user nothing to review.
        ctx, engine, task_id = graph_ctx

        finalise(_state(task_id), ctx)

        task = _reload(engine, task_id)
        assert task.status == TASK_FAILED
        assert task.halt_reason == CEILING
        assert task.finished_at is not None

    def test_a_settled_overlay_row_is_not_work_to_review(self, graph_ctx) -> None:
        """Rejected and applied rows are residue, not pending work.

        Catches counting every overlay row instead of the pending ones, which
        would send a run whose only edit was already rejected back into review
        with nothing in it.
        """
        ctx, engine, task_id = graph_ctx
        edit_file(ctx, "main.tex", "opening", "first")
        with Session(engine) as session:
            row = session.exec(select(AgentFileEdit)).one()
            row.status = EDIT_REJECTED
            session.add(row)
            session.commit()

        finalise(_state(task_id), ctx)

        assert _reload(engine, task_id).status == TASK_FAILED


class TestAutoMode:
    """`mode=auto` applies its own overlay instead of asking.

    Every one of these failed before the fix for the same reason: `mode` was
    written at submit, returned by the route and read by nothing at all, so
    `finalise` chose the status purely on whether edits were staged and the
    panel's Auto button behaved exactly like Review.
    """

    def test_auto_applies_without_asking(self, graph_ctx) -> None:
        ctx, engine, task_id = graph_ctx
        with Session(engine) as session:
            task = session.get(AgentTask, task_id)
            task.mode = MODE_AUTO
            session.add(task)
            session.commit()
        edit_file(ctx, "main.tex", "opening", "first")

        finalise(_state(task_id, halt_reason=None), ctx)

        task = _reload(engine, task_id)
        assert task.status == TASK_COMPLETED
        assert task.review_expires_at is None

    def test_the_text_really_reaches_the_project(self, graph_ctx) -> None:
        """Asserted on the project's own content, not on a status.

        A status of `completed` is what the OLD code produced too for a run
        with nothing staged, so only the file proves the overlay was applied.
        """
        ctx, engine, task_id = graph_ctx
        with Session(engine) as session:
            task = session.get(AgentTask, task_id)
            task.mode = MODE_AUTO
            project_id = task.project_id
            session.add(task)
            session.commit()
        edit_file(ctx, "main.tex", "opening", "first")

        finalise(_state(task_id, halt_reason=None), ctx)

        with Session(engine) as session:
            entry = session.exec(
                select(FileEntry).where(
                    FileEntry.project_id == project_id,
                    FileEntry.name == "main.tex",
                )
            ).one()
            latest = session.exec(
                select(FileSnapshot)
                .where(FileSnapshot.file_id == entry.id)
                .order_by(FileSnapshot.version.desc())
            ).first()
        assert "first" in latest.content
        assert "opening" not in latest.content

    def test_auto_still_leaves_the_overlay_undoable(self, graph_ctx) -> None:
        # Auto removes the human gate, not the safety net. Applying through
        # `accept_task` rather than writing files directly is what keeps the
        # row, its snapshot id and therefore `undo`.
        ctx, engine, task_id = graph_ctx
        with Session(engine) as session:
            task = session.get(AgentTask, task_id)
            task.mode = MODE_AUTO
            session.add(task)
            session.commit()
        edit_file(ctx, "main.tex", "opening", "first")

        finalise(_state(task_id, halt_reason=None), ctx)

        with Session(engine) as session:
            task = session.get(AgentTask, task_id)
            row = session.exec(
                select(AgentFileEdit).where(AgentFileEdit.task_id == task_id)
            ).one()
            assert row.status == EDIT_APPLIED
            assert row.applied_snapshot_id is not None
            assert undo_available(session, task) is True

    def test_auto_applies_what_a_halted_run_staged(self, graph_ctx) -> None:
        # A mode whose promise is "no approval" cannot answer a ceiling by
        # asking for approval -- that would also hold the project's one
        # active slot on a run the user expected to be done.
        ctx, engine, task_id = graph_ctx
        with Session(engine) as session:
            task = session.get(AgentTask, task_id)
            task.mode = MODE_AUTO
            session.add(task)
            session.commit()
        edit_file(ctx, "main.tex", "opening", "first")

        finalise(_state(task_id), ctx)

        task = _reload(engine, task_id)
        assert task.status == TASK_COMPLETED
        # The brake still gets to say why it stopped.
        assert task.halt_reason == CEILING

    def test_review_mode_is_untouched(self, graph_ctx) -> None:
        # The guard is on `mode`, so the default must still wait. Without
        # this, "auto applies" and "everything applies" look identical.
        ctx, engine, task_id = graph_ctx
        edit_file(ctx, "main.tex", "opening", "first")

        finalise(_state(task_id), ctx)

        assert _reload(engine, task_id).status == TASK_AWAITING_REVIEW

    def test_auto_does_not_resurrect_a_cancelled_run(self, graph_ctx) -> None:
        # Cancelling is the user saying stop. Auto must not then apply the
        # edits they just cancelled -- the cancelled branch is checked first
        # and this is what pins that ordering.
        ctx, engine, task_id = graph_ctx
        with Session(engine) as session:
            task = session.get(AgentTask, task_id)
            task.mode = MODE_AUTO
            task.status = TASK_CANCELLED
            session.add(task)
            session.commit()
        edit_file(ctx, "main.tex", "opening", "first")

        finalise(_state(task_id), ctx)

        task = _reload(engine, task_id)
        assert task.status == TASK_CANCELLED
        with Session(engine) as session:
            row = session.exec(
                select(AgentFileEdit).where(AgentFileEdit.task_id == task_id)
            ).one()
        assert row.status == EDIT_PENDING


class TestTheOrdinaryExit:
    def test_a_run_that_finished_with_nothing_staged_completes(self, graph_ctx) -> None:
        # No brake fired and there is nothing to review: a question answered,
        # or a document that needed no change. Not `failed` -- the run did what
        # it was asked.
        ctx, engine, task_id = graph_ctx

        finalise(_state(task_id, halt_reason=None), ctx)

        task = _reload(engine, task_id)
        assert task.status == TASK_COMPLETED
        assert task.halt_reason is None
        assert task.finished_at is not None

    def test_a_finished_run_with_edits_waits_for_the_user(self, graph_ctx) -> None:
        # review mode, which is the default: the edits are staged and a human
        # decides. Same status as the halted-with-edits case, and deliberately
        # so -- what distinguishes them is `halt_reason`, not the state.
        ctx, engine, task_id = graph_ctx
        edit_file(ctx, "main.tex", "opening", "first")

        finalise(_state(task_id, halt_reason=None), ctx)

        assert _reload(engine, task_id).status == TASK_AWAITING_REVIEW


class TestItsTranscriptRow:
    def test_finalise_records_a_step(self, graph_ctx) -> None:
        # §10: every node execution produces a row, and a run must be
        # reconstructable from `agent_steps` alone -- including why it ended.
        ctx, engine, task_id = graph_ctx

        finalise(_state(task_id), ctx)

        with Session(engine) as session:
            steps = steps_for(session, task_id)
        assert [step.node for step in steps] == ["finalise"]
        assert steps[0].tool_name is None
        assert steps[0].message == CEILING
        assert steps[0].iteration == 25

    def test_the_state_comes_back_for_the_graph(self, graph_ctx) -> None:
        # A node returns state. Catches returning None, which LangGraph treats
        # as "no update" rather than as an error.
        ctx, _, task_id = graph_ctx
        state = _state(task_id)
        assert finalise(state, ctx)["task_id"] == task_id


class TestCancellation:
    """A cancelled run must not be reported as a failed one."""

    def test_a_cancelled_task_keeps_its_status(self, graph_ctx) -> None:
        # finalise decides status off the overlay, so without a guard it
        # overwrites `cancelled` -- and the user who pressed cancel is told
        # the run failed. `cancelled` is already terminal; nothing to decide.
        ctx, engine, task_id = graph_ctx
        with Session(engine) as session:
            task = session.get(AgentTask, task_id)
            task.status = TASK_CANCELLED
            session.add(task)
            session.commit()

        finalise(_state(task_id, halt_reason="Cancelled by the user."), ctx)

        task = _reload(engine, task_id)
        assert task.status == TASK_CANCELLED
        assert task.halt_reason == "Cancelled by the user."
        assert task.finished_at is not None

    def test_cancelling_does_not_claim_the_review_slot(self, graph_ctx) -> None:
        # Pending edits stay pending rather than being promoted to review:
        # `awaiting_review` holds the project's one active slot, and claiming
        # it for a run the user just stopped is the opposite of the request.
        ctx, engine, task_id = graph_ctx
        edit_file(ctx, "main.tex", "opening", "first")
        with Session(engine) as session:
            task = session.get(AgentTask, task_id)
            task.status = TASK_CANCELLED
            session.add(task)
            session.commit()

        finalise(_state(task_id, halt_reason="Cancelled by the user."), ctx)

        task = _reload(engine, task_id)
        assert task.status == TASK_CANCELLED
        assert task.review_expires_at is None
