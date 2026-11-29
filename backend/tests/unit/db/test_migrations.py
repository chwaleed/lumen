import hashlib
from pathlib import Path

import pytest
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text

from src.core.config import Settings
from src.db.migrations import get_alembic_config, run_migrations
from src.db.session import _engines, get_engine, init_db


@pytest.fixture()
def sqlite_settings(tmp_path: Path):
    db_path = tmp_path / "migration-test.db"
    database_url = f"sqlite:///{db_path.as_posix()}"
    settings = Settings(database_url=database_url)

    yield settings

    engine = _engines.pop(database_url, None)
    if engine is not None:
        engine.dispose()


def test_init_db_runs_head_migration(sqlite_settings: Settings) -> None:
    init_db(sqlite_settings)
    engine = get_engine(sqlite_settings)
    inspector = inspect(engine)

    assert {"alembic_version", "users", "refresh_tokens", "projects", "file_entries"} <= set(
        inspector.get_table_names()
    )

    with engine.connect() as connection:
        current_revision = connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()

    script = ScriptDirectory.from_config(get_alembic_config(sqlite_settings))
    assert current_revision == script.get_current_head()


def test_init_db_upgrades_legacy_auth_schema(sqlite_settings: Settings) -> None:
    legacy_engine = create_engine(sqlite_settings.database_url)

    with legacy_engine.begin() as connection:
        connection.exec_driver_sql(
            """
            CREATE TABLE users (
                id INTEGER PRIMARY KEY,
                email VARCHAR(320) NOT NULL UNIQUE,
                password_hash VARCHAR(255) NOT NULL,
                name VARCHAR(350) NOT NULL,
                is_active BOOLEAN NOT NULL,
                created_at TIMESTAMP NOT NULL,
                updated_at TIMESTAMP NOT NULL
            )
            """
        )
        connection.exec_driver_sql(
            """
            CREATE TABLE refresh_tokens (
                id INTEGER PRIMARY KEY,
                user_id INTEGER NOT NULL,
                jti VARCHAR(64) NOT NULL UNIQUE,
                token_hash VARCHAR(64) NOT NULL UNIQUE,
                expires_at TIMESTAMP NOT NULL,
                revoked_at TIMESTAMP NULL,
                created_at TIMESTAMP NOT NULL,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            )
            """
        )
        connection.exec_driver_sql("CREATE INDEX ix_refresh_tokens_user_id ON refresh_tokens (user_id)")

    legacy_engine.dispose()

    init_db(sqlite_settings)
    engine = get_engine(sqlite_settings)
    inspector = inspect(engine)

    assert {"alembic_version", "users", "refresh_tokens", "projects", "file_entries"} <= set(
        inspector.get_table_names()
    )


def test_unique_snapshot_version_renumbers_existing_duplicates(
    sqlite_settings: Settings,
) -> None:
    """The repair path has to work, because it runs at boot.

    init_db applies migrations at startup (ADR 0002), so a revision that cannot
    apply does not fail a deploy -- it stops the application starting. Any
    database written before the unique index existed may hold two snapshots at
    the same version, and snapshots are append-only content (ADR 0007), so the
    repair renumbers rather than deletes.
    """
    run_migrations(sqlite_settings, revision="20261009_0001")
    engine = get_engine(sqlite_settings)

    with engine.begin() as connection:
        connection.exec_driver_sql(
            "INSERT INTO users (id, email, password_hash, name, is_active, created_at, updated_at)"
            " VALUES (1, 'o@example.com', 'x', 'Owner', 1, '2026-01-01', '2026-01-01')"
        )
        connection.exec_driver_sql(
            "INSERT INTO projects (id, name, user_id, created_at, updated_at)"
            " VALUES (1, 'Thesis', 1, '2026-01-01', '2026-01-01')"
        )
        connection.exec_driver_sql(
            "INSERT INTO file_entries (id, project_id, name, type, created_at, updated_at)"
            " VALUES (1, 1, 'main.tex', 'file', '2026-01-01', '2026-01-01')"
        )
        # Two savers that both planned version 2, plus an untouched v1 and a
        # later v3 -- so the renumbering has to close a gap it did not create.
        for snapshot_id, version, content in [
            (1, 1, "first"),
            (2, 2, "from A"),
            (3, 2, "from B"),
            (4, 3, "later"),
        ]:
            connection.exec_driver_sql(
                "INSERT INTO file_snapshots (id, file_id, content, version, created_at, updated_at)"
                f" VALUES ({snapshot_id}, 1, '{content}', {version}, '2026-01-01', '2026-01-01')"
            )

    run_migrations(sqlite_settings, revision="head")

    with engine.connect() as connection:
        rows = connection.execute(
            text("SELECT version, content FROM file_snapshots WHERE file_id = 1 ORDER BY id")
        ).all()

    # Nothing dropped, order preserved by id, versions now distinct.
    assert [content for _, content in rows] == ["first", "from A", "from B", "later"]
    assert [version for version, _ in rows] == [1, 2, 3, 4]

    # And the index is now enforcing it.
    with pytest.raises(Exception):
        with engine.begin() as connection:
            connection.exec_driver_sql(
                "INSERT INTO file_snapshots (file_id, content, version, created_at, updated_at)"
                " VALUES (1, 'dupe', 4, '2026-01-01', '2026-01-01')"
            )


def test_content_hash_backfills_existing_snapshots(sqlite_settings: Settings) -> None:
    """ADR 0007 asked for this column the next time a migration touched the table.

    The backfill is best-effort by design: migrations run at startup (ADR 0002),
    and a hash is derived, so a row it did not reach is degraded rather than
    broken. This asserts it does reach them.
    """
    run_migrations(sqlite_settings, revision="20261129_0001")
    engine = get_engine(sqlite_settings)

    with engine.begin() as connection:
        connection.exec_driver_sql(
            "INSERT INTO users (id, email, password_hash, name, is_active, created_at, updated_at)"
            " VALUES (1, 'o@example.com', 'x', 'Owner', 1, '2026-01-01', '2026-01-01')"
        )
        connection.exec_driver_sql(
            "INSERT INTO projects (id, name, user_id, created_at, updated_at)"
            " VALUES (1, 'Thesis', 1, '2026-01-01', '2026-01-01')"
        )
        connection.exec_driver_sql(
            "INSERT INTO file_entries (id, project_id, name, type, created_at, updated_at)"
            " VALUES (1, 1, 'main.tex', 'file', '2026-01-01', '2026-01-01')"
        )
        for snapshot_id, version, content in [(1, 1, "hello"), (2, 2, "")]:
            connection.exec_driver_sql(
                "INSERT INTO file_snapshots (id, file_id, content, version, created_at, updated_at)"
                f" VALUES ({snapshot_id}, 1, '{content}', {version}, '2026-01-01', '2026-01-01')"
            )

    run_migrations(sqlite_settings, revision="head")

    with engine.connect() as connection:
        rows = dict(
            connection.execute(
                text("SELECT id, content_hash FROM file_snapshots ORDER BY id")
            ).all()
        )

    # Known sha256 of "hello", so a changed hashing scheme fails here rather
    # than silently diverging from what create_file_snapshot writes.
    assert rows[1] == "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824"
    # Empty content hashes rather than being skipped.
    assert rows[2] == hashlib.sha256(b"").hexdigest()


def test_new_snapshots_carry_a_hash_matching_the_backfill(sqlite_settings: Settings) -> None:
    # The column is only useful if the two writers agree.
    from src.file_snapshots.service import content_hash

    assert content_hash("hello") == (
        "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824"
    )
