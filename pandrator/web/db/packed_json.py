"""JSON columns that keep their large values compressed.

Runs, plans, jobs and files carry copies of what they were made from: the settings of every
provider, the identity of each recording, the captions of an export. In a library with long
books these copies were most of the database. They are written packed and read as if they
were not:

* ``PackedJSON()`` packs the values that stand under one of :data:`PACKED_NAMES`, at the top
  or a few objects down. Everything else stays readable for SQL.
* ``PackedJSON(whole=True)`` packs the value as a whole. What SQL still has to read of it is
  named in ``beside`` and kept next to the packed value.

SQL sees ``{"$packed": "..."}`` in place of a packed value; :func:`unpack` reads it.
"""

from __future__ import annotations

import json
import zlib
from base64 import b64decode, b64encode
from typing import Any

from sqlalchemy.types import JSON, TypeDecorator

_MARK = "$packed"
# Shorter values gain next to nothing.
_WORTH_BYTES = 400
_DEPTH = 5

#: What is packed wherever it stands. No statement may read into one of these by SQL
#: (``tests/test_packed_json.py`` looks for it), and nothing searches their text for an ID.
PACKED_NAMES = frozenset(
    {
        "display_subtitle_snapshot",
        "generation_audio_identities",
        "generation_selection_guards",
        "logical_passages",
        "provider_configs",
        "semantic_context_snapshot",
        "speech_boundaries",
        "speech_boundary_keys",
        "tts_language_snapshot",
    }
)

# What most passages have in common, so that a record of one or two kilobytes shrinks as well
# as a large one. It is part of the format: values written with it cannot be read without it.
# To change it, add a second one and try both.
_COMMON_TEXT = b"".join(
    (
        b"Overlapping cues retained as separate blocks.Unfinished utterance boundary retained.",
        b"Internal gap exceeded the reconstruction limit.Speech block starts the document.",
        b"Continuation gap exceeded the reconstruction limit.Speaker boundary retained.",
        b"Extended hesitation would exceed the bounded phrase window.",
        b"Speech block split at a deterministic capacity boundary.",
        b"Capacity boundary retained between speech blocks.",
        b"Nearby complete utterances packed into one speech block.",
        b"Source hesitation bridged to keep an unfinished phrase intact.",
        b'"reason_code":"unfinished_pause_bridged","reason_code":"continuation_gap_limit",',
        b'"reason_code":"internal_gap_limit","reason_code":"speaker_boundary",',
        b'{"schema_version":1,"origin":"manual","section_id":"","manual_topology":{"kind":"split",',
        b'{"schema_version":1,"origin":"automatic",',
        b'"source_reference_namespace":"logical_passage_ordinal","turn_id":"',
        b'"source_cues":[{"reference":1,"start_ms":0,"end_ms":0,"display_text":"","speech_text":"",',
        b'"display_spans":[[0,',
        b']],"speech_spans":[[0,',
        b']]}],"formation_events":[{"action":"reconstruct_unfinished_same_speaker",',
        b'"reason_code":"unfinished_same_speaker_reconstructed",',
        b'"summary":"Unfinished same-speaker utterance reconstructed across cues.",',
        b'"measurements":{"gap_ms":0,"continuation_threshold_ms":0,"max_internal_gap_ms":0,',
        b'"previous_end_ms":0,"current_start_ms":0},"source_references":[',
        b']}],"formation_events":[],"boundary_before":{"action":"keep_boundary",',
        b'"reason_code":"complete_utterance_boundary",',
        b'"summary":"Complete utterance boundary retained.",',
        b'"measurements":{"gap_ms":0,"continuation_threshold_ms":0,"max_internal_gap_ms":0,',
        b'"previous_speaker":null,"current_speaker":null},"source_references":[',
        b']},"risk_flags":[]}',
    )
)


def _dump(value: Any) -> bytes:
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return text.encode("utf-8", "surrogatepass")


def pack(value: Any) -> Any:
    """The value in its packed form, or as it is where that would not be shorter."""
    if isinstance(value, dict) and _MARK in value:
        raise ValueError(f"{_MARK} is not a name that data can use.")
    plain = _dump(value)
    if len(plain) < _WORTH_BYTES:
        return value
    packer = zlib.compressobj(1, zdict=_COMMON_TEXT)
    packed = b64encode(packer.compress(plain) + packer.flush()).decode("ascii")
    return {_MARK: packed} if len(packed) < len(plain) else value


def unpack(value: Any) -> Any:
    """What :func:`pack` was given."""
    if not isinstance(value, dict) or _MARK not in value:
        return value
    reader = zlib.decompressobj(zdict=_COMMON_TEXT)
    plain = reader.decompress(b64decode(value[_MARK])) + reader.flush()
    return json.loads(plain.decode("utf-8", "surrogatepass"))


def _each_named(value: Any, change: Any, depth: int = _DEPTH) -> Any:
    """The same object with every value under a packed name changed; others are not copied."""
    if depth == 0 or not isinstance(value, dict):
        return value
    changed = {}
    for name, item in value.items():
        new = change(item) if name in PACKED_NAMES else _each_named(item, change, depth - 1)
        if new is not item:
            changed[name] = new
    return {**value, **changed} if changed else value


def without_packed(value: Any, depth: int = _DEPTH) -> Any:
    """The same object without the large copies; what is left tells what it was."""
    if depth == 0 or not isinstance(value, dict):
        return value
    return {
        name: without_packed(item, depth - 1)
        for name, item in value.items()
        if name not in PACKED_NAMES
    }


class PackedJSON(TypeDecorator[Any]):
    """A JSON column whose large values are packed; see the module."""

    impl = JSON
    cache_ok = True

    def __init__(self, whole: bool = False, beside: tuple[str, ...] = ()) -> None:
        super().__init__()
        self.whole = whole
        self.beside = beside

    def coerce_compared_value(self, op: Any, value: Any) -> Any:
        return self.impl_instance.coerce_compared_value(op, value)

    def process_bind_param(self, value: Any, dialect: Any) -> Any:
        if not self.whole:
            return _each_named(value, pack)
        packed = pack(value)
        if packed is value or not isinstance(value, dict):
            return packed
        return {**packed, **{name: value[name] for name in self.beside if name in value}}

    def process_result_value(self, value: Any, dialect: Any) -> Any:
        # A query can read a single part, ``column["name"]``: then the value is what was packed.
        value = unpack(value)
        return value if self.whole else _each_named(value, unpack)
