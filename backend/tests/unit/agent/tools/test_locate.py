"""`locate(page)`: a PDF page number turned back into source positions.

Page numbers do not exist in the source, so there is nothing to search for and
nothing to approximate -- SyncTeX is the index, and these tests pin the two
places a correct-looking implementation goes wrong: which compile it reads, and
how a work-directory path maps back to a project-relative one.
"""
import gzip
from dataclasses import replace
from pathlib import Path

import pytest
from sqlmodel import Session, select

from src.agent.models import AgentStep
from src.agent.tools.base import ToolError
from src.agent.tools.locate import locate, parse_synctex
from src.file_entries.models import FileEntry
from src.file_snapshots.service import create_file_snapshot

SYNCTEX = b"""SyncTeX Version:1
Input:1:/work/main.tex
Input:2:/work/chapters/intro.tex
Content:
{1
[1,10:100,200
h1,12:100,200
]
}
{2
[2,40:100,200
h2,41:100,200
v2,45:100,200
]
}
"""


def _insert_job(fixture, raw: bytes, *, name: str, human: bool = False):
    """A successful compile_jobs row whose synctex holds `raw`, gzipped.

    The column is RELATIVE to compile_output_dir, so this writes the file under
    that root and stores the relative path -- the same shape the worker records.
    A helper storing an absolute path would let an implementation that reads it
    absolutely pass here and fail in production.
    """
    from src.compiles.models import STATUS_SUCCESS, CompileJob

    settings, engine, project_id, _, task_id = fixture
    relative = f"{project_id}/{name}/main.synctex.gz"
    target = Path(settings.compile_output_dir) / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(gzip.compress(raw))
    with Session(engine) as session:
        job = CompileJob(
            project_id=project_id,
            engine="pdflatex",
            status=STATUS_SUCCESS,
            agent_task_id=None if human else task_id,
            synctex_path=relative,
        )
        session.add(job)
        session.commit()
        session.refresh(job)
        return job.id


class TestParseSynctex:
    def test_returns_only_the_requested_page(self) -> None:
        # Catches a parser that ignores page boundaries and returns every record
        # in the file, which would answer every page identically.
        assert parse_synctex(SYNCTEX, 1) == [("/work/main.tex", 10), ("/work/main.tex", 12)]

    def test_maps_tags_to_the_right_input_file(self) -> None:
        # Catches a tag-to-file map keyed by the order Input lines appear rather
        # than by the tag they declare -- indistinguishable on one input file.
        got = parse_synctex(SYNCTEX, 2)
        assert {path for path, _ in got} == {"/work/chapters/intro.tex"}
        assert sorted(line for _, line in got) == [40, 41, 45]

    def test_an_absent_page_is_empty_not_an_error(self) -> None:
        # Catches an implementation that indexes into pages and raises.
        assert parse_synctex(SYNCTEX, 99) == []

    def test_a_truncated_file_does_not_raise(self) -> None:
        # A killed compile leaves a half-written synctex, and a crash here would
        # turn a degraded answer into a failed run. Catches any parser that
        # requires a closing `}` or splits on a trailing section it assumes
        # exists.
        assert parse_synctex(b"SyncTeX Version:1\nInput:1:/work/main.tex\n{1\n", 1) == []


class TestLocate:
    def test_a_missing_task_is_refused(self, ctx) -> None:
        # Catches a wrapper that passes None into the private half.
        with pytest.raises(ToolError):
            locate(replace(ctx, task_id=999_999), 1)

    def test_reports_no_compile_rather_than_an_empty_answer(self, ctx) -> None:
        # B11. Catches collapsing "you have not compiled" into "page 1 has no
        # source": the agent recompiles on the first and gives up on the second.
        got = locate(ctx, 1)
        assert got.positions == []
        assert got.stale is True
        assert "compile" in got.reason.lower()

    def test_resolves_a_page_to_project_relative_paths(self, compiled_ctx) -> None:
        # Catches two things: returning the raw "/work/main.tex" the synctex
        # records, and reading `synctex_path` as an absolute path -- the column
        # is relative to compile_output_dir, so an absolute read raises
        # FileNotFoundError and the answer degrades to "could not be read".
        got = locate(compiled_ctx, 1)
        assert got.positions == [("main.tex", (10, 12))]
        assert got.stale is False
        assert got.reason is None

    def test_a_nested_file_keeps_its_folder(self, compiled_ctx) -> None:
        # Page 2's records carry tag 2, so this catches a tag-to-file map built
        # off the order Input lines appeared rather than the tag they declare --
        # page 1 alone cannot tell those apart. The folder is kept in the
        # answer, which is what makes the path usable as an edit target.
        assert locate(compiled_ctx, 2).positions == [("chapters/intro.tex", (40, 45))]

    def test_an_absent_page_is_not_reported_as_uncompiled(self, compiled_ctx) -> None:
        # The other half of B11: catches an implementation that sets `stale`
        # whenever `positions` is empty, which would send the agent to recompile
        # for a page the document does not have.
        got = locate(compiled_ctx, 99)
        assert got.positions == []
        assert got.stale is False
        assert got.reason is None

    def test_records_one_step(self, compiled_ctx) -> None:
        # Catches a tool that answers but leaves no transcript entry.
        locate(compiled_ctx, 1)
        with compiled_ctx.session() as session:
            steps = session.exec(
                select(AgentStep).where(AgentStep.task_id == compiled_ctx.task_id)
            ).all()
        assert [s.tool_name for s in steps] == ["locate"]

    def test_reads_this_tasks_compile_not_a_humans(self, compiled_ctx, fixture) -> None:
        # A human compile of the same project describes different source, so
        # reading it maps pages to lines that were never typeset together. This
        # human job is NEWER, so an unscoped "latest successful compile" picks
        # it and resolves page 1 to a file the project does not contain.
        _insert_job(
            fixture,
            b"SyncTeX Version:1\nInput:1:/work/other.tex\nContent:\n{1\n[1,99:0,0\n}\n",
            name="human",
            human=True,
        )
        assert locate(compiled_ctx, 1).positions == [("main.tex", (10, 12))]

    def test_flags_stale_when_the_project_changed_after_the_compile(
        self, compiled_ctx, fixture
    ) -> None:
        # Catches never computing staleness at all: the lines are still returned,
        # but they may have moved, and the agent must be told.
        _, engine, _, entry_id, _ = fixture
        with Session(engine) as session:
            create_file_snapshot(session, entry_id, "edited after the compile")
            session.commit()
        got = locate(compiled_ctx, 1)
        assert got.positions
        assert got.stale is True
        assert "changed" in got.reason.lower()

    def test_another_projects_save_does_not_flag_this_run_stale(
        self, compiled_ctx, fixture
    ) -> None:
        # Catches an unscoped "newest snapshot" query: any other project's save
        # would flag this run stale and send the agent to recompile for nothing.
        from src.auth.models import User
        from src.auth.utils import hash_password
        from src.projects.models import Project

        _, engine, _, _, _ = fixture
        with Session(engine) as session:
            user = User(name="Other", email="other@example.com",
                        password_hash=hash_password("password123"))
            session.add(user)
            session.commit()
            session.refresh(user)
            other = Project(name="Other", user_id=user.id)
            session.add(other)
            session.commit()
            session.refresh(other)
            entry = FileEntry(project_id=other.id, name="main.tex", type="file")
            session.add(entry)
            session.commit()
            session.refresh(entry)
            create_file_snapshot(session, entry.id, "a save in someone else's project")
            session.commit()
        assert locate(compiled_ctx, 1).stale is False

    def test_a_workdir_path_must_match_at_a_path_separator(self, ctx, fixture) -> None:
        # Catches an unanchored `endswith`: "/work/agent-1/xmain.tex" ends with
        # "main.tex", so it would resolve to main.tex and map the page to a file
        # that produced none of it.
        _insert_job(
            fixture,
            b"SyncTeX Version:1\nInput:1:/work/agent-1/xmain.tex\n"
            b"Content:\n{1\n[1,7:0,0\n}\n",
            name="anchor",
        )
        assert locate(ctx, 1).positions == []

    def test_a_bare_relative_input_still_resolves(self, ctx, fixture) -> None:
        # latexmk run inside the work directory records "./main.tex", not an
        # absolute path. Catches a mapping that only handles absolute paths.
        _insert_job(
            fixture,
            b"SyncTeX Version:1\nInput:1:./main.tex\nContent:\n{1\n[1,3:0,0\n}\n",
            name="relative",
        )
        assert locate(ctx, 1).positions == [("main.tex", (3, 3))]

    def test_an_unreadable_index_is_reported_not_raised(self, ctx, fixture) -> None:
        # Catches letting OSError out of the tool: a pruned output directory
        # should degrade the answer, not fail the run.
        job_id = _insert_job(fixture, b"x", name="gone")
        settings, engine, project_id, _, _ = fixture
        from src.compiles.models import CompileJob

        with Session(engine) as session:
            relative = session.get(CompileJob, job_id).synctex_path
        (Path(settings.compile_output_dir) / relative).unlink()
        got = locate(ctx, 1)
        assert got.positions == []
        assert got.stale is True
        assert "could not be read" in got.reason
