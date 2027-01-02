"""The voices of the speech services, as they were put together last.

To put them together takes a second of work: every service with its models,
several thousand voices, and a question to the Manager. A list of voices is
answered from here at once. After each answer the services are looked at again
in the background, and open pages hear of it when something has changed.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections import OrderedDict
from collections.abc import Callable, Hashable
from dataclasses import dataclass, field
from threading import Event, Lock, Thread, current_thread
from typing import Any

from .voice_catalog import ServiceOffer

logger = logging.getLogger(__name__)

# Somebody who types a name asks several times in this time; one look serves them all.
PAUSE_SECONDS = 2.0
# Each holds several thousand voices, about 14 MB.
KEPT = 4


# Every look asks the services anew, so the times of their answers are always others.
_TIMES = frozenset({"checked_at", "health_checked_at"})


def _without_times(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _without_times(item) for key, item in value.items() if key not in _TIMES}
    if isinstance(value, list | tuple):
        return [_without_times(item) for item in value]
    return value


@dataclass(frozen=True, slots=True)
class ServiceVoices:
    """What the services offer a workspace; shared by several answers, so never changed."""

    offer: ServiceOffer
    entries: list[dict[str, Any]]
    digest: str = field(init=False)

    def __post_init__(self) -> None:
        said = json.dumps(
            _without_times([self.offer.services, self.entries]), sort_keys=True, default=str
        )
        object.__setattr__(self, "digest", hashlib.sha256(said.encode()).hexdigest())


class RememberedVoices:
    def __init__(self, *, looks_again: bool = True, pause_seconds: float = PAUSE_SECONDS) -> None:
        """Without ``looks_again`` nothing runs in the background, so nothing is remembered."""

        self._looks_again = looks_again
        self._pause_seconds = pause_seconds
        self._guard = Lock()
        self._kept: OrderedDict[Hashable, ServiceVoices] = OrderedDict()
        # The key being looked at, and whether somebody has asked since that began.
        self._looking: dict[Hashable, bool] = {}
        self._threads: set[Thread] = set()
        self._closed = Event()

    def read(
        self,
        key: Hashable,
        build: Callable[[], ServiceVoices],
        look: Callable[[], ServiceVoices],
        announce: Callable[[], None],
    ) -> ServiceVoices:
        """The last answer for ``key``; only the first one has to wait, for ``build``.

        ``look`` runs in the background after every answer, and may take its time.
        """

        if not self._looks_again:
            return build()
        with self._guard:
            known = self._kept.get(key)
        fresh = build() if known is None else None
        with self._guard:
            # Somebody else may have kept a newer one meanwhile, or pushed this one out.
            voices = self._kept.get(key) or fresh or known
            assert voices is not None
            self._keep(key, voices)
            self._look_again(key, voices.digest, look, announce)
        return voices

    def _keep(self, key: Hashable, voices: ServiceVoices) -> None:
        self._kept[key] = voices
        self._kept.move_to_end(key)
        while len(self._kept) > KEPT:
            self._kept.popitem(last=False)

    def _look_again(
        self,
        key: Hashable,
        answered: str,
        look: Callable[[], ServiceVoices],
        announce: Callable[[], None],
    ) -> None:
        if self._closed.is_set():
            return
        if key in self._looking:
            self._looking[key] = True
            return
        self._looking[key] = False
        thread = Thread(
            target=self._look,
            args=(key, answered, look, announce),
            name="voices-of-the-services",
            daemon=True,
        )
        self._threads.add(thread)
        thread.start()

    def _look(
        self,
        key: Hashable,
        answered: str,
        look: Callable[[], ServiceVoices],
        announce: Callable[[], None],
    ) -> None:
        ended = False
        try:
            while not ended and not self._closed.wait(self._pause_seconds):
                with self._guard:
                    self._looking[key] = False
                voices = look()
                with self._guard:
                    self._keep(key, voices)
                # Compared with the answer, which others may have pushed out meanwhile.
                if voices.digest != answered:
                    answered = voices.digest
                    announce()
                with self._guard:
                    # What was asked for during this look may have come too early for it.
                    ended = not self._looking[key]
                    if ended:
                        del self._looking[key]
        except Exception:  # noqa: BLE001 - the last answer stands, and the next question looks again
            logger.warning(
                "The voices of the speech services could not be read again.", exc_info=True
            )
        finally:
            with self._guard:
                if not ended:
                    self._looking.pop(key, None)
                self._threads.discard(current_thread())

    def close(self) -> None:
        """Look no more, and wait a moment for a look that is under way."""

        self._closed.set()
        with self._guard:
            threads = list(self._threads)
        for thread in threads:
            thread.join(timeout=5)
