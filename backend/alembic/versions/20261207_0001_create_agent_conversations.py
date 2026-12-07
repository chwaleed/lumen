"""create agent_conversations and agent_messages

The model's conversation, so compaction state can outlive one run. Until now
the raw `messages` list existed only in LangGraph's in-memory state, which is
why every submit reseeded a fresh conversation from the prompt.

`agent_tasks.conversation_id` goes in as a NULLABLE FK and carries NO BACKFILL:
every existing run stays NULL and keeps seeding from `prompt`. SET NULL on
delete, not CASCADE -- §6.1's spend cap sums `agent_tasks.cost_microdollars`,
so cascading would let a user wipe a day's spend by deleting conversations.

Batch mode on the `agent_tasks` alter because SQLite cannot ALTER TABLE ADD
CONSTRAINT; on Postgres `batch_alter_table` is a plain ALTER. The column is
guaranteed all-NULL at this point, so the constraint is free -- added later it
would have to validate existing rows, and with migrations running at startup
one dangling id would be a boot failure.

Revision ID: 20261207_0001
Revises: 20261202_0001
Create Date: 2026-12-07
"""
import sqlalchemy as sa
from alembic import op

revision = "20261207_0001"
down_revision = "20261202_0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "agent_conversations",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("project_id", sa.Integer(),
                  sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", sa.Integer(),
                  sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("title", sa.String(length=200), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
    )
    op.create_index("idx_agent_conversations_project_created", "agent_conversations",
                    ["project_id", "created_at"])

    op.create_table(
        "agent_messages",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("conversation_id", sa.Integer(),
                  sa.ForeignKey("agent_conversations.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("role", sa.String(length=20), nullable=False),
        # The block list, dumped verbatim. NOT a reconstruction from the blocks
        # we recognise -- compaction state rides in blocks the SDK may not know.
        sa.Column("content", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
    )
    op.create_index("uq_agent_messages_conversation_seq", "agent_messages",
                    ["conversation_id", "seq"], unique=True)

    with op.batch_alter_table("agent_tasks") as batch_op:
        batch_op.add_column(sa.Column("conversation_id", sa.Integer(), nullable=True))
        batch_op.create_foreign_key(
            "fk_agent_tasks_conversation_id", "agent_conversations",
            ["conversation_id"], ["id"], ondelete="SET NULL",
        )
    op.create_index("idx_agent_tasks_conversation", "agent_tasks", ["conversation_id"])


def downgrade() -> None:
    op.drop_index("idx_agent_tasks_conversation", table_name="agent_tasks")
    with op.batch_alter_table("agent_tasks") as batch_op:
        batch_op.drop_constraint("fk_agent_tasks_conversation_id", type_="foreignkey")
        batch_op.drop_column("conversation_id")
    op.drop_index("uq_agent_messages_conversation_seq", table_name="agent_messages")
    op.drop_table("agent_messages")
    op.drop_index("idx_agent_conversations_project_created",
                  table_name="agent_conversations")
    op.drop_table("agent_conversations")
