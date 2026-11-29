"""Accept: re-apply the replacements to current content.

The design this replaces compared version numbers and aborted the whole accept
on any mismatch. That is the shape that kept a shipped editor's edit tool broken
for sixteen months, and its dominant trigger was not concurrent users but the
product's own saves. Re-applying makes a human edit elsewhere in the same file a
non-event, which is the behaviour these tests pin down.
"""
from pathlib import Path

import pytest
from sqlmodel import Session, select

from src.agent.apply import accept_task
from src.agent.models import (
    AgentFileEdit,
    AgentTask,
    EDIT_APPLIED,
    EDIT_CONFLICTED,
    EDIT_PENDING,
    TASK_AWAITING_REVIEW,
)
from src.agent.overlay import stage_create, stage_edit
from src.agent.replacements import Replacement
from src.core.config import Settings
from src.db.session import _engines, get_engine, init_db
from src.file_entries.models import FileEntry
from src.file_snapshots.models import FileSnapshot
from src.file_snapshots.service import create_file_snapshot, get_latest_file_snapshot
from src.projects.models import Project
from src.shared.project_files import project_source_paths


# Nine paragraphs, not ten: "paragraph 1" is a prefix of "paragraph 10", so a
# tenth makes the anchor these tests edit appear twice and every stage_edit
# refuses as ambiguous before accept is ever reached.
LONG = "\n".join(f"paragraph {n}" for n in range(1, 10))


@pytest.fixture()
def fx(tmp_path: Path):
    from src.auth.models import User
    from src.auth.utils import hash_password
    from src.projects.models import Project

    url = f"sqlite:///{(tmp_path / 'apply.db').as_posix()}"
    settings = Settings(database_url=url)
    init_db(settings)
    engine = get_engine(settings)
    with Session(engine) as s:
        user = User(name="O", email="ap@example.com",
                    password_hash=hash_password("password123"))
        s.add(user); s.commit(); s.refresh(user)
        project = Project(name="P", user_id=user.id)
        s.add(project); s.commit(); s.refresh(project)
        entry = FileEntry(project_id=project.id, name="main.tex", type="file")
        s.add(entry); s.commit(); s.refresh(entry)
        create_file_snapshot(s, entry.id, LONG)
        task = AgentTask(project_id=project.id, user_id=user.id, prompt="p",
                         mode="review", status=TASK_AWAITING_REVIEW,
                         max_iterations=25, max_compiles=20, max_tokens=2_000_000)
        s.add(task); s.commit(); s.refresh(task)
        yield settings, engine, project.id, entry.id, task.id
    _engines.pop(url, None)
    engine.dispose()


def _stage(session, task_id, entry_id, old, new):
    entry = session.get(FileEntry, entry_id)
    stage_edit(session, task_id, entry, Replacement(old, new))
    session.commit()


class TestCleanAccept:
    def test_writes_a_snapshot_matching_the_preview(self, fx) -> None:
        _, engine, _, entry_id, task_id = fx
        with Session(engine) as s:
            _stage(s, task_id, entry_id, "paragraph 1", "PARAGRAPH ONE")
            task = s.get(AgentTask, task_id)

            results = accept_task(s, task)

            assert [r.status for r in results] == [EDIT_APPLIED]
            assert results[0].differs_from_preview is False
            latest = get_latest_file_snapshot(s, entry_id)
            assert "PARAGRAPH ONE" in latest.content
            assert latest.version == 2
            row = s.exec(select(AgentFileEdit)).first()
            assert row.status == EDIT_APPLIED
            assert row.applied_snapshot_id == latest.id


class TestHumanEditElsewhere:
    def test_applies_and_flags_that_it_differs_from_the_preview(self, fx) -> None:
        # The behaviour that makes the whole design work: a human changing a
        # different part of the same file is not a conflict.
        _, engine, _, entry_id, task_id = fx
        with Session(engine) as s:
            _stage(s, task_id, entry_id, "paragraph 1", "PARAGRAPH ONE")
            create_file_snapshot(s, entry_id, LONG.replace("paragraph 9", "HUMAN EDIT"))
            s.commit()
            task = s.get(AgentTask, task_id)

            results = accept_task(s, task)

            assert results[0].status == EDIT_APPLIED
            assert results[0].differs_from_preview is True
            latest = get_latest_file_snapshot(s, entry_id)
            assert "PARAGRAPH ONE" in latest.content
            assert "HUMAN EDIT" in latest.content


class TestReplaceAll:
    def test_it_rewrites_occurrences_the_human_added_during_review(self, fx) -> None:
        """Deliberate, and recorded here because nothing else pins it.

        `replace_all` has no ambiguity check to bypass: the caller has asserted
        "every occurrence", so refusing a second match would contradict the
        request it just made. The consequence is that accept re-applies to
        current content and therefore also rewrites occurrences that appeared
        while the run waited for review -- which is the behaviour, not a gap.
        The narrow alternative, replacing only the count seen at stage time,
        would pick which occurrences by position and silently skip the rest.
        """
        _, engine, project_id, _, task_id = fx
        with Session(engine) as s:
            entry = FileEntry(project_id=project_id, name="tags.tex", type="file")
            s.add(entry); s.commit(); s.refresh(entry)
            create_file_snapshot(s, entry.id, "tag\nmiddle\ntag\n")
            s.commit()
            stage_edit(s, task_id, entry,
                       Replacement("tag", "TAG", replace_all=True))
            # A third occurrence, added by the human after the agent staged.
            create_file_snapshot(s, entry.id, "tag\nmiddle\ntag\nlate tag\n")
            s.commit()
            task = s.get(AgentTask, task_id)

            results = accept_task(s, task)

            assert [r.status for r in results] == [EDIT_APPLIED]
            assert results[0].differs_from_preview is True
            assert get_latest_file_snapshot(s, entry.id).content == (
                "TAG\nmiddle\nTAG\nlate TAG\n"
            )


class TestConflicts:
    def test_a_vanished_region_conflicts_and_writes_nothing(self, fx) -> None:
        _, engine, _, entry_id, task_id = fx
        with Session(engine) as s:
            _stage(s, task_id, entry_id, "paragraph 1", "PARAGRAPH ONE")
            create_file_snapshot(s, entry_id, LONG.replace("paragraph 1", "REWRITTEN"))
            s.commit()
            before = get_latest_file_snapshot(s, entry_id).version
            task = s.get(AgentTask, task_id)

            results = accept_task(s, task)

            assert results[0].status == EDIT_CONFLICTED
            assert results[0].reason is not None
            assert get_latest_file_snapshot(s, entry_id).version == before

    def test_a_blank_line_added_beside_the_anchor_conflicts(self, fx) -> None:
        """The non-overlapping count's live consequence, end to end.

        '\\n\\n' is unique in the staged base, so the edit stages cleanly. The
        human then adds one blank line just above that region. Counting
        non-overlapping still said 1, accept believed the match was unique, and
        str.replace took the LEFTMOST position -- silently editing a line above
        where the agent anchored, with no conflict for anyone to review.
        """
        _, engine, project_id, _, task_id = fx
        with Session(engine) as s:
            entry = FileEntry(project_id=project_id, name="spaced.tex", type="file")
            s.add(entry); s.commit(); s.refresh(entry)
            create_file_snapshot(s, entry.id, "alpha\n\nbeta\n")
            s.commit()
            stage_edit(s, task_id, entry, Replacement("\n\n", "\n\n\\medskip\n"))
            create_file_snapshot(s, entry.id, "alpha\n\n\nbeta\n")
            s.commit()
            before = get_latest_file_snapshot(s, entry.id)
            task = s.get(AgentTask, task_id)

            results = accept_task(s, task)

            assert [r.status for r in results] == [EDIT_CONFLICTED]
            latest = get_latest_file_snapshot(s, entry.id)
            assert latest.version == before.version
            assert latest.content == "alpha\n\n\nbeta\n"
            assert "\\medskip" not in latest.content

    def test_an_edit_whose_target_is_gone_conflicts(self, fx) -> None:
        # file_entry_id is ON DELETE SET NULL, so deleting the file mid-run
        # leaves an edit row pointing at nothing. That is a conflict; turning it
        # into a new file would resurrect a document the human deleted.
        _, engine, project_id, entry_id, task_id = fx
        with Session(engine) as s:
            _stage(s, task_id, entry_id, "paragraph 1", "PARAGRAPH ONE")
            row = s.exec(select(AgentFileEdit)).one()
            row.file_entry_id = None
            s.add(row); s.commit()
            task = s.get(AgentTask, task_id)

            results = accept_task(s, task)

            assert results[0].status == EDIT_CONFLICTED
            project = s.get(Project, project_id)
            assert [rel for _, rel in project_source_paths(s, project)] == ["main.tex"]

    def test_a_now_ambiguous_region_conflicts(self, fx) -> None:
        _, engine, _, entry_id, task_id = fx
        with Session(engine) as s:
            _stage(s, task_id, entry_id, "paragraph 1", "PARAGRAPH ONE")
            create_file_snapshot(s, entry_id, LONG + "\nparagraph 1")
            s.commit()
            before = get_latest_file_snapshot(s, entry_id).version
            task = s.get(AgentTask, task_id)

            results = accept_task(s, task)

            assert results[0].status == EDIT_CONFLICTED
            # Conflicted has to mean nothing was written, not just a label.
            assert get_latest_file_snapshot(s, entry_id).version == before


class TestPerFile:
    def test_one_conflict_does_not_sink_the_others(self, fx) -> None:
        _, engine, project_id, entry_id, task_id = fx
        with Session(engine) as s:
            other = FileEntry(project_id=project_id, name="ch2.tex", type="file")
            s.add(other); s.commit(); s.refresh(other)
            create_file_snapshot(s, other.id, "chapter two")
            s.commit()

            _stage(s, task_id, entry_id, "paragraph 1", "PARAGRAPH ONE")
            stage_edit(s, task_id, other, Replacement("two", "TWO"))
            s.commit()
            # Break only main.tex.
            create_file_snapshot(s, entry_id, LONG.replace("paragraph 1", "GONE"))
            s.commit()
            task = s.get(AgentTask, task_id)

            results = {r.path: r.status for r in accept_task(s, task)}

            assert results == {"main.tex": EDIT_CONFLICTED, "ch2.tex": EDIT_APPLIED}
            assert "TWO" in get_latest_file_snapshot(s, other.id).content

    def test_accepting_a_subset_leaves_the_rest_pending(self, fx) -> None:
        _, engine, project_id, entry_id, task_id = fx
        with Session(engine) as s:
            other = FileEntry(project_id=project_id, name="ch2.tex", type="file")
            s.add(other); s.commit(); s.refresh(other)
            create_file_snapshot(s, other.id, "chapter two")
            s.commit()
            _stage(s, task_id, entry_id, "paragraph 1", "PARAGRAPH ONE")
            stage_edit(s, task_id, other, Replacement("two", "TWO"))
            s.commit()
            task = s.get(AgentTask, task_id)

            accept_task(s, task, paths=["ch2.tex"])

            rows = {r.path: r.status for r in s.exec(select(AgentFileEdit)).all()}
            assert rows == {"main.tex": EDIT_PENDING, "ch2.tex": EDIT_APPLIED}


class TestCreate:
    def test_a_created_file_gets_an_entry_and_a_snapshot(self, fx) -> None:
        _, engine, project_id, _, task_id = fx
        with Session(engine) as s:
            stage_create(s, task_id, project_id, "appendix.tex", "New appendix.")
            s.commit()
            task = s.get(AgentTask, task_id)

            results = accept_task(s, task)

            assert results[0].status == EDIT_APPLIED
            entry = s.exec(
                select(FileEntry).where(FileEntry.name == "appendix.tex")
            ).first()
            assert entry is not None
            assert get_latest_file_snapshot(s, entry.id).content == "New appendix."

    def test_a_nested_create_lands_under_a_folder_entry(self, fx) -> None:
        """A FileEntry holds a name and a parent, not a path.

        Flattening "chapters/new.tex" into the name leaves a separator in it,
        and `project_source_paths` then refuses the whole project -- so every
        later compile breaks, not just this one file.
        """
        _, engine, project_id, _, task_id = fx
        with Session(engine) as s:
            stage_create(s, task_id, project_id, "chapters/new.tex", "Nested.")
            s.commit()
            task = s.get(AgentTask, task_id)

            results = accept_task(s, task)

            assert results[0].status == EDIT_APPLIED
            project = s.get(Project, project_id)
            paths = {rel for _, rel in project_source_paths(s, project)}
            assert "chapters/new.tex" in paths

    def test_a_create_whose_path_appeared_meanwhile_conflicts(self, fx) -> None:
        # stage_create refused a path that already existed, but the human can
        # add that file while the run waits for review. Two entries sharing one
        # path make the materialiser write whichever it reaches last.
        _, engine, project_id, _, task_id = fx
        with Session(engine) as s:
            stage_create(s, task_id, project_id, "appendix.tex", "Mine.")
            s.commit()
            human = FileEntry(project_id=project_id, name="appendix.tex", type="file")
            s.add(human); s.commit(); s.refresh(human)
            create_file_snapshot(s, human.id, "Theirs.")
            s.commit()
            task = s.get(AgentTask, task_id)

            results = accept_task(s, task)

            assert results[0].status == EDIT_CONFLICTED
            assert get_latest_file_snapshot(s, human.id).content == "Theirs."
            project = s.get(Project, project_id)
            paths = [rel for _, rel in project_source_paths(s, project)]
            assert paths.count("appendix.tex") == 1


class TestProjectCeiling:
    def test_refuses_to_exceed_the_project_byte_ceiling(self, fx) -> None:
        settings, engine, _, entry_id, task_id = fx
        with Session(engine) as s:
            _stage(s, task_id, entry_id, "paragraph 1", "x" * 2048)
            task = s.get(AgentTask, task_id)
            tiny = Settings(database_url=settings.database_url,
                            PROJECT_MAX_BYTES=10)
            before = get_latest_file_snapshot(s, entry_id).version

            results = accept_task(s, task, settings=tiny)

            assert results[0].status == EDIT_CONFLICTED
            assert "ceiling" in (results[0].reason or "").lower()
            assert get_latest_file_snapshot(s, entry_id).version == before

    def test_the_baseline_measures_what_the_delta_credits_back(self, fx) -> None:
        """The ceiling charges a delta, so both halves must be one quantity.

        `size_bytes` is client-supplied for any file entry, and the accept loop
        always credits back the latest snapshot. A text entry carrying a stale
        `size_bytes` therefore inflated the baseline while the subtraction
        removed the real bytes -- here a same-size edit on a 115-byte file read
        as 5 KB and conflicted, and the error compounds because `projected`
        carries forward across rows.
        """
        settings, engine, _, entry_id, task_id = fx
        with Session(engine) as s:
            entry = s.get(FileEntry, entry_id)
            entry.size_bytes = 5000  # stale: the file has since shrunk
            s.add(entry)
            _stage(s, task_id, entry_id, "paragraph 1", "PARAGRAPH 1")
            task = s.get(AgentTask, task_id)
            room = Settings(database_url=settings.database_url,
                            PROJECT_MAX_BYTES=1000)

            results = accept_task(s, task, settings=room)

            assert results[0].status == EDIT_APPLIED, results[0].reason

    def test_an_uploaded_asset_still_counts_towards_the_ceiling(self, fx) -> None:
        # The other half of the same fix: an asset has no snapshot, so dropping
        # size_bytes outright would stop charging the images that make a project
        # big in the first place.
        settings, engine, project_id, entry_id, task_id = fx
        with Session(engine) as s:
            s.add(FileEntry(project_id=project_id, name="plot.png", type="file",
                            file_url="https://example.invalid/plot.png",
                            size_bytes=5000))
            s.commit()
            _stage(s, task_id, entry_id, "paragraph 1", "PARAGRAPH 1")
            task = s.get(AgentTask, task_id)
            room = Settings(database_url=settings.database_url,
                            PROJECT_MAX_BYTES=1000)

            results = accept_task(s, task, settings=room)

            assert results[0].status == EDIT_CONFLICTED
            assert "ceiling" in (results[0].reason or "").lower()


class TestAtomicWithinTheSubset:
    def test_nothing_persists_when_a_later_write_fails(self, fx, monkeypatch) -> None:
        """A9. One transaction over the chosen subset.

        This guards a regression rather than proving SQLAlchemy works. The
        natural "fix" when debugging accept is to commit inside the loop, and
        that would make a half-applied run reachable with nothing noticing --
        which is the one state the overlay design exists to make unreachable.
        """
        from src.agent import apply as apply_module

        _, engine, project_id, entry_id, task_id = fx
        with Session(engine) as s:
            other = FileEntry(project_id=project_id, name="ch2.tex", type="file")
            s.add(other); s.commit(); s.refresh(other)
            create_file_snapshot(s, other.id, "chapter two")
            s.commit()
            _stage(s, task_id, entry_id, "paragraph 1", "PARAGRAPH ONE")
            stage_edit(s, task_id, other, Replacement("two", "TWO"))
            s.commit()
            before = {r.id for r in s.exec(select(FileSnapshot)).all()}
            task = s.get(AgentTask, task_id)

            # accept_task orders by path, so ch2.tex is written first and
            # main.tex is the one that blows up.
            calls = {"n": 0}
            real = apply_module.create_file_snapshot

            def explode(session, file_id, content):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise RuntimeError("simulated failure on the second write")
                return real(session, file_id, content)

            monkeypatch.setattr(apply_module, "create_file_snapshot", explode)

            with pytest.raises(RuntimeError):
                accept_task(s, task)
            s.rollback()

            after = {r.id for r in s.exec(select(FileSnapshot)).all()}
            assert after == before, "a partial accept reached the database"
            rows = {r.path: r.status for r in s.exec(select(AgentFileEdit)).all()}
            assert rows == {"main.tex": EDIT_PENDING, "ch2.tex": EDIT_PENDING}


class TestAppendOnly:
    def test_accept_never_mutates_or_deletes_a_snapshot(self, fx) -> None:
        _, engine, _, entry_id, task_id = fx
        with Session(engine) as s:
            before = [(r.id, r.version, r.content)
                      for r in s.exec(select(FileSnapshot)).all()]
            _stage(s, task_id, entry_id, "paragraph 1", "PARAGRAPH ONE")
            task = s.get(AgentTask, task_id)
            accept_task(s, task)

            after = [(r.id, r.version, r.content)
                     for r in s.exec(select(FileSnapshot)).all()]
            # Every original row is still there, byte for byte.
            assert before == after[: len(before)]
            assert len(after) == len(before) + 1


class TestReject:
    def test_marks_rows_rejected_and_leaves_the_project_untouched(self, fx) -> None:
        from src.agent.apply import reject_task
        from src.agent.models import EDIT_REJECTED

        _, engine, _, entry_id, task_id = fx
        with Session(engine) as s:
            before = [(r.id, r.content) for r in s.exec(select(FileSnapshot)).all()]
            _stage(s, task_id, entry_id, "paragraph 1", "PARAGRAPH ONE")
            task = s.get(AgentTask, task_id)

            results = reject_task(s, task)

            assert [r.status for r in results] == [EDIT_REJECTED]
            after = [(r.id, r.content) for r in s.exec(select(FileSnapshot)).all()]
            assert before == after

    def test_leaves_a_conflicted_row_alone(self, fx) -> None:
        # A conflicted row is neither pending nor applied: it already lost, and
        # relabelling it rejected would claim the user made a decision they did
        # not make.
        from src.agent.apply import reject_task
        from src.agent.models import EDIT_CONFLICTED

        _, engine, _, entry_id, task_id = fx
        with Session(engine) as s:
            _stage(s, task_id, entry_id, "paragraph 1", "PARAGRAPH ONE")
            row = s.exec(select(AgentFileEdit)).one()
            row.status = EDIT_CONFLICTED
            s.add(row); s.commit()
            task = s.get(AgentTask, task_id)

            assert reject_task(s, task) == []
            assert s.exec(select(AgentFileEdit)).one().status == EDIT_CONFLICTED


class TestUndo:
    def test_restores_content_by_writing_a_new_snapshot(self, fx) -> None:
        from src.agent.apply import undo_task

        _, engine, _, entry_id, task_id = fx
        with Session(engine) as s:
            _stage(s, task_id, entry_id, "paragraph 1", "PARAGRAPH ONE")
            task = s.get(AgentTask, task_id)
            accept_task(s, task)
            accepted_version = get_latest_file_snapshot(s, entry_id).version

            undo_task(s, task)

            latest = get_latest_file_snapshot(s, entry_id)
            assert latest.content == LONG
            # A new row, not a resurrected one.
            assert latest.version == accepted_version + 1

    def test_undo_deletes_a_created_file(self, fx) -> None:
        from src.agent.apply import undo_task

        _, engine, project_id, _, task_id = fx
        with Session(engine) as s:
            stage_create(s, task_id, project_id, "appendix.tex", "New appendix.")
            s.commit()
            task = s.get(AgentTask, task_id)
            accept_task(s, task)

            undo_task(s, task)

            assert s.exec(
                select(FileEntry).where(FileEntry.name == "appendix.tex")
            ).first() is None

    def test_undo_is_refused_when_the_file_moved_after_accept(self, fx) -> None:
        from src.agent.apply import UndoError, undo_task

        _, engine, _, entry_id, task_id = fx
        with Session(engine) as s:
            _stage(s, task_id, entry_id, "paragraph 1", "PARAGRAPH ONE")
            task = s.get(AgentTask, task_id)
            accept_task(s, task)
            # A human edits afterwards; undoing now would discard their work.
            create_file_snapshot(s, entry_id, "theirs")
            s.commit()
            before = get_latest_file_snapshot(s, entry_id).version

            with pytest.raises(UndoError):
                undo_task(s, task)

            assert get_latest_file_snapshot(s, entry_id).version == before

    def test_availability_is_rechecked_inside_the_transaction(self, fx) -> None:
        # The version undo was offered under can move while the user looks at
        # the button, so the check has to be where the write is.
        from src.agent.apply import UndoError, undo_available, undo_task

        _, engine, _, entry_id, task_id = fx
        with Session(engine) as s:
            _stage(s, task_id, entry_id, "paragraph 1", "PARAGRAPH ONE")
            task = s.get(AgentTask, task_id)
            accept_task(s, task)
            assert undo_available(s, task) is True

            create_file_snapshot(s, entry_id, "theirs")
            s.commit()

            with pytest.raises(UndoError):
                undo_task(s, task)

    def test_undo_never_deletes_a_snapshot(self, fx) -> None:
        from src.agent.apply import undo_task

        _, engine, _, entry_id, task_id = fx
        with Session(engine) as s:
            _stage(s, task_id, entry_id, "paragraph 1", "PARAGRAPH ONE")
            task = s.get(AgentTask, task_id)
            accept_task(s, task)
            before_ids = {r.id for r in s.exec(select(FileSnapshot)).all()}

            undo_task(s, task)

            after_ids = {r.id for r in s.exec(select(FileSnapshot)).all()}
            assert before_ids <= after_ids

    def test_undo_skips_a_file_the_human_deleted_and_restores_the_rest(self, fx) -> None:
        """`file_entry_id` is ON DELETE SET NULL, and `file_snapshots.file_id`
        is NOT NULL.

        Restoring a row whose target is gone raised IntegrityError from the
        in-loop flush -- a 500 instead of the intended 409, a session left
        mid-flush for a caller that does not know to roll back, and every other
        row's restoration in the run lost with it. Retrying failed identically,
        so undo was permanently dead for that task.
        """
        from src.agent.apply import undo_available, undo_task

        _, engine, project_id, entry_id, task_id = fx
        with Session(engine) as s:
            other = FileEntry(project_id=project_id, name="ch2.tex", type="file")
            s.add(other); s.commit(); s.refresh(other)
            create_file_snapshot(s, other.id, "chapter two")
            s.commit()
            _stage(s, task_id, entry_id, "paragraph 1", "PARAGRAPH ONE")
            stage_edit(s, task_id, other, Replacement("two", "TWO"))
            s.commit()
            other_id = other.id
            task = s.get(AgentTask, task_id)
            accept_task(s, task)

            s.delete(s.get(FileEntry, entry_id)); s.commit()
            # Availability has to agree with what undo actually does: this run
            # restores ch2.tex, so a False here would hide a button that works.
            # A null id is "nothing to restore for that row", not "the run
            # would fail" -- only a stale snapshot is the second thing.
            assert undo_available(s, task) is True

            results = undo_task(s, task)

            assert [r.path for r in results] == ["ch2.tex"]
            assert get_latest_file_snapshot(s, other_id).content == "chapter two"
            # Nothing recoverable left, so the button goes away.
            assert undo_available(s, task) is False

    def test_a_second_undo_of_a_create_is_a_no_op(self, fx) -> None:
        # The first undo deletes the entry, which nulls both ids on the row, so
        # the staleness check has nothing left to compare and waves it through.
        # Reporting "undone" a second time having done nothing is a false
        # success; the row's own status is what settles it.
        from src.agent.apply import undo_available, undo_task

        _, engine, project_id, _, task_id = fx
        with Session(engine) as s:
            stage_create(s, task_id, project_id, "appendix.tex", "New appendix.")
            s.commit()
            task = s.get(AgentTask, task_id)
            accept_task(s, task)

            assert len(undo_task(s, task)) == 1

            assert undo_available(s, task) is False
            assert undo_task(s, task) == []

    def test_a_second_undo_of_an_edit_is_a_no_op(self, fx) -> None:
        # The edit path is where marking the row rejected earns its keep: the
        # entry still exists, so a row left applied reaches the staleness
        # compare against the undo's own snapshot and refuses with a conflict
        # message about work nobody did. A no-op is the honest answer.
        from src.agent.apply import undo_available, undo_task

        _, engine, _, entry_id, task_id = fx
        with Session(engine) as s:
            _stage(s, task_id, entry_id, "paragraph 1", "PARAGRAPH ONE")
            task = s.get(AgentTask, task_id)
            accept_task(s, task)
            assert len(undo_task(s, task)) == 1
            restored = get_latest_file_snapshot(s, entry_id).version

            assert undo_available(s, task) is False
            assert undo_task(s, task) == []
            assert get_latest_file_snapshot(s, entry_id).version == restored

    def test_undo_is_unavailable_with_nothing_applied(self, fx) -> None:
        # Vacuously true over an empty row set showed a live Undo button on a
        # run that had just been rejected.
        from src.agent.apply import undo_available

        _, engine, _, entry_id, task_id = fx
        with Session(engine) as s:
            _stage(s, task_id, entry_id, "paragraph 1", "PARAGRAPH ONE")
            task = s.get(AgentTask, task_id)

            assert undo_available(s, task) is False

    def test_undo_ignores_a_row_that_was_never_applied(self, fx) -> None:
        # Pending and applied are different states. Undoing a pending row would
        # write a restoring snapshot for a change the project never saw.
        from src.agent.apply import undo_task

        _, engine, _, entry_id, task_id = fx
        with Session(engine) as s:
            _stage(s, task_id, entry_id, "paragraph 1", "PARAGRAPH ONE")
            task = s.get(AgentTask, task_id)
            before = get_latest_file_snapshot(s, entry_id).version

            assert undo_task(s, task) == []
            assert get_latest_file_snapshot(s, entry_id).version == before


class TestTerminalStatus:
    """The project allows one active task, and awaiting_review is active.

    Until something moves the status out of it, the user cannot submit another
    run -- so every path out of review has to land somewhere terminal.
    """

    def test_accept_completes_the_task(self, fx) -> None:
        from src.agent.models import TASK_COMPLETED

        _, engine, _, entry_id, task_id = fx
        with Session(engine) as s:
            _stage(s, task_id, entry_id, "paragraph 1", "PARAGRAPH ONE")
            task = s.get(AgentTask, task_id)

            accept_task(s, task)

            assert task.status == TASK_COMPLETED
            assert task.finished_at is not None

    def test_a_partial_accept_stays_in_review(self, fx) -> None:
        _, engine, project_id, entry_id, task_id = fx
        with Session(engine) as s:
            other = FileEntry(project_id=project_id, name="ch2.tex", type="file")
            s.add(other); s.commit(); s.refresh(other)
            create_file_snapshot(s, other.id, "chapter two")
            s.commit()
            _stage(s, task_id, entry_id, "paragraph 1", "PARAGRAPH ONE")
            stage_edit(s, task_id, other, Replacement("two", "TWO"))
            s.commit()
            task = s.get(AgentTask, task_id)

            accept_task(s, task, paths=["ch2.tex"])

            assert task.status == TASK_AWAITING_REVIEW

    def test_reject_rejects_the_task(self, fx) -> None:
        from src.agent.apply import reject_task
        from src.agent.models import TASK_REJECTED

        _, engine, _, entry_id, task_id = fx
        with Session(engine) as s:
            _stage(s, task_id, entry_id, "paragraph 1", "PARAGRAPH ONE")
            task = s.get(AgentTask, task_id)

            reject_task(s, task)

            assert task.status == TASK_REJECTED

    def test_undo_rejects_the_task(self, fx) -> None:
        from src.agent.apply import undo_task
        from src.agent.models import TASK_REJECTED

        _, engine, _, entry_id, task_id = fx
        with Session(engine) as s:
            _stage(s, task_id, entry_id, "paragraph 1", "PARAGRAPH ONE")
            task = s.get(AgentTask, task_id)
            accept_task(s, task)

            undo_task(s, task)

            assert task.status == TASK_REJECTED

    def test_accepting_an_undone_run_does_not_complete_it_again(self, fx) -> None:
        """A terminal run has been decided, and a second press must not revise it.

        With no pending rows left, the settle guard passes and the status was
        overwritten: a fully reverted run reported `completed`, with a fresh
        `finished_at`, while nothing it wrote was in the project.
        """
        from src.agent.apply import undo_task
        from src.agent.models import TASK_REJECTED

        _, engine, _, entry_id, task_id = fx
        with Session(engine) as s:
            _stage(s, task_id, entry_id, "paragraph 1", "PARAGRAPH ONE")
            task = s.get(AgentTask, task_id)
            accept_task(s, task)
            undo_task(s, task)
            finished_at = task.finished_at

            assert accept_task(s, task) == []
            assert task.status == TASK_REJECTED
            assert task.finished_at == finished_at

    def test_rejecting_an_accepted_run_does_not_unmake_it(self, fx) -> None:
        # The mirror case: the rows are still EDIT_APPLIED and the text is still
        # in the project, so calling the run `rejected` is a lie about the file.
        from src.agent.apply import reject_task
        from src.agent.models import TASK_COMPLETED

        _, engine, _, entry_id, task_id = fx
        with Session(engine) as s:
            _stage(s, task_id, entry_id, "paragraph 1", "PARAGRAPH ONE")
            task = s.get(AgentTask, task_id)
            accept_task(s, task)

            assert reject_task(s, task) == []
            assert task.status == TASK_COMPLETED


class TestFolderCollision:
    def test_a_create_conflicts_when_a_file_holds_the_folder_name(self, fx) -> None:
        """Minting the folder anyway left two root entries named 'chapters'.

        `project_source_paths` then yields both, and the next materialise raises
        NotADirectoryError on the write -- so every compile in the project fails
        until the user deletes one of them, long after this accept.
        """
        _, engine, project_id, _, task_id = fx
        with Session(engine) as s:
            clash = FileEntry(project_id=project_id, name="chapters", type="file")
            s.add(clash); s.commit(); s.refresh(clash)
            create_file_snapshot(s, clash.id, "a file, not a folder")
            stage_create(s, task_id, project_id, "chapters/new.tex", "Fresh.")
            s.commit()
            task = s.get(AgentTask, task_id)

            results = accept_task(s, task)

            assert [r.status for r in results] == [EDIT_CONFLICTED]
            named_chapters = s.exec(
                select(FileEntry).where(FileEntry.name == "chapters")
            ).all()
            assert [e.type for e in named_chapters] == ["file"]
