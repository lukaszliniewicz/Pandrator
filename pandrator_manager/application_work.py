"""What Pandrator is working on, asked and paused before the Manager ends it.

On Windows no signal reaches a program that is ended, so the application is asked
over HTTP. A version that does not know the question is ended as before.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

import requests

from .context import CancellationSignal
from .errors import CancellationRequested
from .local_http import local_session
from .runtime_specs import PANDRATOR_API_SERVICE, PANDRATOR_WORKER_SERVICES

if TYPE_CHECKING:
    from .supervisor.runtime import ProcessSupervisor

# A long passage on a slow computer takes about a minute.
WAIT_SECONDS = 120.0
_PATH = "/api/v1/running-work"


def saved_secret(credential: Path) -> str:
    """The Manager's credential, which the application accepts from this computer."""
    try:
        return credential.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def in_words(item: dict[str, Any]) -> str:
    """One piece of work: 'Narration of “Film” (43 %)'."""
    project = f" of “{item['project']}”" if item.get("project") else ""
    return f"{item['label']}{project} ({round(100 * float(item.get('progress') or 0))} %)"


def stop_warning(items: list[dict[str, Any]]) -> str | None:
    """What an update or a stop does to the work in progress."""
    pauses, lost = (
        [
            f"{in_words(item)}; {item['note']}" if item.get("note") else in_words(item)
            for item in items
            if bool(item.get("pauses")) is pausing
        ]
        for pausing in (True, False)
    )
    sentences = []
    if pauses:
        sentences.append(
            f"Pandrator is speaking: {', '.join(pauses)}. "
            "It pauses after the present passage and goes on after the restart."
        )
    if lost:
        sentences.append(
            f"Pandrator is busy: {', '.join(lost)}. "
            "This is broken off and has to be started again, so wait for it if you can."
        )
    return " ".join(sentences) or None


def concerns_pandrator(names: Sequence[str]) -> bool:
    """Whether services or components named in a request, or all without one, include it."""
    return not names or any(name.split(".")[0] == "pandrator" for name in names)


class ApplicationWork:
    def __init__(self, supervisor: ProcessSupervisor, secret: str) -> None:
        self._supervisor = supervisor
        self._secret = secret
        self._no_more_waiting = threading.Event()

    def items(self) -> list[dict[str, Any]]:
        """What a stop would interrupt; nothing when Pandrator is not there to say."""
        return self._ask(self._running()[0]) or []

    def hurry(self) -> None:
        """End the wait for the passage: a person will not wait, or asked a second time."""
        self._no_more_waiting.set()

    @contextmanager
    def paused(self, *, goes_on: bool) -> Iterator[None]:
        """End Pandrator inside this; recordings go on after it, unless it is a stop."""
        try:
            self.pause(goes_on=goes_on)
            yield
        except BaseException:
            self.go_on()
            raise
        if goes_on:
            # It has done so by itself if it was started anew, but a worker may
            # have been restarted alone.
            self.go_on()

    def go_on(self) -> None:
        """Let recordings go on, since nothing was stopped or all of it runs again."""
        self._ask(self._running()[0], "/continue", {})

    def pause(
        self,
        *,
        goes_on: bool,
        report: Callable[[str], None] | None = None,
        cancellation: CancellationSignal | None = None,
    ) -> None:
        """Pause recordings and wait for the end of the passage.

        Whoever starts Pandrator again afterwards, a failed update included, need
        not do more: recordings go on at its start if ``goes_on`` says so.
        """
        self._no_more_waiting.clear()
        endpoint, worker_runs = self._running()
        items = self._ask(
            endpoint, "/pause", {"hold_seconds": WAIT_SECONDS + 60, "goes_on": goes_on}
        )
        deadline = time.monotonic() + WAIT_SECONDS
        while items and worker_runs:
            speaking = [in_words(item) for item in items if item.get("pauses")]
            left = deadline - time.monotonic()
            if not speaking or left <= 0:
                return
            if report is not None:
                report(
                    f"{', '.join(speaking)}: waiting for the end of the passage, "
                    f"at most {round(left)} seconds more"
                )
            if self._no_more_waiting.wait(1.0):
                return
            if cancellation is not None:
                try:
                    cancellation.raise_if_requested()
                except CancellationRequested:
                    # Nothing was stopped, so no start follows that lets it go on.
                    self.go_on()
                    raise
            items = self._ask(endpoint)

    def _running(self) -> tuple[str | None, bool]:
        """Where the application answers, and whether a worker is there to end a passage."""
        running = {
            service.id: service
            for service in self._supervisor.snapshot(wait_seconds=0)
            if service.process is not None
        }
        api = running.get(PANDRATOR_API_SERVICE)
        return (
            str(api.endpoint or "").rstrip("/") if api is not None else None,
            any(service_id in running for service_id in PANDRATOR_WORKER_SERVICES),
        )

    def _ask(
        self, endpoint: str | None, path: str = "", body: dict[str, Any] | None = None
    ) -> list[dict[str, Any]] | None:
        if not endpoint or not self._secret:
            return None
        try:
            with local_session() as session:
                response = session.request(
                    "GET" if body is None else "POST",
                    f"{endpoint}{_PATH}{path}",
                    json=body,
                    headers={"Authorization": f"Bearer {self._secret}"},
                    timeout=(3, 15),
                )
            if response.status_code != 200:
                return None
            items = response.json()["items"]
        except (requests.RequestException, ValueError, KeyError, TypeError) as error:
            logging.info("Pandrator did not say what it is working on: %s", error)
            return None
        return [item for item in items if isinstance(item, dict) and item.get("label")]
