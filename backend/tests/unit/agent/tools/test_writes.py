"""B7. The two tools that mutate anything: edit_file and write_file.

Every other tool in Phase 2 reads, so this file is the only place the wrapper's
transaction boundary and its plain-data rule are observable at all. Each test
names the wrong implementation it exists to catch.
"""
import dataclasses

import pytest
from sqlmodel import Session, select

from src.agent.models import OP_CREATE, OP_EDIT, AgentStep
from src.agent.overlay import overlay_creates, overlay_rows
from src.agent.tools.base import ToolError
from src.agent.tools.files import list_files, read_file
from src.agent.tools.writes import EditResult, edit_file, write_file


def _rows(engine, task_id: int) -> list[tuple[str, str, str]]:
    """Every overlay row as plain tuples, read in a session of our own.

    A session of our own and not the tool's, because a wrapper that never
    commits still has its rows visible inside its own transaction -- so reading
    them through anything the tool touched would make the missing commit
    invisible, which is the one mutant this file exists to catch.
    """
    with Session(engine) as session:
        return [(r.path, r.op, r.preview_content) for r in overlay_rows(session, task_id)]


def _steps(engine, task_id: int) -> list[tuple[str | None, dict | None]]:
    with Session(engine) as session:
        return [
            (s.tool_name, s.tool_output)
            for s in session.exec(
                select(AgentStep).where(AgentStep.task_id == task_id)
                .order_by(AgentStep.seq)
            ).all()
        ]


class TestEditFile:
    def test_stages_an_edit_and_returns_what_changed(self, ctx, fixture) -> None:
        """Catches: not staging at all, the wrong op, and returning the ORM row.

        `stage_edit` hands back an `AgentFileEdit`; `expire_on_commit` is True and
        the wrapper closes its session, so a tool that returned the row would
        raise DetachedInstanceError on the first attribute read below.
        """
        got = edit_file(ctx, "main.tex", "Hello", "Goodbye")

        assert isinstance(got, EditResult)
        assert (got.path, got.op, got.replaced, got.preview_lines) == (
            "main.tex", OP_EDIT, 1, 1)
        # Plain values only: a review UI serialises this into a transcript.
        assert {f.name for f in dataclasses.fields(EditResult)} == {
            "path", "op", "preview_lines", "replaced"}
        assert read_file(ctx, "main.tex").content == "Goodbye world"

    def test_the_staged_row_and_its_step_outlive_the_tool_call(
            self, ctx, fixture) -> None:
        """Catches a deleted `session.commit()` in the wrapper.

        Invisible to every read-only tool: they stage nothing, so a missing
        commit loses nothing. Here it loses the edit. The row and the step are
        asserted together because they must land in one transaction -- a step
        claiming an edit that is not there is worse than neither.
        """
        _, engine, _, _, task_id = fixture
        edit_file(ctx, "main.tex", "Hello", "Goodbye")

        assert _rows(engine, task_id) == [("main.tex", OP_EDIT, "Goodbye world")]
        assert _steps(engine, task_id) == [
            ("edit_file", {"path": "main.tex", "replaced": 1})]

    def test_zero_matches_is_refused_naming_the_string(self, ctx, fixture) -> None:
        """Catches a bare "could not edit": the model cannot widen context it
        was never told failed to match. Also catches a retryable refusal, which
        would let Phase 3's graph spin on a path that will never become valid."""
        _, engine, _, _, task_id = fixture
        with pytest.raises(ToolError) as caught:
            edit_file(ctx, "main.tex", "absent", "x")

        assert "absent" in str(caught.value)
        assert caught.value.retryable is False
        assert _rows(engine, task_id) == []
        assert _steps(engine, task_id) == []

    def test_several_matches_is_refused_naming_the_count(
            self, repeated_ctx, fixture) -> None:
        """Catches a refusal that omits the count: the count is what tells the
        model to choose `replace_all` over more surrounding context."""
        _, engine, _, _, task_id = fixture
        with pytest.raises(ToolError) as caught:
            edit_file(repeated_ctx, "main.tex", "a", "b")

        assert "3 times" in str(caught.value)
        assert "replace_all" in str(caught.value)
        assert caught.value.retryable is False
        assert _rows(engine, task_id) == []

    def test_the_count_comes_from_the_pending_preview_not_the_snapshot(
            self, ctx, fixture) -> None:
        """Catches counting against the snapshot instead of what `stage_edit`
        will actually apply to. `stage_edit` chains off `row.preview_content`
        when a pending row exists; the snapshot here holds no `a` at all, so a
        snapshot-counting implementation reports 0 -- the one number the model
        uses to decide between adding context and passing replace_all."""
        edit_file(ctx, "main.tex", "Hello", "a a")

        with pytest.raises(ToolError) as caught:
            edit_file(ctx, "main.tex", "a", "b")
        assert "2 times" in str(caught.value)

    def test_replace_all_rewrites_every_occurrence(
            self, repeated_ctx, fixture) -> None:
        got = edit_file(repeated_ctx, "main.tex", "a", "b", replace_all=True)

        assert got.replaced == 3
        assert read_file(repeated_ctx, "main.tex").content == "b b b"

    def test_an_overlapping_needle_is_ambiguous(self, overlapping_ctx, fixture) -> None:
        """Catches `str.count`. `aaa` contains `aa` at two positions but
        `str.count` says one, so a counting implementation would pass the
        uniqueness check and `str.replace` would edit the leftmost -- one line
        from where the agent aimed, silently and with no conflict raised."""
        _, engine, _, _, task_id = fixture
        with pytest.raises(ToolError) as caught:
            edit_file(overlapping_ctx, "main.tex", "aa", "b")

        assert "2 times" in str(caught.value)
        assert caught.value.retryable is False
        assert _rows(engine, task_id) == []

    def test_replace_all_reports_the_substitutions_actually_made(
            self, overlapping_ctx) -> None:
        """Catches reporting the overlapping position count as `replaced`.

        `str.replace` substitutes non-overlapping matches, so `aaa` -> `ba` is
        one substitution even though `aa` starts at two positions. The review UI
        reads this number against the content, so the two must agree."""
        got = edit_file(overlapping_ctx, "main.tex", "aa", "b", replace_all=True)

        assert read_file(overlapping_ctx, "main.tex").content == "ba"
        assert got.replaced == 1

    def test_an_empty_old_string_is_refused(self, ctx, fixture) -> None:
        """Catches handling only `NoMatch` and `Ambiguous`. An empty needle is
        refused by the engine with a bare `ReplacementError`, which would
        otherwise escape the tool as something Phase 3 has no branch for."""
        _, engine, _, _, task_id = fixture
        with pytest.raises(ToolError) as caught:
            edit_file(ctx, "main.tex", "", "x")

        assert caught.value.retryable is False
        assert _rows(engine, task_id) == []

    def test_an_uploaded_asset_is_refused(self, ctx, fixture) -> None:
        _, engine, _, _, task_id = fixture
        with pytest.raises(ToolError, match="asset") as caught:
            edit_file(ctx, "fig.png", "x", "y")

        assert caught.value.retryable is False
        assert _rows(engine, task_id) == []

    def test_content_over_the_write_ceiling_is_refused(self, ctx, fixture) -> None:
        """Catches a tool that ignores its caller's settings, and a refusal that
        leaves half a transaction behind."""
        settings, engine, _, _, task_id = fixture
        tiny = settings.model_copy(update={"agent_max_file_bytes": 8})

        with pytest.raises(ToolError, match="8") as caught:
            edit_file(ctx, "main.tex", "Hello", "x" * 100, settings=tiny)

        assert caught.value.retryable is False
        assert _rows(engine, task_id) == []
        assert _steps(engine, task_id) == []


class TestWriteFile:
    def test_stages_a_create_visible_to_a_compile(self, ctx, fixture) -> None:
        """`extra_files` is the channel a create reaches a compile through; an
        entry-keyed resolver can never see it. Read in a fresh session, so this
        also catches a deleted commit."""
        _, engine, _, _, task_id = fixture
        got = write_file(ctx, "chapters/new.tex", "New chapter.")

        with Session(engine) as session:
            assert overlay_creates(session, task_id) == {
                "chapters/new.tex": "New chapter."}
        assert (got.path, got.op, got.preview_lines, got.replaced) == (
            "chapters/new.tex", OP_CREATE, 1, 0)
        assert _steps(engine, task_id) == [
            ("write_file", {"path": "chapters/new.tex", "bytes": 12})]

    def test_an_existing_path_is_refused_and_told_to_edit(self, ctx, fixture) -> None:
        """A whole-document overwrite arriving as a create is the one shape that
        loses a human's work without appearing in a diff. Catches passing
        Phase 1's "already exists" message straight through, which does not name
        the tool the model should have reached for."""
        _, engine, _, _, task_id = fixture
        with pytest.raises(ToolError) as caught:
            write_file(ctx, "main.tex", "clobber")

        assert "edit_file" in str(caught.value)
        assert caught.value.retryable is False
        assert _rows(engine, task_id) == []

    @pytest.mark.parametrize("bad", [
        "../escape.tex", "chapters/../../escape.tex", "/abs.tex", "", "chapters/",
        "latexmkrc", "chapters/.latexmkrc", "texmf.cnf",
    ])
    def test_a_path_outside_the_project_or_run_by_the_toolchain_is_refused(
            self, ctx, fixture, bad) -> None:
        _, engine, _, _, task_id = fixture
        with pytest.raises(ToolError) as caught:
            write_file(ctx, bad, "x")

        assert caught.value.retryable is False
        assert _rows(engine, task_id) == []

    def test_no_delete_move_or_rename_tool_exists(self) -> None:
        """The exclusion is enforced by absence, not by a check. This test is
        the thing that fails if someone adds one."""
        import src.agent.tools as tools

        assert not [n for n in dir(tools)
                    if any(verb in n for verb in
                           ("delete", "remove", "move", "rename"))]


class TestReadingBackAStagedCreate:
    """The seam between the two write tools and the two path-taking tools.

    No test spanned it before, and the gap was a dead end mid-run: `list_files`,
    `outline` and `search` all consult `overlay_creates`, while `read_file` and
    `edit_file` went through `resolve_entry`, which walks `FileEntry` rows only.
    So an agent that wrote a file with a typo in it was shown the file in the
    tree, told it did not exist when it tried to read or fix it, and refused a
    second `write_file` as a duplicate.
    """

    def test_a_staged_create_reads_back(self, ctx) -> None:
        """Catches: `read_file` resolving a path through `FileEntry` rows only,
        which is the shipped bug -- ToolError "No file at 'chapters/new.tex'"
        for a path the agent had just written and `list_files` was showing."""
        write_file(ctx, "chapters/new.tex", "\\section{Intro}\nTypo heer.\n")

        got = read_file(ctx, "chapters/new.tex")
        assert got.content == "\\section{Intro}\nTypo heer.\n"
        # Version 0 is the honest answer: the file has no snapshot because it is
        # not in the project yet. A create reported at the latest version of
        # some other file would make the conflict policy compare against it.
        assert got.version == 0
        assert (got.start_line, got.end_line) == (1, got.total_lines)

    def test_editing_a_staged_create_appends_to_that_create(self, ctx, fixture) -> None:
        """Catches three wrong implementations at once: `edit_file` refusing the
        path (the shipped bug); `edit_file` calling `stage_edit`, which keys on
        a `FileEntry` the create does not have; and staging a SECOND row, which
        the (task_id, path) unique index rejects. Also catches writing only
        `preview_content` and leaving `content` stale -- `content` is what
        accept writes, so the typo would survive acceptance."""
        _, engine, _, _, task_id = fixture
        write_file(ctx, "chapters/new.tex", "\\section{Intro}\nTypo heer.\n")

        fixed = edit_file(ctx, "chapters/new.tex", "Typo heer.", "Typo here.")

        # Still a create, and still exactly one row.
        assert fixed.op == OP_CREATE
        assert _rows(engine, task_id) == [
            ("chapters/new.tex", OP_CREATE, "\\section{Intro}\nTypo here.\n")]
        # `content` is the field accept writes, so it is the one that has to
        # carry the fix; read in a session of our own, so a missing commit shows.
        with Session(engine) as session:
            assert overlay_creates(session, task_id) == {
                "chapters/new.tex": "\\section{Intro}\nTypo here.\n"}
        assert read_file(ctx, "chapters/new.tex").content == (
            "\\section{Intro}\nTypo here.\n")

    def test_a_missing_string_in_a_staged_create_is_refused_not_applied(
            self, ctx, fixture) -> None:
        """Catches a create-edit that writes before it applies: the refusal has
        to leave the staged create exactly as the agent last saw it, or a failed
        fix silently truncates the file it was fixing."""
        _, engine, _, _, task_id = fixture
        write_file(ctx, "chapters/new.tex", "Original.\n")

        with pytest.raises(ToolError, match="does not appear"):
            edit_file(ctx, "chapters/new.tex", "absent", "x")

        assert _rows(engine, task_id) == [
            ("chapters/new.tex", OP_CREATE, "Original.\n")]

    def test_list_files_and_read_file_agree_about_what_exists(self, ctx) -> None:
        """Catches the disagreement itself, independently of either tool's own
        tests: a tree advertising a path no read can reach is worse than a tree
        that omits it, because the agent acts on what it is shown."""
        write_file(ctx, "chapters/new.tex", "Staged.\n")

        listed = [info for info in list_files(ctx) if not info.is_asset]
        assert "chapters/new.tex" in {info.path for info in listed}
        for info in listed:
            got = read_file(ctx, info.path)
            # The size the tree advertises is the number the agent uses to
            # decide whether a read will clear the ceiling, so it has to be the
            # size of what the read returns.
            assert info.size_bytes == len(got.content.encode("utf-8")), info.path
