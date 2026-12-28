"""One finished database per test process, copied where a test needs a new one."""

from __future__ import annotations

import atexit
import shutil
import sqlite3
import tempfile
import types
from contextlib import closing
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy.engine import make_url

_template: Path | None = None


def _database_path(config: Config) -> Path:
    database = make_url(config.get_main_option("sqlalchemy.url") or "").database
    assert database
    return Path(database)


def _finished_database(config: Config) -> Path:
    """Build the template with the real migrations, once in this process."""
    global _template
    if _template is None:
        folder = Path(tempfile.mkdtemp(prefix="pandrator-schema-"))
        atexit.register(shutil.rmtree, folder, ignore_errors=True)
        path = folder / "template.db"
        built = Config()
        for option in ("script_location", "sqlalchemy.url"):
            value = config.get_main_option(option) or ""
            if option == "sqlalchemy.url":
                value = make_url(value).set(database=str(path)).render_as_string()
            built.set_main_option(option, value.replace("%", "%%"))
        command.upgrade(built, "head")
        with closing(sqlite3.connect(path)) as connection:
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        # Only a closed database can be copied as a single file.
        assert not any(folder.glob("template.db-*"))
        _template = path
    return _template


def _upgrade(config: Config, revision: str, **options: object) -> None:
    path = _database_path(config)
    if revision != "head" or options or (path.exists() and path.stat().st_size):
        command.upgrade(config, revision, **options)  # pyright: ignore[reportArgumentType]
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(_finished_database(config), path)


_copying = types.ModuleType("alembic.command")
_copying.__dict__.update({**vars(command), "upgrade": _upgrade})


def use(database_module: types.ModuleType, template: bool) -> None:
    """Let ``upgrade_database`` copy the template, or run the migrations again."""
    database_module.__dict__["command"] = _copying if template else command
