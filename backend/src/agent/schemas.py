"""The wire shapes. Frozen by docs/features/agent/phase-5-the-surface.md.

The panel is built against these field names, so renaming one here is an API
change and not a refactor.
"""
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints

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


class PathSelection(BaseModel):
    """The optional `paths` body accept and reject take. None means every
    pending path, which is the accept-all default the panel offers."""

    paths: list[str] | None = None


class TaskResponse(BaseModel):
    """One run, with the ceilings it started under beside what it has used."""

    id: int
    status: str
    mode: str
    prompt: str
    iterations_used: int
    max_iterations: int
    compiles_used: int
    max_compiles: int
    # All four token counters summed, which is what `max_tokens` bounds: the
    # API's `input_tokens` is the uncached remainder only, and weighting the
    # four differently is `cost_microdollars`'s job.
    tokens_used: int
    max_tokens: int
    cost_microdollars: int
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
    """

    seq: int
    node: str
    iteration: int
    tool_name: str | None
    message: str | None
    error: str | None
    duration_ms: int | None
    cost_microdollars: int | None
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
