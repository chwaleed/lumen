"""create agent_quick_edits

The spend ledger for the one-shot edit route. It creates no `agent_tasks` row,
so §6.1's cap -- a sum over `agent_tasks.cost_microdollars` -- cannot see it;
`budget.py` sums this table too, and that is the only reason it exists.

Revision ID: 20261202_0001
Revises: 20261129_0003
Create Date: 2026-12-02
"""
import sqlalchemy as sa
from alembic import op

revision = "20261202_0001"
down_revision = "20261129_0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "agent_quick_edits",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(),
                  sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("project_id", sa.Integer(),
                  sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("input_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("cache_creation_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("cache_read_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("output_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("cost_microdollars", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
    )
    # The budget query's exact shape: this user, this window.
    op.create_index("idx_agent_quick_edits_user_created", "agent_quick_edits",
                    ["user_id", "created_at"])


def downgrade() -> None:
    op.drop_index("idx_agent_quick_edits_user_created", table_name="agent_quick_edits")
    op.drop_table("agent_quick_edits")
