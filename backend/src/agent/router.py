"""The agent routes: ten for a run, two for a conversation, and one for a
one-shot edit. Thin by construction: every one of them resolves the project,
calls `service.py`, and serialises what comes back.

Continuing a thread is NOT a route of its own -- it is `conversation_id` on
submit. A second submit endpoint would be a second place for the active-run
409 and the budget 429 to be enforced, and the one that got forgotten would be
the way around both.

Every route 404s for another user's project, and the 404 comes from the same
`get_project_for_user` the rest of the API uses -- ADR 0003, and the reason the
ownership test is parametrised over all ten rather than written out per route.
"""
from typing import Annotated

from fastapi import APIRouter, Depends, Query, status
from sqlmodel import Session

from src.agent import service
from src.agent.apply import undo_available
from src.agent.budget import is_costly
from src.agent.models import AgentStep, AgentTask
from src.agent.schemas import (
    ConversationCreate,
    ConversationResponse,
    DiffResponse,
    PathSelection,
    QuickEditRequest,
    QuickEditResponse,
    StepDetail,
    StepPage,
    StepResponse,
    TaskCreate,
    TaskResponse,
)
from src.auth.dependencies import get_current_active_user
from src.auth.models import User
from src.core.api_response import ApiResponse, ApiResponseBuilder
from src.core.config import Settings, get_settings
from src.db.session import get_session
from src.shared.project_access import get_project_for_user

router = APIRouter(prefix="/projects", tags=["agent"])

CurrentUser = Annotated[User, Depends(get_current_active_user)]
DbSession = Annotated[Session, Depends(get_session)]
AppSettings = Annotated[Settings, Depends(get_settings)]


def _task(session: Session, task: AgentTask, settings: Settings) -> dict:
    """One task row on the wire.

    `undo_available` is asked per task, including in the list. A project has
    tens of runs and the check reads the applied rows of each, so the cost is
    small and the alternative -- a button the panel offers and the API then
    refuses -- is worse.
    """
    return TaskResponse(
        id=task.id,
        status=task.status,
        mode=task.mode,
        prompt=task.prompt,
        conversation_id=task.conversation_id,
        iterations_used=task.iterations_used,
        max_iterations=task.max_iterations,
        compiles_used=task.compiles_used,
        max_compiles=task.max_compiles,
        # All four counters: `max_tokens` bounds what the model processed, and
        # the API's `input_tokens` is the uncached remainder only.
        tokens_used=(
            task.input_tokens
            + task.cache_creation_tokens
            + task.cache_read_tokens
            + task.output_tokens
        ),
        max_tokens=task.max_tokens,
        cost_microdollars=task.cost_microdollars,
        costly=is_costly(task, settings),
        halt_reason=task.halt_reason,
        summary=task.summary,
        review_expires_at=task.review_expires_at,
        undo_available=undo_available(session, task),
        created_at=task.created_at,
        started_at=task.started_at,
        finished_at=task.finished_at,
    ).model_dump()


def _step(step: AgentStep) -> StepResponse:
    """`tool_input` and `tool_output` are not here, and that is the point: they
    hold truncated file bodies, and `summary` is the one line the panel renders
    in their place. The payloads are the detail route's job."""
    return StepResponse(
        seq=step.seq,
        node=step.node,
        iteration=step.iteration,
        tool_name=step.tool_name,
        summary=service.step_summary(step.tool_name, step.tool_output),
        message=step.message,
        error=step.error,
        duration_ms=step.duration_ms,
        cost_microdollars=step.cost_microdollars,
        created_at=step.created_at,
    )


def _conversation(conversation) -> dict:
    return ConversationResponse(
        id=conversation.id,
        title=conversation.title,
        created_at=conversation.created_at,
        updated_at=conversation.updated_at,
    ).model_dump()


@router.post(
    "/{project_id}/agent/conversations",
    response_model=ApiResponse,
    status_code=status.HTTP_201_CREATED,
)
def post_conversation(
    project_id: int,
    payload: ConversationCreate,
    current_user: CurrentUser,
    session: DbSession,
) -> ApiResponse:
    """Start a thread. The panel's New chat button."""
    project = get_project_for_user(session, current_user, project_id)
    conversation = service.create_conversation(
        session, project, current_user, payload)
    return ApiResponseBuilder.success(
        data=_conversation(conversation), message="Agent conversation started."
    )


@router.get("/{project_id}/agent/conversations", response_model=ApiResponse)
def get_conversations(
    project_id: int, current_user: CurrentUser, session: DbSession
) -> ApiResponse:
    """This project's threads, most recently used first -- the recents list."""
    project = get_project_for_user(session, current_user, project_id)
    return ApiResponseBuilder.success(
        data=[_conversation(row) for row in service.list_conversations(session, project)],
        message="Agent conversations.",
    )


@router.post(
    "/{project_id}/agent/tasks",
    response_model=ApiResponse,
    status_code=status.HTTP_201_CREATED,
)
def post_task(
    project_id: int,
    payload: TaskCreate,
    current_user: CurrentUser,
    session: DbSession,
    settings: AppSettings,
) -> ApiResponse:
    """Submit a run. 409 if one is already active, 429 if over budget."""
    project = get_project_for_user(session, current_user, project_id)
    task = service.submit_task(session, project, current_user, payload, settings)
    return ApiResponseBuilder.success(
        data=_task(session, task, settings), message="Agent task queued."
    )


@router.post("/{project_id}/agent/quick-edit", response_model=ApiResponse)
def post_quick_edit(
    project_id: int,
    payload: QuickEditRequest,
    current_user: CurrentUser,
    session: DbSession,
    settings: AppSettings,
) -> ApiResponse:
    """Rewrite a selection with one model call. 429 past the daily cap.

    Not a task: there is no 201, no id and nothing to poll. 413 for a selection
    over the byte ceiling, 422 when the model declined or returned nothing
    usable -- both carry a sentence the editor can show beside the selection.
    """
    project = get_project_for_user(session, current_user, project_id)
    replacement = service.quick_edit(session, project, current_user, payload, settings)
    return ApiResponseBuilder.success(
        data=QuickEditResponse(replacement=replacement).model_dump(),
        message="Edit ready.",
    )


@router.get("/{project_id}/agent/tasks", response_model=ApiResponse)
def get_tasks(
    project_id: int, current_user: CurrentUser, session: DbSession,
    settings: AppSettings
) -> ApiResponse:
    project = get_project_for_user(session, current_user, project_id)
    tasks = service.list_tasks(session, project)
    return ApiResponseBuilder.success(
        data=[_task(session, task, settings) for task in tasks],
        message="Agent tasks.",
    )


@router.get("/{project_id}/agent/tasks/{task_id}", response_model=ApiResponse)
def get_task(
    project_id: int, task_id: int, current_user: CurrentUser, session: DbSession,
    settings: AppSettings
) -> ApiResponse:
    project = get_project_for_user(session, current_user, project_id)
    task = service.get_task(session, project, task_id)
    return ApiResponseBuilder.success(
        data=_task(session, task, settings), message="Agent task."
    )


@router.get("/{project_id}/agent/tasks/{task_id}/steps", response_model=ApiResponse)
def get_task_steps(
    project_id: int,
    task_id: int,
    current_user: CurrentUser,
    session: DbSession,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> ApiResponse:
    project = get_project_for_user(session, current_user, project_id)
    task = service.get_task(session, project, task_id)
    steps, total = service.task_steps(session, task, limit=limit, offset=offset)
    return ApiResponseBuilder.success(
        data=StepPage(steps=[_step(step) for step in steps], total=total).model_dump(),
        message="Agent task steps.",
    )


@router.get(
    "/{project_id}/agent/tasks/{task_id}/steps/{seq}", response_model=ApiResponse
)
def get_task_step(
    project_id: int,
    task_id: int,
    seq: int,
    current_user: CurrentUser,
    session: DbSession,
    settings: AppSettings,
) -> ApiResponse:
    """One step in full: what an expanded tool call shows.

    The payloads the list omits live here, fetched on demand rather than on
    every poll. `payload_pruned` says the sweep has redacted them, so the panel
    can say so instead of rendering an empty box.
    """
    project = get_project_for_user(session, current_user, project_id)
    task = service.get_task(session, project, task_id)
    step = service.task_step(session, task, seq)
    return ApiResponseBuilder.success(
        data=StepDetail(
            seq=step.seq,
            node=step.node,
            iteration=step.iteration,
            tool_name=step.tool_name,
            tool_input=step.tool_input,
            tool_output=step.tool_output,
            message=step.message,
            error=step.error,
            duration_ms=step.duration_ms,
            input_tokens=step.input_tokens,
            cache_creation_tokens=step.cache_creation_tokens,
            cache_read_tokens=step.cache_read_tokens,
            output_tokens=step.output_tokens,
            cost_microdollars=step.cost_microdollars,
            payload_pruned=service.payloads_pruned(task, settings),
            created_at=step.created_at,
        ).model_dump(),
        message="Agent task step.",
    )


@router.get("/{project_id}/agent/tasks/{task_id}/diff", response_model=ApiResponse)
def get_task_diff(
    project_id: int, task_id: int, current_user: CurrentUser, session: DbSession
) -> ApiResponse:
    project = get_project_for_user(session, current_user, project_id)
    task = service.get_task(session, project, task_id)
    return ApiResponseBuilder.success(
        data=DiffResponse(files=service.task_diff(session, task)).model_dump(),
        message="Agent task diff.",
    )


@router.post("/{project_id}/agent/tasks/{task_id}/accept", response_model=ApiResponse)
def post_task_accept(
    project_id: int,
    task_id: int,
    current_user: CurrentUser,
    session: DbSession,
    settings: AppSettings,
    payload: PathSelection | None = None,
) -> ApiResponse:
    """Apply the named paths, or every pending one -- the accept-all default."""
    project = get_project_for_user(session, current_user, project_id)
    task = service.get_task(session, project, task_id)
    paths = payload.paths if payload else None
    applied = service.accept(session, task, paths, settings)
    return ApiResponseBuilder.success(
        data=[row.model_dump() for row in applied], message="Agent edits applied."
    )


@router.post("/{project_id}/agent/tasks/{task_id}/reject", response_model=ApiResponse)
def post_task_reject(
    project_id: int,
    task_id: int,
    current_user: CurrentUser,
    session: DbSession,
    payload: PathSelection | None = None,
) -> ApiResponse:
    project = get_project_for_user(session, current_user, project_id)
    task = service.get_task(session, project, task_id)
    paths = payload.paths if payload else None
    rejected = service.reject(session, task, paths)
    return ApiResponseBuilder.success(
        data=[row.model_dump() for row in rejected], message="Agent edits discarded."
    )


@router.post("/{project_id}/agent/tasks/{task_id}/cancel", response_model=ApiResponse)
def post_task_cancel(
    project_id: int, task_id: int, current_user: CurrentUser, session: DbSession,
    settings: AppSettings
) -> ApiResponse:
    project = get_project_for_user(session, current_user, project_id)
    task = service.get_task(session, project, task_id)
    task = service.cancel_task(session, task)
    return ApiResponseBuilder.success(
        data=_task(session, task, settings), message="Agent task cancelled."
    )


@router.post("/{project_id}/agent/tasks/{task_id}/undo", response_model=ApiResponse)
def post_task_undo(
    project_id: int, task_id: int, current_user: CurrentUser, session: DbSession
) -> ApiResponse:
    """Revert an accepted run. 409 when a file has moved since."""
    project = get_project_for_user(session, current_user, project_id)
    task = service.get_task(session, project, task_id)
    undone = service.undo(session, task)
    return ApiResponseBuilder.success(
        data=[row.model_dump() for row in undone], message="Agent run undone."
    )
