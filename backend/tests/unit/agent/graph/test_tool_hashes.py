"""Every one of the nine tools fills both hash columns.

The columns exist and were NULL for the whole of Phase 2, so the no-progress
detector reads nothing off a real run. Parametrised over all nine rather than
spot-checked, because the failure is PER TOOL: one call site left unchanged is
one tool the detector is blind to, and nothing else in the suite would say so.

An integration test and not a fixture, deliberately. The detectors' own unit
tests build step rows by hand with the hashes populated -- a fixture prettier
than production -- and no mutation of a tool module can make them fail, because
those fixtures are the only source of hashes in the suite.
"""
from __future__ import annotations

import dataclasses

import pytest
from sqlmodel import Session

from src.agent.tools import (
    edit_file,
    list_files,
    locate,
    outline,
    read_file,
    read_log,
    run_compile,
    search,
    write_file,
)
from src.compiles.models import STATUS_SUCCESS
from tests.unit.agent.graph.conftest import settle_next_job, tool_steps_for


def _compile_with_a_worker(ctx, engine):
    """`run_compile` blocks until the job settles, so something has to settle it."""
    thread = settle_next_job(engine, STATUS_SUCCESS)
    try:
        return run_compile(ctx)
    finally:
        thread.join(timeout=10)


# (the recorded tool_name, the call). The recorded name is asserted rather than
# assumed: `run_compile` records "compile", because that is the name the model
# is given -- `run_compile` only avoids shadowing the builtin.
CALLS = [
    ("list_files", lambda ctx, engine: list_files(ctx)),
    ("read_file", lambda ctx, engine: read_file(ctx, "main.tex")),
    ("outline", lambda ctx, engine: outline(ctx)),
    ("locate", lambda ctx, engine: locate(ctx, 1)),
    ("search", lambda ctx, engine: search(ctx, "the")),
    ("edit_file", lambda ctx, engine: edit_file(ctx, "main.tex", "opening", "first")),
    ("write_file", lambda ctx, engine: write_file(ctx, "new.tex", "Fresh.\n")),
    ("read_log", lambda ctx, engine: read_log(ctx)),
    ("compile", _compile_with_a_worker),
]


@pytest.mark.parametrize("tool_name,call", CALLS, ids=[name for name, _ in CALLS])
def test_every_tool_fills_both_hash_columns(tool_name, call, compiled_graph_ctx) -> None:
    # `compiled_graph_ctx` and not `graph_ctx`: `locate` and `read_log` answer
    # from the last compile, so without one they return early and this test
    # would assert on the early return rather than on the tool.
    ctx, engine, task_id = compiled_graph_ctx
    call(ctx, engine)

    with Session(engine) as session:
        steps = tool_steps_for(session, task_id)
        assert steps, f"{tool_name} recorded no step at all."
        step = steps[-1]
        assert step.tool_name == tool_name
        assert step.tool_args_sha256 is not None
        assert step.result_sha256 is not None


def test_the_same_call_twice_hashes_the_same(graph_ctx) -> None:
    """The property the repeat detector is built on, end to end.

    Two identical reads must agree on both digests. A per-call nonce, a
    timestamp or an id anywhere in the hashed value would pass the test above
    and make every repeat look novel here.

    One read per ITERATION since D14: the same call twice in one iteration now
    upserts into one row, and it was never two as far as a detector was
    concerned -- `_without_replays` collapses them. Across iterations is the
    repeat the digests exist to let the detector see.
    """
    ctx, engine, task_id = graph_ctx
    read_file(ctx, "main.tex")
    read_file(dataclasses.replace(ctx, iteration=1), "main.tex")

    with Session(engine) as session:
        first, second = tool_steps_for(session, task_id)
    assert first.tool_args_sha256 == second.tool_args_sha256
    assert first.result_sha256 == second.result_sha256


def test_a_different_argument_changes_the_digest(graph_ctx) -> None:
    """And the other half: two different reads must NOT collide.

    Without this the test above is satisfied by a constant.
    """
    ctx, engine, task_id = graph_ctx
    read_file(ctx, "main.tex")
    read_file(ctx, "chapters/intro.tex")

    with Session(engine) as session:
        first, second = tool_steps_for(session, task_id)
    assert first.tool_args_sha256 != second.tool_args_sha256
    assert first.result_sha256 != second.result_sha256


def test_an_edit_the_tool_output_cannot_tell_apart_still_changes_the_digest(
        graph_ctx) -> None:
    """Why the digest is over the ARGUMENTS and not over `tool_input`.

    `tool_input` records the path and `replace_all` only, so two different
    replacements in one file are identical there. Hashing the column would make
    the second edit read as a repeat of the first and stall a run that was
    making progress.
    """
    ctx, engine, task_id = graph_ctx
    edit_file(ctx, "main.tex", "opening", "first")
    edit_file(ctx, "main.tex", "paragraph", "sentence")

    with Session(engine) as session:
        first, second = tool_steps_for(session, task_id)
    assert first.tool_input == second.tool_input
    assert first.tool_args_sha256 != second.tool_args_sha256
