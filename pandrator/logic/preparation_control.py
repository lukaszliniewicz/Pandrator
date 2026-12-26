"""Let a running text preparation be stopped, and let it say how far it is.

The segmenter and the normaliser sit many calls below the job that prepares a
text. One may first have to download a model of half a gigabyte, and a book
then keeps the processor busy for minutes.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

__all__ = [
    "PreparationStopped",
    "preparation_control",
    "raise_if_stopped",
    "report_share",
    "report_wait",
]


class PreparationStopped(RuntimeError):
    """The user cancelled the preparation while it was working."""

    def __init__(self) -> None:
        super().__init__("The text preparation was cancelled.")


@dataclass(slots=True)
class _Control:
    stopped: Callable[[], bool]
    # Gets a message and the share of the text that is done, from 0 to 1.
    report: Callable[[str, float], None] | None
    share: float = 0.0


_ACTIVE: ContextVar[_Control | None] = ContextVar("preparation_control", default=None)


@contextmanager
def preparation_control(
    stopped: Callable[[], bool], report: Callable[[str, float], None] | None = None
) -> Iterator[None]:
    token = _ACTIVE.set(_Control(stopped, report))
    try:
        yield
    finally:
        _ACTIVE.reset(token)


def raise_if_stopped() -> None:
    control = _ACTIVE.get()
    if control is not None and control.stopped():
        raise PreparationStopped()


def report_wait(message: str) -> None:
    control = _ACTIVE.get()
    if control is not None and control.report is not None:
        control.report(message, control.share)


def report_share(share: float, message: str) -> None:
    """Say how much of the text is done, at most once for every hundredth."""

    control = _ACTIVE.get()
    if (
        control is not None
        and control.report is not None
        and share - control.share >= 0.01
    ):
        control.share = share
        control.report(message, share)
