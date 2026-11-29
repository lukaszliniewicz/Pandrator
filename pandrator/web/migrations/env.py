from __future__ import annotations

import logging
import time

from alembic import context
from sqlalchemy import engine_from_config, pool

from pandrator.web.models import Base

config = context.config
target_metadata = Base.metadata

# Matches the time the Manager allows the server to start.
MIGRATION_LOCK_WAIT_MS = 15 * 60 * 1000

# The upgrade's log bridge shows this logger's lines on the progress page.
_log = logging.getLogger("pandrator.web.migrations")


def run_migrations_offline() -> None:
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        is_sqlite = connection.dialect.name == "sqlite"
        if is_sqlite:
            # Alembic's SQLite batch mode replaces a table by copying it and
            # dropping the original.  Enforced inbound FKs can either reject
            # that DROP or cascade-delete dependent rows.  Disable enforcement
            # before the migration transaction, then validate the finished
            # graph before allowing it to commit.
            connection.exec_driver_sql("PRAGMA foreign_keys = OFF")
            connection.commit()
            if connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one():
                raise RuntimeError(
                    "SQLite foreign-key enforcement could not be suspended "
                    "for batch migrations."
                )
            connection.commit()

        try:
            # SQLite's legacy driver does not emit BEGIN for DDL, even inside
            # SQLAlchemy's transaction object. Start the physical transaction
            # before any migration reads/DDL so rollback also removes new tables.
            with connection.begin():
                if is_sqlite:
                    connection.exec_driver_sql(
                        f"PRAGMA busy_timeout = {MIGRATION_LOCK_WAIT_MS}"
                    )
                    connection.exec_driver_sql("BEGIN IMMEDIATE")
                context.configure(
                    connection=connection,
                    target_metadata=target_metadata,
                    render_as_batch=True,
                )
                with context.begin_transaction():
                    context.run_migrations()
                if is_sqlite:
                    # Reads the whole database after a last step that may take
                    # no time at all; without these lines the progress page
                    # shows that step for minutes on a large library.
                    _log.info("Checking every reference in the upgraded database.")
                    checking = time.monotonic()
                    violations = connection.exec_driver_sql(
                        "PRAGMA foreign_key_check"
                    ).fetchmany(10)
                    # The commit that follows can write gigabytes back from
                    # the write-ahead log, so this line stands for it too.
                    _log.info(
                        "Checked every reference in %.1f s; saving the upgrade.",
                        time.monotonic() - checking,
                    )
                    if violations:
                        raise RuntimeError(
                            "SQLite foreign-key validation failed after "
                            f"migration: {violations!r}"
                        )
        finally:
            if is_sqlite:
                connection.exec_driver_sql("PRAGMA foreign_keys = ON")
                connection.commit()
                if not connection.exec_driver_sql(
                    "PRAGMA foreign_keys"
                ).scalar_one():
                    raise RuntimeError(
                        "SQLite foreign-key enforcement could not be restored "
                        "after migrations."
                    )


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
