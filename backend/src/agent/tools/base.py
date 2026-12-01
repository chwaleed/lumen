"""What every tool shares: its error type and how a call becomes a step row."""
from __future__ import annotations

import dataclasses
import hashlib
import json
from collections.abc import Callable
from contextlib import AbstractContextManager as ContextManager
from dataclasses import dataclass

from sqlalchemy.sql.elements import ColumnElement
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


def _jsonable(value: object) -> object:
    """A tool result as JSON. Honours `as_dict` before falling back to the fields.

    `as_dict` first because `Diagnostic` defines one that deliberately OMITS
    `raw` -- the verbatim log text `read_log`'s whole security argument keeps
    away from the model. `dataclasses.asdict` would put it back and count bytes
    the instrument exists to prove absent.
    """
    as_dict = getattr(value, "as_dict", None)
    if callable(as_dict):
        return as_dict()
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return dataclasses.asdict(value)
    raise TypeError(f"{type(value).__name__} is not a tool result shape.")


def result_bytes(result: object) -> int:
    """How many bytes of `result` will occupy the model's context.

    ONE definition for all five recorders, because §1.1 SUMS their
    `result_bytes` into `retrieval_tokens` to judge whether retrieval earns its
    cost -- and until this existed the sum added up four different
    measurements. `read_file` counted the slice it returned; `search` counted
    hit TEXT and dropped the path, line number and bucket around it (~40 B a
    hit, so a 200-hit search undercounted by ~8 KB); `outline`, `locate` and
    `read_log` counted `len(repr(...))`, which is Python punctuation, quoting
    and a repeated field name per record that the model never sees. The error
    did not even have a consistent sign, so the instrument could not support
    the one decision it exists for.

    JSON is the serialisation, and compactly, because that is the form a tool
    result crosses into context in: Phase 3 hands the model a tool_result
    block, and `AgentStep.tool_output` is itself a JSON column. So the number
    is the WHOLE result object, not the one field a tool happens to think of as
    its payload -- a search hit's path is as much context as its text.

    An approximation of tokens and not a count of them, deliberately: a
    tokeniser would make every tool call depend on a model vocabulary, and
    there is no model anywhere in this package by design. Bytes are monotone in
    tokens, which is all a cost/benefit ratio needs.
    """
    return len(
        json.dumps(result, default=_jsonable, separators=(",", ":")).encode("utf-8")
    )


def canonical_json(value: object) -> str:
    """The one serialisation every digest in this project is taken over.

    All four arguments are deliberate and all four defaults are wrong for a
    hash: unsorted keys, ", "/": " separators and \\uXXXX escaping each give two
    writers two digests for one value. A digest that disagrees across writers
    makes every repeat look novel, so the no-progress detector silently never
    fires -- and nothing fails, which is the part that makes it expensive.
    """
    return json.dumps(
        value, default=_jsonable, sort_keys=True,
        separators=(",", ":"), ensure_ascii=False,
    )


def _sha256(value: object) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def args_hash(tool_input: dict | None) -> str | None:
    """A tool call's arguments, or None for a step that made no call.

    None rather than the digest of `null`: a plan step has no arguments, and
    giving every one of them the same digest would make the repeat detector
    read consecutive model turns as a repeated tool call.
    """
    return None if tool_input is None else _sha256(tool_input)


def result_hash(result: object) -> str | None:
    """A tool result, over the same serialisation `result_bytes` measures.

    Same `_jsonable`, so `Diagnostic.as_dict`'s omission of `raw` holds here
    too: the verbatim log never reaches the model, so it must not be able to
    change the digest the detector compares.
    """
    return None if result is None else _sha256(result)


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


def _matches(column, value) -> ColumnElement[bool]:
    """`column = value`, or `column IS NULL` when the value is None.

    Spelled out because neither shorthand works for both: `column == None`
    renders IS NULL but reads to every later reader as the bug linters flag it
    as, and `column.is_(value)` renders `IS 'read_file'`, which SQLite accepts
    and Postgres rejects -- so the dialect the suite runs on would not catch it.
    """
    return column.is_(None) if value is None else column == value


def _already_recorded(
    session: Session,
    task_id: int,
    *,
    node: str,
    iteration: int,
    tool_name: str | None,
    tool_args_sha256: str | None,
) -> AgentStep | None:
    """This step's existing row, if the iteration being replayed wrote one.

    (iteration, node, tool_name, tool_args_sha256) is what makes two records
    the same LOGICAL step, and it is not a new invention: `act`'s replay guard
    keys a guarded compile on (iteration, tool_name, args), and
    `progress.py:_without_replays` deduplicates the no-progress detectors on
    exactly that triple. `node` is the fourth field because `plan` and
    `observe` both leave `tool_name` and the args digest NULL, and the graph
    routes plan -> act* -> observe -> plan with `observe` owning the increment,
    so each writes at most one row per iteration.

    `iteration` is in the key and that is the whole safety argument: the same
    call made again in a LATER iteration was asked after the agent changed
    something, so it stays a separate row and the repeat detectors can still
    see the loop. Within ONE iteration a replay and a deliberate duplicate call
    are indistinguishable -- the model would have to ask the identical question
    twice in one turn -- and collapsing them is the safe direction, matching
    what `_without_replays` already decided.

    Ordered by `seq` so a transcript that already carries pre-fix duplicates
    converges on the first row rather than ping-ponging between them.
    """
    return session.exec(
        select(AgentStep)
        .where(
            AgentStep.task_id == task_id,
            AgentStep.iteration == iteration,
            AgentStep.node == node,
            _matches(AgentStep.tool_name, tool_name),
            _matches(AgentStep.tool_args_sha256, tool_args_sha256),
        )
        .order_by(AgentStep.seq)
    ).first()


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
    # New in Phase 3. All keyword-only and all defaulted, so Phase 2's five
    # existing call sites keep compiling untouched.
    tool_args_sha256: str | None = None,
    result_sha256: str | None = None,
    input_tokens: int | None = None,
    cache_creation_tokens: int | None = None,
    cache_read_tokens: int | None = None,
    output_tokens: int | None = None,
    cost_microdollars: int | None = None,
    duration_ms: int | None = None,
    error: str | None = None,
) -> AgentStep:
    """Append one step, or refresh the one this step already has. D14.

    Idempotent per logical step, because DBOS replay granularity is one
    ITERATION and not one step (ADR 0012): a recovered run re-executes the tool
    calls of the iteration it died in and re-records every one of them. With
    `seq` as max+1 and nothing else, each re-record claimed a fresh position and
    the unique index on (task_id, seq) was satisfied by two rows describing one
    call -- and four of those under the default `AGENT_REPEAT_LIMIT` of 4 are
    the exact shape `repeated_calls` halts a working run for.

    The commit stays with the tool so a step row and whatever it staged land in
    the same transaction -- a crash between them would otherwise leave a step
    claiming an edit that is not there.

    The hashes are passed in rather than derived from `tool_input` and
    `tool_output` here, because what a tool RETURNS is not what it records: the
    `tool_output` column holds a summary (counts and `result_bytes`), while the
    digest the no-progress detector compares has to be over the full result the
    model was handed. Deriving them here would hash the summary, and two calls
    returning different documents with the same line count would then look
    identical.
    """
    step = _already_recorded(
        session, task.id, node=node, iteration=iteration,
        tool_name=tool_name, tool_args_sha256=tool_args_sha256,
    )
    if step is None:
        # Only a step that has no row yet takes a position. `seq` stays a
        # derivation rather than becoming a parameter -- the other fix
        # models.py:129 offers -- because the position of a step is not
        # something any of the twelve call sites knows: `act` cannot count how
        # many tools the iteration before it ran, and a deterministic `seq`
        # computed per caller would be twelve chances to compute it
        # differently. This is the upsert, keyed on the identity the rest of
        # the package already keys replays on.
        step = AgentStep(
            task_id=task.id,
            seq=next_seq(session, task.id),
            node=node,
            iteration=iteration,
            tool_name=tool_name,
            tool_args_sha256=tool_args_sha256,
        )
    # Assigned on both paths, so a replay REFRESHES rather than skips: the
    # re-executed call really ran, and its duration and result are the current
    # truth. A step that crashed and left `error` set then succeeds on resume,
    # and the row has to stop claiming the failure.
    step.tool_input = tool_input
    step.tool_output = tool_output
    step.message = message
    step.result_sha256 = result_sha256
    step.input_tokens = input_tokens
    step.cache_creation_tokens = cache_creation_tokens
    step.cache_read_tokens = cache_read_tokens
    step.output_tokens = output_tokens
    step.cost_microdollars = cost_microdollars
    step.duration_ms = duration_ms
    step.error = error
    session.add(step)
    return step
