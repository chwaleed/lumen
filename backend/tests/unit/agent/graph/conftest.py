"""The shared harness every Phase 3 graph test is written against.

Both halves live here -- the stub model AND the database fixtures -- because
pytest conftest scoping is per-directory: nothing in
`tests/unit/agent/tools/conftest.py` is visible from this directory, so the
`fixture` / `ctx` / `settle_next_job` chain has to be rebuilt rather than
imported. Written once, here, so the tasks that use it cannot each invent a
slightly different `graph_ctx` and then disagree about what a run started from.

Like `tools/conftest.py`, every fixture builds its OWN file-backed SQLite
engine through `init_db` and pops it from `_engines` on teardown, and carries
its OWN `Settings`, so a test can tighten one ceiling without a process-wide
monkeypatch -- `get_settings` is lru_cached, so a patched environment would
never reach it.

The plain functions here (`task_with`, `steps_for`, `run_graph`, ...) are
imported by test modules rather than taken as fixtures:

    from tests.unit.agent.graph.conftest import steps_for, stub_response
"""
from __future__ import annotations

import gzip
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy.engine import Engine
from sqlmodel import Session, select

from src.agent.models import TASK_QUEUED, AgentStep, AgentTask
from src.agent.tools.base import ToolContext
from src.core.config import Settings
from src.db.session import _engines, get_engine, init_db
from src.file_entries.models import FileEntry
from src.file_snapshots.service import create_file_snapshot

# ---------------------------------------------------------------------------
# The stub model.
# ---------------------------------------------------------------------------

# Blocks and responses are plain objects with `.type` and the fields that type
# carries, duck-typed against what the wrapper reads. Deliberately NOT
# anthropic's own pydantic models: building them here would make these tests
# assert the SDK's validation rather than our handling, and an SDK upgrade
# would then fail tests that have nothing to do with the change.
StubResponse = SimpleNamespace


def _block(**fields) -> SimpleNamespace:
    """One response content block, shaped like the SDK's.

    `model_dump` is the point. The real block models are pydantic, and
    `model.py:_block` calls `model_dump()` to turn an assistant turn's blocks
    into dicts it may safely add `cache_control` to -- falling through to
    `return block` for anything that has no such method. A stub block without
    it therefore travelled back out as an OBJECT while production sent a dict,
    so any test reading the built request's assistant blocks as dicts raised
    AttributeError. The stub mimics the SDK rather than `_block` loosening to
    accept objects: a pass-through that cannot be marked is a cache miss, and
    production code should not learn to tolerate it.
    """
    return SimpleNamespace(model_dump=lambda: dict(fields), **fields)


def stub_response(
    *,
    text: str | None = None,
    tool_calls: list[tuple[str, dict]] = (),
    stop_reason: str | None = None,
    stop_details: object = None,
    thinking: bool = False,
    input_tokens: int = 0,
    cache_creation_input_tokens: int = 0,
    cache_read_input_tokens: int = 0,
    output_tokens: int = 0,
) -> StubResponse:
    """One scripted Messages response.

    `thinking=True` gives a thinking block whose text is EMPTY, because
    `thinking.display` defaults to "omitted" on Opus 5: the block still
    arrives, carrying no prose. A prose-filled block is a shape production
    never returns, so a filter that drops empty thinking would pass against it
    and then drop every real one.

    `stop_reason` DERIVES from `tool_calls` unless you pass one: a response
    carrying tool_use blocks gets "tool_use", everything else "end_turn". It
    is not defaulted to "end_turn", because `tool_calls=[...]` with
    "end_turn" is a response the API never returns, and the failure it causes
    is silent and misattributed -- the graph reads end_turn, routes to
    finalise, and a test meant to exercise `act` passes having tested the exit
    path. Pass `stop_reason` explicitly only to build a shape deliberately,
    such as a refusal.

    `stop_details` stays None even when `stop_reason="refusal"`, because the
    API populates it only on a refusal and may leave it null even then. Branch
    on `stop_reason`; never on the truthiness of `stop_details`.

    The usage names are the API's, not the step row's: the API returns
    `cache_creation_input_tokens` / `cache_read_input_tokens` and the columns
    are called `cache_creation_tokens` / `cache_read_tokens`. The names differ
    by `_input`, and mapping the wrong pair reads as zero cache activity for
    ever with no error -- so the stub keeps the API spelling and the mapping
    stays something a test can catch.
    """
    if stop_reason is None:
        stop_reason = "tool_use" if tool_calls else "end_turn"
    content = []
    if thinking:
        content.append(_block(
            type="thinking", thinking="", signature="stub-signature"))
    if text is not None:
        content.append(_block(type="text", text=text))
    for index, (name, arguments) in enumerate(tool_calls, start=1):
        content.append(_block(
            type="tool_use", id=f"toolu_stub_{index}", name=name, input=arguments))
    return StubResponse(
        id="msg_stub",
        type="message",
        role="assistant",
        model="claude-opus-5",
        content=content,
        stop_reason=stop_reason,
        stop_details=stop_details,
        usage=SimpleNamespace(
            input_tokens=input_tokens,
            cache_creation_input_tokens=cache_creation_input_tokens,
            cache_read_input_tokens=cache_read_input_tokens,
            output_tokens=output_tokens,
        ),
    )


def never_stops(count: int = 60) -> list[StubResponse]:
    """`count` responses that each ask for one more tool call and never finish.

    For the brakes: a model that always wants another tool is the only way to
    reach a ceiling, since every other script ends by returning text.

    It CYCLES three distinct tools rather than repeating one, because a repeat
    would be stopped by the no-progress detector instead of by the ceiling
    under test -- `repeated_calls` fires on four identical consecutive calls
    and `alternating` on two tools cycling for six, so a period of three trips
    neither. The count is generous on purpose: `StubModel` raises when its
    script runs out, and that exception would be caught by `run_task` and
    reported as a halt, turning "the graph looped further than expected" into
    a passing test.
    """
    cycle = [("read_file", {"path": "main.tex"}), ("outline", {}), ("list_files", {})]
    return [stub_response(tool_calls=[cycle[index % len(cycle)]])
            for index in range(count)]


class StubModel:
    """Scripted responses, and a record of every request it was handed.

    Shaped like the client the wrapper calls, which is
    `client.beta.messages.create(...)` -- the compaction beta requires the beta
    namespace. A stub exposing only `create` raises AttributeError on `.beta`,
    so the attribute chain is part of the contract, not an accident.

    An unscripted call RAISES rather than returning a default. A stub that
    invents a response when the script runs out turns "the graph looped once
    more than we expected" into a passing test.
    """

    def __init__(self, responses: list[StubResponse]) -> None:
        self._responses = list(responses)
        # The kwargs of each create(), so a test can assert on what was sent --
        # cache_control placement, max_tokens headroom, the compaction betas.
        # Without this record those tests would have nothing but the stub's own
        # return values to look at, which prove nothing about the request.
        self.calls: list[dict] = []
        self.beta = SimpleNamespace(messages=self)

    def create(self, **kwargs) -> StubResponse:
        self.calls.append(kwargs)
        if not self._responses:
            raise AssertionError(
                f"The stub was called {len(self.calls)} times but only "
                f"{len(self.calls) - 1} responses were scripted. The graph "
                f"looped further than the test expected."
            )
        return self._responses.pop(0)


# ---------------------------------------------------------------------------
# Settings.
# ---------------------------------------------------------------------------

def keyless_settings(**overrides) -> Settings:
    """A Settings with no model key, built so the absence is real.

    Not `env -u ANTHROPIC_API_KEY`: `Settings` reads `env_file=(BACKEND_DIR /
    ".env", REPO_ROOT / ".env")` whether or not the variable is in the
    environment, so .env supplies the key regardless and that form is a green
    test asserting nothing. Not `_env_file=None` alone either -- s3_bucket_name
    and s3_region are required with no defaults and live only in .env, so they
    have to be passed.
    """
    return Settings(_env_file=None, anthropic_api_key=None,
                    s3_bucket_name="test", s3_region="test",
                    jwt_secret_key="test", **overrides)


# ---------------------------------------------------------------------------
# The database harness.
# ---------------------------------------------------------------------------

# Page 1 maps into main.tex and page 2 into chapters/intro.tex, so `locate` has
# two distinct pages to resolve and a wrong tag-to-file map shows up as the
# wrong file rather than as no answer.
_SYNCTEX = b"""SyncTeX Version:1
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

# A WARNING and not an error, because the compile below has to have SUCCEEDED
# for `locate` to read its page index at all -- `_last_agent_compile` filters
# on STATUS_SUCCESS. One diagnostic rather than none, though: an empty list is
# also what a missing log produces, and the two must not be indistinguishable
# in the fixture every graph test starts from.
_LOG = r"""This is pdfTeX, Version 3.141592653-2.6-1.40.25
Overfull \hbox (12.34pt too wide) in paragraph at lines 2--3
Output written on main.pdf (1 page).
"""

_MAIN = "\\section{Intro}\nThe opening paragraph of the document.\n"


@pytest.fixture()
def graph_ctx(tmp_path: Path):
    """(ToolContext, Engine, task_id) for one QUEUED run that has done nothing.

    Nothing compiled, nothing staged, every counter zero -- which is the state
    a run actually starts from, and the only state a test of a ceiling or a
    counter can reason about. For `locate` and `read_log`, which answer from
    the last compile, take `compiled_graph_ctx` instead: it layers one settled
    compile on top of this.
    """
    from src.auth.models import User
    from src.auth.utils import hash_password
    from src.projects.models import Project

    url = f"sqlite:///{(tmp_path / 'graph.db').as_posix()}"
    settings = Settings(
        database_url=url,
        compile_output_dir=str(tmp_path / "out"),
        compile_work_dir=str(tmp_path / "work"),
    )
    (tmp_path / "out").mkdir(exist_ok=True)
    (tmp_path / "work").mkdir(exist_ok=True)
    init_db(settings)
    engine = get_engine(settings)

    with Session(engine) as session:
        user = User(name="G", email="graph@example.com",
                    password_hash=hash_password("password123"))
        session.add(user)
        session.commit()
        session.refresh(user)
        project = Project(name="P", user_id=user.id)
        session.add(project)
        session.commit()
        session.refresh(project)

        main = FileEntry(project_id=project.id, name="main.tex", type="file")
        session.add(main)
        session.commit()
        session.refresh(main)
        create_file_snapshot(session, main.id, _MAIN)

        chapters = FileEntry(project_id=project.id, name="chapters", type="folder")
        session.add(chapters)
        session.commit()
        session.refresh(chapters)
        intro = FileEntry(project_id=project.id, name="intro.tex", type="file",
                          parent_id=chapters.id)
        session.add(intro)
        session.commit()
        session.refresh(intro)
        create_file_snapshot(session, intro.id, "The first chapter.\n")

        task = AgentTask(project_id=project.id, user_id=user.id,
                         prompt="Fix the undefined control sequence.",
                         mode="review", status=TASK_QUEUED,
                         max_iterations=settings.agent_max_iterations,
                         max_compiles=settings.agent_max_compiles,
                         max_tokens=settings.agent_max_tokens)
        session.add(task)
        session.commit()
        session.refresh(task)
        task_id = task.id

        ctx = ToolContext(
            task_id=task_id,
            project_id=project.id,
            user_id=user.id,
            # A factory, not this session: it is closed by the time a tool runs.
            session_factory=lambda: Session(engine),
            settings=settings,
        )

    yield ctx, engine, task_id

    _engines.pop(url, None)
    engine.dispose()


@pytest.fixture()
def compiled_graph_ctx(graph_ctx):
    """`graph_ctx` plus ONE settled, successful compile of this task.

    One job and not two, carrying both the log and the page index, because that
    is what a real compile leaves -- and because a second fixture job would
    make `count_compile_jobs` start at two and quietly weaken every test that
    counts compiles. `compiles_used` is moved with it, so the task row and the
    job table agree.
    """
    from src.compiles.models import STATUS_SUCCESS, CompileJob

    ctx, engine, task_id = graph_ctx
    settings = ctx.settings
    # Both paths are RELATIVE to compile_output_dir, which is what the column
    # holds and what `output_path` resolves; an absolute path here would let a
    # tool pass while reading it the wrong way.
    base = Path(settings.compile_output_dir) / str(ctx.project_id) / "agent"
    base.mkdir(parents=True, exist_ok=True)
    (base / "main.synctex.gz").write_bytes(gzip.compress(_SYNCTEX))
    (base / "main.log").write_bytes(_LOG.encode("utf-8"))

    with Session(engine) as session:
        session.add(CompileJob(
            project_id=ctx.project_id, engine="pdflatex", status=STATUS_SUCCESS,
            agent_task_id=task_id, error_count=0, duration_ms=1234,
            synctex_path=f"{ctx.project_id}/agent/main.synctex.gz",
            log_path=f"{ctx.project_id}/agent/main.log",
        ))
        task = session.get(AgentTask, task_id)
        task.compiles_used = 1
        session.add(task)
        session.commit()

    return ctx, engine, task_id


def task_with(session: Session, **overrides) -> AgentTask:
    """The run's task row with `overrides` applied -- ceilings per test.

    Mutates the one task `graph_ctx` created rather than inserting a second,
    because the partial unique index allows exactly one ACTIVE task per
    project: a second queued row passes on SQLite and fails on Postgres, so
    inserting would make these tests green on the backend nobody ships.
    """
    task = session.exec(select(AgentTask)).one()
    for name, value in overrides.items():
        setattr(task, name, value)
    session.add(task)
    session.commit()
    session.refresh(task)
    return task


def steps_for(session: Session, task_id: int) -> list[AgentStep]:
    """Every transcript row for this task, in transcript order."""
    return list(session.exec(
        select(AgentStep).where(AgentStep.task_id == task_id).order_by(AgentStep.seq)
    ).all())


def tool_steps_for(session: Session, task_id: int) -> list[AgentStep]:
    """Only the rows a tool wrote. Model turns have `tool_name` NULL."""
    return [step for step in steps_for(session, task_id) if step.tool_name is not None]


def count_compile_jobs(session: Session, task_id: int) -> int:
    """How many compiles this run has queued, settled or not.

    Counted off CompileJob rather than `task.compiles_used`, so a test can tell
    a budget that was spent from a job that was actually inserted.
    """
    from src.compiles.models import CompileJob

    return len(session.exec(
        select(CompileJob).where(CompileJob.agent_task_id == task_id)
    ).all())


def settle_next_job(engine: Engine, status: str, *, error_count: int = 0,
                    duration_ms: int = 1234) -> threading.Thread:
    """Stand in for the compile worker, from another thread.

    `run_compile` blocks from the moment it inserts a job, so the settle has to
    happen while the call is in flight -- which is exactly what a worker does.
    Returns the thread so a test can join it.
    """
    from src.compiles.models import STATUS_QUEUED, CompileJob

    def drain() -> None:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            with Session(engine) as session:
                job = session.exec(
                    select(CompileJob)
                    .where(CompileJob.status == STATUS_QUEUED)
                    .order_by(CompileJob.created_at, CompileJob.id)
                ).first()
                if job is not None:
                    job.status = status
                    job.error_count = error_count
                    job.duration_ms = duration_ms
                    session.add(job)
                    session.commit()
                    return
            time.sleep(0.01)

    thread = threading.Thread(target=drain, daemon=True)
    thread.start()
    return thread


def run_graph(stub: StubModel, ctx: ToolContext) -> AgentTask:
    """Run the agent graph against `stub` and return the task row it left.

    The import is deliberately lazy and deliberately the ONLY reference to the
    graph's entrypoint in the harness: the graph is a later task in this phase,
    while the nine tasks written against this file need the name `run_graph`
    fixed now. When the graph lands, this one line is what has to agree with
    it.

    `run_task(task_id, client, ctx)` is the signature the plan specifies, so it
    is the one named here. The harness does not get to pick it -- a guessed
    name costs the graph task either a rename or a silent divergence from the
    document nine tasks were written against.
    """
    from src.agent.graph import run_task

    run_task(ctx.task_id, stub, ctx)
    with ctx.session() as session:
        # Loaded inside the transaction and handed back as a plain detached
        # row: nothing commits after this, so the columns a test reads are
        # already in __dict__ and cannot expire.
        return session.get(AgentTask, ctx.task_id)
