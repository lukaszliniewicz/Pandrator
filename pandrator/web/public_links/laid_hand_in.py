"""What a volunteer handed in, laid on the version that is there now."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from pandrator.logic.dubbing.laid_corrections import lay_corrections

#: free: nobody else changed the sentence. already_there: the present version reads like this.
#: both_changed: somebody has to choose. no_place: the sentence is gone, divided or joined.
ChangeState = Literal["free", "already_there", "both_changed", "no_place"]


@dataclass(frozen=True, slots=True)
class LaidChange:
    segment_id: str
    text: str
    state: ChangeState
    ordinal: int
    base: Mapping[str, Any]
    #: The sentences of the present version that hold its words.
    present: tuple[Mapping[str, Any], ...]


def lay_hand_in(
    base: Sequence[Mapping[str, Any]],
    present: Sequence[Mapping[str, Any]],
    changes: Sequence[Mapping[str, str]],
) -> list[LaidChange]:
    """The changes in the order of the text. ``KeyError`` if one names no sentence of ``base``."""
    positions = {str(row["id"]): index for index, row in enumerate(base)}
    corrections = {positions[change["segment_id"]]: change["text"] for change in changes}
    laid = lay_corrections(
        [str(row["text"]) for row in base],
        [str(row["text"]) for row in present],
        corrections,
        [(row["start_ms"], row["end_ms"]) for row in base],
        [(row["start_ms"], row["end_ms"]) for row in present],
    )
    places: dict[int, tuple[ChangeState, tuple[int, ...]]] = {
        index: ("free", (place,)) for index, place in laid.places.items()
    }
    places.update(
        {index: ("already_there", (place,)) for index, place in laid.already_there.items()}
    )
    for both in laid.both_changed:
        places[both.base] = ("both_changed" if both.can_be_replaced else "no_place", both.present)
    return [
        LaidChange(
            segment_id=str(base[index]["id"]),
            text=text,
            state=places[index][0],
            ordinal=index,
            base=base[index],
            present=tuple(present[place] for place in places[index][1]),
        )
        for index, text in sorted(corrections.items())
    ]
