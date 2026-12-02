from __future__ import annotations

import sys
from logging.config import fileConfig
from pathlib import Path

from alembic import context
from sqlalchemy import engine_from_config, pool
from sqlmodel import SQLModel

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from src.agent import models as _agent_models
from src.auth import models as _auth_models
from src.compiles import models as _compile_models
from src.core.config import Settings, get_settings
from src.file_entries import models as _file_entry_models
from src.file_snapshots import models as _file_snapshot_models
from src.projects import models as _project_models

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = SQLModel.metadata

# Indexes that exist in the database on purpose and are deliberately absent from
# the models, so autogenerate must not offer to drop them.
#
# uq_agent_tasks_active_project is a PARTIAL unique index on agent_tasks
# (project_id) WHERE status IS ACTIVE -- the agent's one-run-per-project
# guarantee. It cannot live in SQLModel.metadata: unconditional there, it would
# forbid a project from ever having two runs, including the finished ones tests
# create, and the suite builds some schemas with create_all rather than
# migrations. So it is created by 20261129_0003 on Postgres only, and excluded
# from comparison here.
UNMANAGED_INDEXES = frozenset({"uq_agent_tasks_active_project"})


def include_object(obj, name, type_, reflected, compare_to) -> bool:
    return not (type_ == "index" and name in UNMANAGED_INDEXES)


def _get_settings() -> Settings:
    settings = config.attributes.get("settings")
    if isinstance(settings, Settings):
        return settings
    return get_settings()


def _get_database_url() -> str:
    return _get_settings().database_url


def run_migrations_offline() -> None:
    url = _get_database_url()
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
        compare_server_default=True,
        include_object=include_object,
        render_as_batch=url.startswith("sqlite"),
    )

    with context.begin_transaction():
        context.run_migrations()


# A fixed, arbitrary key for the session advisory lock that serialises the DBOS
# migration below. Any constant works as long as nothing else in this database
# uses it; it is derived from the string "lumen.dbos.migrate" by hand rather
# than hashed at runtime so two processes on different Python versions cannot
# compute different keys.
_DBOS_MIGRATE_LOCK_KEY = 0x6C756D656E_64626F


def _migrate_dbos(connectable) -> None:
    """Bring schema `dbos` current BEFORE Alembic runs its own revisions.

    Takes its OWN short-lived connection, and that is load-bearing rather than
    tidy. The first version of this ran on Alembic's connection, and under
    SQLAlchemy 2.0 -- which has no autocommit -- `exec_driver_sql` for the lock
    opened a transaction that was never committed. Alembic then ran its
    revisions inside that transaction, and closing the connection rolled the
    whole upgrade back: schema `dbos` appeared, `public` stayed empty, and
    `alembic upgrade head` exited 0. A silent no-op migration on every Postgres
    deploy, invisible to the SQLite suite because this function returns early
    there. Found by the first `-m postgres` run.

    A session advisory lock is released when its session ends, so closing this
    connection unlocks even if `DBOS.migrate` raises.

    `DBOS.launch()` migrates its own system schema, which races this file --
    the same class of problem a LangGraph `checkpointer.setup()` would have had,
    and `CLAUDE.md` forbids creating tables outside Alembic either way. Running
    it here means `launch()` finds the schema already current and does nothing.

    Serialised with a Postgres SESSION advisory lock, not a transaction-scoped
    one: `DBOS.migrate` opens its own connection, so a lock tied to this
    transaction would not be held while the work it is protecting runs. Two
    concurrent `alembic upgrade head` runs would then both migrate the same
    schema, which is exactly the race the lock exists to stop.

    Postgres only. DBOS needs Postgres, and the suite's SQLite runs have no
    `dbos` schema to migrate and no advisory locks to take -- so this is a
    no-op there rather than a failure, which is what keeps the default test run
    free of a Postgres dependency.
    """
    if connectable.dialect.name != "postgresql":
        return

    from dbos import DBOS

    url = _get_database_url()
    with connectable.connect() as lock_connection:
        lock_connection.exec_driver_sql(
            "SELECT pg_advisory_lock(%s)", (_DBOS_MIGRATE_LOCK_KEY,))
        try:
            DBOS.migrate(system_database_url=url, schema="dbos")
        finally:
            lock_connection.exec_driver_sql(
                "SELECT pg_advisory_unlock(%s)", (_DBOS_MIGRATE_LOCK_KEY,))
            lock_connection.commit()


def run_migrations_online() -> None:
    configuration = config.get_section(config.config_ini_section, {})
    configuration["sqlalchemy.url"] = _get_database_url()

    connectable = engine_from_config(
        configuration,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    # Before Alembic's connection is opened, on a connection of its own.
    _migrate_dbos(connectable)

    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
            compare_server_default=True,
            include_object=include_object,
            render_as_batch=configuration["sqlalchemy.url"].startswith("sqlite"),
        )

        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
