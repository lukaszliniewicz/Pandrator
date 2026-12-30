"""Speech-plan signatures and bounded semantic context primitives."""

from __future__ import annotations

import os
from collections.abc import Collection, Iterable, Iterator
from contextlib import contextmanager
from typing import Any

import regex
from sqlalchemy import and_, literal, select

from ..db import models as m
from ..db.block_content import CONTENT_FIELDS as CONTENT_FIELDS
from ..db.block_content import block_content_hash
from ..settings.settings_policy import stable_hash

SIGNATURE_FIELDS = (
    "ordinal",
    "text",
    "optimized_text",
    "node_kind",
    "speaker",
    "language",
    "voice",
    "voice_id",
    "silence_after_ms",
    "removed",
    "source_segment_ids_json",
    "speech_block_provenance_json",
    "speech_plan_json",
    "paragraph_break_after",
)

# :data:`CONTENT_FIELDS` is a block's own content: what it says and how,
# without where it sits in the revision (``ordinal``, ``removed``) and without
# the two fields read live from a saved project speech reference (``voice``,
# ``voice_id``). It is imported above from the module beside the block it
# describes, because the block class must read it without importing this one.

# Stored signatures carry the format they were written in. A value without the
# prefix was written before blocks stored the hash of their own content and is
# still compared through the legacy function.
SIGNATURE_PREFIX = "v2:"
# What a stamp from before the upgrade becomes once it is found not to fit: a
# current-format value no revision's signature can equal, so it is never
# compared by hashing the whole revision the old way again.
STALE_SIGNATURE_PREFIX = SIGNATURE_PREFIX + "stale:"
# Set to "1" to recompute every stored block hash a signature read uses. The
# test suite sets it, so a write that leaves a hash stale fails loudly.
VERIFY_ENV = "PANDRATOR_VERIFY_BLOCK_HASHES"
_ROW_CHUNK = 500


def plan_signature(session, revision_id: str) -> str:
    """The revision's signature, without the per-block shares."""
    return _revision_signature(_signature_inputs(session, revision_id))


def plan_signature_parts(session, revision_id: str) -> tuple[str, dict[str, str]]:
    """The revision's signature and each block's own share of it.

    A block's share covers its stored content hash and the values read live
    around it, so it changes when that block is edited and not when a
    neighbour is.
    """
    rows = _signature_inputs(session, revision_id)
    return _revision_signature(rows), {
        block_id: _block_signature(content_hash, removed, voice, voice_id, reference)
        for block_id, _ordinal, content_hash, removed, voice, voice_id, reference in rows
    }


@contextmanager
def signatures_around_writes(
    session, revision_ids: Iterable[str], block_ids: Collection[str]
) -> Iterator[dict[str, tuple[str, str]]]:
    """Each revision's signature before and after writes to some of its blocks.

    The whole revision is read once; afterwards only the written blocks are, so a
    long plan is not read twice for a few passages. The dictionary is filled when
    the block ends. The writes must change nothing but those blocks.
    """

    before = {revision_id: _signature_inputs(session, revision_id) for revision_id in revision_ids}
    result: dict[str, tuple[str, str]] = {}
    yield result
    if not before:
        return
    session.flush()
    for revision_id, rows in before.items():
        written = {row[0]: row for row in _signature_inputs(session, revision_id, list(block_ids))}
        result[revision_id] = (
            _revision_signature(rows),
            _revision_signature([written.get(row[0], row) for row in rows]),
        )


def block_hashes(session, revision_id: str, block_ids: Any) -> dict[str, str]:
    """The per-block share of the signature, for the given blocks only."""
    return {
        block_id: _block_signature(content_hash, removed, voice, voice_id, reference)
        for block_id, _ordinal, content_hash, removed, voice, voice_id, reference in (
            _signature_inputs(session, revision_id, block_ids)
        )
    }


def legacy_plan_signature(session, revision_id: str) -> str:
    return legacy_plan_signature_parts(session, revision_id)[0]


def legacy_plan_signature_parts(session, revision_id: str) -> tuple[str, dict[str, str]]:
    """The signature of a revision as it was computed before stored block hashes.

    Nothing new is stored in this format; it exists so a signature written
    before the upgrade still compares correctly.
    """
    from ..cast.project_speech_references import (
        StoredProjectSpeechReference,
        segment_speech_reference_identity,
    )
    from ..cast.speech_input_contracts import SpeechInputOwner
    from ..projects.identity import session_project

    columns = [getattr(m.GenerationSegment, key) for key in SIGNATURE_FIELDS]
    reference = m.ProjectSpeechReference
    rows = session.execute(
        select(
            *columns,
            m.GenerationSegment.id,
            reference.session_id,
            reference.selector_json,
            reference.selector_hash,
            reference.binding_json,
            reference.input_artifact_id,
            reference.input_content_hash,
            reference.revision,
        )
        .join(
            m.GenerationPlanRevision,
            m.GenerationPlanRevision.id == m.GenerationSegment.plan_revision_id,
        )
        .join(m.GenerationPlan, m.GenerationPlan.id == m.GenerationPlanRevision.plan_id)
        .outerjoin(
            reference,
            and_(
                reference.session_id == m.GenerationPlan.session_id,
                reference.slot_key == literal("segment:") + m.GenerationSegment.id,
            ),
        )
        .where(m.GenerationSegment.plan_revision_id == revision_id)
        .order_by(m.GenerationSegment.ordinal)
    )
    values, owners, blocks = [], {}, {}
    for row in rows:
        payload: dict[str, Any] = dict(
            zip(SIGNATURE_FIELDS, row[: len(SIGNATURE_FIELDS)], strict=True)
        )
        identifier, session_id, selector, selector_hash, binding, artifact_id, digest, version = (
            row[len(SIGNATURE_FIELDS) :]
        )
        if session_id is not None:
            if session_id not in owners:
                project = session_project(session, session_id)
                owners[session_id] = SpeechInputOwner(project.workspace_id, project.id, session_id)
            stored = StoredProjectSpeechReference(
                owner=owners[session_id],
                slot_key=f"segment:{identifier}",
                selector=selector,
                selector_hash=selector_hash,
                binding=binding,
                pin=None
                if artifact_id is None and digest is None
                else {
                    "version": 1,
                    "artifact_id": artifact_id,
                    "content_hash": digest,
                },
                revision=version,
            )
            payload["_speech_reference"] = segment_speech_reference_identity(stored)
            # Library FK deletion does not edit the authored project choice.
            payload["voice_id"] = stored.selector.get("voice_id")
            payload["voice"] = stored.selector.get("voice") or None
        values.append(payload)
        blocks[str(identifier)] = stable_hash(
            {key: value for key, value in payload.items() if key != "ordinal"}
        )
    return stable_hash(values), blocks


def signature_matches(
    session, revision_id: str, stored: str | None, *, live: str | None = None
) -> bool:
    """Whether a durable signature still describes the revision.

    ``live`` is a signature the caller read from the same database snapshot;
    when it is absent the live value is read here. A value written before the
    upgrade is compared with the legacy signature of the revision.
    """

    if not stored:
        return False
    if stored.startswith(SIGNATURE_PREFIX):
        return stored == (live if live is not None else plan_signature(session, revision_id))
    return stored == legacy_plan_signature(session, revision_id)


def stored_signature_matches(stored: str | None, *, live: str, legacy: str) -> bool:
    """``signature_matches`` for plain rows, which have no session to read."""

    if not stored:
        return False
    return stored == (live if stored.startswith(SIGNATURE_PREFIX) else legacy)


def _revision_signature(rows: list[tuple[Any, ...]]) -> str:
    return SIGNATURE_PREFIX + stable_hash([list(row[1:]) for row in rows])


def _block_signature(
    content_hash: str,
    removed: bool,
    voice: str | None,
    voice_id: str | None,
    reference: tuple[str, ...] | None,
) -> str:
    return SIGNATURE_PREFIX + stable_hash([content_hash, removed, voice, voice_id, reference])


def _verifying() -> bool:
    return os.environ.get(VERIFY_ENV) == "1"


def _signature_inputs(
    session, revision_id: str, block_ids: Any = None
) -> list[tuple[str, int, str, bool, str | None, str | None, tuple[str, ...] | None]]:
    """Read what a signature needs, in ordinal order, without the content fields.

    One statement per call while every block stores its hash. A block without
    one is hashed from its fields in a second read restricted to those IDs,
    and nothing is written back.
    """
    from ..cast.project_speech_references import (
        StoredProjectSpeechReference,
        segment_speech_reference_identity,
    )
    from ..cast.speech_input_contracts import SpeechInputOwner
    from ..projects.identity import session_project

    reference = m.ProjectSpeechReference
    columns = [
        m.GenerationSegment.id,
        m.GenerationSegment.ordinal,
        m.GenerationSegment.content_hash,
        m.GenerationSegment.removed,
        m.GenerationSegment.voice,
        m.GenerationSegment.voice_id,
        reference.session_id,
        reference.selector_json,
        reference.selector_hash,
        reference.binding_json,
        reference.input_artifact_id,
        reference.input_content_hash,
        reference.revision,
    ]
    statement = (
        select(*columns)
        .join(m.GenerationPlan, m.GenerationPlan.id == m.GenerationSegment.plan_id)
        .outerjoin(
            reference,
            and_(
                reference.session_id == m.GenerationPlan.session_id,
                reference.slot_key == literal("segment:") + m.GenerationSegment.id,
            ),
        )
        .where(m.GenerationSegment.plan_revision_id == revision_id)
        .order_by(m.GenerationSegment.ordinal)
    )
    ids = None if block_ids is None else list(dict.fromkeys(block_ids))
    if ids is not None:
        if not ids:
            return []
        statement = statement.where(m.GenerationSegment.id.in_(ids))
    owners: dict[str, SpeechInputOwner] = {}
    holders: list[tuple[str, int, bool, str | None, str | None, tuple[str, ...] | None]] = []
    hashes: dict[str, str] = {}
    unhashed: list[str] = []
    for (
        block_id,
        ordinal,
        content_hash,
        removed,
        voice,
        voice_id,
        reference_session,
        selector,
        selector_hash,
        binding,
        artifact_id,
        digest,
        version,
    ) in session.execute(statement):
        holder = None
        read_voice, read_voice_id = voice, voice_id
        if reference_session is not None:
            if reference_session not in owners:
                project = session_project(session, reference_session)
                owners[reference_session] = SpeechInputOwner(
                    project.workspace_id, project.id, reference_session
                )
            held = StoredProjectSpeechReference(
                owner=owners[reference_session],
                slot_key=f"segment:{block_id}",
                selector=selector,
                selector_hash=selector_hash,
                binding=binding,
                pin=None
                if artifact_id is None and digest is None
                else {
                    "version": 1,
                    "artifact_id": artifact_id,
                    "content_hash": digest,
                },
                revision=version,
            )
            holder = segment_speech_reference_identity(held)
            # Library FK deletion does not edit the authored project choice.
            read_voice_id = held.selector.get("voice_id")
            read_voice = held.selector.get("voice") or None
        if content_hash is None:
            unhashed.append(block_id)
        else:
            hashes[block_id] = content_hash
        holders.append((block_id, ordinal, removed, read_voice, read_voice_id, holder))
    if unhashed:
        hashes.update(_content_hashes(session, revision_id, unhashed))
    if _verifying():
        computed = set(unhashed)
        _verify_stored_hashes(
            session,
            revision_id,
            {block_id: digest for block_id, digest in hashes.items() if block_id not in computed},
        )
    return [
        (block_id, ordinal, hashes[block_id], removed, voice, voice_id, holder)
        for block_id, ordinal, removed, voice, voice_id, holder in holders
    ]


def _content_hashes(session, revision_id: str, block_ids: Any) -> dict[str, str]:
    """The content hash of the given blocks, read from their fields."""

    columns = [m.GenerationSegment.id] + [
        getattr(m.GenerationSegment, name) for name in CONTENT_FIELDS
    ]
    ids = list(dict.fromkeys(block_ids))
    found: dict[str, str] = {}
    for start in range(0, len(ids), _ROW_CHUNK):
        for row in session.execute(
            select(*columns).where(
                m.GenerationSegment.plan_revision_id == revision_id,
                m.GenerationSegment.id.in_(ids[start : start + _ROW_CHUNK]),
            )
        ):
            values = tuple(row)
            found[values[0]] = block_content_hash(
                dict(zip(CONTENT_FIELDS, values[1:], strict=True))
            )
    return found


def _verify_stored_hashes(session, revision_id: str, stored: dict[str, str]) -> None:
    """Fail loudly when a stored hash no longer describes its block."""

    if not stored:
        return
    computed = _content_hashes(session, revision_id, list(stored))
    stale = sorted(
        block_id for block_id, digest in stored.items() if computed.get(block_id) != digest
    )
    if stale:
        raise AssertionError("Stored block content hashes are stale: " + ", ".join(stale))


def semantic_context_unit(item) -> dict[str, Any]:
    """One block's share of the semantic context, as its row gives it."""

    return {
        "id": item.id,
        "text": item.text,
        "speaker": item.speaker or "",
        "language": item.language or "",
        "node_kind": item.node_kind,
        "section_id": str((item.speech_block_provenance_json or {}).get("section_id") or ""),
    }


def _context_mode(settings: dict[str, Any]) -> str:
    mode = str(settings.get("tts_context_mode") or "both")
    if mode not in {"off", "before", "both"}:
        raise ValueError("tts_context_mode must be off, before, or both.")
    return mode


def context_sizes(settings: dict[str, Any]) -> tuple[int, int]:
    """How many blocks a window reads on each side of a target.

    The sizes ``semantic_context_window`` uses, after its own validation and
    its mode rules: ``off`` gives ``(0, 0)`` and ``before`` gives an ``after``
    of 0. A reader that fetches only a target's neighbours fetches this many.
    """

    sizes = {}
    for name, default, maximum in (("before", 2, 20), ("after", 1, 20)):
        value = settings.get(f"performance_context_{name}", default)
        if value is None:
            value = default
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= maximum:
            raise ValueError(f"Context {name} must be an integer between 0 and {maximum}.")
        sizes[name] = value
    mode = _context_mode(settings)
    if mode == "off":
        return 0, 0
    if mode == "before":
        sizes["after"] = 0
    return sizes["before"], sizes["after"]


def window_blocks(
    session, revision_id: str, block_ids: Any, before: int, after: int
) -> list[m.GenerationSegment]:
    """The non-removed blocks a context window reads for these targets.

    Each target itself, and the ``before`` blocks immediately before it and the
    ``after`` immediately after it by ordinal, which is what
    :func:`semantic_context_window` reads around a target.

    Targets close together, as on a page, are read as one run: every block
    from the first target to the last, and the sides of the two ends. That run
    is a contiguous stretch of the revision holding every target's neighbours,
    so the windows over it are the same, and it takes four selects whatever
    the page's size. Targets far apart take one indexed ``ORDER BY ... LIMIT``
    select per side per target instead, so a sparse set never reads the
    stretches between them.
    """

    blocks = m.GenerationSegment
    base = select(blocks).where(blocks.plan_revision_id == revision_id, blocks.removed.is_(False))
    ids = list(dict.fromkeys(str(value) for value in block_ids))
    if not ids:
        return []
    targets = list(session.scalars(base.where(blocks.id.in_(ids))))
    if not targets:
        return []
    found: dict[str, m.GenerationSegment] = {row.id: row for row in targets}
    low = min(row.ordinal for row in targets)
    high = max(row.ordinal for row in targets)
    if high - low < 4 * len(targets) + 32:
        if high - low > 1:
            for other in session.scalars(base.where(blocks.ordinal > low, blocks.ordinal < high)):
                found.setdefault(other.id, other)
        ends = [(low, high)]
    else:
        ends = [(row.ordinal, row.ordinal) for row in targets]
    for first, last in ends:
        if before > 0:
            for other in session.scalars(
                base.where(blocks.ordinal < first).order_by(blocks.ordinal.desc()).limit(before)
            ):
                found.setdefault(other.id, other)
        if after > 0:
            for other in session.scalars(
                base.where(blocks.ordinal > last).order_by(blocks.ordinal).limit(after)
            ):
                found.setdefault(other.id, other)
    return sorted(found.values(), key=lambda row: row.ordinal)


def semantic_context_units(
    session,
    revision_id: str,
    *,
    around: Any = None,
    before: int = 0,
    after: int = 0,
) -> list[dict[str, Any]]:
    """The blocks of the revision a context window can read, in ordinal order.

    Without ``around`` the full accepted plan is read, as before. With it, only
    the blocks that can matter for those targets: each of them, the ``before``
    non-removed blocks immediately before it and the ``after`` immediately
    after it (see :func:`window_blocks`). Feed the result to
    :func:`semantic_context_window` with the same ``target_ids`` and its output
    is the output over the whole revision.
    """

    if around is None:
        return [
            semantic_context_unit(item)
            for item in session.scalars(
                select(m.GenerationSegment)
                .where(
                    m.GenerationSegment.plan_revision_id == revision_id,
                    m.GenerationSegment.removed.is_(False),
                )
                .order_by(m.GenerationSegment.ordinal)
            )
        ]
    return [
        semantic_context_unit(row)
        for row in window_blocks(session, revision_id, around, before, after)
    ]


def semantic_context_window(
    units: list[dict[str, Any]], settings: dict[str, Any], *, target_ids: set[str] | None = None
) -> dict[str, dict[str, str]]:
    """Bounded context without audio conditioning or whitespace tokenization.

    Each target reads at most ``before`` units immediately before it and
    ``after`` immediately after it, stopping at a boundary, so the window over
    a list that holds, for every target, the target and those neighbours is the
    window over the whole list: the reduced list carries exactly what each
    target's own window can reach, and no more.
    """
    sizes = {}
    before, after = context_sizes(settings)
    max_chars = settings.get("performance_context_max_chars", 4000)
    if max_chars is None:
        max_chars = 4000
    if isinstance(max_chars, bool) or not isinstance(max_chars, int) or not 0 <= max_chars <= 16000:
        raise ValueError("Context max_chars must be an integer between 0 and 16000.")
    if _context_mode(settings) == "off":
        return {}
    sizes["before"], sizes["after"], sizes["max_chars"] = before, after, max_chars
    section_kinds = {"heading", "title", "chapter", "chapter_title", "section", "section_title"}

    def boundary(left, right):
        return (
            (
                left.get("language")
                and right.get("language")
                and left["language"] != right["language"]
            )
            or (
                left.get("section_id")
                and right.get("section_id")
                and left["section_id"] != right["section_id"]
            )
            or str(left.get("node_kind") or "").lower() in section_kinds
            or str(right.get("node_kind") or "").lower() in section_kinds
        )

    def context_text(other, current):
        text = str(other.get("text") or "")
        if other.get("speaker") and other.get("speaker") != current.get("speaker"):
            # This is semantic evidence, not a voice reference. A short answer
            # may need another speaker's question to make sense.
            return f"[Other speaker: {str(other['speaker'])[:160]}] {text}"
        return text

    def trim_graphemes(value: str, limit: int, *, from_end: bool) -> str:
        if limit <= 0:
            return ""
        graphemes = [match.group(0) for match in regex.finditer(r"\X", value)]
        if from_end:
            result = []
            size = 0
            for item in reversed(graphemes):
                if size + len(item) > limit:
                    break
                result.append(item)
                size += len(item)
            return "".join(reversed(result))
        result = []
        size = 0
        for item in graphemes:
            if size + len(item) > limit:
                break
            result.append(item)
            size += len(item)
        return "".join(result)

    def marker_and_text(value: str) -> tuple[str, str]:
        prefix = "[Other speaker: "
        if value.startswith(prefix):
            marker_end = value.find("] ", len(prefix))
            if marker_end >= 0:
                marker_end += 2
                return value[:marker_end], value[marker_end:]
        return "", value

    def trim_context(value: str, limit: int, *, from_end: bool) -> str:
        marker, text = marker_and_text(value)
        if not marker:
            return trim_graphemes(value, limit, from_end=from_end)
        if len(marker) > limit:
            # Omitting the unit is preferable to exposing another speaker's
            # words without the marker that makes their meaning safe.
            return ""
        return marker + trim_graphemes(text, limit - len(marker), from_end=from_end)

    def fit_side(items: list[str], budget: int, *, nearest_is_last: bool) -> str:
        selected: list[str] = []
        remaining = budget
        candidates = list(reversed(items)) if nearest_is_last else list(items)
        for item in candidates:
            separator = 1 if selected else 0
            allowance = remaining - separator
            if allowance <= 0:
                break
            if len(item) <= allowance:
                selected.append(item)
                remaining -= separator + len(item)
                continue
            shortened = trim_context(item, allowance, from_end=nearest_is_last)
            if shortened:
                selected.append(shortened)
            break
        if nearest_is_last:
            selected.reverse()
        return "\n".join(selected)

    result = {}
    for index, unit in enumerate(units):
        if target_ids is not None and str(unit["id"]) not in target_ids:
            continue
        before, after = [], []
        for offset in range(1, sizes["before"] + 1):
            previous = index - offset
            if previous < 0 or boundary(units[previous], units[previous + 1]):
                break
            before.append(context_text(units[previous], unit))
        for offset in range(1, sizes["after"] + 1):
            following = index + offset
            if following >= len(units) or boundary(units[following - 1], units[following]):
                break
            after.append(context_text(units[following], unit))
        previous_text = "\n".join(reversed(before))
        following_text = "\n".join(after)
        limit = sizes["max_chars"]
        if len(previous_text) + len(following_text) > limit:
            before_budget = min(len(previous_text), limit // 2)
            after_budget = min(len(following_text), limit - before_budget)
            before_budget = min(len(previous_text), limit - after_budget)
            previous_text = fit_side(list(reversed(before)), before_budget, nearest_is_last=True)
            following_text = fit_side(after, after_budget, nearest_is_last=False)
        result[str(unit["id"])] = {"before": previous_text, "after": following_text}
    return result
