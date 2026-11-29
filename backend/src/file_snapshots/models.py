from datetime import datetime

from sqlalchemy import Column, DateTime, ForeignKey, Index, Integer, String, Text, func
from sqlmodel import Field, SQLModel

from src.core.security import utc_now


class FileSnapshot(SQLModel, table=True):
    __tablename__ = "file_snapshots"
    __table_args__ = (
        Index("idx_file_snapshots_file_id", "file_id"),
        # The version sequence is the thing every staleness check compares
        # against, so the database has to own it. `create_file_snapshot` reads
        # the latest version and adds one, which is a read-then-write: two tabs
        # saving at once both planned version 2, both inserted, and because
        # `get_latest_file_snapshot` orders by version then id, one edit was
        # silently shadowed by the other. Measured, not theorised.
        #
        # A unique index rather than a UniqueConstraint: identical guarantee,
        # and it applies without rebuilding the table on SQLite.
        Index("uq_file_snapshots_file_version", "file_id", "version", unique=True),
    )

    id: int | None = Field(default=None, sa_column=Column(Integer, primary_key=True))

    file_id: int = Field(
        sa_column=Column(
            Integer,
            ForeignKey("file_entries.id", ondelete="CASCADE"),
            nullable=False,
        )
    )

    content: str = Field(sa_column=Column(Text, nullable=False))

    # sha256 of `content`, hex. ADR 0007 asked for this to be added the next
    # time a migration touched this table, because the column is free against a
    # small table and awkward against a large one.
    #
    # Nullable so the backfill cannot fail a boot: migrations run at startup
    # (ADR 0002), and a table bigger than expected should not stop the app.
    # Anything reading it treats null as "hash the content yourself".
    content_hash: str | None = Field(
        default=None, sa_column=Column(String(64), nullable=True)
    )

    version: int = Field(sa_column=Column(Integer, nullable=False))

    created_at: datetime = Field(
        default_factory=utc_now,
        sa_column=Column(DateTime(timezone=True), nullable=False, server_default=func.now()),
    )

    updated_at: datetime = Field(
        default_factory=utc_now,
        sa_column=Column(
            DateTime(timezone=True),
            nullable=False,
            server_default=func.now(),
            onupdate=func.now(),
        ),
    )
