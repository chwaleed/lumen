"""Gate 2, B17 and B18: the nine tools, composed.

Every tool has unit tests of its own, so a test here that exercises one tool
proves nothing new. Each of these runs two or more and asserts they agree --
`outline` naming a section that `search` can scope to and `read_file` can page,
`edit_file` staging text that `read_file` and `search` then see, `run_compile`
producing the log `read_log` parses and the page index `locate` resolves.

The fixtures come from the unit tree's `conftest.py`, imported rather than
re-derived. `phase-2-test-fixtures.md` makes their numbers part of the contract
and `tests/unit/agent/tools/test_fixtures.py` pins them, so a second definition
here would be a second thing to drift -- and B17's reduction assertion depends
on those exact byte sizes. The helper `_nest_entry` stays copied in that file for
the reason its docstring gives; a *fixture* is a contract and is imported.
"""
from __future__ import annotations

import ast
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest
from sqlmodel import Session, select

from src.agent.models import AgentStep, AgentTask, TASK_QUEUED
from src.agent.tools import (
    edit_file,
    locate,
    outline,
    read_file,
    read_log,
    run_compile,
    search,
    write_file,
)
from src.agent.tools.base import ToolContext
from src.compiles.models import STATUS_FAILURE, STATUS_SUCCESS, CompileJob
from src.compiles.service import work_dir_for_job
from src.compiles.worker import run_once
from src.core.config import Settings
from src.db.session import _engines, get_engine, init_db
from src.file_entries.models import FileEntry
from src.file_snapshots.service import create_file_snapshot, get_latest_file_snapshot

# Imported for pytest to collect, not called directly. `fixture` comes along
# because every other one is built on it.
from tests.unit.agent.tools.conftest import (  # noqa: F401
    big_search_ctx,
    ctx,
    fixture,
    flat_ctx,
    settle_next_job,
)


def _settler(settle_next_job, status: str, **kwargs) -> threading.Thread:
    """Stand in for the compile worker, from another thread.

    `settle_next_job` can only settle a job that already exists and
    `run_compile` blocks from the moment it inserts one, so the settle has to
    land while the call is in flight. Copied from the unit suite's
    `test_compiling.py` rather than imported: it is three lines of test
    plumbing, not a contract.
    """
    def drain() -> None:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if settle_next_job(status, **kwargs) is not None:
                return
            time.sleep(0.01)

    thread = threading.Thread(target=drain, daemon=True)
    thread.start()
    return thread


# --------------------------------------------------------------------------
# B17: outline -> scoped search -> paged read, and what it costs.
# --------------------------------------------------------------------------

def _hit_lines(hits) -> list[int]:
    return [hit.line_number for hit in hits]


def _spent(ctx) -> int:
    """`result_bytes` off the step the last tool call recorded.

    Measured from the TRANSCRIPT rather than recomputed here, which is the
    point: §1.1 sums these rows into `retrieval_tokens`, so a reduction proven
    against a `len(repr(...))` in a test body would be a reduction in a
    quantity that exists nowhere outside this file. Reading the recorded number
    makes B17 double as a check on the instrument it claims to be about.
    """
    with ctx.session() as session:
        last = session.exec(
            select(AgentStep)
            .where(AgentStep.task_id == ctx.task_id)
            .order_by(AgentStep.seq.desc())
        ).first()
        return last.tool_output["result_bytes"]


class TestTwoStageRetrieval:
    """§4.2's retrieval path, on the five-chapter fixture.

    `widget` appears ~40 times across four chapters and exactly three times
    inside `chapters/three.tex`'s one section, which is what makes the contrast
    between a scoped and an unscoped search measurable rather than rhetorical.
    """

    def test_b17_the_path_reaches_the_passage(self, big_search_ctx) -> None:
        skeleton = outline(big_search_ctx)
        assert skeleton.has_sectioning is True

        # Coarse: pick the section off the outline, the way a reader uses a
        # contents page. The heading is `Widgets`, capitalised, so the
        # lowercase search below does not match it.
        target = next(h for h in skeleton.headings if "Widgets" in h[3])
        path, line = target[0], target[1]
        assert (path, line) == ("chapters/three.tex", 1)

        wide = search(big_search_ctx, "widget")
        narrow = search(big_search_ctx, "widget", scope=(path, line))

        # Fine: the section's three hits, out of the project's forty-two.
        assert len(wide.hits) >= 20
        assert len(narrow.hits) == 3
        assert {hit.path for hit in narrow.hits} == {path}

        first = narrow.hits[0]
        passage = read_file(big_search_ctx, first.path,
                            offset=max(1, first.line_number - 2), limit=5)
        assert "widget" in passage.content
        # The passage brackets the hit rather than merely containing the word
        # somewhere: a read_file that ignored `offset` would still pass the
        # line above, because every chapter mentions a widget.
        assert passage.start_line <= first.line_number <= passage.end_line

    def test_b17_and_costs_a_fraction_of_reading_the_chapters(self, big_search_ctx) -> None:
        """The reduction is the claim, so it is asserted and not assumed.

        Context is resent every iteration, so bytes saved on iteration 3 are
        still saved on iteration 25.
        """
        skeleton = outline(big_search_ctx)
        outline_bytes = _spent(big_search_ctx)
        target = next(h for h in skeleton.headings if "Widgets" in h[3])
        narrow = search(big_search_ctx, "widget", scope=(target[0], target[1]))
        narrow_bytes = _spent(big_search_ctx)
        read_file(big_search_ctx, narrow.hits[0].path,
                  offset=max(1, narrow.hits[0].line_number - 2), limit=5)
        passage_bytes = _spent(big_search_ctx)

        whole = 0
        for p in ("chapters/one.tex", "chapters/two.tex", "chapters/three.tex"):
            read_file(big_search_ctx, p)
            whole += _spent(big_search_ctx)

        # Measured: 1,436 bytes spent against a 7,819 budget (23,457 / 3).
        spent = outline_bytes + narrow_bytes + passage_bytes
        assert spent < whole / 3

        # The same budget spent WITHOUT scoping, because `spent < whole / 3`
        # does not discriminate on its own: an unscoped search costs 6,348
        # bytes against that 7,819, so an implementation that ignored `scope`
        # entirely would pass the assertion above. That is the shape of test
        # this project keeps catching -- green for a reason that is not the
        # claim. The claim is the RATIO, so it is asserted directly: scoping is
        # what makes the fine stage cheap, and it has to earn the same factor
        # of three against the thing it replaces.
        #
        # IT STILL DOES NOT PIN THE SPAN. Both sides carry the same outline and
        # passage bytes, so this reduces to a hit-count ratio in a byte-budget
        # costume, and it would also hold for a `scope` that filtered by path
        # and ignored `section_range` entirely. What pins the span is
        # `len(narrow.hits) == 3` in the sibling test above. B17 is proven by
        # the PAIR of tests; neither half proves it alone.
        search(big_search_ctx, "widget")
        flat_spent = outline_bytes + _spent(big_search_ctx) + passage_bytes
        assert spent < flat_spent / 3


# --------------------------------------------------------------------------
# §4.2's three degradation rows, each asserted rather than assumed.
# --------------------------------------------------------------------------

class TestDegradation:
    def test_sectioned_with_labels_keeps_the_label_signal(self, big_search_ctx) -> None:
        """Row 1: a labelled section, built from the unlabelled one.

        The labelled chapter is `chapters/three.tex` with one `\\label` line
        inserted, staged through `write_file` -- so the comparison between the
        two rows is exact rather than approximate, and the outline and search
        both have to read through the overlay to see it at all.
        """
        source = read_file(big_search_ctx, "chapters/three.tex").content
        head, body = source.split("\n", 1)
        write_file(big_search_ctx, "chapters/labelled.tex",
                   f"{head}\n\\label{{sec:widgets}}\n{body}")

        skeleton = outline(big_search_ctx)
        labelled = next(h for h in skeleton.headings
                        if h[0] == "chapters/labelled.tex")
        unlabelled = next(h for h in skeleton.headings
                          if h[0] == "chapters/three.tex")
        assert labelled[3] == unlabelled[3] == "Widgets"
        assert labelled[4] == "sec:widgets"
        # The label belongs to the heading above it and to nothing else: the
        # unlabelled section must not inherit the one two files away.
        assert unlabelled[4] is None

        with_label = search(big_search_ctx, "widget",
                            scope=(labelled[0], labelled[1]))
        without = search(big_search_ctx, "widget",
                         scope=(unlabelled[0], unlabelled[1]))

        # Same hits, plus the label itself -- `sec:widgets` contains the term,
        # and it sorts FIRST because a name the author chose outranks prose
        # about it. That is the only difference the label makes.
        assert with_label.hits[0].where == "label"
        assert with_label.hits[0].line_number == 2
        assert [h.where for h in with_label.hits[1:]] == [h.where for h in without.hits]
        # One line was inserted, so every body hit moved down exactly one.
        assert _hit_lines(with_label.hits)[1:] == [n + 1 for n in _hit_lines(without.hits)]
        assert all(hit.where != "label" for hit in without.hits)

    def test_sectioned_without_labels_still_finds_the_same_hits(
        self, big_search_ctx,
    ) -> None:
        """Row 2, stated on its own terms: no label anywhere, no functional loss."""
        skeleton = outline(big_search_ctx)
        assert skeleton.has_sectioning is True
        assert [h[4] for h in skeleton.headings] == [None]

        target = skeleton.headings[0]
        hits = search(big_search_ctx, "widget", scope=(target[0], target[1])).hits
        assert len(hits) == 3
        # Ordering falls back to document order within one rank, which is the
        # degradation: the hits are the same three either way.
        assert _hit_lines(hits) == sorted(_hit_lines(hits))

    def test_no_sectioning_falls_back_to_flat_search(self, flat_ctx) -> None:
        """Row 3, the one that matters most.

        An empty outline must mean "fall back", never "not found": an agent
        that conflates the two stops looking. So the same term the outline
        cannot help with is then found by a flat search.
        """
        skeleton = outline(flat_ctx)
        assert skeleton.has_sectioning is False
        assert skeleton.headings == []

        everywhere = search(flat_ctx, "[Pp]rose")
        # The term is there, in several files -- the document is unsectioned,
        # not empty. This is the assertion that separates the two answers.
        assert len({hit.path for hit in everywhere.hits}) >= 3

        # Scoped by file, which is the documented fallback for this shape.
        by_file = search(flat_ctx, "[Pp]rose", path_glob="main.tex")
        assert {hit.path for hit in by_file.hits} == {"main.tex"}
        assert len(by_file.hits) < len(everywhere.hits)

        # And by a line range, the shape `locate` hands back, since there is no
        # heading to scope to in a document like this one.
        span = search(flat_ctx, "[Pp]rose", scope=("main.tex", (2, 2)))
        assert _hit_lines(span.hits) == [2]

        passage = read_file(flat_ctx, by_file.hits[0].path,
                            offset=by_file.hits[0].line_number, limit=1)
        assert re.search("[Pp]rose", passage.content)


# --------------------------------------------------------------------------
# The write loop: stage, see it, compile it, read the fallout.
# --------------------------------------------------------------------------

def test_the_write_loop_closes(ctx, settle_next_job) -> None:
    """edit_file -> read_file -> search -> run_compile -> read_log.

    No unit test spans this, and Phase 3's graph is only this loop with a model
    choosing the arguments. The compile here is settled by a stand-in worker
    rather than a container, so what it proves is the queueing half: the real
    PDF and real diagnostics are the `texlive` test below.
    """
    staged = edit_file(ctx, "main.tex", "Hello world", "Goodbye world")
    assert (staged.replaced, staged.path) == (1, "main.tex")

    # The agent must see its own work, through two different tools.
    assert read_file(ctx, "main.tex").content == "Goodbye world"
    found = search(ctx, "Goodbye", path_glob="main.tex")
    assert [(h.path, h.line_number) for h in found.hits] == [("main.tex", 1)]
    # And must not still see what it replaced, or it edits the same line twice.
    assert search(ctx, "Hello", path_glob="main.tex").hits == []
    # The project itself never moved: that is what makes a run abortable.
    with ctx.session() as session:
        entry = session.exec(
            select(FileEntry).where(FileEntry.project_id == ctx.project_id,
                                    FileEntry.name == "main.tex")
        ).first()
        assert get_latest_file_snapshot(session, entry.id).content == "Hello world"

    _settler(settle_next_job, STATUS_SUCCESS, error_count=0)
    outcome = run_compile(ctx)

    assert outcome.status == STATUS_SUCCESS
    with ctx.session() as session:
        job = session.get(CompileJob, outcome.job_id)
        # The job carries the task, which is the only thing that makes the
        # staged text reach the compile -- and makes it reach nothing else.
        assert job.agent_task_id == ctx.task_id
        assert work_dir_for_job(ctx.settings, job).name == f"agent-{ctx.task_id}"
        assert session.get(AgentTask, ctx.task_id).compiles_used == 1

    # Nothing wrote a log, and that is an empty list rather than an error: an
    # agent asking for diagnostics too early has made a sequencing mistake, not
    # hit a failure, and a raise here would end a run that could continue.
    assert read_log(ctx) == []


# --------------------------------------------------------------------------
# B18: nothing in the agent package can reach a model or the network.
# --------------------------------------------------------------------------

# Every way out of this process, by the top-level module that provides it.
# `urllib` covers urllib.request, `http` covers http.client, and `importlib` is
# in here because `import_module("httpx")` is the one bypass a module-name check
# cannot otherwise see. Nothing under src/agent/ has a use for any of them.
_NO_MODEL = ("anthropic", "openai", "cohere", "mistralai", "google", "transformers",
             "tiktoken", "langchain", "litellm")
_NO_NETWORK = ("httpx", "httpx2", "requests", "aiohttp", "urllib", "urllib3",
               "http", "socket", "ssl", "ftplib", "smtplib", "telnetlib",
               "websockets", "websocket", "xmlrpc", "boto3", "botocore",
               "paramiko", "importlib")
FORBIDDEN_IMPORTS = frozenset(_NO_MODEL + _NO_NETWORK)

# Phase 3 gives the package exactly ONE door to a model, and this is it. The
# invariant is narrowed rather than dropped, because the half that still earns
# its keep is the tools: all nine stay model-free and network-free, which is
# what lets the whole tool surface be tested without an API key.
#
# Scoped to the model names only. `_NO_NETWORK` stays forbidden even here --
# the SDK owns the transport, so this file has no business naming httpx,
# socket or urllib, and a hand-rolled request in the one exempted module is
# precisely what the exemption must not be allowed to hide.
MODEL_BOUNDARY = Path("graph/model.py")


def _imported_roots(source: str) -> set[str]:
    """The top-level module of every import in `source`."""
    roots: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        # `level == 0` because a relative import cannot leave the package.
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            roots.add(node.module.split(".")[0])
    return roots


def test_b18_the_agent_package_names_no_model_and_no_http_client() -> None:
    """B18 as a test, because an invariant nobody runs decays.

    Matched on the IMPORT SURFACE rather than on text, and that is the fix for
    a test that could not fail as named. It used to grep three literals,
    `anthropic|httpx|requests`, so a tool reaching the network through
    `urllib.request`, `http.client`, `aiohttp`, `socket` or a model through
    `openai` passed clean -- while the word "requests" in a comment failed it.
    An import is how a module gets into this package, so parsing the imports is
    both wider and free of false positives.
    """
    root = Path(__file__).resolve().parents[3] / "src" / "agent"
    offenders = []
    for path in root.rglob("*.py"):
        relative = path.relative_to(root)
        # The boundary module may name the SDK; it may still not name a
        # transport, so only the model names are waived for it.
        forbidden = (FORBIDDEN_IMPORTS - frozenset(_NO_MODEL)
                     if relative == MODEL_BOUNDARY else FORBIDDEN_IMPORTS)
        offenders += [f"{relative}: {name}"
                      for name in _imported_roots(path.read_text()) & forbidden]
    assert sorted(offenders) == []


def test_the_model_boundary_is_exactly_one_file() -> None:
    """The exemption above is only worth having if it stays a single door.

    Two failures this catches, and the empty-list assertion above catches
    neither. If a second module starts importing the SDK the waiver does not
    cover it, so that is already a failure -- but if `graph/model.py` is
    renamed or the client moves, the waiver silently covers a file that no
    longer needs it and the package gains an unasserted door. So assert both
    directions: the boundary imports the SDK, and nothing else does.
    """
    root = Path(__file__).resolve().parents[3] / "src" / "agent"
    importers = sorted(
        str(path.relative_to(root))
        for path in root.rglob("*.py")
        if _imported_roots(path.read_text()) & frozenset(_NO_MODEL)
    )
    assert importers == [str(MODEL_BOUNDARY)]


def test_b18s_own_pattern_catches_what_it_claims_to() -> None:
    """The test above asserts an empty list, so it is green when it is looking
    at nothing at all -- a wrong `root`, a typo in the glob, a parser returning
    the empty set. This drives the same two functions over source that MUST be
    rejected, which is what makes the empty list above mean something."""
    assert _imported_roots("import urllib.request\n") == {"urllib"}
    assert _imported_roots("from http.client import HTTPSConnection\n") == {"http"}
    assert _imported_roots("import anthropic as a, json\n") == {"anthropic", "json"}
    # A relative import stays inside the package and must not be reported.
    assert _imported_roots("from .overlay import stage_edit\n") == set()
    # And the old pattern's false positive is now impossible.
    assert _imported_roots("# requests are not made here\nimport json\n") == {"json"}

    for bad in ("import httpx", "import socket", "from openai import OpenAI",
                "import importlib", "from urllib.request import urlopen"):
        assert _imported_roots(bad) & FORBIDDEN_IMPORTS, bad


# --------------------------------------------------------------------------
# The same loop against a real container: a staged edit becomes a real PDF,
# and its log and page index come back through the tools.
# --------------------------------------------------------------------------

DOC = r"""\documentclass{article}
\begin{document}
Hello world
\end{document}
"""


def _pdf_text(pdf: Path) -> str:
    out = subprocess.run(["pdftotext", str(pdf), "-"], capture_output=True, text=True)
    return out.stdout


@pytest.fixture()
def real_ctx(tmp_path: Path):
    """A task over a one-file project, with real compile directories.

    Its own fixture rather than the unit tree's `ctx`: that project carries an
    uploaded `fig.png`, and materialising it would have the compile fetch the
    asset from S3. The work root is not under /tmp because a Snap-confined
    Docker mounts /tmp binds empty, which would leave the test asserting
    against a document that never compiled.
    """
    from src.auth.models import User
    from src.auth.utils import hash_password
    from src.projects.models import Project

    work_root = Path.home() / ".lumen-test" / "agent-roundtrip"
    if work_root.exists():
        shutil.rmtree(work_root)
    work_root.mkdir(parents=True)

    url = f"sqlite:///{(tmp_path / 'b17.db').as_posix()}"
    settings = Settings(
        database_url=url,
        compile_work_dir=str(work_root / "work"),
        compile_output_dir=str(work_root / "out"),
        compile_cache_dir=str(work_root / "cache"),
        # Snap's Docker cannot exec with no-new-privileges, and it is the host
        # that needs the compile, not the assertion.
        compile_security_opt="",
    )
    init_db(settings)
    engine = get_engine(settings)
    with Session(engine) as session:
        user = User(name="O", email="roundtrip@example.com",
                    password_hash=hash_password("password123"))
        session.add(user); session.commit(); session.refresh(user)
        project = Project(name="P", user_id=user.id)
        session.add(project); session.commit(); session.refresh(project)
        entry = FileEntry(project_id=project.id, name="main.tex", type="file")
        session.add(entry); session.commit(); session.refresh(entry)
        create_file_snapshot(session, entry.id, DOC)
        task = AgentTask(project_id=project.id, user_id=user.id, prompt="p",
                         mode="review", status=TASK_QUEUED, max_iterations=25,
                         max_compiles=20, max_tokens=2_000_000)
        session.add(task); session.commit(); session.refresh(task)
        context = ToolContext(
            task_id=task.id, project_id=project.id, user_id=user.id,
            session_factory=lambda: Session(engine), settings=settings,
        )
        yield context, engine, entry.id, project.id

    _engines.pop(url, None)
    engine.dispose()


def _worker(settings: Settings) -> threading.Thread:
    """The compile worker, from a thread, for one job.

    `run_compile` polls for the row it inserted itself, so the thing that
    settles that row has to run while the call is in flight. This is the real
    worker loop body rather than a stand-in, which is what makes the PDF real.
    """
    def drain() -> None:
        deadline = time.monotonic() + 240
        while time.monotonic() < deadline:
            if run_once(settings) is not None:
                return
            time.sleep(0.05)

    thread = threading.Thread(target=drain, daemon=True)
    thread.start()
    return thread


@pytest.mark.texlive
def test_the_write_loop_reaches_a_real_pdf_and_reads_its_own_diagnostics(
    real_ctx,
) -> None:
    """The whole loop, with a container doing the compiling.

    Six tools agreeing: `edit_file` stages, `read_file` and `search` see it,
    `run_compile` typesets it, `locate` maps the printed page back to the line
    that produced it, and `read_log` reads the errors a second edit introduces.
    """
    ctx, engine, entry_id, project_id = real_ctx

    edit_file(ctx, "main.tex", "Hello world", "Goodbye world")
    assert "Goodbye world" in read_file(ctx, "main.tex").content
    assert _hit_lines(search(ctx, "Goodbye", path_glob="main.tex").hits) == [3]

    _worker(ctx.settings)
    outcome = run_compile(ctx)

    with Session(engine) as session:
        job = session.get(CompileJob, outcome.job_id)
        assert job.status == STATUS_SUCCESS, job.failure_reason
        # The staged text typeset. Nothing but the overlay could have put it
        # in a PDF: the project's own snapshot still says otherwise.
        assert "Goodbye world" in _pdf_text(
            Path(ctx.settings.compile_output_dir) / job.pdf_path)
        assert get_latest_file_snapshot(session, entry_id).content == DOC
        # And it compiled where a human's compile would not look, so pressing
        # Compile during a review cannot collide with it.
        assert work_dir_for_job(ctx.settings, job).exists()
        assert not (Path(ctx.settings.compile_work_dir) / str(project_id)).exists()

    # Page back to source, through a real synctex rather than a fixture one --
    # which is also the only place the `work/agent-<id>/` prefix gets mapped
    # back to a project-relative path for real.
    where = locate(ctx, 1)
    assert where.stale is False
    spans = dict(where.positions)
    assert "main.tex" in spans, where.positions
    start, end = spans["main.tex"]
    assert start <= 3 <= end
    assert "Goodbye world" in read_file(ctx, "main.tex", offset=start,
                                       limit=end - start + 1).content

    # Now break it, and read the breakage back as diagnostics.
    edit_file(ctx, "main.tex", "Goodbye world", "Goodbye \\nosuchmacro world")
    _worker(ctx.settings)
    broken = run_compile(ctx)
    assert broken.status == STATUS_FAILURE

    diagnostics = read_log(ctx)
    assert diagnostics, "a failed compile must give the agent something to act on"
    first = diagnostics[0]
    assert "Undefined control sequence" in first.message
    # Actionable, which means a position in the file the agent itself staged --
    # the line the edit above landed on, read out of a log TeX wrote, not out of
    # anything this test told it.
    assert first.line == 3
    assert "nosuchmacro" in (first.context or "")
    # Records, not log text: the banner pdfTeX writes at the top of every log is
    # the cheapest proof that nothing handed back the file itself.
    assert "pdfTeX" not in repr(diagnostics)
