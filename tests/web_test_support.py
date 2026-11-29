"""Shared helpers for fast, isolated web tests."""

from __future__ import annotations

import atexit
import shutil
import tempfile
import threading
from copy import deepcopy
from pathlib import Path

from pandrator.runtime import DataPaths
from pandrator.web import models as m
from pandrator.web.database import upgrade_database

_TEMPLATE_DIRECTORY = tempfile.TemporaryDirectory(prefix="pandrator-web-test-schema-")
atexit.register(_TEMPLATE_DIRECTORY.cleanup)
_TEMPLATE_LOCK = threading.Lock()
_TEMPLATE_DATABASE: Path | None = None


def prepare_web_test_data_root(value: str | Path) -> DataPaths:
    """Create an isolated data root seeded from one migrated database template."""
    global _TEMPLATE_DATABASE

    paths = DataPaths.from_value(value).ensure()
    with _TEMPLATE_LOCK:
        if _TEMPLATE_DATABASE is None:
            template_paths = DataPaths.from_value(_TEMPLATE_DIRECTORY.name).ensure()
            upgrade_database(template_paths.database)
            _TEMPLATE_DATABASE = template_paths.database
        shutil.copy2(_TEMPLATE_DATABASE, paths.database)
    return paths


def narrow_stored_run(database, run_id: str, block_ids) -> dict:
    """Cut a stored run's per-block freezes to ``block_ids``, as a narrowed run.

    The cast ``segments`` and the performance ``annotations`` keep only those
    blocks, and each map names its scope, where the snapshot has them. Returns
    the snapshot as it was stored, so a test can put it back.
    """
    kept = {str(value) for value in block_ids}
    with database.immediate_session() as session:
        run = session.get_one(m.GenerationRun, run_id)
        original = deepcopy(run.settings_snapshot_json)
        cut = deepcopy(original)
        for key, entries in (
            ("generation_control_snapshot", "segments"),
            ("performance_snapshot", "annotations"),
        ):
            frozen = cut.get(key)
            if not isinstance(frozen, dict):
                continue
            frozen[entries] = {
                block: value
                for block, value in (frozen.get(entries) or {}).items()
                if block in kept
            }
            frozen["scope"] = sorted(kept)
        run.settings_snapshot_json = cut
    return original
