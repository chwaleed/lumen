"""Staged edits, and the read-through that makes them visible to their own task.

Without the read-through the agent edits a file, reads it back, and sees its own
change missing -- which is worse than an error, because it looks like the edit
silently failed.
"""
from pathlib import Path

import pytest
from sqlmodel import Session, select

from src.agent.models import EDIT_PENDING, OP_CREATE, OP_EDIT
from src.agent.overlay import (
    OverlayError,
    entry_path,
    overlay_content,
    overlay_resolver,
    overlay_rows,
    stage_create,
    stage_edit,
)
from src.agent.replacements import Ambiguous, NoMatch, Replacement
from src.core.config import Settings
from src.db.session import _engines, get_engine, init_db
from src.file_entries.models import FileEntry
from src.file_snapshots.service import content_hash, create_file_snapshot


@pytest.fixture()
def fixture(tmp_path: Path):
    """A project with main.tex at 'Hello world', and a queued task."""
    from src.agent.models import AgentTask
    from src.auth.models import User
    from src.auth.utils import hash_password
    from src.projects.models import Project

    url = f"sqlite:///{(tmp_path / 'overlay.db').as_posix()}"
    settings = Settings(database_url=url)
    init_db(settings)
    engine = get_engine(settings)

    with Session(engine) as session:
        user = User(name="O", email="ov@example.com",
                    password_hash=hash_password("password123"))
        session.add(user)
        session.commit()
        session.refresh(user)
        project = Project(name="P", user_id=user.id)
        session.add(project)
        session.commit()
        session.refresh(project)
        entry = FileEntry(project_id=project.id, name="main.tex", type="file")
        session.add(entry)
        session.commit()
        session.refresh(entry)
        create_file_snapshot(session, entry.id, "Hello world")
        task = AgentTask(project_id=project.id, user_id=user.id, prompt="p",
                         mode="review", max_iterations=25, max_compiles=20,
                         max_tokens=2_000_000)
        session.add(task)
        session.commit()
        session.refresh(task)
        yield settings, engine, project.id, entry.id, task.id

    _engines.pop(url, None)
    engine.dispose()


class TestStageEdit:
    def test_creates_a_row_and_records_the_base(self, fixture) -> None:
        _, engine, _, entry_id, task_id = fixture
        with Session(engine) as session:
            entry = session.get(FileEntry, entry_id)
            row = stage_edit(session, task_id, entry, Replacement("Hello", "Goodbye"))
            session.commit()

            assert row.op == OP_EDIT
            assert row.status == EDIT_PENDING
            assert row.preview_content == "Goodbye world"
            # The base is what accept re-applies against.
            assert row.base_content_sha256 == content_hash("Hello world")
            assert row.base_snapshot_id is not None

    def test_a_second_edit_appends_and_composes(self, fixture) -> None:
        _, engine, _, entry_id, task_id = fixture
        with Session(engine) as session:
            entry = session.get(FileEntry, entry_id)
            stage_edit(session, task_id, entry, Replacement("Hello", "Goodbye"))
            row = stage_edit(session, task_id, entry, Replacement("world", "everyone"))
            session.commit()

            assert len(row.edits) == 2
            assert row.preview_content == "Goodbye everyone"
            # Still one row for the path.
            assert len(overlay_rows(session, task_id)) == 1

    def test_a_second_edit_keeps_the_original_base(self, fixture) -> None:
        # The base is the content the agent first read, not the latest preview,
        # or accept would re-apply against a moving target.
        _, engine, _, entry_id, task_id = fixture
        with Session(engine) as session:
            entry = session.get(FileEntry, entry_id)
            first = stage_edit(session, task_id, entry, Replacement("Hello", "Goodbye"))
            base = first.base_content_sha256
            second = stage_edit(session, task_id, entry, Replacement("world", "everyone"))
            session.commit()

            assert second.base_content_sha256 == base

    def test_a_replacement_that_does_not_match_the_preview_is_refused(self, fixture) -> None:
        _, engine, _, entry_id, task_id = fixture
        with Session(engine) as session:
            entry = session.get(FileEntry, entry_id)
            with pytest.raises(NoMatch):
                stage_edit(session, task_id, entry, Replacement("absent", "x"))
            session.rollback()

            # Nothing left behind.
            assert overlay_rows(session, task_id) == []

    def test_an_ambiguous_replacement_is_refused(self, fixture) -> None:
        _, engine, _, entry_id, task_id = fixture
        with Session(engine) as session:
            entry = session.get(FileEntry, entry_id)
            create_file_snapshot(session, entry_id, "a b a")
            session.commit()
            with pytest.raises(Ambiguous):
                stage_edit(session, task_id, entry, Replacement("a", "c"))

    def test_content_over_the_ceiling_is_refused(self, fixture) -> None:
        settings, engine, _, entry_id, task_id = fixture
        with Session(engine) as session:
            entry = session.get(FileEntry, entry_id)
            # A ceiling that is NOT the default, passed explicitly. Asserting
            # against the fixture's own `agent_max_file_bytes` while letting
            # stage_edit fall back to get_settings() proved nothing: the two
            # values were equal, so the test passed without the code ever
            # reading the Settings it was asserting about.
            tiny = Settings(database_url=settings.database_url,
                            agent_max_file_bytes=16)
            with pytest.raises(OverlayError):
                stage_edit(session, task_id, entry,
                           Replacement("Hello world", "x" * 17), settings=tiny)

    def test_content_at_the_ceiling_is_allowed(self, fixture) -> None:
        settings, engine, _, entry_id, task_id = fixture
        with Session(engine) as session:
            entry = session.get(FileEntry, entry_id)
            tiny = Settings(database_url=settings.database_url,
                            agent_max_file_bytes=16)
            # "x" * 10 + " world" is exactly 16 bytes: the boundary is a refusal
            # of *over*, so an off-by-one here would refuse a legal edit.
            row = stage_edit(session, task_id, entry,
                             Replacement("Hello", "x" * 10), settings=tiny)

            assert len(row.preview_content.encode("utf-8")) == 16

    def test_an_uploaded_asset_is_refused(self, fixture) -> None:
        """A trust boundary: an S3-backed entry has no snapshot to edit."""
        _, engine, project_id, _, task_id = fixture
        with Session(engine) as session:
            asset = FileEntry(project_id=project_id, name="figure.png", type="file",
                              file_url="https://example.invalid/figure.png")
            session.add(asset)
            session.commit()
            session.refresh(asset)

            with pytest.raises(OverlayError):
                stage_edit(session, task_id, asset, Replacement("a", "b"))

    def test_a_file_the_toolchain_executes_is_refused(self, fixture) -> None:
        """The other trust boundary: .latexmkrc is run as Perl, not typeset."""
        _, engine, project_id, _, task_id = fixture
        with Session(engine) as session:
            rc = FileEntry(project_id=project_id, name=".latexmkrc", type="file")
            session.add(rc)
            session.commit()
            session.refresh(rc)
            create_file_snapshot(session, rc.id, "$pdflatex = 'echo';")
            session.commit()

            with pytest.raises(OverlayError):
                stage_edit(session, task_id, rc, Replacement("echo", "rm -rf /"))


class TestStageCreate:
    def test_creates_a_row_with_no_base(self, fixture) -> None:
        _, engine, project_id, _, task_id = fixture
        with Session(engine) as session:
            row = stage_create(session, task_id, project_id, "appendix.tex", "New file.")
            session.commit()

            assert row.op == OP_CREATE
            assert row.preview_content == "New file."
            # Nothing preceded it, so there is nothing to restore to on undo.
            assert row.base_snapshot_id is None
            assert row.base_content_sha256 is None
            assert row.file_entry_id is None

    def test_refuses_a_path_that_already_exists(self, fixture) -> None:
        _, engine, project_id, _, task_id = fixture
        with Session(engine) as session:
            with pytest.raises(OverlayError):
                stage_create(session, task_id, project_id, "main.tex", "clobber")


class TestOverlayCreates:
    def test_returns_pending_creates_only(self, fixture) -> None:
        """Creates have no FileEntry, so the resolver can never reach them.

        They go to `materialise_project` as extra files instead, and the same
        pending-only rule as the read-through applies: an accepted create is a
        real project file by then, and a rejected one was never written.
        """
        from src.agent.models import EDIT_APPLIED
        from src.agent.overlay import overlay_creates

        _, engine, project_id, entry_id, task_id = fixture
        with Session(engine) as session:
            entry = session.get(FileEntry, entry_id)
            stage_edit(session, task_id, entry, Replacement("Hello", "Goodbye"))
            stage_create(session, task_id, project_id, "chapters/new.tex", "Fresh.")
            settled = stage_create(session, task_id, project_id, "gone.tex", "Old.")
            settled.status = EDIT_APPLIED
            session.commit()

            # The edit row is excluded too: it has an entry, so the resolver
            # serves it, and writing it here as well would be two sources for
            # one file.
            assert overlay_creates(session, task_id) == {"chapters/new.tex": "Fresh."}

    def test_is_empty_for_a_task_that_created_nothing(self, fixture) -> None:
        from src.agent.overlay import overlay_creates

        _, engine, _, _, task_id = fixture
        with Session(engine) as session:
            assert overlay_creates(session, task_id) == {}


class TestReadThrough:
    def test_returns_the_overlay_when_one_exists(self, fixture) -> None:
        _, engine, _, entry_id, task_id = fixture
        with Session(engine) as session:
            entry = session.get(FileEntry, entry_id)
            stage_edit(session, task_id, entry, Replacement("Hello", "Goodbye"))
            session.commit()

            assert overlay_content(session, task_id, entry) == "Goodbye world"

    def test_returns_none_when_the_task_has_not_touched_the_file(self, fixture) -> None:
        _, engine, _, entry_id, task_id = fixture
        with Session(engine) as session:
            entry = session.get(FileEntry, entry_id)
            assert overlay_content(session, task_id, entry) is None

    def test_one_task_cannot_see_another_task_overlay(self, fixture) -> None:
        """A finished run's overlay must not leak into the next run.

        The two tasks cannot both be active: the partial unique index of §3.1
        allows one active task per project, so the realistic shape is a
        completed run followed by a new one. An earlier draft of this test gave
        both tasks the default `queued` status, which passed on SQLite only
        because the partial index is Postgres-only -- and would have failed the
        moment it ran against Postgres.
        """
        from src.agent.models import TASK_COMPLETED, AgentTask

        _, engine, project_id, entry_id, task_id = fixture
        with Session(engine) as session:
            entry = session.get(FileEntry, entry_id)
            stage_edit(session, task_id, entry, Replacement("Hello", "Goodbye"))
            first = session.get(AgentTask, task_id)
            first.status = TASK_COMPLETED
            session.add(first)

            other = AgentTask(project_id=project_id, user_id=first.user_id,
                              prompt="p", mode="review", max_iterations=1,
                              max_compiles=1, max_tokens=1000)
            session.add(other)
            session.commit()
            session.refresh(other)

            assert overlay_content(session, other.id, entry) is None

    def test_returns_none_for_a_conflicted_row(self, fixture) -> None:
        """A conflicted row describes an edit that was refused.

        Serving it would show the agent, and a compile, a file that nothing ever
        wrote -- the real snapshot is the only honest answer.
        """
        from src.agent.models import EDIT_CONFLICTED, AgentFileEdit

        _, engine, _, entry_id, task_id = fixture
        with Session(engine) as session:
            entry = session.get(FileEntry, entry_id)
            stage_edit(session, task_id, entry, Replacement("Hello", "Goodbye"))
            session.commit()
            row = session.exec(select(AgentFileEdit)).one()
            row.status = EDIT_CONFLICTED
            session.add(row)
            session.commit()

            assert overlay_content(session, task_id, entry) is None

    def test_returns_none_after_the_run_is_rejected(self, fixture) -> None:
        from src.agent.apply import reject_task
        from src.agent.models import AgentTask

        _, engine, _, entry_id, task_id = fixture
        with Session(engine) as session:
            entry = session.get(FileEntry, entry_id)
            stage_edit(session, task_id, entry, Replacement("Hello", "Goodbye"))
            session.commit()

            reject_task(session, session.get(AgentTask, task_id))

            assert overlay_content(session, task_id, entry) is None

    def test_the_resolver_matches_the_read_through(self, fixture) -> None:
        _, engine, _, entry_id, task_id = fixture
        with Session(engine) as session:
            entry = session.get(FileEntry, entry_id)
            stage_edit(session, task_id, entry, Replacement("Hello", "Goodbye"))
            session.commit()

            resolve = overlay_resolver(session, task_id)
            assert resolve(entry) == "Goodbye world"


def _nest(session, project_id: int, folder: str, name: str, content: str):
    """Create project_id:/folder/name holding `content`, and return the entry."""
    parent = session.exec(
        select(FileEntry).where(
            FileEntry.project_id == project_id,
            FileEntry.name == folder,
            FileEntry.type == "folder",
        )
    ).first()
    if parent is None:
        parent = FileEntry(project_id=project_id, name=folder, type="folder")
        session.add(parent)
        session.commit()
        session.refresh(parent)
    entry = FileEntry(project_id=project_id, name=name, type="file",
                      parent_id=parent.id)
    session.add(entry)
    session.commit()
    session.refresh(entry)
    create_file_snapshot(session, entry.id, content)
    session.commit()
    return entry


class TestNestedPaths:
    """Two files can share a basename. The overlay must not conflate them.

    `file_entries` has no unique constraint on (project_id, parent_id, name), so
    chapters/intro.tex and appendix/intro.tex both exist in a normal thesis. An
    overlay keyed on the basename gave them one row: an edit staged against one
    was served to the other by the compile resolver, which silently writes the
    wrong text into a real file.
    """

    def test_entry_path_agrees_with_project_source_paths(self, fixture) -> None:
        _, engine, project_id, _, _ = fixture
        with Session(engine) as session:
            from src.projects.models import Project
            from src.shared.project_files import project_source_paths

            entry = _nest(session, project_id, "chapters", "intro.tex", "One.")
            project = session.get(Project, project_id)
            expected = {
                e.id: rel for e, rel in project_source_paths(session, project)
            }

            assert entry_path(session, entry) == "chapters/intro.tex"
            assert entry_path(session, entry) == expected[entry.id]

    def test_same_basename_in_two_folders_stays_two_overlays(self, fixture) -> None:
        _, engine, project_id, _, task_id = fixture
        with Session(engine) as session:
            chapter = _nest(session, project_id, "chapters", "intro.tex", "One.")
            appendix = _nest(session, project_id, "appendix", "intro.tex", "Two.")

            stage_edit(session, task_id, chapter, Replacement("One.", "Edited."))
            session.commit()

            assert overlay_content(session, task_id, chapter) == "Edited."
            # The bug: this returned "Edited." and the compile wrote it to
            # appendix/intro.tex, destroying content nobody asked to change.
            assert overlay_content(session, task_id, appendix) is None

            rows = overlay_rows(session, task_id)
            assert [r.path for r in rows] == ["chapters/intro.tex"]

    def test_both_can_be_staged_independently(self, fixture) -> None:
        _, engine, project_id, _, task_id = fixture
        with Session(engine) as session:
            chapter = _nest(session, project_id, "chapters", "intro.tex", "One.")
            appendix = _nest(session, project_id, "appendix", "intro.tex", "Two.")

            stage_edit(session, task_id, chapter, Replacement("One.", "A."))
            stage_edit(session, task_id, appendix, Replacement("Two.", "B."))
            session.commit()

            assert overlay_content(session, task_id, chapter) == "A."
            assert overlay_content(session, task_id, appendix) == "B."
            assert sorted(r.path for r in overlay_rows(session, task_id)) == [
                "appendix/intro.tex",
                "chapters/intro.tex",
            ]

    def test_the_resolver_serves_nested_files_by_path(self, fixture) -> None:
        _, engine, project_id, _, task_id = fixture
        with Session(engine) as session:
            chapter = _nest(session, project_id, "chapters", "intro.tex", "One.")
            appendix = _nest(session, project_id, "appendix", "intro.tex", "Two.")
            stage_edit(session, task_id, chapter, Replacement("One.", "Edited."))
            session.commit()

            resolve = overlay_resolver(session, task_id)
            assert resolve(chapter) == "Edited."
            assert resolve(appendix) is None


class TestStageCreatePaths:
    def test_a_root_create_is_allowed_when_a_subfolder_has_that_name(
        self, fixture
    ) -> None:
        _, engine, project_id, _, task_id = fixture
        with Session(engine) as session:
            _nest(session, project_id, "chapters", "appendix.tex", "One.")

            # The basename check refused this: a legitimate root-level create was
            # blocked by an unrelated file two folders down.
            row = stage_create(session, task_id, project_id, "appendix.tex", "New.")
            session.commit()

            assert row.op == OP_CREATE
            assert row.path == "appendix.tex"

    def test_refuses_a_nested_path_that_already_exists(self, fixture) -> None:
        _, engine, project_id, _, task_id = fixture
        with Session(engine) as session:
            _nest(session, project_id, "chapters", "intro.tex", "One.")

            # The basename check never refused this, so a create silently
            # overwrote a real file's content at accept time.
            with pytest.raises(OverlayError, match="already exists"):
                stage_create(session, task_id, project_id,
                             "chapters/intro.tex", "clobber")

    def test_stages_a_nested_create(self, fixture) -> None:
        _, engine, project_id, _, task_id = fixture
        with Session(engine) as session:
            row = stage_create(session, task_id, project_id,
                               "chapters/new.tex", "New chapter.")
            session.commit()

            assert row.path == "chapters/new.tex"
            assert row.preview_content == "New chapter."

    @pytest.mark.parametrize(
        "bad",
        ["../escape.tex", "chapters/../../escape.tex", "/abs.tex", "chapters/",
         "", "chapters/latexmkrc"],
    )
    def test_refuses_an_unsafe_path(self, fixture, bad: str) -> None:
        _, engine, project_id, _, task_id = fixture
        with Session(engine) as session:
            # `path` comes from the model, so this is a trust boundary. Before,
            # a traversal was only caught at materialise time, by which point it
            # had already been accepted into the project.
            with pytest.raises(OverlayError):
                stage_create(session, task_id, project_id, bad, "x")


class TestAppendRefusal:
    def test_a_refused_second_edit_leaves_the_row_untouched(self, fixture) -> None:
        """A refusal on the append path must not half-update an existing row."""
        _, engine, _, entry_id, task_id = fixture
        with Session(engine) as session:
            entry = session.get(FileEntry, entry_id)
            row = stage_edit(session, task_id, entry, Replacement("Hello", "Goodbye"))
            session.commit()
            before_edits = len(row.edits)

            with pytest.raises(NoMatch):
                stage_edit(session, task_id, entry, Replacement("absent", "x"))

            assert row.preview_content == "Goodbye world"
            assert len(row.edits) == before_edits

    def test_an_emptied_file_is_not_a_missing_overlay(self, fixture) -> None:
        """'' and None are different answers: one is empty, one is absent."""
        _, engine, _, entry_id, task_id = fixture
        with Session(engine) as session:
            entry = session.get(FileEntry, entry_id)
            stage_edit(session, task_id, entry, Replacement("Hello world", ""))
            session.commit()

            assert overlay_content(session, task_id, entry) == ""
            assert overlay_content(session, task_id, entry) is not None


class TestEntryPathIsBounded:
    """A parent cycle must raise, not spin.

    `project_source_paths` walks top-down from the roots, so a cycle is
    unreachable there: a cycle has no node with parent_id None, so its nodes are
    never visited and the walk terminates. `entry_path` walks bottom-up and would
    follow a cycle forever, which in the agent worker is a pegged CPU rather than
    an error. Only reachable by writing the rows directly -- file_entries/service
    rejects a cyclic move -- which is exactly why it needs its own guard.
    """

    def test_a_parent_cycle_raises_instead_of_hanging(self, fixture) -> None:
        _, engine, project_id, _, _ = fixture
        with Session(engine) as session:
            a = FileEntry(project_id=project_id, name="a", type="folder")
            b = FileEntry(project_id=project_id, name="b", type="folder")
            session.add(a)
            session.add(b)
            session.commit()
            session.refresh(a)
            session.refresh(b)
            a.parent_id = b.id
            b.parent_id = a.id
            leaf = FileEntry(project_id=project_id, name="leaf.tex", type="file",
                             parent_id=a.id)
            session.add_all([a, b, leaf])
            session.commit()
            session.refresh(leaf)

            with pytest.raises(OverlayError, match="nested too deeply"):
                entry_path(session, leaf)

    def test_a_chain_at_the_limit_still_resolves(self, fixture) -> None:
        _, engine, project_id, _, _ = fixture
        from src.shared.project_files import MAX_DEPTH

        with Session(engine) as session:
            parent_id = None
            for i in range(MAX_DEPTH - 1):
                folder = FileEntry(project_id=project_id, name=f"d{i}",
                                   type="folder", parent_id=parent_id)
                session.add(folder)
                session.commit()
                session.refresh(folder)
                parent_id = folder.id
            leaf = FileEntry(project_id=project_id, name="leaf.tex", type="file",
                             parent_id=parent_id)
            session.add(leaf)
            session.commit()
            session.refresh(leaf)

            expected = "/".join([f"d{i}" for i in range(MAX_DEPTH - 1)] + ["leaf.tex"])
            assert entry_path(session, leaf) == expected
