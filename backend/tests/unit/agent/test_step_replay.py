"""D14: a replayed step is one transcript row, not two.

DBOS replay granularity is one ITERATION, not one step (ADR 0012), so a
recovered run re-executes the tool calls of the iteration it died in and
re-records every one of them. Until this, `record_step` derived `seq` as
max(seq)+1, so each re-record claimed a FRESH position and the unique index on
(task_id, seq) was satisfied by two rows describing one call.

The cost is not untidiness. `agent_steps` is the system of record §10 wants a
run reconstructable from, the token and cost counters are summed off it, and
`AGENT_REPEAT_LIMIT` defaults to 4 -- so four crash-resume duplicates of one
`read_file` are exactly the shape `repeated_calls` halts a run for. Phase 3's
`_without_replays` already works around that by deduplicating on
(iteration, tool_name, tool_args_sha256); these tests pin that `record_step`
now writes a transcript on which that workaround is a NO-OP, which is the
same key and the reason it is the same key.
"""
from pathlib import Path

import pytest
from sqlmodel import Session, select

from src.agent.graph.progress import _without_replays, no_progress
from src.agent.models import AgentStep, AgentTask, TASK_QUEUED
from src.agent.tools.base import args_hash, record_step, result_hash
from src.core.config import Settings
from src.db.session import _engines, get_engine, init_db


@pytest.fixture()
def task(tmp_path: Path):
    """(engine, task_id) on a file-backed SQLite database.

    Its own engine rather than the suite-wide `session` chain, like every other
    module in this tree: `uq_agent_steps_task_seq` is created on SQLite too, so
    the whole of D14 is provable without Postgres -- which the phase's global
    constraints require of `seq` by name.
    """
    from src.auth.models import User
    from src.auth.utils import hash_password
    from src.projects.models import Project

    url = f"sqlite:///{(tmp_path / 'replay.db').as_posix()}"
    settings = Settings(database_url=url)
    init_db(settings)
    engine = get_engine(settings)
    with Session(engine) as session:
        user = User(name="O", email="replay@example.com",
                    password_hash=hash_password("password123"))
        session.add(user)
        session.commit()
        session.refresh(user)
        project = Project(name="P", user_id=user.id)
        session.add(project)
        session.commit()
        session.refresh(project)
        row = AgentTask(project_id=project.id, user_id=user.id, prompt="p",
                        mode="review", status=TASK_QUEUED, max_iterations=25,
                        max_compiles=20, max_tokens=2_000_000)
        session.add(row)
        session.commit()
        session.refresh(row)
        yield engine, row.id
    _engines.pop(url, None)
    engine.dispose()


def _read_file(session: Session, task_row: AgentTask, *, iteration: int = 0,
               path: str = "main.tex", **extra) -> AgentStep:
    """One `read_file` tool row, written the way `files.py` writes it."""
    args = {"path": path}
    return record_step(
        session, task_row, node="tool", iteration=iteration,
        tool_name="read_file", tool_input=args, tool_args_sha256=args_hash(args),
        result_sha256=result_hash({"text": "Hello"}), **extra,
    )


def test_a_replayed_step_does_not_create_a_second_row(task) -> None:
    """D14. The same logical step recorded twice is one row at one position."""
    engine, task_id = task
    with Session(engine) as session:
        row = session.get(AgentTask, task_id)
        first = _read_file(session, row)
        session.commit()
        first_seq = first.seq

        # The resumed iteration, re-executing and re-recording the same call.
        replayed = _read_file(session, row)
        session.commit()

        assert replayed.seq == first_seq
    with Session(engine) as fresh:
        assert len(fresh.exec(select(AgentStep)).all()) == 1


def test_a_replay_refreshes_the_row_it_found(task) -> None:
    """The second pass's measurements land, at the first pass's position.

    An upsert, not a skip: the re-executed call really ran, so its duration and
    its result are the current truth about what the transcript's reader would
    see if they ran it again. Keeping the first pass's numbers would attribute
    a crashed call's timing to the one that completed.
    """
    engine, task_id = task
    with Session(engine) as session:
        row = session.get(AgentTask, task_id)
        _read_file(session, row, duration_ms=11, error="crashed mid-call")
        session.commit()

        _read_file(session, row, duration_ms=22)
        session.commit()
    with Session(engine) as fresh:
        step = fresh.exec(select(AgentStep)).one()
        assert (step.seq, step.duration_ms, step.error) == (1, 22, None)


def test_a_different_call_in_the_same_iteration_still_appends(task) -> None:
    """Different arguments are a different step, so the transcript grows."""
    engine, task_id = task
    with Session(engine) as session:
        row = session.get(AgentTask, task_id)
        first = _read_file(session, row, path="main.tex")
        second = _read_file(session, row, path="intro.tex")
        session.commit()

        assert [first.seq, second.seq] == [1, 2]


def test_the_same_call_in_a_later_iteration_still_appends(task) -> None:
    """`iteration` is in the key, so a genuine repeat survives.

    A second `read_file` of one path in the NEXT iteration was asked after the
    agent changed something, so it is a new question -- and a run of them is
    precisely the loop `repeated_calls` exists to catch. Collapsing those would
    disarm the detector instead of cleaning the transcript.
    """
    engine, task_id = task
    with Session(engine) as session:
        row = session.get(AgentTask, task_id)
        first = _read_file(session, row, iteration=0)
        second = _read_file(session, row, iteration=1)
        session.commit()

        assert [first.seq, second.seq] == [1, 2]


def test_two_model_turns_in_one_iteration_stay_two_rows(task) -> None:
    """`node` is in the key, because `plan` and `observe` have no tool name.

    Both write `tool_name` NULL and `tool_args_sha256` NULL in the same
    iteration, so a key without `node` would fold `observe`'s nudge into
    `plan`'s turn and lose the token counters on one of them.
    """
    engine, task_id = task
    with Session(engine) as session:
        row = session.get(AgentTask, task_id)
        planned = record_step(session, row, node="plan", iteration=0,
                              message="I will read main.tex", output_tokens=7)
        observed = record_step(session, row, node="observe", iteration=0,
                               message="stall: nothing changed")
        session.commit()

        assert [planned.seq, observed.seq] == [1, 2]


def test_a_replayed_iteration_does_not_read_as_a_stall(task) -> None:
    """The point of D14, stated in the terms that make it expensive.

    Four re-records of one call under `AGENT_REPEAT_LIMIT = 4` are the exact
    shape `repeated_calls` halts a run for. Phase 3 survived it by making
    `_without_replays` dedupe on (iteration, tool_name, tool_args_sha256);
    `record_step` now uses that SAME key, so the transcript it writes needs no
    deduplication at all -- asserted as the dedup being a no-op, which is what
    fails if the two keys ever drift apart.
    """
    engine, task_id = task
    settings = Settings()
    assert settings.agent_repeat_limit == 4
    with Session(engine) as session:
        row = session.get(AgentTask, task_id)
        for _ in range(settings.agent_repeat_limit):
            _read_file(session, row, iteration=0)
        session.commit()
    with Session(engine) as fresh:
        steps = fresh.exec(select(AgentStep).order_by(AgentStep.seq)).all()
        assert _without_replays(steps) == steps
        assert no_progress(steps, settings) is None

    # The control: the same call once per iteration is a real loop, and it must
    # still halt. A fix that silenced this one would be deleting the detector.
    with Session(engine) as session:
        row = session.get(AgentTask, task_id)
        for iteration in range(1, settings.agent_repeat_limit + 1):
            _read_file(session, row, iteration=iteration)
        session.commit()
    with Session(engine) as fresh:
        steps = fresh.exec(select(AgentStep).order_by(AgentStep.seq)).all()
        assert no_progress(steps, settings) is not None
