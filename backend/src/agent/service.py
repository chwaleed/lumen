"""The agent's service layer: the routes' worth of validation and DB work.

It COMPOSES what the earlier phases already shipped and reimplements none of
it. Accept, reject, undo and the availability check are Phase 1's transaction
boundaries in `apply.py`; the queue handoff is Phase 4's `enqueue_task`; the
spend cap is `budget.py`; cancelling an in-flight build is the compile
feature's own `cancel_job`. What is new here is submit's two refusals -- one
active run per project, and the budget -- and the read-only shapes the panel
polls.

`quick_edit` is the exception to the composition: it is one model call with no
task, no overlay and no queue behind it. It still goes through `budget.py`,
because the cap is the one thing every path to a model has to share.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from fastapi import status as http_status
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from src.agent.apply import (
    UndoError,
    _resolve,
    accept_task,
    reject_task,
    undo_task,
)
from src.agent.budget import user_budget
from src.agent.graph.observe import HALT_CANCELLED
from src.agent.models import (
    EDIT_APPLIED,
    EDIT_CONFLICTED,
    EDIT_PENDING,
    OP_CREATE,
    TASK_ACTIVE_STATUSES,
    TASK_CANCELLED,
    TASK_TERMINAL_STATUSES,
    AgentConversation,
    AgentFileEdit,
    AgentQuickEdit,
    AgentStep,
    AgentTask,
)
from src.agent.overlay import overlay_rows
from src.agent.quick_edit import SelectionTooLarge, max_tokens_for
from src.agent.quick_edit import quick_edit as run_quick_edit
from src.agent.replacements import ReplacementError
from src.agent.schemas import (
    AppliedFile,
    ConversationCreate,
    FileDiff,
    QuickEditRequest,
    TaskCreate,
)
from src.auth.models import User
from src.compiles.models import TERMINAL_STATUSES as COMPILE_TERMINAL
from src.compiles.models import CompileJob
from src.compiles.service import cancel_job
from src.core.config import Settings
from src.core.security import ensure_utc, utc_now
from src.file_snapshots.service import content_hash, get_latest_file_snapshot
from src.projects.models import Project
from src.shared.project_access import projects_exception
from src.shared.project_files import project_source_paths

logger = logging.getLogger(__name__)

ACTIVE_CONFLICT = (
    "This project already has an agent run in progress; it is {status}. "
    "Finish, reject or cancel it before starting another."
)
OVER_BUDGET = (
    "You have used {spent} of your {cap} microdollar agent budget for the "
    "last 24 hours, which leaves fewer than {floor} tokens to work with. "
    "Try again later."
)
OVER_BUDGET_EDIT = (
    "You have used {spent} of your {cap} microdollar AI budget for the last 24 "
    "hours, which is not enough left for this edit. Try again later."
)


def _enqueue(task: AgentTask) -> None:
    """Hand the task to Phase 4's queue. Best effort, and deliberately so.

    Imported inside the call because `src.agent.worker` imports DBOS, and the
    API process neither launches it nor needs it to answer a request -- the
    worker runs on the host, where it can reach the Docker socket.

    `client_enqueue_task` and not `enqueue_task` for that same reason: the
    in-process enqueue needs a launched DBOS, so here it raised on every
    submit ever made and this function logged it and moved on. The sweep was
    doing all the work and a user watched `queued` for minutes. The client
    writes the queue row over the system database instead, which needs no
    runtime in this process.

    A failed enqueue is logged, not raised. The task row is already committed,
    `queued`, and visible in the panel, and the sweep re-enqueues a stranded
    non-terminal task on its next pass rather than failing it. Raising would
    turn a submit that already succeeded into a 500 and leave the row holding
    the project's one active slot with no way for the user to see why.

    The seam tests patch this symbol, which is why the enqueue lives behind a
    module-level name instead of inline.
    """
    try:
        from src.agent.worker import client_enqueue_task

        client_enqueue_task(task.id, task.user_id)
    except Exception:  # noqa: BLE001 - the sweep is the backstop
        logger.exception("could not enqueue agent task %s; left for the sweep", task.id)


def create_conversation(
    session: Session, project: Project, user: User, payload: ConversationCreate
) -> AgentConversation:
    """Start a thread. The panel's New chat button, server side.

    Nothing else happens here: a conversation with no messages is exactly what
    an empty composer is, and the first submit against it is what gives it a
    first turn. Creating it eagerly rather than on first submit is what lets
    the panel show the thread before the user has committed to a prompt.
    """
    conversation = AgentConversation(
        project_id=project.id, user_id=user.id, title=payload.title)
    session.add(conversation)
    session.commit()
    session.refresh(conversation)
    return conversation


def list_conversations(
    session: Session, project: Project
) -> list[AgentConversation]:
    """This project's threads, most recently used first.

    By `updated_at` and not `created_at`: this is a recents list, and the
    thread a user wants to carry on from is the one they last sent a message
    to, which need not be the newest one they started.
    """
    return list(
        session.exec(
            select(AgentConversation)
            .where(AgentConversation.project_id == project.id)
            .order_by(AgentConversation.updated_at.desc(), AgentConversation.id.desc())
        ).all()
    )


def get_conversation(
    session: Session, project: Project, conversation_id: int
) -> AgentConversation:
    """One thread of THIS project. 404 for anything else, per ADR 0003.

    Both sides of the check, like `get_task`: existing but belonging to another
    project is a 404 too. Without that, a submit could attach a run to a thread
    about a different document and the agent would be replayed a conversation
    it has no business seeing.
    """
    conversation = session.get(AgentConversation, conversation_id)
    if conversation is None or conversation.project_id != project.id:
        raise projects_exception(
            "Agent conversation not found.", http_status.HTTP_404_NOT_FOUND
        )
    return conversation


def submit_task(
    session: Session,
    project: Project,
    user: User,
    payload: TaskCreate,
    settings: Settings,
) -> AgentTask:
    """Create a run, snapshot its ceilings, and enqueue it.

    Two refusals, and they are different kinds. One active run per project is a
    409: `awaiting_review` is ACTIVE, so a reviewed run still holds the slot and
    starting another would interleave two overlays on one project. Being over
    budget is a 429: a quota, not a validation error, and answered here rather
    than at claim so that a rejected run says so immediately instead of sitting
    queued looking broken.

    The 409 covers a threaded submit too, deliberately. Review is per message
    and accepted as you go, so the next message in a thread waits for this one
    to be settled -- threading adds turns to a conversation, it does not add
    concurrency to a project.

    `conversation_id` is resolved BEFORE the active check so a request naming
    someone else's thread is a 404 rather than a 409 about an unrelated run.
    """
    conversation = (
        None if payload.conversation_id is None
        else get_conversation(session, project, payload.conversation_id)
    )

    active = session.exec(
        select(AgentTask).where(
            AgentTask.project_id == project.id,
            AgentTask.status.in_(TASK_ACTIVE_STATUSES),
        )
    ).first()
    if active is not None:
        raise projects_exception(
            ACTIVE_CONFLICT.format(status=active.status),
            http_status.HTTP_409_CONFLICT,
        )

    # Priced at the SUBMITTED model's rate: what is left buys five times as
    # many Haiku tokens as Opus ones, and clamping a Haiku run at Opus rates
    # would cut it to a fifth of what the user had already paid for.
    budget = user_budget(session, user.id, settings, payload.model)
    if budget.max_tokens < settings.agent_min_tokens:
        raise projects_exception(
            OVER_BUDGET.format(
                spent=budget.spent,
                cap=settings.agent_user_cost_cap_microdollars,
                floor=settings.agent_min_tokens,
            ),
            http_status.HTTP_429_TOO_MANY_REQUESTS,
        )

    task = AgentTask(
        project_id=project.id,
        user_id=user.id,
        prompt=payload.prompt,
        mode=payload.mode,
        # Snapshotted like the ceilings, and for the same reason: the panel's
        # picker moves between messages, so the row has to remember which
        # model this one ran on. Everything that prices the run reads it here.
        #
        # SWITCHING MODEL MID-CONVERSATION IS NOT FREE, and the cost is not
        # obvious from this line. Prompt caches are per-model, and a change of
        # model (like any change of thinking or top-level effort) invalidates
        # the whole cached prefix behind it -- not just the tail. Cache reads
        # cost a tenth of the input rate and carry 60-98% of our tokens, so
        # the first message after a switch re-pays FULL input price for the
        # entire conversation history, not for the new message. On a long
        # thread that one turn can cost more than every turn before it.
        #
        # Per-message switching is still what we want -- a cheap model for a
        # follow-up question is worth more than the cache it drops, and the
        # user is the one who knows which. This comment is here so the next
        # person reads it as a deliberate trade and not as free flexibility.
        model=payload.model,
        conversation_id=None if conversation is None else conversation.id,
        # Snapshotted, so the limits a run started under cannot move under it.
        # `max_tokens` is the CLAMPED one -- the per-run ceiling is only an
        # upper bound, and the daily cap is what binds (§6.1).
        max_iterations=settings.agent_max_iterations,
        max_compiles=settings.agent_max_compiles,
        max_tokens=budget.max_tokens,
    )
    session.add(task)
    try:
        session.commit()
    except IntegrityError:
        # Two submits racing. The check above loses that race by construction;
        # `uq_agent_tasks_active_project` is the guarantee with teeth, and this
        # turns its rejection into the same 409 rather than a 500.
        session.rollback()
        raise projects_exception(
            ACTIVE_CONFLICT.format(status="starting"),
            http_status.HTTP_409_CONFLICT,
        ) from None
    session.refresh(task)

    if conversation is not None:
        # Touched so the recents list orders by USE. Written after the task
        # commits, so a submit refused by the active check or the unique index
        # does not move a thread the user never got to send to.
        conversation.updated_at = utc_now()
        session.add(conversation)
        session.commit()

    _enqueue(task)
    return task


def quick_edit(
    session: Session,
    project: Project,
    user: User,
    payload: QuickEditRequest,
    settings: Settings,
) -> str:
    """One model call, priced against the same daily cap as a run.

    No task row, no overlay and no enqueue: there is nothing to track, because
    the call either returns the replacement to the editor or it does not. What
    it DOES share with submit is the budget, and in the same direction -- 429
    past the cap -- because a path to the model that spent from nothing would
    be §6.1's attack with the task row removed.

    The 429 is answered against `max_tokens_for`, the ceiling this exact
    request will carry, rather than against `agent_min_tokens`: that floor is
    the smallest run worth starting and refusing a 300-token edit by it would
    reject every quick edit while $4 of budget was still unspent.

    The spend row is written and COMMITTED before a refusal is raised. A
    refusal is an HTTP 200 that billed for the input it read, so the row has to
    outlive the 422 the user sees; losing it would make refusals the cheap way
    to spend uncounted.
    """
    needed = max_tokens_for(payload.selection, settings)
    budget = user_budget(session, user.id, settings)
    if budget.max_tokens < needed:
        raise projects_exception(
            OVER_BUDGET_EDIT.format(
                spent=budget.spent,
                cap=settings.agent_user_cost_cap_microdollars,
            ),
            http_status.HTTP_429_TOO_MANY_REQUESTS,
        )

    try:
        result = run_quick_edit(
            payload.selection, payload.instruction, settings, path=payload.path
        )
    except SelectionTooLarge as exc:
        raise projects_exception(
            str(exc), http_status.HTTP_413_CONTENT_TOO_LARGE
        ) from None

    session.add(AgentQuickEdit(
        user_id=user.id,
        project_id=project.id,
        input_tokens=result.input_tokens,
        cache_creation_tokens=result.cache_creation_tokens,
        cache_read_tokens=result.cache_read_tokens,
        output_tokens=result.output_tokens,
        cost_microdollars=result.cost_microdollars,
    ))
    session.commit()

    if result.refusal is not None:
        raise projects_exception(
            result.refusal, http_status.HTTP_422_UNPROCESSABLE_CONTENT
        )
    return result.replacement


def list_tasks(session: Session, project: Project) -> list[AgentTask]:
    """This project's runs, newest first."""
    return list(
        session.exec(
            select(AgentTask)
            .where(AgentTask.project_id == project.id)
            .order_by(AgentTask.created_at.desc(), AgentTask.id.desc())
        ).all()
    )


def get_task(session: Session, project: Project, task_id: int) -> AgentTask:
    """One run of THIS project. 404 for anything else, per ADR 0003."""
    task = session.get(AgentTask, task_id)
    if task is None or task.project_id != project.id:
        raise projects_exception("Agent task not found.", http_status.HTTP_404_NOT_FOUND)
    return task


def task_steps(
    session: Session, task: AgentTask, limit: int = 100, offset: int = 0
) -> tuple[list[AgentStep], int]:
    """A page of the transcript, oldest first, with the total beside it.

    Oldest first because the panel appends while a run is going and a reversed
    list would jump the viewport on every poll.
    """
    total = session.exec(
        select(func.count()).select_from(AgentStep).where(AgentStep.task_id == task.id)
    ).one()
    rows = session.exec(
        select(AgentStep)
        .where(AgentStep.task_id == task.id)
        .order_by(AgentStep.seq)
        .offset(offset)
        .limit(limit)
    ).all()
    return list(rows), total


def task_step(session: Session, task: AgentTask, seq: int) -> AgentStep:
    """One transcript row of THIS task, in full. 404 for anything else.

    By `seq` and not by id: `seq` is the position the list already shipped, and
    it is what the panel has in hand when a user expands a row.
    """
    step = session.exec(
        select(AgentStep).where(AgentStep.task_id == task.id, AgentStep.seq == seq)
    ).first()
    if step is None:
        raise projects_exception(
            "Agent task step not found.", http_status.HTTP_404_NOT_FOUND
        )
    return step


def payloads_pruned(
    task: AgentTask, settings: Settings, now: datetime | None = None
) -> bool:
    """Whether the sweep has redacted this task's step payloads -- §7.1.

    Derived from the TASK, deliberately, because it is the task the sweep
    selects on: `prune_step_payloads` nulls three columns and leaves nothing on
    the row to tell a redacted payload from one that was never written. The
    same two conditions it uses, so the answer cannot drift from the thing it
    describes -- terminal, and finished before the retention cutoff.

    A step row read from a pruned task therefore reports pruned even if it was
    an empty `plan` row to begin with. That is the safe direction: "no longer
    retained" on a row that held nothing is a true statement about the run,
    while an empty box on a row whose payload existed is a bug report.
    """
    if task.status not in TASK_TERMINAL_STATUSES or task.finished_at is None:
        return False
    cutoff = (now or utc_now()) - timedelta(
        days=settings.agent_step_payload_retention_days
    )
    return ensure_utc(task.finished_at) < cutoff


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


# tool_name -> the one line it reads as, from the `tool_output` its recorder in
# `tools/` writes. Keys come from those writers and not from the tool
# signatures: `read_log` records {"diagnostics": <count>}, not a list.
_SUMMARIES = {
    "list_files": lambda out: _plural(out["files"], "file"),
    "outline": lambda out: _plural(out["headings"], "heading"),
    "read_file": lambda out: out["path"],
    "edit_file": lambda out: (
        f"{out['path']} · {_plural(out['replaced'], 'replacement')}"
    ),
    "write_file": lambda out: f"{out['path']} · {_plural(out['bytes'], 'byte')}",
    "search": lambda out: (
        _plural(out["hits"], "hit") + (" · capped" if out.get("capped") else "")
    ),
    "locate": lambda out: (
        _plural(out["positions"], "position")
        + (" · stale" if out.get("stale") else "")
    ),
    "compile": lambda out: (
        f"{out['status']} · {_plural(out['error_count'], 'error')}"
    ),
    "read_log": lambda out: _plural(out["diagnostics"], "diagnostic"),
}


def step_summary(tool_name: str | None, tool_output: dict | None) -> str | None:
    """A tool row's one human line, or None.

    None and never a dump of the payload: the whole point of keeping
    `tool_output` off the list response is that it holds truncated file bodies,
    and `{"path": "main.tex", "content_sha256": "9f2c..."}` on screen is the
    blank row's problem with extra steps. A tool with no rule here, a `plan`
    row, a payload the sweep has redacted and a shape that has moved since it
    was written all fall back to None, and the panel shows `message` or the
    detail route instead.
    """
    rule = _SUMMARIES.get(tool_name or "")
    if rule is None or not tool_output:
        return None
    try:
        return rule(tool_output)
    except (KeyError, TypeError):
        # An old row whose payload predates the current shape. The transcript
        # is a read, and one renamed key must not 500 the panel's poll.
        return None


def _conflicted(session: Session, task: AgentTask, row: AgentFileEdit) -> bool:
    """Would accept refuse this row?

    Asked by REPLAYING accept's own resolution rather than by comparing version
    numbers, because that is the behaviour that makes staged edits usable: a
    human editing a different paragraph moves the base and is still not a
    conflict. Answering it any other way here would flag rows accept then
    applies happily, and the panel's warning would mean nothing.
    """
    if row.status == EDIT_CONFLICTED:
        return True
    if row.status != EDIT_PENDING:
        return False

    if row.op == OP_CREATE:
        # The other half of accept's refusal: the human can add the file while
        # the run waits for review, and two entries sharing one path make the
        # materialiser write whichever it reaches last. Per create row, which a
        # run stages a handful of at most.
        project = session.get(Project, task.project_id)
        if project is None:
            return True
        return row.path in {rel for _, rel in project_source_paths(session, project)}

    try:
        _resolve(session, row)
    except ReplacementError:
        return True
    return False


def _drifted(session: Session, row: AgentFileEdit) -> bool:
    """Has anything OTHER THAN THIS RUN changed the file? A warning, never a
    blocker.

    Both sides of the comparison are the project's COMMITTED content, which is
    what makes the answer mean "someone else": the snapshot this run was
    working from, against the snapshot the project has now. The run's own
    staged edits are in the overlay and appear in neither.

    `base_content_sha256` is that baseline. `stage_edit` sets it from the
    then-latest snapshot on the first edit to a path and deliberately never
    moves it afterwards, so it is exactly the committed content the run read.

    This used to consult the run's read set first, on the reading that §13's
    drift is about what the agent SAW. It cannot be read that way: `read_file`
    serves the overlay-MERGED view, so every read after the first edit records
    the hash of the run's own staged content, and comparing that against the
    project reported drift on every file the agent edited and read back -- which
    is nearly every file it puts up for review. A warning that fires every time
    is one the reviewer learns to skip. Nor did the read set hold anything the
    base does not: a read before the first edit saw committed content, which is
    the base, and after it the overlay wins.
    """
    if row.op == OP_CREATE or row.file_entry_id is None:
        # Nothing preceded a create, so it has no version to have drifted from;
        # a null entry means the file is gone, which `conflicted` already says
        # in stronger terms.
        return False

    snapshot = get_latest_file_snapshot(session, row.file_entry_id)
    if row.status == EDIT_APPLIED:
        # Accept moved the project itself, so this run's committed baseline is
        # now the snapshot it wrote, and drift is anything written since.
        # `apply.py` decides undo-ability by this same test, so the panel's
        # warning and undo's refusal cannot disagree.
        return snapshot is None or snapshot.id != row.applied_snapshot_id

    current = content_hash("" if snapshot is None else snapshot.content)
    return row.base_content_sha256 is not None and row.base_content_sha256 != current


def task_diff(session: Session, task: AgentTask) -> list[FileDiff]:
    """The overlay as the review panel reads it, conflict and drift per file."""
    return [
        FileDiff(
            path=row.path,
            op=row.op,
            status=row.status,
            preview_content=row.preview_content,
            conflicted=_conflicted(session, task, row),
            drifted=_drifted(session, row),
        )
        for row in overlay_rows(session, task.id)
    ]


def accept(
    session: Session,
    task: AgentTask,
    paths: list[str] | None,
    settings: Settings,
) -> list[AppliedFile]:
    """Phase 1's `accept_task`. The route adds auth, 404s and serialisation."""
    return accept_task(session, task, paths=paths, settings=settings)


def reject(
    session: Session, task: AgentTask, paths: list[str] | None
) -> list[AppliedFile]:
    """Phase 1's `reject_task`, unchanged: the project was never touched."""
    return reject_task(session, task, paths=paths)


def undo(session: Session, task: AgentTask) -> list[AppliedFile]:
    """Phase 1's `undo_task`, with its one refusal turned into a 409.

    `UndoError` means a file has moved since the run was accepted, so undoing
    would discard that work. The rollback matters: the refusal can come from
    the second loop, after earlier rows have already written restoring
    snapshots, and leaving those in the session would commit half an undo on
    the next request to borrow the connection.
    """
    try:
        return undo_task(session, task)
    except UndoError as exc:
        session.rollback()
        raise projects_exception(str(exc), http_status.HTTP_409_CONFLICT) from None


def cancel_task(session: Session, task: AgentTask) -> AgentTask:
    """Stop a run, and stop the build it is waiting on.

    The status is written first so `observe` halts on its next pass even if the
    kill below is slow, and the compile is cancelled through the compile
    feature's own `cancel_job` -- otherwise a user who cancels waits out a
    300-second build watching a spinner.

    Pending overlay rows are left pending. They are partial work the user can
    still look at, and the sweeper clears them; promoting them to review would
    claim the project's active slot for a run the user just stopped.
    """
    if task.status in TASK_TERMINAL_STATUSES:
        raise projects_exception(
            f"This run has already finished; it is {task.status}.",
            http_status.HTTP_409_CONFLICT,
        )

    task.status = TASK_CANCELLED
    task.halt_reason = HALT_CANCELLED
    # Set HERE as well as in `observe`, because a run cancelled while still
    # QUEUED never reaches `observe` at all -- it has no workflow running to
    # notice the status -- so the reason would stay NULL for ever on the one
    # terminal state that most obviously has a reason. Seen live: a task
    # cancelled from the panel before the worker picked it up came back
    # `cancelled` with `finished_at` set and nothing to show the user.
    #
    # `observe`'s own constant, not a second string: the panel renders this
    # field as the explanation, and two wordings for one event is how a UI ends
    # up matching on prose.
    task.finished_at = utc_now()
    session.add(task)
    session.commit()

    jobs = session.exec(
        select(CompileJob).where(
            CompileJob.agent_task_id == task.id,
            CompileJob.status.notin_(list(COMPILE_TERMINAL)),
        )
    ).all()
    for job in jobs:
        cancel_job(session, job)

    session.refresh(task)
    return task
