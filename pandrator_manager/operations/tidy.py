"""What finished operations leave behind: replaced versions, their working folders and archives.

Nothing goes that a pointer or an unfinished operation names, or that a program still runs from.
What goes is moved aside first, which Windows refuses for a folder in use, and then deleted.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import time
from collections.abc import Iterator
from pathlib import Path

import psutil

from ..components import audiocpp, audiocpp_espeak, audiocpp_kokoro, crispasr, text_recognition
from ..components.slots import active_component_path
from ..context import WorkspaceLayout
from ..control_files import remove_tree
from ..environments import PIXI_VERSION, outdated_pixi
from ..models import TERMINAL_OPERATION_STATES, OperationRecord, OperationState
from ..state import ManagerStore

_SET_ASIDE = ".removed-"
_DAY = 24 * 60 * 60
_ARCHIVE_DAYS = 7


def set_aside(
    layout: WorkspaceLayout, store: ManagerStore, *, starting: bool = False
) -> list[Path]:
    """Move aside what is no longer needed. Only while no operation is at work."""
    operations = store.list_operations(limit=500)
    if any(operation.state not in TERMINAL_OPERATION_STATES for operation in operations):
        return []
    waiting = [item for item in operations if item.state == OperationState.RECOVERY_REQUIRED]
    named = "".join(_everything_said(layout, store, operation) for operation in waiting)
    old = [slot for slot in _old_slots(layout) if slot.name not in named]
    if old:
        made = _put_into_use(store, operations)
        old = [slot for slot in old if slot in made or slot.parent == layout.manager_versions]
    used = _in_use(old)
    doomed = [*_left_set_aside(layout), *working_folders(layout, operations), *_archives(layout)]
    if starting:
        # Only before this Manager has started anything: what it knows how to start
        # was written down with the program that was there then.
        programs = outdated_pixi(layout)
        running = _programs_running() if programs else set()
        doomed += [path for path in programs if path.resolve() not in running]
    for slot in old:
        if slot in used:
            continue
        aside = slot.with_name(f"{_SET_ASIDE}{slot.name}")
        try:
            os.replace(slot, aside)
        except OSError as error:
            logging.info("Kept the old version %s for now: %s", slot.name, error)
        else:
            doomed.append(aside)
    return doomed


def remove(layout: WorkspaceLayout, doomed: list[Path]) -> None:
    if not doomed:
        return
    before = shutil.disk_usage(layout.root).free
    gone = []
    for path in doomed:
        try:
            if path.is_dir():
                remove_tree(path, attempts=3)
            else:
                path.unlink(missing_ok=True)
        except OSError as error:
            logging.warning("Could not remove %s: %s", path, error)
        else:
            gone.append(path.name.removeprefix(_SET_ASIDE))
    freed = max(0, shutil.disk_usage(layout.root).free - before)
    logging.info("Removed what is no longer needed, %.1f GB: %s", freed / 1e9, ", ".join(gone))


def _put_into_use(store: ManagerStore, operations: list[OperationRecord]) -> set[Path]:
    """The versions that operations made. Some engines keep tools of their own beside them."""
    return {
        Path(active)
        for operation in operations
        for task in store.operation_tasks(operation.id)
        if isinstance(active := task.result.get("active_path"), str)
    }


def _everything_said(
    layout: WorkspaceLayout, store: ManagerStore, operation: OperationRecord
) -> str:
    """All texts of an operation, to look up names in."""
    said = [operation.model_dump_json()]
    said += [task.model_dump_json() for task in store.operation_tasks(operation.id)]
    for journal in (layout.staging / operation.id).glob("*/activation.json"):
        said.append(journal.read_text(encoding="utf-8", errors="replace"))
    return "".join(said)


def _folders(root: Path) -> list[Path]:
    try:
        return [path for path in root.iterdir() if path.is_dir() and not path.is_symlink()]
    except OSError:
        return []


def _version_folders(layout: WorkspaceLayout) -> list[Path]:
    engines = [service / "versions" for service in _folders(layout.services)]
    return [layout.app_versions, layout.manager_versions, *engines]


def _left_set_aside(layout: WorkspaceLayout) -> Iterator[Path]:
    for versions in _version_folders(layout):
        yield from (slot for slot in _folders(versions) if slot.name.startswith(_SET_ASIDE))


def _old_slots(layout: WorkspaceLayout) -> Iterator[Path]:
    for versions in _version_folders(layout):
        pointer = versions.parent / "current.json"
        if versions == layout.manager_versions:
            active = _active_manager(layout, pointer)
        else:
            component = "pandrator" if versions == layout.app_versions else versions.parent.name
            active = active_component_path(layout, component)
        if active is None:
            continue
        others = [
            slot
            for slot in _folders(versions)
            if slot.resolve() != active and not slot.name.startswith(".")
        ]
        if versions == layout.manager_versions:
            # Whoever tries out a Manager gives its folder another name.
            others = [slot for slot in others if re.fullmatch(r"\d+(\.\d+)+", slot.name)]
        if others and versions.parent.parent != layout.services and _is_new(pointer):
            # Until the new version has run for a day, the one before it stays.
            others.remove(max(others, key=lambda slot: slot.stat().st_mtime))
        yield from others


def _active_manager(layout: WorkspaceLayout, pointer: Path) -> Path | None:
    try:
        path = Path(json.loads(pointer.read_text(encoding="utf-8"))["path"]).resolve()
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return path if path.is_dir() and layout.contains(layout.manager_versions, path) else None


def _is_new(pointer: Path) -> bool:
    return time.time() - pointer.stat().st_mtime < _DAY


def _programs_running() -> set[Path]:
    running: set[Path] = set()
    for process in psutil.process_iter():
        try:
            if executable := process.exe():
                running.add(Path(executable))
        except (psutil.Error, OSError):
            continue
    return running


def _in_use(slots: list[Path]) -> set[Path]:
    if not slots:
        return set()
    names = {slot: (str(slot), str(slot.resolve())) for slot in slots}
    used: set[Path] = set()
    for process in psutil.process_iter():
        said: list[str] = []
        for question in (process.exe, process.cwd, process.cmdline):
            try:
                answer = question()
            except (psutil.Error, OSError):
                continue
            said += [answer] if isinstance(answer, str) else answer
        text = "\n".join(said)
        used.update(slot for slot, paths in names.items() if any(path in text for path in paths))
    return used


def working_folders(layout: WorkspaceLayout, operations: list[OperationRecord]) -> Iterator[Path]:
    for operation in operations:
        if operation.state != OperationState.RECOVERY_REQUIRED:
            for root in (layout.staging, layout.backups):
                if (root / operation.id).is_dir():
                    yield root / operation.id


def _archives(layout: WorkspaceLayout) -> Iterator[Path]:
    """Downloads of versions that this Manager does not install any more."""
    current = {
        *(asset.name for assets in audiocpp.ASSETS.values() for asset in assets),
        *(asset.name for asset in crispasr.ASSETS.values()),
        *(asset.artifact.filename for asset in audiocpp_espeak.ESPEAK_ASSETS.values()),
        *(asset.artifact.filename for asset in audiocpp_kokoro.MECAB_ASSETS.values()),
        audiocpp_kokoro.UNIDIC.filename,
        *(artifact.filename for artifact in text_recognition.model_artifacts()),
    }
    before = time.time() - _ARCHIVE_DAYS * _DAY
    for root in (layout.cache / "artifacts", layout.cache / "releases"):
        for path in root.glob("*/*"):
            if (
                path.is_file()
                and path.name not in current
                and path.parent.name != f"pixi-{PIXI_VERSION}"
                and path.stat().st_mtime < before
            ):
                yield path
