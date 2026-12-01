"""Gate 3: one whole run, through every real part except the model.

Every other test in this phase exercises one node, or one pair. This drives a
complete loop -- read, edit, compile, read the log, finish -- against the real
tools, the real overlay and a real `compile_jobs` row, and then asserts the
things only a whole run can show:

- the transcript reads in order with no gap in `seq`
- the staged edit is in the overlay and NOT in the project
- the task lands in `awaiting_review`, because the overlay holds work a human
  can still accept

The model is the only stub, which is the spec's rule (§14) and the reason this
file needs no API key. The one thing it cannot prove is a cache HIT: the stub
returns whatever usage it was scripted with. That is Gate 3's single real run,
recorded in `docs/features/agent/phase-3-evidence.md`.
"""
from __future__ import annotations

import threading

from sqlmodel import Session, select

from src.agent.graph import run_task
from src.agent.models import (
    EDIT_PENDING,
    OP_EDIT,
    TASK_AWAITING_REVIEW,
    AgentFileEdit,
    AgentTask,
)
from src.compiles.models import STATUS_SUCCESS
from src.file_snapshots.service import get_latest_file_snapshot
from tests.unit.agent.graph.conftest import (
    StubModel,
    settle_next_job,
    steps_for,
    stub_response,
    tool_steps_for,
)

ORIGINAL = "opening"
REPLACEMENT = "a corrected opening"


def _script() -> list:
    """What a model would do about "fix the opening", one turn at a time.

    One tool call per response, because that is what the loop is shaped for:
    `act` executes one and `plan` is asked again. A response carrying three
    calls is exercised in `test_act.py`; this is the ordinary path.
    """
    return [
        stub_response(text="Reading the file first.",
                      tool_calls=[("read_file", {"path": "main.tex"})],
                      input_tokens=1200, output_tokens=90),
        stub_response(text="Fixing the opening.",
                      tool_calls=[("edit_file", {
                          "path": "main.tex",
                          "old_string": ORIGINAL,
                          "new_string": REPLACEMENT})],
                      input_tokens=800, cache_read_input_tokens=1200,
                      output_tokens=120),
        stub_response(text="Typesetting to check it.",
                      tool_calls=[("compile", {})],
                      input_tokens=300, cache_read_input_tokens=2000,
                      output_tokens=40),
        stub_response(text="Checking the log.",
                      tool_calls=[("read_log", {"limit": 5})],
                      input_tokens=200, cache_read_input_tokens=2300,
                      output_tokens=35),
        stub_response(text="Replaced the opening sentence. The document "
                           "compiles with no errors.",
                      input_tokens=150, cache_read_input_tokens=2500,
                      output_tokens=60),
    ]


def _run(ctx, engine) -> tuple[AgentTask, StubModel]:
    """Drive the whole loop, settling the one compile from another thread.

    `run_compile` blocks from the moment it inserts the job, so the settle must
    land while the call is in flight -- which is what the real worker does.
    """
    stub = StubModel(_script())
    settler: threading.Thread = settle_next_job(engine, STATUS_SUCCESS,
                                                error_count=0)
    task = run_task(ctx.task_id, stub, ctx)
    settler.join(timeout=5)
    return task, stub


class TestOneWholeRun:
    def test_the_run_ends_awaiting_review_with_its_edit_staged(
        self, graph_ctx
    ) -> None:
        ctx, engine, task_id = graph_ctx

        task, _stub = _run(ctx, engine)

        # The overlay holds work, so the run is not finished -- it is waiting
        # for a human. C9's branch, reached through the whole loop this time.
        assert task.status == TASK_AWAITING_REVIEW
        assert task.halt_reason is None
        assert task.finished_at is not None
        assert task.review_expires_at is not None
        assert task.summary is not None

    def test_the_edit_is_in_the_overlay_and_not_in_the_project(
        self, graph_ctx
    ) -> None:
        """The property the whole phase exists for.

        Nothing the agent did touched the project. A staged edit that had
        leaked into `file_snapshots` would make the run unabortable and the
        review meaningless.
        """
        ctx, engine, task_id = graph_ctx

        _run(ctx, engine)

        with Session(engine) as session:
            rows = session.exec(
                select(AgentFileEdit).where(AgentFileEdit.task_id == task_id)
            ).all()
            assert len(rows) == 1
            row = rows[0]
            assert (row.path, row.op, row.status) == (
                "main.tex", OP_EDIT, EDIT_PENDING)
            assert REPLACEMENT in row.preview_content

            # And the project itself is untouched.
            snapshot = get_latest_file_snapshot(session, ctx_entry_id(session, ctx))
            assert REPLACEMENT not in snapshot.content
            assert ORIGINAL in snapshot.content

    def test_the_transcript_is_ordered_and_has_no_gaps(self, graph_ctx) -> None:
        """A run has to be reconstructable from `agent_steps` alone (§10).

        A gap in `seq` means a step was rolled back after taking its number,
        and the numbers are what a reviewer reads the run in. Checked over the
        whole run rather than per node, because `seq` is derived as max+1 from
        inside each tool's own transaction -- the place where a gap could open.
        """
        ctx, engine, task_id = graph_ctx

        _run(ctx, engine)

        with Session(engine) as session:
            steps = steps_for(session, task_id)
        sequence = [step.seq for step in steps]
        assert sequence == sorted(sequence)
        assert sequence == list(range(1, len(sequence) + 1))

    def test_every_tool_the_model_called_left_its_own_row(
        self, graph_ctx
    ) -> None:
        # Four calls, four rows, in the order they were made. The hashes are
        # what the no-progress detectors read, so a row without them is a row
        # the brakes cannot see.
        ctx, engine, task_id = graph_ctx

        _run(ctx, engine)

        with Session(engine) as session:
            tools = tool_steps_for(session, task_id)
        assert [step.tool_name for step in tools] == [
            "read_file", "edit_file", "compile", "read_log"]
        assert all(step.tool_args_sha256 is not None for step in tools)

    def test_the_four_counters_total_onto_the_task_row(self, graph_ctx) -> None:
        # Summed from the `plan` rows by `observe`. The script's figures are
        # arbitrary, but the totals must be their sum -- an off-by-one-turn
        # accumulator is invisible in any single-node test.
        ctx, engine, task_id = graph_ctx

        task, _stub = _run(ctx, engine)

        assert task.input_tokens == 1200 + 800 + 300 + 200 + 150
        assert task.cache_read_tokens == 1200 + 2000 + 2300 + 2500
        assert task.output_tokens == 90 + 120 + 40 + 35 + 60
        assert task.cost_microdollars > 0
        # Retrieval is instrumented separately: §1.1 asks whether reading the
        # project earns its cost, and a run that read a file and a log must
        # show something here or the instrument is dead.
        assert task.retrieval_tokens > 0

    def test_one_compile_was_enqueued_and_no_more(self, graph_ctx) -> None:
        # The ceiling counts compiles, so a loop that enqueued two for one
        # request would spend the budget twice as fast as the transcript says.
        ctx, engine, task_id = graph_ctx

        task, _stub = _run(ctx, engine)

        assert task.compiles_used == 1

    def test_the_model_was_asked_once_per_tool_call_plus_once_to_finish(
        self, graph_ctx
    ) -> None:
        # Five turns for four tool calls. One more model call than that would
        # mean `act` re-requested work it already had in state.
        ctx, engine, task_id = graph_ctx

        _task, stub = _run(ctx, engine)

        assert len(stub.calls) == 5

    def test_every_request_carried_the_tools_and_the_system_prompt(
        self, graph_ctx
    ) -> None:
        # Not just the first. A prefix that changes mid-run is a cache miss on
        # every later turn, and `tools` dropping out mid-run would leave the
        # model unable to continue what it started.
        ctx, engine, task_id = graph_ctx

        _task, stub = _run(ctx, engine)

        assert all(call.get("tools") for call in stub.calls)
        assert all(call.get("system") for call in stub.calls)
        # Byte-identical across all five, which is what makes the prefix
        # cacheable at all.
        assert len({str(call["system"]) for call in stub.calls}) == 1


def ctx_entry_id(session: Session, ctx) -> int:
    """The project's `main.tex` entry id, for reading its snapshot back."""
    from src.file_entries.models import FileEntry

    return session.exec(
        select(FileEntry.id).where(
            FileEntry.project_id == ctx.project_id,
            FileEntry.name == "main.tex",
        )
    ).first()
