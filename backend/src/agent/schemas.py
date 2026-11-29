from pydantic import BaseModel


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
