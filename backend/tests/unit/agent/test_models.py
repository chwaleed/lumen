"""The tables exist, the invariants are the database's, and the enums are shared.

The partial unique index is the isolation guarantee the spec leans on: not "the
UI prevents a second run" but "the database refuses one".
"""
from pathlib import Path

import pytest
from sqlalchemy import inspect
from sqlmodel import Session

from src.agent.models import (
    AgentConversation,
    AgentFileEdit,
    AgentMessage,
    AgentStep,
    AgentTask,
    EDIT_PENDING,
    OP_EDIT,
    TASK_AWAITING_REVIEW,
    TASK_QUEUED,
)
from src.core.config import Settings
from src.db.session import _engines, get_engine, init_db


@pytest.fixture()
def agent_settings(tmp_path: Path):
    url = f"sqlite:///{(tmp_path / 'agent.db').as_posix()}"
    settings = Settings(database_url=url)
    init_db(settings)
    yield settings
    engine = _engines.pop(url, None)
    if engine is not None:
        engine.dispose()


def _task(session: Session, project_id: int, user_id: int, status: str = TASK_QUEUED) -> AgentTask:
    task = AgentTask(
        project_id=project_id, user_id=user_id, prompt="fix it",
        mode="review", status=status,
        max_iterations=25, max_compiles=20, max_tokens=2_000_000,
    )
    session.add(task)
    session.commit()
    session.refresh(task)
    return task


def test_migration_creates_the_three_tables(agent_settings: Settings) -> None:
    names = set(inspect(get_engine(agent_settings)).get_table_names())
    assert {"agent_tasks", "agent_steps", "agent_file_edits"} <= names


def test_a_task_round_trips(agent_settings: Settings) -> None:
    engine = get_engine(agent_settings)
    with Session(engine) as session:
        user_id, project_id = _seed_owner(session)
        task = _task(session, project_id, user_id)

        assert task.id is not None
        assert task.iterations_used == 0
        assert task.cost_microdollars == 0
        assert task.retrieval_missed is False


def test_steps_are_unique_on_task_and_seq(agent_settings: Settings) -> None:
    # This is the idempotency key, not housekeeping: a replayed step must be a
    # no-op rather than a second row.
    engine = get_engine(agent_settings)
    with Session(engine) as session:
        user_id, project_id = _seed_owner(session)
        task = _task(session, project_id, user_id)
        session.add(AgentStep(task_id=task.id, seq=1, node="plan", iteration=0))
        session.commit()

        session.add(AgentStep(task_id=task.id, seq=1, node="act", iteration=0))
        with pytest.raises(Exception):
            session.commit()


def test_one_overlay_row_per_task_and_path(agent_settings: Settings) -> None:
    engine = get_engine(agent_settings)
    with Session(engine) as session:
        user_id, project_id = _seed_owner(session)
        task = _task(session, project_id, user_id)
        session.add(AgentFileEdit(
            task_id=task.id, path="main.tex", op=OP_EDIT,
            edits=[], preview_content="x", status=EDIT_PENDING,
        ))
        session.commit()

        session.add(AgentFileEdit(
            task_id=task.id, path="main.tex", op=OP_EDIT,
            edits=[], preview_content="y", status=EDIT_PENDING,
        ))
        with pytest.raises(Exception):
            session.commit()


def test_migration_creates_the_conversation_tables(agent_settings: Settings) -> None:
    names = set(inspect(get_engine(agent_settings)).get_table_names())
    assert {"agent_conversations", "agent_messages"} <= names


def test_a_task_carries_a_nullable_conversation(agent_settings: Settings) -> None:
    """The FK is NULLABLE, which is what makes the migration backfill-free.

    Every `agent_tasks` row that existed before threading stays NULL and keeps
    today's behaviour -- `run_task` seeds from the prompt. A NOT NULL column
    here would mean inventing a conversation for every historical run.
    """
    engine = get_engine(agent_settings)
    with Session(engine) as session:
        user_id, project_id = _seed_owner(session)
        task = _task(session, project_id, user_id)
        assert task.conversation_id is None

        conversation = AgentConversation(project_id=project_id, user_id=user_id)
        session.add(conversation)
        session.commit()
        session.refresh(conversation)
        task.conversation_id = conversation.id
        session.add(task)
        session.commit()
        session.refresh(task)

        assert task.conversation_id == conversation.id


def test_messages_are_unique_on_conversation_and_seq(agent_settings: Settings) -> None:
    """One row per position in the model's conversation.

    `seq` is the send order, and the whole conversation is replayed from it. Two
    rows claiming position N would make the replay order undefined, and the
    message the API sees would depend on how the rows happened to sort.
    """
    engine = get_engine(agent_settings)
    with Session(engine) as session:
        user_id, project_id = _seed_owner(session)
        conversation = AgentConversation(project_id=project_id, user_id=user_id)
        session.add(conversation)
        session.commit()
        session.refresh(conversation)

        session.add(AgentMessage(
            conversation_id=conversation.id, seq=0, role="user",
            content=[{"type": "text", "text": "hi"}]))
        session.commit()

        session.add(AgentMessage(
            conversation_id=conversation.id, seq=0, role="assistant",
            content=[{"type": "text", "text": "there"}]))
        with pytest.raises(Exception):
            session.commit()


def test_only_one_active_task_per_project(agent_settings: Settings) -> None:
    engine = get_engine(agent_settings)
    if engine.dialect.name != "postgresql":
        pytest.skip("partial unique index is enforced on Postgres only")
    with Session(engine) as session:
        user_id, project_id = _seed_owner(session)
        _task(session, project_id, user_id, TASK_AWAITING_REVIEW)

        with pytest.raises(Exception):
            _task(session, project_id, user_id, TASK_QUEUED)


def _seed_owner(session: Session) -> tuple[int, int]:
    from src.auth.models import User
    from src.auth.utils import hash_password
    from src.projects.models import Project

    user = User(name="O", email="agent@example.com",
                password_hash=hash_password("password123"))
    session.add(user)
    session.commit()
    session.refresh(user)
    project = Project(name="P", user_id=user.id)
    session.add(project)
    session.commit()
    session.refresh(project)
    return user.id, project.id
