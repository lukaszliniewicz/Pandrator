"""Keep what users change in audio.cpp's ``server.json``.

The Manager writes the file at installation and users edit it. A start only
adds options that are missing and updates those the Manager itself wrote and
has since changed. An update or another choice of models writes a new file,
which takes over what the user changed in the old one.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

from .audiocpp import MODEL_PACKAGES, server_config
from .audiocpp_espeak import espeak_ready, espeak_session_options

_SECTIONS = ("session_options", "load_options")
# The Manager starts and checks the server by these.
_MANAGED_SETTINGS = ("host", "port", "backend", "models")
_MANAGED_MODEL_KEYS = ("id", "family", "path", "task", "mode", *_SECTIONS)


def written_settings(config: dict[str, Any]) -> dict[str, Any]:
    """The server's own settings as the Manager wrote them."""

    return {key: value for key, value in config.items() if key not in _MANAGED_SETTINGS}


def written_options(models: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """The options the Manager wrote for each model of a ``server.json``."""

    return {
        entry["id"]: {key: dict(entry[key]) for key in _SECTIONS if key in entry}
        for entry in models
    }


def _current_options(
    model_id: str,
    backend: str,
    system: str,
    slot: Path,
    espeak: bool,
    drama3_memory: str = "native",
) -> dict[str, dict[str, Any]]:
    """What this version of the Manager would write for one installed model."""

    entry = server_config(backend, [model_id], drama3_memory=drama3_memory)["models"][0]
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


def _read_object(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _possibly_written(
    model_id: str, backend: str, system: str, slot: Path, receipt: dict[str, Any]
) -> list[dict[str, dict[str, Any]]]:
    """What the Manager wrote for a model, or may have where it kept no note."""

    recorded = (receipt.get("server_options") or {}).get(model_id)
    if recorded is not None:
        return [recorded]
    try:
        return [
            _current_options(model_id, backend, system, slot, True, memory)
            for memory in ("native", "disk")
        ]
    except ValueError:
        return []


def keep_user_settings(config: dict[str, Any], slot: Path, system: str) -> None:
    """Take over into a new configuration what the user changed in ``slot``."""

    old = _read_object(slot / "server.json")
    receipt = _read_object(slot / "install.json")
    baseline = receipt.get("server_settings") or written_settings(config)
    same_backend = old.get("backend") == config["backend"]
    for key, value in old.items():
        if key in _MANAGED_SETTINGS or (key == "device" and not same_backend):
            continue
        if key not in baseline or value != baseline[key]:
            config[key] = value
    rows = old.get("models")
    entries = {
        entry["id"]: entry
        for entry in (rows if isinstance(rows, list) else [])
        if isinstance(entry, dict) and isinstance(entry.get("id"), str)
    }
    for entry in config["models"]:
        stored = entries.get(entry["id"])
        if stored is None:
            continue
        written = _possibly_written(
            entry["id"], str(old.get("backend") or ""), system, slot, receipt
        )
        for key, value in stored.items():
            if key not in _MANAGED_MODEL_KEYS:
                entry[key] = value
        for section in _SECTIONS:
            options = stored.get(section)
            if not isinstance(options, dict):
                continue
            defaults = [item.get(section, {}) for item in written]
            own = {
                key: value
                for key, value in options.items()
                if not any(key in known and known[key] == value for known in defaults)
            }
            if own:
                entry[section] = {**entry.get(section, {}), **own}


def keep_unreadable_settings(slot: Path, target: Path) -> None:
    """A file with a comma too few says nothing to a program, but something to its owner."""
    old = slot / "server.json"
    if old.is_file() and not _read_object(old):
        kept = target / "server.json.unreadable"
        shutil.copyfile(old, kept)
        logging.warning("%s could not be read, so %s was written anew", kept, "server.json")


def sync_server_options(slot: Path, system: str) -> list[str]:
    """Bring ``server.json`` in one slot up to date; return the changed models."""

    path = slot / "server.json"
    before_change = path.read_text(encoding="utf-8")
    config = json.loads(before_change)
    receipt_path = slot / "install.json"
    receipt = _read_object(receipt_path)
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
        written = _possibly_written(model_id, backend, system, slot, receipt)
        recorded[model_id] = {}
        for section in _SECTIONS:
            options = wanted.get(section, {})
            stored = entry.get(section)
            if stored is not None and not isinstance(stored, dict):
                continue
            merged = dict(stored or {})
            # A value that differs from what the Manager wrote is the user's.
            own = {
                key: value
                for known in written
                for key, value in known.get(section, {}).items()
                if key in merged and merged[key] == value
            }
            for key, value in options.items():
                if key not in merged or key in own:
                    merged[key] = value
            if own or options:
                recorded[model_id][section] = {**own, **options}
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
