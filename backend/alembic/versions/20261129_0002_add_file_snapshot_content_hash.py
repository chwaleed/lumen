"""add file_snapshots.content_hash

ADR 0007 decided to keep append-only full-content snapshots and to add this
column "the next time a migration touches this area", because it is free against
a small table and awkward against a large one. 20261129_0001 touched the table
and did not take the opportunity; this is that correction.

Nullable, and the backfill is best-effort by design. Migrations run at
application startup (ADR 0002), so a revision that cannot finish does not fail a
deploy -- it stops the app booting. A hash is a derived value: anything reading
it can recompute from `content`, so a row the backfill did not reach is
degraded, not broken.

Revision ID: 20261129_0002
Revises: 20261129_0001
Create Date: 2026-11-29
"""
import hashlib

import sqlalchemy as sa
from alembic import op

revision = "20261129_0002"
down_revision = "20261129_0001"
branch_labels = None
depends_on = None

# Rows per round trip. Small enough that a large table does not load wholesale
# into memory at boot, large enough that a small one finishes in one pass.
BATCH = 500


def upgrade() -> None:
    op.add_column(
        "file_snapshots",
        sa.Column("content_hash", sa.String(length=64), nullable=True),
    )

    connection = op.get_bind()
    hashed = 0
    while True:
        rows = connection.execute(
            sa.text(
                """
                SELECT id, content
                FROM file_snapshots
                WHERE content_hash IS NULL
                ORDER BY id
                LIMIT :batch
                """
            ),
            {"batch": BATCH},
        ).all()
        if not rows:
            break

        for snapshot_id, content in rows:
            connection.execute(
                sa.text("UPDATE file_snapshots SET content_hash = :h WHERE id = :id"),
                {
                    "h": hashlib.sha256((content or "").encode("utf-8")).hexdigest(),
                    "id": snapshot_id,
                },
            )
        hashed += len(rows)

    if hashed:
        print(f"{revision}: hashed {hashed} existing file_snapshots")


def downgrade() -> None:
    op.drop_column("file_snapshots", "content_hash")
