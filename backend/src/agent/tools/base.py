"""What every tool shares: its error type and how a call becomes a step row."""
from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager as ContextManager
from dataclasses import dataclass

from sqlmodel import Session, func, select

from src.agent.models import AgentStep, AgentTask
from src.core.config import Settings


@dataclass(frozen=True)
class ToolContext:
    """What a tool is given instead of a session.

    A session FACTORY, not a session: the compile tool blocks for up to 120s and
    must not hold a pooled connection while it waits. Each tool opens its own
    short transaction and commits it, so a tool call and whatever it staged land
    together or not at all.
    """

    task_id: int
    project_id: int
    user_id: int
    session_factory: Callable[[], ContextManager[Session]]
    # Carried so no tool calls get_settings() behind its caller's back, and so a
    # test can tighten one ceiling without a process-wide monkeypatch --
    # get_settings is lru_cached, so a patched env would not even reach it.
    settings: Settings
    iteration: int = 0

    def session(self) -> ContextManager[Session]:
        return self.session_factory()


class ToolError(Exception):
    """A tool refused or could not complete.

    `retryable` is the only thing the caller decides on: Phase 3's graph either
    hands the message back to the model to try again, or fails the step. A queue
    timeout is retryable; a refused path never will be.
    """

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


def next_seq(session: Session, task_id: int) -> int:
    """The next step sequence number for this task.

    Read-then-write, and safe because `uq_agent_steps_task_seq` is a PLAIN
    unique index on (task_id, seq) -- models.py:129, created unconditionally, so
    it holds on SQLite as well as Postgres. Two writers racing one task cannot
    produce a duplicate `seq`: the loser gets an IntegrityError at flush, which
    inside a tool's wrapper rolls that whole call back. Worst case is a crashed
    tool call, never a second row claiming the same position in the transcript.
    """
    highest = session.exec(
        select(func.max(AgentStep.seq)).where(AgentStep.task_id == task_id)
    ).one()
    return 1 if highest is None else int(highest) + 1


def record_step(
    session: Session,
    task: AgentTask,
    *,
    node: str,
    iteration: int,
    tool_name: str | None = None,
    tool_input: dict | None = None,
    tool_output: dict | None = None,
    message: str | None = None,
) -> AgentStep:
    """Append one step. The tool commits; this never does.

    The commit stays with the tool so a step row and whatever it staged land in
    the same transaction -- a crash between them would otherwise leave a step
    claiming an edit that is not there.
    """
    step = AgentStep(
        task_id=task.id,
        seq=next_seq(session, task.id),
        node=node,
        iteration=iteration,
        tool_name=tool_name,
        tool_input=tool_input,
        tool_output=tool_output,
        message=message,
    )
    session.add(step)
    return step
