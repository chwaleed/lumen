from datetime import datetime

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    false,
    func,
)
from sqlmodel import Field, SQLModel

from src.agent.catalog import DEFAULT_MODEL
from src.core.security import utc_now

TASK_QUEUED = "queued"
TASK_RUNNING = "running"
TASK_AWAITING_REVIEW = "awaiting_review"
TASK_COMPLETED = "completed"
TASK_REJECTED = "rejected"
TASK_FAILED = "failed"
TASK_CANCELLED = "cancelled"

TASK_STATUSES = (
    TASK_QUEUED, TASK_RUNNING, TASK_AWAITING_REVIEW,
    TASK_COMPLETED, TASK_REJECTED, TASK_FAILED, TASK_CANCELLED,
)
# A run holding the project's one active slot. The lock covers awaiting_review
# too, which is why that state needs a TTL.
TASK_ACTIVE_STATUSES = (TASK_QUEUED, TASK_RUNNING, TASK_AWAITING_REVIEW)
TASK_TERMINAL_STATUSES = (TASK_COMPLETED, TASK_REJECTED, TASK_FAILED, TASK_CANCELLED)

MODE_AUTO = "auto"
MODE_REVIEW = "review"

EDIT_PENDING = "pending"
EDIT_APPLIED = "applied"
EDIT_CONFLICTED = "conflicted"
EDIT_REJECTED = "rejected"

OP_EDIT = "edit"
OP_CREATE = "create"


class AgentConversation(SQLModel, table=True):
    """One thread of the MODEL's conversation, continuing across runs.

    A run is a single submit; a conversation is every submit the user made
    against the same thread. `agent_messages` holds the turns, this row holds
    the identity the panel's recents list reads and the FK a task points at.

    It is NOT the human transcript. `agent_steps` is that, it belongs to one
    task, and the two have different lifetimes: steps are kept for the audit
    trail and redacted after retention, while messages before a stored
    compaction block are DELETED because the API has already stopped reading
    them.
    """

    __tablename__ = "agent_conversations"
    __table_args__ = (
        # The recents list's exact shape: this project, newest first.
        Index("idx_agent_conversations_project_created", "project_id", "created_at"),
    )

    id: int | None = Field(default=None, sa_column=Column(Integer, primary_key=True))
    project_id: int = Field(sa_column=Column(
        Integer, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False))
    user_id: int = Field(sa_column=Column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False))

    title: str | None = Field(default=None, sa_column=Column(String(200), nullable=True))

    created_at: datetime = Field(default_factory=utc_now, sa_column=Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()))
    updated_at: datetime = Field(default_factory=utc_now, sa_column=Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()))


class AgentMessage(SQLModel, table=True):
    """One turn of the model's conversation, stored EXACTLY as the API saw it.

    `content` is the block list dumped verbatim. Never rebuild a message from
    the blocks this code recognises: compaction state arrives as a block type
    the SDK may not know, and a reconstruction that keeps only text and
    tool_use drops it silently -- C5, in a new place. The round trip is pinned
    by a test for exactly that reason.

    Rows here are deleted once a later message carries a compaction block,
    because the API ignores everything before one. That is what bounds storage:
    the compaction trigger, not the length of the conversation.
    """

    __tablename__ = "agent_messages"
    __table_args__ = (
        # One row per position. The conversation is replayed in `seq` order, so
        # two rows at position N would make what the API sees depend on how the
        # rows happened to sort.
        Index("uq_agent_messages_conversation_seq", "conversation_id", "seq",
              unique=True),
    )

    id: int | None = Field(default=None, sa_column=Column(Integer, primary_key=True))
    conversation_id: int = Field(sa_column=Column(
        Integer, ForeignKey("agent_conversations.id", ondelete="CASCADE"),
        nullable=False))
    seq: int = Field(sa_column=Column(Integer, nullable=False))
    role: str = Field(sa_column=Column(String(20), nullable=False))
    content: list = Field(sa_column=Column(JSON, nullable=False))

    created_at: datetime = Field(default_factory=utc_now, sa_column=Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()))


class AgentTask(SQLModel, table=True):
    """One run. Holds the request, the mode, the ceilings and the totals."""

    __tablename__ = "agent_tasks"
    __table_args__ = (
        CheckConstraint(
            "status IN ('queued','running','awaiting_review','completed','rejected','failed','cancelled')",
            name="ck_agent_tasks_status",
        ),
        CheckConstraint("mode IN ('auto','review')", name="ck_agent_tasks_mode"),
        Index("idx_agent_tasks_status_created", "status", "created_at"),
        Index("idx_agent_tasks_project_created", "project_id", "created_at"),
    )

    id: int | None = Field(default=None, sa_column=Column(Integer, primary_key=True))
    project_id: int = Field(sa_column=Column(
        Integer, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False))
    user_id: int = Field(sa_column=Column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False))

    # NULLABLE, which is what keeps the migration backfill-free: every run that
    # predates threading stays NULL and seeds from `prompt` exactly as before.
    #
    # SET NULL rather than CASCADE on purpose. §6.1's spend cap is a SUM over
    # `agent_tasks.cost_microdollars`, so cascading would let a user clear a
    # day's spend by deleting conversations -- the cap walked around by a
    # delete button. The run's cost history outlives the thread it was part of.
    conversation_id: int | None = Field(default=None, sa_column=Column(
        Integer, ForeignKey("agent_conversations.id", ondelete="SET NULL"),
        nullable=True))

    prompt: str = Field(sa_column=Column(Text, nullable=False))
    mode: str = Field(sa_column=Column(String(20), nullable=False))

    # Which model ran this message. PER MESSAGE and not per thread, so a
    # conversation can answer the hard turn on Opus and the follow-up on Haiku.
    # `budget.py` prices the run's ceiling from this column, which is what
    # keeps a thread of mixed models correctly priced row by row.
    #
    # The server_default is the migration's backfill AND a live default: a row
    # inserted without a model is the Opus run every row used to be.
    model: str = Field(default=DEFAULT_MODEL, sa_column=Column(
        String(40), nullable=False, server_default=DEFAULT_MODEL))
    status: str = Field(default=TASK_QUEUED, sa_column=Column(
        String(20), nullable=False, server_default=TASK_QUEUED))

    # DBOS handles, unused until Phase 4. Nullable so this phase never sets them.
    workflow_id: str | None = Field(default=None, sa_column=Column(String(128), nullable=True))
    workflow_version: str | None = Field(default=None, sa_column=Column(String(64), nullable=True))

    # Snapshotted at submit so the limits a run started under cannot move.
    max_iterations: int = Field(sa_column=Column(Integer, nullable=False))
    max_compiles: int = Field(sa_column=Column(Integer, nullable=False))
    max_tokens: int = Field(sa_column=Column(Integer, nullable=False))
    deadline_at: datetime | None = Field(default=None, sa_column=Column(
        DateTime(timezone=True), nullable=True))
    review_expires_at: datetime | None = Field(default=None, sa_column=Column(
        DateTime(timezone=True), nullable=True))

    iterations_used: int = Field(default=0, sa_column=Column(
        Integer, nullable=False, server_default="0"))
    compiles_used: int = Field(default=0, sa_column=Column(
        Integer, nullable=False, server_default="0"))

    # Four counters, not two: `input_tokens` from the API is the uncached
    # remainder only, and a cached run is mostly reads at 0.1x.
    input_tokens: int = Field(default=0, sa_column=Column(Integer, nullable=False, server_default="0"))
    cache_creation_tokens: int = Field(default=0, sa_column=Column(Integer, nullable=False, server_default="0"))
    cache_read_tokens: int = Field(default=0, sa_column=Column(Integer, nullable=False, server_default="0"))
    output_tokens: int = Field(default=0, sa_column=Column(Integer, nullable=False, server_default="0"))
    cost_microdollars: int = Field(default=0, sa_column=Column(Integer, nullable=False, server_default="0"))

    # The instrument behind the cost/benefit rule in the spec.
    retrieval_tokens: int = Field(default=0, sa_column=Column(Integer, nullable=False, server_default="0"))
    # sa.false() rather than the string "false": the migration renders it that
    # way, and a textual difference is drift as far as autogenerate is concerned.
    retrieval_missed: bool = Field(default=False, sa_column=Column(
        Boolean, nullable=False, server_default=false()))

    halt_reason: str | None = Field(default=None, sa_column=Column(String(500), nullable=True))
    summary: str | None = Field(default=None, sa_column=Column(Text, nullable=True))

    created_at: datetime = Field(default_factory=utc_now, sa_column=Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()))
    started_at: datetime | None = Field(default=None, sa_column=Column(
        DateTime(timezone=True), nullable=True))
    finished_at: datetime | None = Field(default=None, sa_column=Column(
        DateTime(timezone=True), nullable=True))


class AgentQuickEdit(SQLModel, table=True):
    """One one-shot edit's spend. This table exists for `budget.py` and for
    nothing else.

    A quick edit is a single model call with no task, no overlay and no
    transcript, so none of the agent's rows describe it. That makes it a NEW
    PATH TO THE MODEL, and §6.1's cap is a sum over `agent_tasks` -- which means
    without this row a user could spend roughly $0.06 a call, for ever,
    completely uncounted. Exactly the attack the cap exists to prevent, reached
    by a route that never creates a task.

    So the row carries the two things the cap needs -- the user and the clock --
    plus the four counters, because `cost_microdollars` is a derived number and
    a pricing change would otherwise leave no way to tell what was actually
    bought. `project_id` is here for support rather than for the cap: the cap is
    per user on purpose (per project is the boundary the attack walks around).

    Written on EVERY call, including a refused one: a refusal is an HTTP 200
    that bills for the input it read.
    """

    __tablename__ = "agent_quick_edits"
    __table_args__ = (
        # The budget query's exact shape: this user, this window.
        Index("idx_agent_quick_edits_user_created", "user_id", "created_at"),
    )

    id: int | None = Field(default=None, sa_column=Column(Integer, primary_key=True))
    user_id: int = Field(sa_column=Column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False))
    project_id: int = Field(sa_column=Column(
        Integer, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False))

    input_tokens: int = Field(default=0, sa_column=Column(Integer, nullable=False, server_default="0"))
    cache_creation_tokens: int = Field(default=0, sa_column=Column(Integer, nullable=False, server_default="0"))
    cache_read_tokens: int = Field(default=0, sa_column=Column(Integer, nullable=False, server_default="0"))
    output_tokens: int = Field(default=0, sa_column=Column(Integer, nullable=False, server_default="0"))
    cost_microdollars: int = Field(default=0, sa_column=Column(Integer, nullable=False, server_default="0"))

    created_at: datetime = Field(default_factory=utc_now, sa_column=Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()))


class AgentStep(SQLModel, table=True):
    """The transcript. The system of record for what a run did.

    A failed step is a row with `error` set, not a missing row -- `act` writes
    it, because a tool that raises rolls back its own transaction and takes its
    `record_step` with it.

    No longer append-only, and this docstring said so until Phase 4 falsified
    it twice. Two writers update a row here, both deliberately:

    - a replayed step UPSERTS rather than appending, keyed on
      `(task_id, iteration, node, tool_name, tool_args_sha256)`, so a recovered
      iteration re-recording its calls does not grow a second copy of the
      transcript (see `record_step`);
    - the sweep NULLS `tool_input`, `tool_output` and `message` on a terminal
      task past its retention window, keeping the row and every counter. A
      redaction, not a delete -- §7.1.

    Nothing DELETES a row here, which is the part that still holds, and is what
    the audit trail and the cost history actually depend on.
    """

    __tablename__ = "agent_steps"
    __table_args__ = (
        # One row per position in the transcript: a `seq` cannot be reused for
        # this task, so two racing writers cannot both claim position N -- the
        # loser gets an IntegrityError and its whole tool call rolls back.
        #
        # NOT an idempotency key, which this comment claimed until it was
        # checked. `record_step` derives `seq` as max(seq)+1, so a Phase 4 DBOS
        # replay recomputes a FRESH number and inserts a second row for the same
        # logical step; the index is satisfied because the two seqs differ.
        #
        # Settled in Phase 4, and the two options this comment used to offer
        # turned out not to be independent: an upsert on (task_id, seq) is a
        # NO-OP while `seq` is still max+1, because the replay upserts into a
        # position nothing occupies. Identity cannot come from `seq` at all.
        # `record_step` upserts on (task_id, iteration, node, tool_name,
        # tool_args_sha256) instead -- the same key `act`'s compile guard and
        # `progress._without_replays` already used. This index keeps the job it
        # was always right about: one row per POSITION.
        Index("uq_agent_steps_task_seq", "task_id", "seq", unique=True),
    )

    id: int | None = Field(default=None, sa_column=Column(Integer, primary_key=True))
    task_id: int = Field(sa_column=Column(
        Integer, ForeignKey("agent_tasks.id", ondelete="CASCADE"), nullable=False))
    seq: int = Field(sa_column=Column(Integer, nullable=False))
    node: str = Field(sa_column=Column(String(64), nullable=False))
    iteration: int = Field(sa_column=Column(Integer, nullable=False))

    tool_name: str | None = Field(default=None, sa_column=Column(String(64), nullable=True))
    tool_args_sha256: str | None = Field(default=None, sa_column=Column(String(64), nullable=True))
    result_sha256: str | None = Field(default=None, sa_column=Column(String(64), nullable=True))
    tool_input: dict | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    tool_output: dict | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    message: str | None = Field(default=None, sa_column=Column(Text, nullable=True))

    input_tokens: int | None = Field(default=None, sa_column=Column(Integer, nullable=True))
    cache_creation_tokens: int | None = Field(default=None, sa_column=Column(Integer, nullable=True))
    cache_read_tokens: int | None = Field(default=None, sa_column=Column(Integer, nullable=True))
    output_tokens: int | None = Field(default=None, sa_column=Column(Integer, nullable=True))
    cost_microdollars: int | None = Field(default=None, sa_column=Column(Integer, nullable=True))
    duration_ms: int | None = Field(default=None, sa_column=Column(Integer, nullable=True))
    error: str | None = Field(default=None, sa_column=Column(Text, nullable=True))

    created_at: datetime = Field(default_factory=utc_now, sa_column=Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()))


class AgentFileEdit(SQLModel, table=True):
    """The overlay. Pending edits live here, never in the project, until accepted.

    `edits` stores the *operations*, not just the result, because accept
    re-applies them to the file's current content: a replacement that still
    matches uniquely is unambiguous however the rest of the file moved.
    """

    __tablename__ = "agent_file_edits"
    __table_args__ = (
        CheckConstraint("op IN ('edit','create')", name="ck_agent_file_edits_op"),
        CheckConstraint(
            "status IN ('pending','applied','conflicted','rejected')",
            name="ck_agent_file_edits_status",
        ),
        Index("uq_agent_file_edits_task_path", "task_id", "path", unique=True),
    )

    id: int | None = Field(default=None, sa_column=Column(Integer, primary_key=True))
    task_id: int = Field(sa_column=Column(
        Integer, ForeignKey("agent_tasks.id", ondelete="CASCADE"), nullable=False))
    file_entry_id: int | None = Field(default=None, sa_column=Column(
        Integer, ForeignKey("file_entries.id", ondelete="SET NULL"), nullable=True))
    path: str = Field(sa_column=Column(String(1024), nullable=False))
    op: str = Field(sa_column=Column(String(16), nullable=False))

    # For op=edit: [{"old_string": ..., "new_string": ..., "replace_all": bool}]
    edits: list | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    # For op=create: the whole new file.
    content: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    preview_content: str = Field(sa_column=Column(Text, nullable=False))

    base_snapshot_id: int | None = Field(default=None, sa_column=Column(
        Integer, ForeignKey("file_snapshots.id", ondelete="SET NULL"), nullable=True))
    base_content_sha256: str | None = Field(default=None, sa_column=Column(String(64), nullable=True))
    applied_snapshot_id: int | None = Field(default=None, sa_column=Column(
        Integer, ForeignKey("file_snapshots.id", ondelete="SET NULL"), nullable=True))

    status: str = Field(default=EDIT_PENDING, sa_column=Column(
        String(16), nullable=False, server_default=EDIT_PENDING))

    created_at: datetime = Field(default_factory=utc_now, sa_column=Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()))
    applied_at: datetime | None = Field(default=None, sa_column=Column(
        DateTime(timezone=True), nullable=True))
