"""make (file_id, version) unique on file_snapshots

`create_file_snapshot` reads the latest version and adds one. Two savers that
read before either commits both plan the same number and both insert, because
nothing stopped them -- and since `get_latest_file_snapshot` orders by version
then id, the loser's content is still on disk but never read again. A silent
lost update.

Any existing duplicates are renumbered rather than deleted. init_db runs
migrations at startup (ADR 0002), so a revision that cannot apply does not fail
a deploy, it stops the application booting -- and snapshots are append-only
content (ADR 0007), so dropping a row to satisfy a constraint would be throwing
away the very thing the table exists to keep.

Revision ID: 20261129_0001
Revises: 20261009_0001
Create Date: 2026-11-29
"""
import sqlalchemy as sa
from alembic import op

revision = "20261129_0001"
down_revision = "20261009_0001"
branch_labels = None
depends_on = None

INDEX_NAME = "uq_file_snapshots_file_version"


def _renumber_duplicates(connection: sa.engine.Connection) -> int:
    """Give every snapshot of an affected file a distinct version.

    Ordered by (version, id), so the sequence keeps the order the rows were
    actually written in -- id is monotonic and breaks ties the version number
    cannot. Done row by row in Python rather than as one window-function UPDATE
    because this has to apply on SQLite as well as Postgres, and the affected
    row count is tiny by definition.
    """
    affected_files = connection.execute(
        sa.text(
            """
            SELECT file_id
            FROM file_snapshots
            GROUP BY file_id, version
            HAVING COUNT(*) > 1
            """
        )
    ).scalars().all()

    repaired = 0
    for file_id in sorted(set(affected_files)):
        rows = connection.execute(
            sa.text(
                """
                SELECT id, version
                FROM file_snapshots
                WHERE file_id = :file_id
                ORDER BY version, id
                """
            ),
            {"file_id": file_id},
        ).all()

        # Safe to write transient duplicates here: the unique index does not
        # exist yet, which is the whole reason this runs first.
        for position, (snapshot_id, current_version) in enumerate(rows, start=1):
            if current_version != position:
                connection.execute(
                    sa.text(
                        "UPDATE file_snapshots SET version = :version WHERE id = :id"
                    ),
                    {"version": position, "id": snapshot_id},
                )
                repaired += 1

    return repaired


def upgrade() -> None:
    connection = op.get_bind()
    repaired = _renumber_duplicates(connection)
    if repaired:
        print(f"{revision}: renumbered {repaired} duplicate file_snapshot versions")

    op.create_index(INDEX_NAME, "file_snapshots", ["file_id", "version"], unique=True)


def downgrade() -> None:
    op.drop_index(INDEX_NAME, table_name="file_snapshots")
