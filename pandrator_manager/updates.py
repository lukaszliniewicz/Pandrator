"""Whether something newer than what is installed can be had.

Asked only when a page or a command wants to know, from where planning already
reads: Pandrator's repository and the Manager's signed release channel. Each
answer is kept for twelve hours.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import tomllib
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from dulwich import porcelain
from dulwich.objects import Commit
from dulwich.repo import Repo
from packaging.version import InvalidVersion, Version

from ._version import __version__
from .components.audiocpp import AUDIO_CPP_VERSION, tools_missing
from .components.crispasr import CRISPASR_VERSION
from .components.slots import active_component_path
from .components.text_recognition import COMPONENT_ID as TEXT_RECOGNITION
from .components.text_recognition import component_revision
from .context import ManagerContext
from .models import ComponentState
from .tls import dulwich_config_with_ca

KEEP = timedelta(hours=12)
# A source that gave no answer is left alone for a while; pages do not wait for it.
_PAUSE_AFTER_FAILURE = timedelta(minutes=5)
# Somebody who asks again sooner gets the answer just received.
_PAUSE_BETWEEN_REFRESHES = timedelta(minutes=1)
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
    active = active_component_path(context.layout, "pandrator")
    root = active or context.layout.root / "Pandrator"
    return _read_version(root / "pyproject.toml")


def checked_out_commit(context: ManagerContext) -> str | None:
    """The commit of a Pandrator from before the Manager's own folders.

    Its version alone does not say what is installed: the version changes only
    at a release, and such a checkout may be from any day after it.
    """

    if active_component_path(context.layout, "pandrator") is not None:
        return None
    try:
        with Repo(str(context.layout.root / "Pandrator")) as repository:
            head = repository[repository.head()]
            return head.id.decode("ascii") if isinstance(head, Commit) else None
    except Exception:
        return None


def _component_newer(context: ManagerContext, item: dict[str, Any]) -> bool | None:
    """Whether this Manager would install another version than the one there.

    None for an engine that is taken from the newest state of its project:
    without asking there, nobody knows.
    """

    definition = item["definition"]
    revision = str(item["inspection"].get("installed_revision") or "")
    if definition["id"] == "audio_cpp":
        active = active_component_path(context.layout, "audio_cpp")
        return bool(revision) and (
            AUDIO_CPP_VERSION not in revision
            # An update brings the command-line program it was installed without.
            or (active is not None and tools_missing(context, active))
        )
    if definition["id"] == "crispasr":
        active = active_component_path(context.layout, "crispasr")
        if active is None:
            return False
        try:
            receipt = json.loads((active / "install.json").read_text(encoding="utf-8"))
            return str(receipt["version"]) != CRISPASR_VERSION
        except (OSError, ValueError, KeyError, TypeError):
            return False
    if definition["id"] == TEXT_RECOGNITION:
        return bool(revision) and revision != component_revision()
    pinned = str(definition.get("source_revision") or "")
    if not pinned and definition.get("repo_url"):
        return None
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
        self._lookups: dict[str, threading.Event] = {}
        self._asked_at: dict[str, datetime] = {}

    @property
    def _path(self) -> Path:
        return self.context.layout.state / "updates.json"

    def _now(self) -> datetime:
        return datetime.fromtimestamp(self.context.clock.time(), timezone.utc)

    def _kept(self) -> dict[str, dict[str, Any]]:
        """The last answer of each source: its ``version`` and when it was asked."""

        try:
            payload = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        kept: dict[str, dict[str, Any]] = {}
        for name in self._sources:
            try:
                answer = payload[name]
                datetime.fromisoformat(answer["checked_at"])
                kept[name] = {"version": answer["version"], "checked_at": answer["checked_at"]}
            except (ValueError, KeyError, TypeError):
                continue
        return kept

    def _look(self, name: str, done: threading.Event) -> None:
        try:
            version = self._sources[name]()
            with self._lock:
                checked = self._now().isoformat().replace("+00:00", "Z")
                kept = {**self._kept(), name: {"version": version, "checked_at": checked}}
                self._path.parent.mkdir(parents=True, exist_ok=True)
                self._path.write_text(json.dumps(kept), encoding="utf-8")
        except Exception as error:
            logging.info("Could not look for a newer %s: %s", name, error)
        finally:
            done.set()

    def _recent(self, answer: dict[str, Any] | None) -> bool:
        return (
            answer is not None and self._now() - datetime.fromisoformat(answer["checked_at"]) < KEEP
        )

    def _answer(self, *, refresh: bool) -> dict[str, dict[str, Any]]:
        with self._lock:
            kept = self._kept()
            waited_for = []
            for name in self._sources:
                asked = self._asked_at.get(name)
                pause = _PAUSE_BETWEEN_REFRESHES if refresh else _PAUSE_AFTER_FAILURE
                resting = asked is not None and self._now() - asked < pause
                done = self._lookups.get(name)
                looking = done is not None and not done.is_set()
                if refresh:
                    if resting and not looking:
                        continue
                elif resting or self._recent(kept.get(name)):
                    continue
                overdue = timedelta(seconds=_ASK_SECONDS)
                if looking and asked is not None and self._now() - asked > overdue:
                    # Still running past the time a page waits: that answer is
                    # not waited for again, or every later read waits in vain.
                    continue
                if done is None or not looking:
                    # Daemon threads: one that hangs does not hold up the
                    # Manager's end, and is asked again only once it has ended.
                    done = self._lookups[name] = threading.Event()
                    self._asked_at[name] = self._now()
                    threading.Thread(
                        target=self._look,
                        args=(name, done),
                        name=f"pandrator-manager-updates-{name}",
                        daemon=True,
                    ).start()
                waited_for.append(done)
        deadline = time.monotonic() + _ASK_SECONDS
        for done in waited_for:
            done.wait(max(0.0, deadline - time.monotonic()))
        with self._lock:
            return self._kept()

    def read(self, *, refresh: bool = False) -> dict[str, Any]:
        answer = self._answer(refresh=refresh)
        items = [item for item in self._components() if item["inspection"]["state"] in _INSTALLED]
        has_pandrator = any(item["definition"]["id"] == "pandrator" for item in items)
        installed = {
            "pandrator": installed_pandrator(self.context) if has_pandrator else None,
            "manager": __version__,
        }
        result: dict[str, Any] = {}
        for name, version in installed.items():
            known = answer.get(name)
            available = known["version"] if known else None
            result[name] = {
                "installed": version,
                "available": available,
                "newer": _newer(available, version),
                "checked_at": known["checked_at"] if known else None,
                # Whether "nothing newer" can still be said.
                "recent": self._recent(known),
            }
        result["components"] = {
            item["definition"]["id"]: {"newer": _component_newer(self.context, item)}
            for item in items
            if item["definition"]["id"] != "pandrator"
        }
        return result
