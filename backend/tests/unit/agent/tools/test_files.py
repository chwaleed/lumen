"""B1. The file tree the agent sees: structure, never content."""
import dataclasses

import pytest
from sqlmodel import Session

from src.agent.models import AgentTask
from src.agent.overlay import stage_create, stage_edit
from src.agent.replacements import Replacement
from src.agent.tools.base import ToolError
from src.agent.tools.files import FileInfo, list_files
from src.file_entries.models import FileEntry


class TestListFiles:
    def test_returns_paths_sizes_and_asset_flag_but_no_content(self, ctx) -> None:
        infos = list_files(ctx)

        by_path = {i.path: i for i in infos}
        assert "main.tex" in by_path
        assert "chapters/intro.tex" in by_path
        assert by_path["fig.png"].is_asset is True
        assert by_path["main.tex"].is_asset is False
        # Structure only. A tool that leaked content would make the tree
        # unusable on a large project, which is the one place it is needed.
        # Sizes are real, not None: a tree of None sizes cannot tell the
        # agent whether a read will clear the ceiling.
        assert by_path["main.tex"].size_bytes == len(b"Hello world")
        # The field set, not just the repr. The brief asserted only the two
        # strings below, and against a FileInfo with no content field that
        # cannot fail -- the text is not reachable from the dataclass at all.
        # This is the assertion a future content field actually breaks.
        assert {f.name for f in dataclasses.fields(FileInfo)} == {
            "path", "size_bytes", "is_asset", "staged_create",
        }
        blob = repr(infos)
        assert "Hello world" not in blob
        assert "Chapter intro" not in blob

    def test_paths_are_project_relative_not_basenames(self, ctx) -> None:
        paths = {i.path for i in list_files(ctx)}
        # A basename here would make two same-named files indistinguishable,
        # which is the defect Phase 1 fixed in the overlay.
        assert "chapters/intro.tex" in paths
        assert "intro.tex" not in paths
        assert "appendix/intro.tex" in paths

    def test_folders_are_not_listed_as_files(self, ctx) -> None:
        paths = {i.path for i in list_files(ctx)}
        assert "chapters" not in paths

    def test_a_staged_create_is_listed_and_flagged(self, ctx, fixture) -> None:
        # A create has no FileEntry, so nothing in the project tree yields it.
        # A tree that omits the file the agent just wrote invites it to write
        # the file twice.
        _, engine, project_id, _, task_id = fixture
        with Session(engine) as session:
            stage_create(session, task_id, project_id, "chapters/new.tex", "Fresh.")
            session.commit()

        by_path = {i.path: i for i in list_files(ctx)}

        assert by_path["chapters/new.tex"].staged_create is True
        assert by_path["chapters/new.tex"].size_bytes == len(b"Fresh.")
        assert by_path["main.tex"].staged_create is False

    def test_a_staged_edits_size_is_the_staged_size(self, ctx, fixture) -> None:
        # `size_bytes` comes from file_content, which reads through the overlay.
        # Reporting the snapshot's size instead would tell the agent a read of
        # its own edit fits a budget it no longer fits.
        _, engine, _, entry_id, task_id = fixture
        with Session(engine) as session:
            entry = session.get(FileEntry, entry_id)
            stage_edit(session, task_id, entry,
                       Replacement("Hello world", "Hello wonderful world"))
            session.commit()

        by_path = {i.path: i for i in list_files(ctx)}

        assert by_path["main.tex"].size_bytes == len(b"Hello wonderful world")


class TestMissingTask:
    def test_a_deleted_task_is_a_tool_error(self, ctx, fixture) -> None:
        # The wrapper looks the task up in its own session, so a task deleted
        # between dispatch and the call must refuse rather than crash on None.
        _, engine, _, _, task_id = fixture
        with Session(engine) as session:
            session.delete(session.get(AgentTask, task_id))
            session.commit()

        with pytest.raises(ToolError):
            list_files(ctx)
