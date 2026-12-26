"""Keep an installed audio.cpp server's model options up to date.

``server.json`` is written at installation and users edit it, so this only
adds options that are missing and updates those the Manager itself wrote and
has since changed. It never removes anything.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Any

from .audiocpp import MODEL_PACKAGES, server_config
from .audiocpp_espeak import espeak_ready, espeak_session_options

_SECTIONS = ("session_options", "load_options")


def written_options(models: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """The options the Manager wrote for each model of a ``server.json``."""

    return {
        entry["id"]: {key: dict(entry[key]) for key in _SECTIONS if key in entry}
        for entry in models
    }


def _current_options(
    model_id: str, backend: str, system: str, slot: Path, espeak: bool
) -> dict[str, dict[str, Any]]:
    """What this version of the Manager would write for one installed model."""

    entry = server_config(backend, [model_id])["models"][0]
    family = MODEL_PACKAGES[model_id].family
    if espeak and (options := espeak_session_options(family, system)):
        entry["session_options"] = {**options, **entry.get("session_options", {})}
    return {key: entry[key] for key in _SECTIONS if key in entry}


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    descriptor, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def sync_server_options(slot: Path, system: str) -> list[str]:
    """Bring ``server.json`` in one slot up to date; return the changed models."""

    path = slot / "server.json"
    before_change = path.read_text(encoding="utf-8")
    config = json.loads(before_change)
    receipt_path = slot / "install.json"
    try:
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        receipt = {}
    previous = receipt.get("server_options") or {}
    backend = str(config.get("backend") or "")
    espeak = espeak_ready(slot, system)
    changed: list[str] = []
    recorded: dict[str, dict[str, Any]] = {}
    for entry in config.get("models") or []:
        model_id = entry.get("id") if isinstance(entry, dict) else None
        if model_id not in MODEL_PACKAGES:
            continue
        try:
            wanted = _current_options(model_id, backend, system, slot, espeak)
        except ValueError as error:
            logging.warning("Kept the options of %s as they are: %s", model_id, error)
            continue
        written = previous.get(model_id) or {}
        recorded[model_id] = {}
        for section, options in wanted.items():
            stored = entry.get(section)
            if stored is not None and not isinstance(stored, dict):
                continue
            merged = dict(stored or {})
            for key, value in options.items():
                before = written.get(section, {})
                # A value that differs from what the Manager wrote is the user's.
                if key not in merged or (key in before and merged[key] == before[key]):
                    merged[key] = value
            recorded[model_id][section] = options
            if merged != (stored or {}):
                entry[section] = merged
                if model_id not in changed:
                    changed.append(model_id)
    if changed:
        if path.read_text(encoding="utf-8") != before_change:
            # Someone saved the file meanwhile; start from what they wrote.
            return sync_server_options(slot, system)
        _write_json(path, config)
    # Also noted for older installations, whose values an older Manager wrote
    # without a note. One a user typed that equals the Manager's cannot be told
    # apart from those.
    merged_record = {**previous, **recorded}
    if receipt and merged_record != previous:
        _write_json(receipt_path, {**receipt, "server_options": merged_record})
    return changed
