"""create agent_tasks, agent_steps and agent_file_edits

The partial unique index on active tasks is Postgres-only. SQLite has no partial
unique index with a WHERE clause expressed this way through Alembic's batch
mode, and the test suite runs on SQLite single-threaded where the race it guards
cannot happen -- the same split ADR 0011 already made for SKIP LOCKED.

Revision ID: 20261129_0003
Revises: 20261129_0002
Create Date: 2026-11-29
"""
import sqlalchemy as sa
from alembic import op

revision = "20261129_0003"
down_revision = "20261129_0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "agent_tasks",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("project_id", sa.Integer(),
                  sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", sa.Integer(),
                  sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("prompt", sa.Text(), nullable=False),
        sa.Column("mode", sa.String(length=20), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False, server_default="queued"),
        sa.Column("workflow_id", sa.String(length=128), nullable=True),
        sa.Column("workflow_version", sa.String(length=64), nullable=True),
        sa.Column("max_iterations", sa.Integer(), nullable=False),
        sa.Column("max_compiles", sa.Integer(), nullable=False),
        sa.Column("max_tokens", sa.Integer(), nullable=False),
        sa.Column("deadline_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("review_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("iterations_used", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("compiles_used", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("input_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("cache_creation_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("cache_read_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("output_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("cost_microdollars", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("retrieval_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("retrieval_missed", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("halt_reason", sa.String(length=500), nullable=True),
        sa.Column("summary", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('queued','running','awaiting_review','completed','rejected','failed','cancelled')",
            name="ck_agent_tasks_status",
        ),
        sa.CheckConstraint("mode IN ('auto','review')", name="ck_agent_tasks_mode"),
    )
    op.create_index("idx_agent_tasks_status_created", "agent_tasks", ["status", "created_at"])
    op.create_index("idx_agent_tasks_project_created", "agent_tasks", ["project_id", "created_at"])

    # The isolation guarantee with teeth. Postgres only -- see the docstring.
    if op.get_bind().dialect.name == "postgresql":
        op.execute(
            """
            CREATE UNIQUE INDEX uq_agent_tasks_active_project
              ON agent_tasks (project_id)
              WHERE status IN ('queued', 'running', 'awaiting_review')
            """
        )

    op.create_table(
        "agent_steps",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("task_id", sa.Integer(),
                  sa.ForeignKey("agent_tasks.id", ondelete="CASCADE"), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("node", sa.String(length=64), nullable=False),
        sa.Column("iteration", sa.Integer(), nullable=False),
        sa.Column("tool_name", sa.String(length=64), nullable=True),
        sa.Column("tool_args_sha256", sa.String(length=64), nullable=True),
        sa.Column("result_sha256", sa.String(length=64), nullable=True),
        sa.Column("tool_input", sa.JSON(), nullable=True),
        sa.Column("tool_output", sa.JSON(), nullable=True),
        sa.Column("message", sa.Text(), nullable=True),
        sa.Column("input_tokens", sa.Integer(), nullable=True),
        sa.Column("cache_creation_tokens", sa.Integer(), nullable=True),
        sa.Column("cache_read_tokens", sa.Integer(), nullable=True),
        sa.Column("output_tokens", sa.Integer(), nullable=True),
        sa.Column("cost_microdollars", sa.Integer(), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
    )
    op.create_index("uq_agent_steps_task_seq", "agent_steps", ["task_id", "seq"], unique=True)

    op.create_table(
        "agent_file_edits",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("task_id", sa.Integer(),
                  sa.ForeignKey("agent_tasks.id", ondelete="CASCADE"), nullable=False),
        sa.Column("file_entry_id", sa.Integer(),
                  sa.ForeignKey("file_entries.id", ondelete="SET NULL"), nullable=True),
        sa.Column("path", sa.String(length=1024), nullable=False),
        sa.Column("op", sa.String(length=16), nullable=False),
        sa.Column("edits", sa.JSON(), nullable=True),
        sa.Column("content", sa.Text(), nullable=True),
        sa.Column("preview_content", sa.Text(), nullable=False),
        sa.Column("base_snapshot_id", sa.Integer(),
                  sa.ForeignKey("file_snapshots.id", ondelete="SET NULL"), nullable=True),
        sa.Column("base_content_sha256", sa.String(length=64), nullable=True),
        sa.Column("applied_snapshot_id", sa.Integer(),
                  sa.ForeignKey("file_snapshots.id", ondelete="SET NULL"), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="pending"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("applied_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("op IN ('edit','create')", name="ck_agent_file_edits_op"),
        sa.CheckConstraint(
            "status IN ('pending','applied','conflicted','rejected')",
            name="ck_agent_file_edits_status",
        ),
    )
    op.create_index("uq_agent_file_edits_task_path", "agent_file_edits",
                    ["task_id", "path"], unique=True)

    # compile_jobs gains the back-reference so an agent build is traceable to its
    # run and the UI can tell one from a user's own.
    #
    # The foreign key goes in now, while the column is guaranteed all-NULL and
    # the constraint is therefore free. Added in a later revision, ADD CONSTRAINT
    # would have to validate existing rows, and one dangling id would make the
    # revision fail -- which, with migrations running at startup, is a boot
    # failure. SET NULL, not CASCADE: deleting a run must not delete the compile
    # history it produced.
    #
    # Batch mode because SQLite cannot ALTER TABLE ADD CONSTRAINT; on Postgres
    # batch_alter_table is a plain ALTER.
    with op.batch_alter_table("compile_jobs") as batch_op:
        batch_op.add_column(sa.Column("agent_task_id", sa.Integer(), nullable=True))
        batch_op.create_foreign_key(
            "fk_compile_jobs_agent_task_id", "agent_tasks",
            ["agent_task_id"], ["id"], ondelete="SET NULL",
        )
    op.create_index("idx_compile_jobs_agent_task", "compile_jobs", ["agent_task_id"])


def downgrade() -> None:
    op.drop_index("idx_compile_jobs_agent_task", table_name="compile_jobs")
    with op.batch_alter_table("compile_jobs") as batch_op:
        batch_op.drop_constraint("fk_compile_jobs_agent_task_id", type_="foreignkey")
        batch_op.drop_column("agent_task_id")
    op.drop_index("uq_agent_file_edits_task_path", table_name="agent_file_edits")
    op.drop_table("agent_file_edits")
    op.drop_index("uq_agent_steps_task_seq", table_name="agent_steps")
    op.drop_table("agent_steps")
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP INDEX IF EXISTS uq_agent_tasks_active_project")
    op.drop_index("idx_agent_tasks_project_created", table_name="agent_tasks")
    op.drop_index("idx_agent_tasks_status_created", table_name="agent_tasks")
    op.drop_table("agent_tasks")
