"""The plumbing every tool sits on: the context, the error, the step row."""
import dataclasses

import pytest
from sqlmodel import Session, select

from src.agent.models import AgentStep, AgentTask
from src.agent.tools.base import ToolContext, ToolError, record_step


class TestRecordStep:
    def test_sequence_numbers_start_at_one_and_increment(self, fixture) -> None:
        # `(task_id, seq)` is a unique index, so a constant or a restarting seq
        # is an IntegrityError on the second step rather than a wrong number.
        _, engine, _, _, task_id = fixture
        with Session(engine) as session:
            task = session.get(AgentTask, task_id)

            first = record_step(session, task, node="act", iteration=0,
                                tool_name="list_files")
            second = record_step(session, task, node="act", iteration=1,
                                 tool_name="list_files")
            session.commit()

            assert [first.seq, second.seq] == [1, 2]

    def test_it_does_not_commit(self, fixture) -> None:
        # The commit belongs to the tool, so a step row and whatever it staged
        # land together. A commit here would leave a step claiming an edit that
        # rolled back.
        _, engine, _, _, task_id = fixture
        with Session(engine) as session:
            task = session.get(AgentTask, task_id)
            record_step(session, task, node="act", iteration=0)
            session.rollback()

        with Session(engine) as fresh:
            assert fresh.exec(select(AgentStep)).all() == []

    def test_it_stores_the_tool_input_and_output(self, fixture) -> None:
        _, engine, _, _, task_id = fixture
        with Session(engine) as session:
            task = session.get(AgentTask, task_id)
            record_step(session, task, node="act", iteration=2,
                        tool_name="read_file", tool_input={"path": "main.tex"},
                        tool_output={"bytes": 11}, message="read it")
            session.commit()

        with Session(engine) as fresh:
            step = fresh.exec(select(AgentStep)).one()
            assert step.task_id == task_id
            assert step.node == "act"
            assert step.iteration == 2
            assert step.tool_name == "read_file"
            assert step.tool_input == {"path": "main.tex"}
            assert step.tool_output == {"bytes": 11}
            assert step.message == "read it"


class TestToolError:
    def test_it_is_fatal_unless_asked_to_be_retryable(self) -> None:
        # Phase 3's graph has one decision to make, so the default has to be
        # the safe one: a refused path retried forever is a wedged run.
        assert ToolError("nope").retryable is False
        assert ToolError("timed out", retryable=True).retryable is True
        assert str(ToolError("nope")) == "nope"


class TestToolContext:
    def test_session_opens_a_new_session_each_call(self, ctx) -> None:
        """A factory, not a session.

        The compile tool blocks for up to 120s and must not hold a pooled
        connection while it waits, so `ctx.session()` has to hand out a fresh
        short-lived session rather than re-entering one long-lived one.
        """
        with ctx.session() as first:
            first_id = id(first)
        with ctx.session() as second:
            assert id(second) != first_id
            # And it is usable after the first was closed, which a stored
            # session would not be.
            assert second.get(AgentTask, ctx.task_id) is not None

    def test_it_is_frozen(self, ctx) -> None:
        # Nine tools share one context per iteration; a tool that could rewrite
        # task_id or settings would change what every later tool sees.
        with pytest.raises(dataclasses.FrozenInstanceError):
            ctx.task_id = 999

    def test_iteration_defaults_to_zero(self, fixture) -> None:
        settings, engine, project_id, _, task_id = fixture
        bare = ToolContext(task_id=task_id, project_id=project_id, user_id=1,
                           session_factory=lambda: Session(engine),
                           settings=settings)
        assert bare.iteration == 0
