"""Whether something newer than what is installed can be had.

Asked only when a page or a command wants to know, from where planning already
reads: Pandrator's repository and the Manager's signed release channel. The
answer is kept for twelve hours.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import tomllib
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from dulwich import porcelain
from packaging.version import InvalidVersion, Version

from ._version import __version__
from .components.audiocpp import AUDIO_CPP_VERSION
from .components.crispasr import CRISPASR_VERSION
from .components.slots import active_component_path
from .context import ManagerContext
from .models import ComponentState
from .releases.bundles import active_release_bundle
from .tls import dulwich_config_with_ca

KEEP = timedelta(hours=12)
# After a check that reached nothing, pages are answered at once for a while.
_PAUSE_AFTER_FAILURE = timedelta(minutes=5)
_ASK_SECONDS = 20.0
_RELEASE_TAG = re.compile(rb"^refs/tags/v\.?(\d+\.\d+\.\d+)$")
_INSTALLED = {ComponentState.PRESENT.value, ComponentState.DEGRADED.value}


def newest_tag(context: ManagerContext, repo_url: str) -> str | None:
    """The newest release tagged in the repository the Manager installs from."""

    config, _selection = dulwich_config_with_ca(context.environment)
    result = porcelain.ls_remote(repo_url, config=config, quiet=True)
    versions = [
        Version(found.group(1).decode("ascii"))
        for name in result.refs
        if (found := _RELEASE_TAG.match(name))
    ]
    return str(max(versions)) if versions else None


def _newer(available: str | None, installed: str | None) -> bool:
    if not available or not installed:
        return False
    try:
        return Version(available) > Version(installed)
    except InvalidVersion:
        return False


def _read_version(path: Path) -> str | None:
    try:
        return str(tomllib.loads(path.read_text(encoding="utf-8"))["project"]["version"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def installed_pandrator(context: ManagerContext) -> str | None:
    release = active_release_bundle(context.layout)
    if release is not None:
        return release.metadata.version
    active = active_component_path(context.layout, "pandrator")
    root = active or context.layout.root / "Pandrator"
    return _read_version(root / "pyproject.toml")


def _component_newer(context: ManagerContext, item: dict[str, Any]) -> bool:
    """Whether this Manager would install another version than the one there."""

    definition = item["definition"]
    revision = str(item["inspection"].get("installed_revision") or "")
    if definition["id"] == "audio_cpp":
        return bool(revision) and AUDIO_CPP_VERSION not in revision
    if definition["id"] == "crispasr":
        active = active_component_path(context.layout, "crispasr")
        if active is None:
            return False
        try:
            receipt = json.loads((active / "install.json").read_text(encoding="utf-8"))
            return str(receipt["version"]) != CRISPASR_VERSION
        except (OSError, ValueError, KeyError, TypeError):
            return False
    pinned = str(definition.get("source_revision") or "")
    return bool(pinned and revision) and not revision.casefold().startswith(pinned.casefold())


class UpdateCheck:
    def __init__(
        self,
        context: ManagerContext,
        *,
        components: Callable[[], list[dict[str, Any]]],
        manager_release: Callable[[], str | None],
        pandrator_release: Callable[[], str | None],
    ) -> None:
        self.context = context
        self._components = components
        self._sources = {"pandrator": pandrator_release, "manager": manager_release}
        self._lock = threading.Lock()
        self._failed_at: datetime | None = None

    @property
    def _path(self) -> Path:
        return self.context.layout.state / "updates.json"

    def _now(self) -> datetime:
        return datetime.fromtimestamp(self.context.clock.time(), timezone.utc)

    def _kept(self) -> dict[str, Any]:
        try:
            payload = json.loads(self._path.read_text(encoding="utf-8"))
            datetime.fromisoformat(payload["checked_at"])
            return {
                "checked_at": str(payload["checked_at"]),
                "available": dict(payload["available"]),
            }
        except (OSError, ValueError, KeyError, TypeError):
            return {"checked_at": None, "available": {}}

    def _ask(self, kept: dict[str, Any]) -> dict[str, Any]:
        pool = ThreadPoolExecutor(max_workers=len(self._sources))
        futures = {pool.submit(ask): name for name, ask in self._sources.items()}
        finished, _unfinished = wait(futures, timeout=_ASK_SECONDS)
        # A source that hangs is left behind; its answer is not waited for.
        pool.shutdown(wait=False, cancel_futures=True)
        answers: dict[str, str | None] = {}
        for future in finished:
            try:
                answers[futures[future]] = future.result()
            except Exception as error:
                logging.info("Could not look for a newer %s: %s", futures[future], error)
        if not answers:
            self._failed_at = self._now()
            return kept
        self._failed_at = None
        fresh = {
            "checked_at": self._now().isoformat().replace("+00:00", "Z"),
            "available": {**kept["available"], **answers},
        }
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._path.write_text(json.dumps(fresh), encoding="utf-8")
        except OSError:
            logging.warning("Could not keep the answer about updates", exc_info=True)
        return fresh

    def _answer(self, *, refresh: bool) -> dict[str, Any]:
        with self._lock:
            kept = self._kept()
            if not refresh:
                checked = kept["checked_at"]
                if checked and self._now() - datetime.fromisoformat(checked) < KEEP:
                    return kept
                if self._failed_at and self._now() - self._failed_at < _PAUSE_AFTER_FAILURE:
                    return kept
            return self._ask(kept)

    def read(self, *, refresh: bool = False) -> dict[str, Any]:
        answer = self._answer(refresh=refresh)
        items = [
            item
            for item in self._components()
            if item["inspection"]["state"] in _INSTALLED
        ]
        has_pandrator = any(item["definition"]["id"] == "pandrator" for item in items)
        installed = {
            "pandrator": installed_pandrator(self.context) if has_pandrator else None,
            "manager": __version__,
        }
        result: dict[str, Any] = {}
        for name, version in installed.items():
            available = answer["available"].get(name)
            result[name] = {
                "installed": version,
                "available": available,
                "newer": _newer(available, version),
            }
        result["components"] = {
            item["definition"]["id"]: {"newer": _component_newer(self.context, item)}
            for item in items
            if item["definition"]["id"] != "pandrator"
        }
        result["checked_at"] = answer["checked_at"]
        return result
