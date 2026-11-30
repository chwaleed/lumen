"""The no-progress detectors, over plain step rows.

Every row here is an UNSAVED `AgentStep`, built by the same `args_hash` and
`result_hash` the tools write with. Pure functions over rows is the whole point
of `progress.py`: no session, no graph and no stub model, so a detector is
exercised against the exact column values production puts in the transcript.

The hashes are taken over real payloads rather than written out as literals,
because a fixture inventing digests would agree with itself whatever
`canonical_json` did, and a digest that disagrees across writers is the one
failure that makes the detector silently never fire.
"""
from __future__ import annotations

import pytest

from src.agent.graph.progress import (
    alternating,
    no_progress,
    repeated_calls,
    repeated_errors,
    stagnant_diagnostics,
)
from src.agent.models import AgentStep
from src.agent.tools.base import args_hash, result_hash
from src.compiles.log_parser import SEVERITY_ERROR, Diagnostic
from tests.unit.agent.graph.conftest import keyless_settings


@pytest.fixture()
def settings():
    """Real `Settings`, so the limits under test are the shipped defaults."""
    return keyless_settings()


def _row(seq: int, tool: str, arguments: dict, *, iteration: int,
         result: object = None, error: str | None = None,
         output: dict | None = None) -> AgentStep:
    """One transcript row, hashed the way the tools hash.

    Unsaved and never added to a session: these functions read columns and
    nothing else, so a database here would only slow the suite down and hide
    which column a detector actually depends on.
    """
    return AgentStep(
        task_id=1, seq=seq, node="tool", iteration=iteration, tool_name=tool,
        tool_input=arguments, tool_args_sha256=args_hash(arguments),
        result_sha256=result_hash(result), tool_output=output, error=error,
    )


_EDIT = {"path": "main.tex", "old_text": "\\bad", "new_text": "\\good"}


def _diagnostics(count: int, *, offset: int = 0) -> list[Diagnostic]:
    """`count` distinct errors, in the order `parse_log` would rank them."""
    return [
        Diagnostic(severity=SEVERITY_ERROR, message=f"Undefined control sequence {n}.",
                   file="main.tex", line=n + offset, context=f"\\bad{n}")
        for n in range(1, count + 1)
    ]


def _compile_row(seq: int, iteration: int, diagnostics: list[Diagnostic],
                 *, error_count: int | None = None) -> AgentStep:
    """A `compile` row shaped exactly like `_record_compile`'s.

    Including `job_id` and `duration_ms` in `tool_output` but NOT in the
    digest, which is what the shipped tool does: both move on every compile, so
    hashing them would make four identical failed builds four novel results.
    """
    errors = len(diagnostics) if error_count is None else error_count
    return AgentStep(
        task_id=1, seq=seq, node="tool", iteration=iteration, tool_name="compile",
        tool_input={}, tool_args_sha256=args_hash({}),
        result_sha256=result_hash({"status": "failure", "error_count": errors}),
        tool_output={"job_id": seq, "status": "failure", "error_count": errors,
                     "duration_ms": 1000 + seq,
                     "diagnostic_sha256": result_hash(diagnostics)},
    )


# ---------------------------------------------------------------------------
# The three that must NOT fire. Written first, because a brake that stops a
# working run costs more than one that misses a stuck one -- the staged overlay
# goes with it.
# ---------------------------------------------------------------------------

def four_reads_differing_results() -> list[AgentStep]:
    """Four reads of one file whose content changed between them.

    The arguments are identical, which is the whole trap: a detector keyed on
    them alone reads an agent watching a file it is editing as a loop.
    """
    return [
        _row(n, "read_file", {"path": "main.tex"}, iteration=n,
             result={"text": f"revision {n}"})
        for n in range(1, 5)
    ]


def decreasing_errors_with_repeated_edits() -> list[AgentStep]:
    """50, 40, 30, 20 errors, then four identical edits.

    The repeat is at the TAIL on purpose: the detectors look at the most recent
    `limit` calls, so a run that loops and then recovers stops being reported
    and `observe`'s stall counter can reset. An edit and a compile interleaved
    every iteration never gives `repeated_calls` four consecutive identical
    triples, so the fixture that has to trip it puts the four together.
    """
    rows = [
        _compile_row(n, n, _diagnostics(count), error_count=count)
        for n, count in enumerate([50, 40, 30, 20], start=1)
    ]
    rows += [
        _row(seq, "edit_file", _EDIT, iteration=seq, result={"applied": True})
        for seq in range(5, 9)
    ]
    return rows


def three_reads_plus_one_resume_duplicate() -> list[AgentStep]:
    """Three reads under the limit of four, plus a replay of the third.

    The three share a triple deliberately. Three DISTINCT reads trip nothing
    with or without deduplication, so the test would pass against a detector
    that never dedupes at all; three identical ones sit one short of the limit,
    and the replay is what pushes the raw row count over it.
    """
    rows = [
        _row(n, "read_file", {"path": "main.tex"}, iteration=n,
             result={"text": "unchanged"})
        for n in range(1, 4)
    ]
    # Same iteration, same tool, same arguments: Task 4's replay guard covers
    # `compile` only, so a resumed `read_file` re-executes and writes this.
    rows.append(_row(4, "read_file", {"path": "main.tex"}, iteration=3,
                     result={"text": "unchanged"}))
    return rows


def test_identical_arguments_with_differing_results_do_not_trip() -> None:
    # Four reads of a file whose content changes between them. Keying on
    # arguments alone flags legitimate work as a loop -- that exact false
    # positive had to be fixed in a shipped detector, so it has a test here
    # before the detector exists.
    assert repeated_calls(four_reads_differing_results(), 4) is None


def test_a_strictly_decreasing_error_count_trips_no_detector_at_all(settings) -> None:
    """50, 40, 30, 20 errors. The exemption is global, so assert on the guard.

    Two clauses, because the first alone cannot fail. If the signature hashes
    the full dedup set, an identical hash implies an identical error count --
    so a fixture whose count drops hashes differently and
    stagnant_diagnostics returns None whether or not any exemption was ever
    written. The second clause is what discriminates: some detector DOES fire
    on these rows, and the exemption is what suppresses it.
    """
    rows = decreasing_errors_with_repeated_edits()
    assert repeated_calls(rows, settings.agent_repeat_limit) is not None
    assert no_progress(rows, settings) is None


def test_a_crash_resume_duplicate_is_not_counted_as_a_repeat(settings) -> None:
    # Task 4's replay guard covers compile only, so a resumed read_file
    # writes a second row with an identical triple. Counting raw rows turns
    # one crash into a free repeat and four into a halt on a working run.
    rows = three_reads_plus_one_resume_duplicate()
    assert no_progress(rows, settings) is None
    # And the raw rows are what a detector counting them would halt on, which
    # is what makes the assertion above discriminate.
    assert repeated_calls(rows, settings.agent_repeat_limit) is not None


# ---------------------------------------------------------------------------
# The four that must fire.
# ---------------------------------------------------------------------------

def test_four_identical_calls_trip_the_repeat_detector(settings) -> None:
    rows = [
        _row(n, "read_file", {"path": "main.tex"}, iteration=n,
             result={"text": "unchanged"})
        for n in range(1, 5)
    ]
    assert repeated_calls(rows, 4) is not None
    # Three is ordinary persistence; the limit is what makes it a loop.
    assert repeated_calls(rows[:3], 4) is None
    assert no_progress(rows, settings) is not None


def test_four_identical_failures_trip_the_repeat_error_detector(settings) -> None:
    """Keyed on the error text, not the result: a failed call has no result.

    `repeated_calls` must not answer for these either, or an agent hammering
    one broken path would be reported as a repeated successful call.
    """
    rows = [
        _row(n, "edit_file", _EDIT, iteration=n,
             error="No file at 'main.tex' in this project.")
        for n in range(1, 5)
    ]
    assert repeated_errors(rows, 4) is not None
    assert repeated_calls(rows, 4) is None
    assert no_progress(rows, settings) is not None


def test_an_a_b_alternation_trips_at_six(settings) -> None:
    """[A,B,A,B,A,B] -- neither call repeats consecutively, both go nowhere."""
    rows: list[AgentStep] = []
    for iteration in range(1, 4):
        rows.append(_row(len(rows) + 1, "read_file", {"path": "main.tex"},
                         iteration=iteration, result={"text": "unchanged"}))
        rows.append(_row(len(rows) + 1, "outline", {}, iteration=iteration,
                         result={"headings": 3}))
    assert alternating(rows, 6) is not None
    assert alternating(rows[:4], 6) is None
    # Not a consecutive repeat of either call, so only the alternation sees it.
    assert repeated_calls(rows, 4) is None
    assert no_progress(rows, settings) is not None


def test_three_compiles_with_one_signature_trip_the_diagnostic_detector(
        settings) -> None:
    diagnostics = _diagnostics(25)
    rows = [_compile_row(n, n, diagnostics) for n in range(1, 4)]

    assert stagnant_diagnostics(rows, 3) is not None
    assert stagnant_diagnostics(rows[:2], 3) is None
    assert no_progress(rows, settings) is not None


def test_a_compile_that_left_no_signature_is_not_stagnation() -> None:
    """A timed-out compile read no log, so it has nothing to compare.

    Treating a missing signature as "the same as last time" would halt a run
    whose real problem is a stopped compile worker -- which `run_compile`
    already reports as a retryable error the model can act on.
    """
    rows = [_compile_row(n, n, _diagnostics(25)) for n in range(1, 4)]
    rows[-1].tool_output = {**rows[-1].tool_output, "diagnostic_sha256": None}

    assert stagnant_diagnostics(rows, 3) is None


def test_progress_below_the_display_cut_is_still_progress() -> None:
    # The agent sees a ranked top-N. If the signature hashed only those, a run
    # fixing errors 51-80 of 80 would hash identically three times running and
    # be halted for stagnating while it was working.
    assert stagnant_diagnostics(compiles_fixing_only_unranked_errors(), 3) is None


def compiles_fixing_only_unranked_errors() -> list[AgentStep]:
    """Three compiles identical in their top 20 and shrinking below it.

    `read_log` hands the model `parse_log(text)[:limit]` with limit defaulting
    to 20, so these three look identical to the agent and are not.
    """
    return [
        _compile_row(seq, seq, _diagnostics(80 - 10 * seq))
        for seq in range(1, 4)
    ]
