"""The no-progress signals: four detectors over the transcript, and one guard.

Pure functions over step rows. No session, no I/O and no graph, so each one is
exercised from a list of plain `AgentStep` objects -- which is also why they
read COLUMNS (`tool_args_sha256`, `result_sha256`, `error`,
`tool_output["diagnostic_sha256"]`) rather than re-deriving anything: the
digests were taken at the moment of the call, over the result the model was
actually handed, and nothing here can recompute that after the fact.

Each detector looks at the LAST `limit` calls rather than scanning the whole
transcript for a window that once matched. A run that looped, got nudged and
then recovered must stop being reported, or `observe`'s stall counter never
resets and the second stall halts a run for a loop it escaped ten iterations
ago -- which is a brake firing on history.

`no_progress` owns two things the individual detectors deliberately do not:
the decreasing-error exemption, which §8 applies to ALL FOUR signals, and the
replay deduplication. Both are explained where they are implemented.
"""
from __future__ import annotations

from collections.abc import Sequence

from src.agent.models import AgentStep
from src.core.config import Settings

# Each reason LEADS with the signal that fired, like the halt reasons in
# `observe`: Phase 5 branches on the prefix without parsing prose, and the
# sentence after it is what a human reads. `stall:` rather than `no_progress:`
# because the first trip is a nudge and only the second is a halt -- the text
# is reused for both, and a message beginning "no_progress" reads as a verdict.
STALL_REPEAT = ("stall: {tool} was called {count} times running with the same "
                "arguments and returned the same result every time.")
STALL_REPEAT_ERROR = ("stall: {tool} failed {count} times running with the same "
                      "arguments and the same error: {error}")
STALL_ALTERNATION = ("stall: alternated between {first} and {second} for {count} "
                     "calls without either result changing.")
STALL_DIAGNOSTICS = ("stall: {count} compiles running reported exactly the same "
                     "diagnostics ({errors} errors), so the edits between them "
                     "changed nothing the compiler could see.")

# The model-facing name of `run_compile`, which is what lands in `tool_name`.
COMPILE = "compile"
_SIGNATURE = "diagnostic_sha256"


def _tool_rows(steps: Sequence[AgentStep]) -> list[AgentStep]:
    """Only the rows a tool wrote. Model turns have `tool_name` NULL."""
    return [step for step in steps if step.tool_name is not None]


def _triple(step: AgentStep) -> tuple:
    """What makes two calls the same call: the tool, its arguments, its result.

    The result is in the key because arguments alone are not enough. Four
    reads of a file being edited carry identical arguments and are ordinary
    work; it is the result not moving that makes a loop.
    """
    return (step.tool_name, step.tool_args_sha256, step.result_sha256)


def _tail(steps: Sequence[AgentStep], limit: int) -> list[AgentStep] | None:
    """The last `limit` tool calls, or None if there are not that many yet."""
    rows = _tool_rows(steps)
    return rows[-limit:] if limit >= 1 and len(rows) >= limit else None


def repeated_calls(steps: Sequence[AgentStep], limit: int) -> str | None:
    """`limit` consecutive identical (tool, arguments, result) triples."""
    tail = _tail(steps, limit)
    if tail is None:
        return None
    # Failures are `repeated_errors`'s signal. A failed call has no result, so
    # a run of them shares a NULL `result_sha256` and would otherwise be
    # reported here as a repeated successful call.
    if any(step.error is not None for step in tail):
        return None
    if tail[0].result_sha256 is None:
        return None
    if len({_triple(step) for step in tail}) != 1:
        return None
    return STALL_REPEAT.format(tool=tail[0].tool_name, count=limit)


def repeated_errors(steps: Sequence[AgentStep], limit: int) -> str | None:
    """`limit` consecutive identical (tool, arguments, error) triples.

    Its own detector and its own limit because a failing call is a different
    situation from a succeeding one: the agent is not being told anything new,
    and the message it keeps getting is worth naming in the reason.
    """
    tail = _tail(steps, limit)
    if tail is None or any(step.error is None for step in tail):
        return None
    if len({(step.tool_name, step.tool_args_sha256, step.error) for step in tail}) != 1:
        return None
    return STALL_REPEAT_ERROR.format(tool=tail[0].tool_name, count=limit,
                                     error=tail[0].error)


def alternating(steps: Sequence[AgentStep], limit: int) -> str | None:
    """[A,B,A,B,...] over the last `limit` calls, with both halves static.

    The loop `repeated_calls` cannot see: an agent reading a file and then
    outlining it, over and over, never repeats a call consecutively. Both
    halves have to be unchanging AND different from each other -- equal halves
    are a plain repeat, which belongs to `repeated_calls` and its own limit.
    """
    tail = _tail(steps, limit)
    if tail is None:
        return None
    evens = {_triple(step) for step in tail[0::2]}
    odds = {_triple(step) for step in tail[1::2]}
    if len(evens) != 1 or len(odds) != 1 or evens == odds:
        return None
    return STALL_ALTERNATION.format(first=tail[0].tool_name, second=tail[1].tool_name,
                                    count=limit)


def stagnant_diagnostics(steps: Sequence[AgentStep], limit: int) -> str | None:
    """`limit` consecutive compiles whose diagnostic signature is identical.

    The signature is hashed over the FULL deduplicated `parse_log` set by
    `_record_compile`, never the ranked top-N the agent is shown: a run fixing
    errors 51-80 of 80 sees an identical list three times running and is
    making progress, so a signature taken over the display slice would halt it
    for stagnating while it worked.

    A missing signature breaks the run rather than matching it. A compile that
    timed out left no log to parse, and reading "no diagnostics" as "the same
    diagnostics" would halt a run whose actual problem is a stopped compile
    worker -- which `run_compile` already reports as retryable.
    """
    compiles = [step for step in steps if step.tool_name == COMPILE]
    if limit < 1 or len(compiles) < limit:
        return None
    tail = compiles[-limit:]
    signatures = {(step.tool_output or {}).get(_SIGNATURE) for step in tail}
    if None in signatures or len(signatures) != 1:
        return None
    return STALL_DIAGNOSTICS.format(
        count=limit, errors=(tail[-1].tool_output or {}).get("error_count"))


def _without_replays(steps: Sequence[AgentStep]) -> list[AgentStep]:
    """Collapse rows that are the same call recorded twice.

    Task 4's replay guard covers `compile` only -- a compile already queued is
    not queued again -- so a node that crashed after a `read_file` re-executes
    it on resume and writes a second row with an identical
    (iteration, tool_name, tool_args_sha256). Counting raw rows turns one
    crash into a free repeat and four into a halt on a run that was working.

    `iteration` is in the key, so the same call made again in a LATER iteration
    survives: that is the repeat these detectors exist to catch. Within one
    iteration it cannot be told apart from a replay, and collapsing it is the
    safe direction -- the cost is a missed stall, not a halted working run.
    """
    seen: set[tuple] = set()
    kept: list[AgentStep] = []
    for step in _tool_rows(steps):
        key = (step.iteration, step.tool_name, step.tool_args_sha256)
        if key in seen:
            continue
        seen.add(key)
        kept.append(step)
    return kept


def _errors_decreasing(steps: Sequence[AgentStep], window: int) -> bool:
    """Is the error count strictly falling across the last `window` compiles?

    Read off `tool_output["error_count"]`, which `_record_compile` writes from
    the same `parse_log` pass the signature is hashed over, so the two cannot
    disagree about what a compile reported.

    The last `window` and not the whole run: a count that fell early and then
    sat still must stop granting the exemption, or the first productive stretch
    of a run buys it immunity for the rest.
    """
    counts = [
        (step.tool_output or {}).get("error_count")
        for step in steps if step.tool_name == COMPILE
    ]
    recent = [count for count in counts[-window:] if count is not None]
    return len(recent) >= 2 and all(
        before > after for before, after in zip(recent, recent[1:])
    )


def no_progress(steps: Sequence[AgentStep], settings: Settings) -> str | None:
    """The four signals, over deduplicated rows, behind the global exemption.

    §8: "none of the above fires while the error count is strictly decreasing
    across compiles" -- ALL FOUR, which is why the guard is here and not inside
    `stagnant_diagnostics`. An agent clearing fifty errors one at a time is
    making exactly the progress the agent exists to make, and its edits have
    the same `(edit_file, args, result)` shape every time; a per-detector
    exemption would leave `repeated_calls` to halt it anyway.

    Returned in signal order, and the first one wins: the reason is read by a
    human and by the nudge that tells the model what it has already tried, so
    naming one concrete thing beats listing every signal that happens to agree.
    """
    rows = _without_replays(steps)
    if _errors_decreasing(rows, settings.agent_no_progress_limit):
        return None
    return (
        repeated_calls(rows, settings.agent_repeat_limit)
        or repeated_errors(rows, settings.agent_repeat_error_limit)
        or alternating(rows, settings.agent_alternation_limit)
        or stagnant_diagnostics(rows, settings.agent_no_progress_limit)
    )
