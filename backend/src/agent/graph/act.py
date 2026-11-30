"""The `act` node: exactly one tool call per execution, replay-safe compile.

Two properties carry the whole design, and both are about what a RESUMED run
does:

1. One call per execution. LangGraph re-executes an incomplete node from the
   top, so a node that ran three tools and crashed on the third would re-run
   the first two. Executing one and leaving the rest in `pending_tool_calls` is
   the only shape where "re-run the node" is cheap. It is also the fix for the
   Phase 2 carry-in where `read_log` could answer from a stale log: that needs
   a compile running beside it, and nothing here runs two tools at once.

2. Results are BUFFERED into `state["tool_results"]`, never emitted. The API
   rejects a follow-up where any `tool_use` id lacks a matching `tool_result`,
   and parallel results must arrive in ONE user message, so `plan` flushes the
   buffer as a single turn once `pending_tool_calls` is empty. Emitting one
   result per execution is a 400 at runtime that no stub can catch, because a
   stub accepts any shape.

`act` does NOT call `record_step` for a call that SUCCEEDS. All nine tools write
their own `node="tool"` row from inside their own transaction, and the hashes,
`duration_ms` and `error` reach the row the TOOL writes. A `record_step` there
would be a second row per call.

A call that FAILS is the exception, and it has to be: the tool raised inside its
own transaction, so that transaction rolled back and `record_step` never ran.
`agent_steps` promises the opposite -- "a failed step is a row with `error` set,
not a missing row" (models.py:122) -- and §10 wants a run reconstructable from
the transcript alone. Four failing `read_file` calls in a row were leaving no
trace at all, which also made `repeated_errors` nearly dead: it keys on
`(tool_name, args, error)` and nothing was writing an error. So the rule is one
row per call either way, written by the tool when it returns and by `act` when
it raises.
"""
from __future__ import annotations

import dataclasses
from collections.abc import Callable

from sqlmodel import select

from src.agent.graph.envelope import wrap_tool_result
from src.agent.graph.state import AgentState
from src.agent.models import AgentStep, AgentTask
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
from src.agent.tools.base import (
    ToolContext,
    ToolError,
    args_hash,
    canonical_json,
    record_step,
)
from src.agent.tools.compiling import CompileOutcome
from src.core.config import Settings

TOOL_REGISTRY: dict[str, Callable] = {
    "list_files": list_files, "read_file": read_file, "outline": outline,
    "locate": locate, "search": search, "edit_file": edit_file,
    "write_file": write_file, "read_log": read_log,
    # The model-facing name is `compile`; the Python name is `run_compile`,
    # because `compile` is a builtin and shadowing it in that namespace is a
    # trap for every later reader. tools/__init__.py says the same.
    "compile": run_compile,
}

# `compile` only. `edit_file` and `write_file` are idempotent because they
# upsert on (task_id, path), and every read tool is idempotent by definition --
# re-running one costs a duplicate transcript row and nothing else. A replayed
# compile enqueues a SECOND job, blocks on it, and spends a unit of
# `max_compiles` for an answer already in the transcript.
_REPLAY_GUARDED = frozenset({"compile"})

# What a replayed compile is allowed to hand back, taken from the dataclass the
# tool itself returns so the two cannot drift. `tool_output` is a transcript
# SUMMARY and a superset: it also carries `diagnostic_sha256`, which exists for
# the no-progress detector and which the model has never been shown. Handing
# the row back whole would make a replayed compile's answer differ from the
# answer the same call gave the first time.
_COMPILE_RESULT_FIELDS = frozenset(
    field.name for field in dataclasses.fields(CompileOutcome))


def _recorded_outcome(ctx: ToolContext, name: str, arguments: dict) -> dict | None:
    """A guarded call's own recorded result, if this iteration already made it.

    Keyed on `(iteration, tool_name, tool_args_sha256)` from `agent_steps`,
    which is the only place a resumed run can learn what it already did: state
    is rebuilt from the last checkpoint, and the checkpoint `act` resumes from
    is the one `plan` wrote -- so it still lists every call as pending.

    Scoped to the iteration on purpose. A compile in a LATER iteration is asked
    after the agent changed something, so it is a new question with the same
    arguments and must really run.

    What this does not do: suppress the duplicate transcript row. `seq` is
    `max+1`, so the guard stops the side effect, not the row -- except for a
    guarded hit, which writes no row at all because no tool runs. Phase 4 owns
    idempotent `seq`.
    """
    if name not in _REPLAY_GUARDED:
        return None
    with ctx.session() as session:
        # The column, not the row: the session closes here and an ORM instance
        # would be detached. A NULL `tool_output` is indistinguishable from no
        # row at all, which falls through to re-executing -- the safe direction.
        recorded = session.exec(
            select(AgentStep.tool_output)
            .where(
                AgentStep.task_id == ctx.task_id,
                AgentStep.iteration == ctx.iteration,
                AgentStep.tool_name == name,
                AgentStep.tool_args_sha256 == args_hash(arguments),
            )
            .order_by(AgentStep.seq.desc())
        ).first()
    if not recorded or not _COMPILE_RESULT_FIELDS <= recorded.keys():
        # A row that cannot answer the call in full is no answer: re-executing
        # costs a compile, while a half-populated result silently lies to the
        # model about a build it never saw.
        return None
    return {field: recorded[field] for field in _COMPILE_RESULT_FIELDS}


def _answer(
    call: dict,
    payload: object,
    *,
    settings: Settings | None = None,
    is_error: bool = False,
) -> dict:
    """The `tool_result` block that answers one `tool_use` id.

    `canonical_json` and not `str`: tool results are dataclasses, the model has
    to parse them, and the sorted-key compact form is the same serialisation
    every digest in the transcript is taken over -- so a replayed compile's
    recorded `tool_output` dict and a fresh `CompileOutcome` with the same
    fields produce the identical block.

    A successful result goes through the untrusted-channel envelope (§10): it
    is project text the model must read as DATA, and it is also where a
    prompt-injection attempt would arrive. Both halves of that existed and
    passed their own tests while connected to nothing -- `wrap_tool_result`
    had no caller -- so C17 was true of a function the graph never reached.

    An error passes through unwrapped, deliberately: that text is OUR prose
    about a refusal or a bad argument, not content from the project, and
    marking it untrusted would tell the model to distrust the one thing in the
    turn that it should act on.
    """
    if is_error or settings is None:
        content = payload if isinstance(payload, str) else canonical_json(payload)
    else:
        content = wrap_tool_result(
            call.get("name") or "tool",
            payload if isinstance(payload, str) else canonical_json(payload),
            settings,
        )
    block = {
        "type": "tool_result",
        "tool_use_id": call.get("id"),
        "content": content,
    }
    if is_error:
        block["is_error"] = True
    return block


def _record_failure(ctx: ToolContext, call: dict, message: str) -> None:
    """The step row the tool could not write, because it raised.

    Its transaction rolled back, so this opens a fresh one. Best-effort: a run
    must not die because its transcript write failed, and the alternative to a
    missing row is a lost tool result and the 400 this node exists to prevent.
    """
    arguments = call.get("input") or {}
    try:
        with ctx.session() as session:
            task = session.get(AgentTask, ctx.task_id)
            if task is None:
                return
            record_step(
                session, task, node="tool", iteration=ctx.iteration,
                tool_name=call.get("name"), tool_input=arguments,
                tool_args_sha256=args_hash(arguments), error=message,
            )
            session.commit()
    except Exception:  # noqa: BLE001 -- see the docstring
        pass


def _execute(call: dict, ctx: ToolContext) -> dict:
    """Run one call and turn whatever happens into exactly one answer.

    EVERY path returns a block, including every failure. A dropped result is a
    missing `tool_use_id` and therefore a 400 on the next request, so there is
    no such thing here as a call that goes unanswered.
    """
    name = call.get("name")
    arguments = call.get("input") or {}

    tool = TOOL_REGISTRY.get(name)
    if tool is None:
        message = (f"There is no tool called {name!r}. Call one of: "
                   f"{', '.join(sorted(TOOL_REGISTRY))}.")
        _record_failure(ctx, call, message)
        return _answer(call, message, is_error=True)

    recorded = _recorded_outcome(ctx, name, arguments)
    if recorded is not None:
        return _answer(call, recorded, settings=ctx.settings)

    try:
        # No `settings=`. Eight of the nine accept one, and `ctx.settings` is
        # already the Settings this run was built with -- passing a second
        # would override the ceiling a caller (or a test) tightened.
        result = tool(ctx, **arguments)
    except ToolError as error:
        # `retryable` is the only thing a caller decides on, and here it
        # decides what the model is told: a queue timeout is worth another
        # attempt, a refused path never will be. Both are emitted either way.
        advice = "" if error.retryable else " Retrying this call will not help."
        # The row the tool's rolled-back transaction could not write. Also what
        # makes `repeated_errors` able to fire at all: it keys on
        # (tool_name, args, error), and before this nothing wrote an error.
        _record_failure(ctx, call, str(error))
        return _answer(call, f"{error}{advice}", is_error=True)
    except Exception as error:  # noqa: BLE001 -- see below
        # Broad on purpose. The likeliest failure is the model inventing an
        # argument name, which is a TypeError from the call itself and not a
        # ToolError -- letting it escape would lose the result, and the next
        # request would be the 400 this node exists to prevent.
        message = f"{type(error).__name__}: {error}"
        _record_failure(ctx, call, message)
        return _answer(call, message, is_error=True)

    return _answer(call, result, settings=ctx.settings)


def act(state: AgentState, ctx: ToolContext) -> AgentState:
    """Execute the first pending call, buffer its result, keep the rest.

    Returns only the two keys it changes. Returning the whole state would
    re-append `messages` through `add_messages_whole`, duplicating the
    transcript on every pass.
    """
    pending = list(state.get("pending_tool_calls") or ())
    buffered = list(state.get("tool_results") or ())

    if not pending:
        # `plan` routes here only with calls pending, but a resumed graph can
        # re-enter a node whose work is already done. Doing nothing is right.
        return {"pending_tool_calls": [], "tool_results": buffered}

    return {
        "pending_tool_calls": pending[1:],
        "tool_results": [*buffered, _execute(pending[0], ctx)],
    }
