"""The wire shapes. Frozen by docs/features/agent/phase-5-the-surface.md.

The panel is built against these field names, so renaming one here is an API
change and not a refactor.
"""
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints

from src.agent.catalog import DEFAULT_MODEL, ModelName
from src.agent.models import MODE_REVIEW


class AppliedFile(BaseModel):
    """What happened to one overlay row during accept."""

    path: str
    status: str
    snapshot_id: int | None = None
    # True when the file moved under the agent but the replacements still
    # applied, so the result is not what the reviewer saw.
    differs_from_preview: bool = False
    # Why it conflicted, in one sentence the user can act on.
    reason: str | None = None


class ConversationCreate(BaseModel):
    """What starting a thread takes: a title, or nothing.

    Optional because the panel's New chat button opens an empty composer before
    there is anything to name the thread after.
    """

    # Bounded at the trust boundary and to the column's own width, so an
    # oversized title is a 422 the user can read rather than a database error.
    title: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)
    ] | None = None


class ConversationResponse(BaseModel):
    """One thread, as the recents list renders it.

    `updated_at` and not only `created_at`: the list is ordered by when a
    thread was last used, which is what makes "carry on from it" land on the
    conversation the user was actually in.
    """

    id: int
    title: str | None
    created_at: datetime
    updated_at: datetime


class TaskCreate(BaseModel):
    """What submit takes. `mode` defaults to review -- an agent that silently
    rewrites a thesis is not a good first impression (§12)."""

    # Bounded at the trust boundary: the prompt goes into every turn's context,
    # so an unbounded one is a cost multiplier the token ceiling only notices
    # after the first call.
    prompt: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=10_000)
    ]
    mode: Literal["auto", "review"] = MODE_REVIEW
    # Which model answers THIS message. Per message and not per thread: the
    # panel's picker sits next to the composer, so a conversation can change
    # model between turns. Validated against the table rather than taken as a
    # free string -- an unknown model would be priced at the fallback rate and
    # might 400 on its first call.
    model: ModelName = DEFAULT_MODEL
    # The thread this message continues. Absent means a one-off run that seeds
    # from its prompt alone -- the behaviour every run had before threading, and
    # still the behaviour when the panel has no conversation open.
    conversation_id: int | None = None


class QuickEditRequest(BaseModel):
    """What the one-shot edit takes: a passage, and what to do to it.

    `selection` is NOT stripped, and that is deliberate rather than an
    oversight. The reply is spliced back at the offsets the selection came
    from, so the model is asked to preserve the passage's leading and trailing
    whitespace -- stripping it here would mean asking the model to preserve
    whitespace it was never shown. Its length is bounded in the service
    instead, against the configured byte ceiling: a limit the deployer can move
    does not belong in a frozen schema constraint.

    `path` is optional because the editor may not have one (an unsaved buffer),
    and it is a hint only -- nothing is read from disk by this route.
    """

    selection: Annotated[str, StringConstraints(min_length=1)]
    # Bounded at the trust boundary, like `TaskCreate.prompt`: shorter, because
    # an instruction for one passage is a sentence, not a brief.
    instruction: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2_000)
    ]
    path: str | None = None


class QuickEditResponse(BaseModel):
    """The replacement, and nothing else.

    No task id, no status, no overlay row: the editor applies this text to the
    selection it already has, and Monaco's own undo stack is the way back. A
    refusal is an error response rather than a null here, so the panel never
    has to decide what an empty replacement means.
    """

    replacement: str


class PathSelection(BaseModel):
    """The optional `paths` body accept and reject take. None means every
    pending path, which is the accept-all default the panel offers."""

    paths: list[str] | None = None


class TaskResponse(BaseModel):
    """One run, with the ceilings it started under beside what it has used."""

    id: int
    status: str
    mode: str
    # The model this run actually used, echoed back so the panel can label a
    # past message with the model that answered it rather than with whatever
    # the picker happens to say now.
    model: str
    prompt: str
    # Which thread this run belongs to, or None for a one-off. The panel needs
    # it to put the run's messages under the right conversation.
    conversation_id: int | None
    iterations_used: int
    max_iterations: int
    compiles_used: int
    max_compiles: int
    # All four token counters summed, which is what `max_tokens` bounds: the
    # API's `input_tokens` is the uncached remainder only, and weighting the
    # four differently is `cost_microdollars`'s job.
    tokens_used: int
    max_tokens: int
    # No `cost_microdollars`, and none of the three response shapes carries one.
    # The product decision is that a user never sees what a run cost, and
    # hiding the tile while still shipping the figure would leave it a devtools
    # tab away. `costly` is the whole of what the panel is told.
    # Cost is still recorded per step and per task, and `budget.py` still sums
    # it for the daily cap -- it just never leaves the server.
    # Whether this run has spent enough of its own ceiling to be worth telling
    # the user about while they can still stop it. A bool and not the share,
    # because a percentage is a price in disguise -- anyone could multiply it
    # back out -- and the panel only ever needs to know whether to say
    # something.
    costly: bool
    halt_reason: str | None
    summary: str | None
    review_expires_at: datetime | None
    undo_available: bool
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


class StepResponse(BaseModel):
    """One transcript row, as the live list renders it.

    `tool_input` and `tool_output` are deliberately absent: they hold truncated
    file bodies, the sweep nulls them after retention anyway, and the panel
    renders a one-line summary -- shipping them would put a thesis chapter in
    every poll response.

    `summary` is that one line, derived server-side from `tool_name` and
    `tool_output` so the list stays cheap to poll and a tool row is not a blank
    one. None for a tool with no rule: the detail route is where the payload
    lives.
    """

    seq: int
    node: str
    iteration: int
    tool_name: str | None
    summary: str | None
    message: str | None
    error: str | None
    duration_ms: int | None
    created_at: datetime


class StepDetail(BaseModel):
    """One transcript row in full, for an expanded tool call.

    The other half of the split `StepResponse` exists for: the list ships no
    payload and is polled every second, this ships the whole row and is fetched
    when a user opens one step.

    `payload_pruned` because the sweep NULLS `tool_input`, `tool_output` and
    `message` on a terminal task past its retention window (§7.1) and keeps the
    row. Without the flag the panel cannot tell a step that never had a payload
    from one whose payload is gone, and would render an empty box for both.
    """

    seq: int
    node: str
    iteration: int
    tool_name: str | None
    tool_input: dict | None
    tool_output: dict | None
    message: str | None
    error: str | None
    duration_ms: int | None
    input_tokens: int | None
    cache_creation_tokens: int | None
    cache_read_tokens: int | None
    output_tokens: int | None
    payload_pruned: bool
    created_at: datetime


class StepPage(BaseModel):
    """`total` so the panel can page without asking twice."""

    steps: list[StepResponse]
    total: int


class FileDiff(BaseModel):
    """One overlay row as the review panel shows it."""

    path: str
    op: str
    status: str
    preview_content: str
    # The base moved in a way that makes the staged edit ambiguous or
    # impossible, so accept would refuse this row. Called out, not hidden.
    conflicted: bool
    # Read-set drift: the file changed since the agent read it, but the edit
    # still applies. A warning, not a blocker -- §13.
    drifted: bool


class DiffResponse(BaseModel):
    files: list[FileDiff] = Field(default_factory=list)
