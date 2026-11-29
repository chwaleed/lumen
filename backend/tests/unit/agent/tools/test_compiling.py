"""`run_compile`: the one tool that blocks."""
from __future__ import annotations

import threading
import time

import pytest

from src.agent.models import TASK_TERMINAL_STATUSES, AgentTask
from src.agent.tools.base import ToolContext, ToolError
from src.agent.tools.compiling import run_compile
from src.compiles.models import STATUS_FAILURE, STATUS_SUCCESS, CompileJob
from src.compiles.service import halt_on_error_for


def _no_wait(ctx: ToolContext):
    """Settings whose queue timeout has already elapsed.

    `model_copy` rather than an env var: `get_settings` is lru_cached, so a
    monkeypatched environment would never reach it.
    """
    return ctx.settings.model_copy(update={"compile_queue_timeout_seconds": 0})


def _settler(settle_next_job, status: str, **kwargs) -> threading.Thread:
    """Stand in for the compile worker, from another thread.

    `settle_next_job` can only settle a job that already exists, and
    `run_compile` blocks from the moment it inserts one -- so the settle has to
    happen while the call is in flight, which is exactly what a worker does.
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


class TestCompileTool:
    def test_inserts_a_job_carrying_the_agent_task_id(self, ctx, settle_next_job) -> None:
        _settler(settle_next_job, STATUS_SUCCESS, error_count=0)
        got = run_compile(ctx)

        assert got.status == STATUS_SUCCESS
        with ctx.session() as session:
            job = session.get(CompileJob, got.job_id)
            assert job.agent_task_id == ctx.task_id
            # The flag the agent needs, derived rather than stored.
            assert halt_on_error_for(job) is True

    def test_a_queue_timeout_is_retryable_and_does_not_end_the_run(self, ctx) -> None:
        with pytest.raises(ToolError) as caught:
            run_compile(ctx, settings=_no_wait(ctx))

        assert caught.value.retryable is True
        with ctx.session() as session:
            task = session.get(AgentTask, ctx.task_id)
            # A stopped compile worker must not kill a run; only the ceilings
            # end one, and a timeout is something the model can react to.
            assert task.status not in TASK_TERMINAL_STATUSES

    def test_counts_against_compiles_not_iterations(self, ctx, settle_next_job) -> None:
        with ctx.session() as session:
            task = session.get(AgentTask, ctx.task_id)
            before_compiles, before_iterations = task.compiles_used, task.iterations_used

        _settler(settle_next_job, STATUS_SUCCESS, error_count=0)
        run_compile(ctx)

        with ctx.session() as session:
            task = session.get(AgentTask, ctx.task_id)
            assert task.compiles_used == before_compiles + 1
            assert task.iterations_used == before_iterations

    def test_a_timed_out_compile_still_consumed_its_capacity(self, ctx) -> None:
        with ctx.session() as session:
            before = session.get(AgentTask, ctx.task_id).compiles_used

        with pytest.raises(ToolError):
            run_compile(ctx, settings=_no_wait(ctx))

        with ctx.session() as session:
            # Incremented on insert, not on settle: the capacity was spent.
            # Otherwise a run facing a stopped worker retries without limit.
            assert session.get(AgentTask, ctx.task_id).compiles_used == before + 1

    def test_reports_what_the_job_settled_to(self, ctx, settle_next_job) -> None:
        # Plain values, read off the row before the transaction closed: an ORM
        # instance handed back here would be detached and expired by the time
        # the caller touched it.
        _settler(settle_next_job, STATUS_FAILURE, error_count=3, duration_ms=4321)
        got = run_compile(ctx)

        assert (got.status, got.error_count, got.duration_ms) == (STATUS_FAILURE, 3, 4321)
