"""B1. The file tree the agent sees: structure, never content. B4, the read set."""
import dataclasses

import pytest
from sqlmodel import Session, select

from src.agent.models import EDIT_REJECTED, AgentStep, AgentTask
from src.agent.overlay import stage_create, stage_edit
from src.agent.replacements import Replacement
from src.agent.tools.base import ToolError, result_bytes
from src.agent.tools.files import FileInfo, list_files, read_file
from src.file_entries.models import FileEntry
from src.file_snapshots.service import create_file_snapshot, get_latest_file_snapshot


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

    def test_a_settled_create_leaves_the_listing(self, ctx, fixture) -> None:
        # Pending only, like the rest of the overlay. An accepted create is a
        # real project file by now and would be listed twice; a rejected one was
        # never written and would be advertised as present forever. Every row in
        # the other fixtures is pending, so dropping the status filter in
        # `overlay_creates` survives all of them.
        _, engine, project_id, _, task_id = fixture
        with Session(engine) as session:
            row = stage_create(session, task_id, project_id,
                               "chapters/new.tex", "Fresh.")
            session.commit()
            assert "chapters/new.tex" in {i.path for i in list_files(ctx)}

            row.status = EDIT_REJECTED
            session.add(row)
            session.commit()

        assert "chapters/new.tex" not in {i.path for i in list_files(ctx)}

    def test_a_real_file_beats_a_staged_create_at_the_same_path(self, ctx, fixture) -> None:
        """The project wins, exactly as `materialise_project` resolves it.

        `stage_create` refuses a path that already exists, so this only arises
        when the human creates the file AFTER the agent staged it -- and then
        the listing and the compile must agree on which content is real, or the
        agent reads one file and typesets another. The size has to come from the
        snapshot too: the right path with the wrong byte count is the subtler
        half of the same divergence.
        """
        _, engine, project_id, _, task_id = fixture
        with Session(engine) as session:
            stage_create(session, task_id, project_id, "appendix.tex", "Mine.")
            session.commit()
            human = FileEntry(project_id=project_id, name="appendix.tex", type="file")
            session.add(human)
            session.commit()
            session.refresh(human)
            create_file_snapshot(session, human.id, "Theirs, and longer.")
            session.commit()

        infos = list_files(ctx)

        at_path = [i for i in infos if i.path == "appendix.tex"]
        assert len(at_path) == 1, "one path, one entry -- a compile resolves one file"
        assert at_path[0].staged_create is False
        assert at_path[0].size_bytes == len(b"Theirs, and longer.")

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


class TestReadFile:
    def test_reads_through_the_overlay(self, ctx, fixture) -> None:
        # Catches a read that goes straight to the latest snapshot: the agent
        # would edit a file, read it back, and find its own change missing.
        _, engine, _, entry_id, task_id = fixture
        with Session(engine) as session:
            entry = session.get(FileEntry, entry_id)
            stage_edit(session, task_id, entry, Replacement("Hello", "Goodbye"))
            session.commit()

            assert read_file(ctx, "main.tex").content == "Goodbye world"
            # The project is untouched; that is the whole point of the overlay.
            assert get_latest_file_snapshot(session, entry_id).content == "Hello world"

    def test_another_task_does_not_see_this_overlay(self, ctx, other_ctx, fixture) -> None:
        # Catches an overlay lookup keyed on path alone, which would leak one
        # task's staged edit into every other task on the project.
        _, engine, _, entry_id, task_id = fixture
        with Session(engine) as session:
            entry = session.get(FileEntry, entry_id)
            stage_edit(session, task_id, entry, Replacement("Hello", "Goodbye"))
            session.commit()

        assert read_file(ctx, "main.tex").content == "Goodbye world"
        assert read_file(other_ctx, "main.tex").content == "Hello world"

    def test_a_whole_file_read_over_the_ceiling_is_refused_not_truncated(
        self, ctx, big_file
    ) -> None:
        """Catches a silent truncation, and a refusal that names neither number.

        `big_file` is 100 lines of `line N`, comfortably over both ceilings.
        The first draft set the ceiling to 16 against an 11-byte `main.tex`, so
        `11 > 16` was False and the test DID NOT RAISE -- and its paired paged
        test reused the same 16 against the same 11 bytes, so fixing one broke
        the other. The two need different numbers and a file bigger than both.
        """
        over = ctx.settings.model_copy(update={"agent_max_read_bytes": 64})
        with pytest.raises(ToolError) as caught:
            read_file(ctx, big_file.path, settings=over)
        # Both numbers, because "too big" without them tells the agent nothing
        # about how to page.
        assert "64" in str(caught.value)
        assert str(big_file.size_bytes) in str(caught.value)

    def test_a_paged_read_of_the_same_file_succeeds(self, ctx, big_file) -> None:
        # Catches applying the whole-file ceiling to a slice, and a 0-based
        # offset -- which would return "line 4\nline 5" from the same call.
        over = ctx.settings.model_copy(update={"agent_max_read_bytes": 64})
        got = read_file(ctx, big_file.path, offset=3, limit=2, settings=over)
        assert got.content == "line 3\nline 4"
        assert (got.start_line, got.end_line) == (3, 4)
        assert got.total_lines == 100

    def test_the_hash_is_of_the_whole_file_even_on_a_partial_read(
        self, ctx, fixture, _nest
    ) -> None:
        # Catches hashing the slice: the conflict policy would then see drift
        # on every file the agent happened to page through.
        _, engine, project_id, _, _ = fixture
        with Session(engine) as session:
            _nest(session, project_id, "chapters", "long.tex",
                  "\n".join(f"line {n}" for n in range(1, 21)))
            session.commit()

        whole = read_file(ctx, "chapters/long.tex")
        part = read_file(ctx, "chapters/long.tex", offset=3, limit=2)

        assert part.content == "line 3\nline 4"
        # Drift detection in the conflict policy must not depend on how the
        # agent chose to page, so the hash covers the file, not the slice.
        assert part.content_sha256 == whole.content_sha256
        assert part.total_lines == 20

    def test_the_read_is_recorded_as_a_step(self, ctx, fixture) -> None:
        # Catches a read_file that returns the right data but records nothing:
        # the conflict policy reads drift off the step rows, not the return.
        _, engine, _, _, task_id = fixture
        got = read_file(ctx, "main.tex", offset=1, limit=1)

        with Session(engine) as session:
            step = session.exec(
                select(AgentStep).where(AgentStep.task_id == task_id)
            ).one()
        assert step.tool_name == "read_file"
        assert step.tool_output["content_sha256"] == got.content_sha256
        assert step.tool_output["version"] == got.version
        # The COST of retrieval, which a line count cannot be turned back into
        # -- and the WHOLE result, through the one helper the other four
        # recorders use, because §1.1 sums all five into `retrieval_tokens`.
        # Catches a recorder that counts its own idea of the payload: this used
        # to count the slice alone, so the path, version and hash the model is
        # also handed were free.
        assert step.tool_output["result_bytes"] == result_bytes(got)
        assert step.tool_output["result_bytes"] > len(b"Hello world")

    def test_an_unknown_path_is_a_tool_error_naming_it(self, ctx) -> None:
        # Catches a lookup that returns None or raises a bare AttributeError,
        # leaving the agent with no idea which path it got wrong.
        with pytest.raises(ToolError, match="nope.tex"):
            read_file(ctx, "nope.tex")

    def test_an_uploaded_asset_is_refused(self, ctx) -> None:
        # `fig.png` has a file_url and no snapshot, so without the asset guard
        # this returns empty content and the agent concludes the file is blank.
        with pytest.raises(ToolError, match="asset"):
            read_file(ctx, "fig.png")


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
