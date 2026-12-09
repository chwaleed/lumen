"""add agent_tasks.model

The model is chosen PER MESSAGE, so it cannot live in settings: one thread can
run Opus for the hard turn and Haiku for the follow-up, and the row has to say
which one it was long after the run finished. `budget.py` prices a run's
ceiling from it, and §6.1's daily total sums rows of mixed models, so a run
whose model is unknown is a run nobody can price.

NOT NULL with a server_default, which is what makes the backfill free: every
existing row predates the picker and was in fact an Opus run, so the default
is the historical truth rather than a convenience. The default stays on the
column afterwards -- a direct insert from a fixture or a shell is then priced
like the panel's own submit instead of failing.

No CHECK constraint, unlike `mode`. The set of models is a table in
`src/agent/catalog.py` and the wire type is validated at the trust boundary;
a CHECK would make adding a fourth model a schema migration, and an old
deployment's rows would then name a model its own constraint forbids.

Revision ID: 20261209_0001
Revises: 20261207_0001
Create Date: 2026-12-09
"""
import sqlalchemy as sa
from alembic import op

revision = "20261209_0001"
down_revision = "20261207_0001"
branch_labels = None
depends_on = None

# Spelled out rather than imported from `src.agent.catalog`: a migration is a
# historical record and must keep applying the same way after the default in
# the application moves on.
OPUS = "claude-opus-5"


def upgrade() -> None:
    op.add_column(
        "agent_tasks",
        sa.Column("model", sa.String(length=40), nullable=False, server_default=OPUS),
    )


def downgrade() -> None:
    op.drop_column("agent_tasks", "model")
