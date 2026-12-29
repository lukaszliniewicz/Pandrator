"""List what cleaning left out of a book, and put passages back on request."""

from __future__ import annotations

import hashlib
from collections import OrderedDict
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import uuid4

from sqlalchemy import select

from pandrator.logic.source_cleaning.left_out import (
    BEFORE_CHARS,
    LEFT_OUT_REASONS,
    LeftOut,
    cleaned_paragraphs,
    counts_by_reason,
    read_left_out,
    words_left_out,
    write_left_out,
)

from .artifacts import ArtifactService
from .models import (
    Artifact,
    ArtifactEdge,
    SessionSetting,
    SessionSettingHistory,
    SessionStageSelection,
    utcnow,
)

CHOICES_SECTION = "left_out_choices"
CHAPTER_MARK = "[[Chapter]]"
MAX_PAGE = 500


class LeftOutError(ValueError):
    status = 422
    code = "validation_error"


class LeftOutNotFound(LeftOutError):
    status = 404
    code = "not_found"


class LeftOutRevisionConflict(LeftOutError):
    status = 409
    code = "revision_conflict"


def choice_key(text: str) -> str:
    return hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()[:24]


def get_choices(session, session_id: str) -> list[dict[str, str]]:
    row = session.get(SessionSetting, (session_id, CHOICES_SECTION))
    if row is None:
        return []
    return [dict(item) for item in (row.value_json or {}).get("choices", []) if isinstance(item, dict)]


def set_choices(session, session_id: str, choices: list[dict[str, str]]) -> None:
    """Keep only keys and short descriptions, never whole passages."""
    unique: dict[str, dict[str, str]] = {}
    for item in choices:
        if isinstance(item, dict) and item.get("key"):
            unique[str(item["key"])] = {
                "key": str(item["key"]),
                "first_words": str(item.get("first_words") or "")[:120],
                "place": str(item.get("place") or ""),
                "reason": str(item.get("reason") or ""),
            }
    value = {"choices": list(unique.values())}
    row = session.get(SessionSetting, (session_id, CHOICES_SECTION))
    if row is None:
        row = SessionSetting(
            session_id=session_id,
            section=CHOICES_SECTION,
            value_json=value,
            revision=1,
        )
        session.add(row)
        session.add(
            SessionSettingHistory(
                session_id=session_id,
                section=CHOICES_SECTION,
                value_json=value,
                revision=1,
            )
        )
    else:
        row.value_json = value
        row.revision = int(row.revision or 1) + 1
        row.updated_at = utcnow()
        session.add(
            SessionSettingHistory(
                session_id=session_id,
                section=CHOICES_SECTION,
                value_json=value,
                revision=row.revision,
            )
        )


def choice_for(entry: LeftOut) -> dict[str, str]:
    return {
        "key": choice_key(entry.text),
        "first_words": entry.first_words,
        "place": entry.place,
        "reason": entry.reason,
    }


def resolve_left_out_artifacts(
    session, session_id: str, artifact_id: str
) -> tuple[Artifact, Artifact]:
    """Find the cleaned text and its left-out list from either artifact ID."""
    target = session.get(Artifact, artifact_id)
    if target is None or target.session_id != session_id or target.state == "deleted":
        raise LeftOutNotFound("The cleaned text or its left-out list was not found.")
    if target.role == "left_out_list":
        edge = session.scalar(
            select(ArtifactEdge).where(ArtifactEdge.child_artifact_id == target.id)
        )
        clean = session.get(Artifact, edge.parent_artifact_id) if edge else None
        left_list = target
    else:
        clean = target
        edge = session.scalar(
            select(ArtifactEdge)
            .join(Artifact, Artifact.id == ArtifactEdge.child_artifact_id)
            .where(
                ArtifactEdge.parent_artifact_id == target.id,
                Artifact.role == "left_out_list",
                Artifact.state != "deleted",
            )
        )
        left_list = session.get(Artifact, edge.child_artifact_id) if edge else None
    if clean is None or left_list is None:
        raise LeftOutNotFound("This cleaned text has no left-out list.")
    return clean, left_list


def _entry_public(entry: LeftOut) -> dict[str, Any]:
    payload = entry.to_dict()
    payload.pop("file", None)
    payload.pop("block_index", None)
    payload["first_words"] = entry.first_words
    payload["restored"] = False
    payload["part"] = entry.part
    return payload


def list_left_out(
    session,
    session_id: str,
    artifact_id: str,
    *,
    paths,
    offset: int = 0,
    limit: int = 100,
    reason: str | None = None,
) -> dict[str, Any]:
    clean, left_list = resolve_left_out_artifacts(session, session_id, artifact_id)
    entries = read_left_out(Path(paths.managed_path(left_list.relative_path)))
    if reason:
        if reason not in LEFT_OUT_REASONS:
            raise LeftOutError(f"Unknown left-out reason: {reason}")
        entries = [entry for entry in entries if entry.reason == reason]
    offset = max(0, int(offset))
    limit = min(MAX_PAGE, max(1, int(limit)))
    counts = counts_by_reason(entries)
    groups = [
        {"reason": code, "label": LEFT_OUT_REASONS[code], "count": count}
        for code, count in counts.items()
    ]
    page = entries[offset : offset + limit]
    return {
        "clean_text_artifact_id": clean.id,
        "left_out_list_artifact_id": left_list.id,
        "expected_clean_text_artifact_id": clean.id,
        "expected_content_hash": clean.content_hash,
        "total": len(entries),
        "offset": offset,
        "limit": limit,
        "has_more": offset + len(page) < len(entries),
        "groups": groups,
        "reasons": LEFT_OUT_REASONS,
        "entries": [_entry_public(entry) for entry in page],
        "kept": get_choices(session, session_id),
    }


def _chapter_ending(paragraphs: list[str], entry: LeftOut, place: str) -> int | None:
    """Index just before the next chapter mark, after the entry's chapter."""
    wanted = ""
    if "before " in place:
        wanted = place.split("before ", 1)[1].split(", page")[0].strip().lower()
    elif place and not place.startswith("at the end"):
        wanted = place.split(", page")[0].strip().lower()
    if not wanted:
        return None
    start: int | None = None
    for index, paragraph in enumerate(paragraphs):
        if paragraph.startswith(CHAPTER_MARK):
            title = paragraph.removeprefix(CHAPTER_MARK).strip().lower()
            if start is not None and wanted not in title and title not in wanted:
                return index
            if start is None and (wanted in title or title in wanted):
                start = index
    return len(paragraphs) if start is not None else None


def _find_anchor(paragraphs: list[str], entry: LeftOut) -> int | None:
    """Use the exact before_index, searching outwards only if that moved."""
    needle = str(entry.before or "").strip()[:BEFORE_CHARS]
    if not needle:
        return entry.before_index if entry.before_index is not None else len(paragraphs)
    exact = entry.before_index
    if exact is not None and 0 <= exact < len(paragraphs) and paragraphs[exact].startswith(needle):
        return exact
    origin = exact if exact is not None and 0 <= exact < len(paragraphs) else len(paragraphs)
    for distance in range(max(len(paragraphs), 1)):
        for candidate in (origin - distance, origin + distance):
            if 0 <= candidate < len(paragraphs) and paragraphs[candidate].startswith(needle):
                return candidate
    return None


def insert_passages(
    cleaned_text: str, selected: list[LeftOut]
) -> tuple[str, list[dict[str, Any]], list[tuple[int, int, int | None]]]:
    """Insert passages before their paragraph in their original list order.

    Returns the new text, placements for passages moved to a chapter end, and
    the paragraph shifts (index, delta, passage order) for remaining entries.
    """
    paragraphs = [line.strip() for line in str(cleaned_text or "").split("\n\n") if line.strip()]
    placements: list[dict[str, Any]] = []
    by_anchor: OrderedDict[int, list[LeftOut]] = OrderedDict()
    exchanges: dict[int, str] = {}
    fallback: list[LeftOut] = []
    ranked = [
        replace(item, order=item.order if item.order is not None else position)
        for position, item in enumerate(selected)
    ]
    ordered = sorted(ranked, key=lambda item: (item.order if item.order is not None else 10**9, item.entry_id))
    for entry in ordered:
        index = _find_anchor(paragraphs, entry)
        if index is None or index > len(paragraphs):
            fallback.append(entry)
        elif entry.replaces:
            exchanges[index] = entry.text.strip()
        else:
            by_anchor.setdefault(index, []).append(entry)

    for entry in fallback:
        end = _chapter_ending(paragraphs, entry, entry.place)
        if end is None:
            end = len(paragraphs)
        by_anchor.setdefault(end, []).append(entry)
        placements.append(
            {
                "id": entry.entry_id,
                "placed_at_end_of_chapter": True,
                "note": (
                    "The paragraph this passage stood before is gone; "
                    "the passage was placed at the end of its chapter."
                ),
            }
        )
    shifts: list[tuple[int, int, int | None]] = []
    for index in sorted(set(by_anchor) | set(exchanges), reverse=True):
        if index in exchanges:
            paragraphs[index] = exchanges[index]
        group = by_anchor.get(index) or []
        if group:
            offset = 0
            for item in group:
                inserted = [
                    part.strip()
                    for part in item.text.strip().split("\n\n")
                    if part.strip()
                ]
                if not inserted:
                    continue
                paragraphs[index + offset : index + offset] = inserted
                shifts.append((index + offset, len(inserted), item.order))
                offset += len(inserted)
    return "\n\n".join(paragraphs), placements, shifts


def shift_entries(
    entries: list[LeftOut], shifts: list[tuple[int, int, int | None]], cleaned_text: str
) -> list[LeftOut]:
    """Shift before_index of remaining entries by earlier passages only."""
    paragraphs = cleaned_paragraphs(cleaned_text)
    updated: list[LeftOut] = []
    for entry in entries:
        index = entry.before_index
        if index is not None:
            for position, delta, order in shifts:
                if order is None or (entry.order is not None and order < entry.order):
                    if position <= index:
                        index += delta
        if entry.replaces:
            updated.append(entry)
            continue
        before = paragraphs[index][:BEFORE_CHARS] if index is not None and index < len(paragraphs) else ""
        updated.append(replace(entry, before=before, before_index=index))
    for position, item in enumerate(updated):
        updated[position] = replace(item, order=position)
    return updated


def apply_kept_choices(
    choices: list[dict[str, str]], cleaned_text: str, entries: list[LeftOut]
) -> tuple[str, list[LeftOut]]:
    """Keep passages a person put back when cleaning runs again."""
    kept_keys = {str(item.get("key") or "") for item in choices}
    if not kept_keys:
        return cleaned_text, entries
    selected = [entry for entry in entries if choice_key(entry.text) in kept_keys]
    if not selected:
        return cleaned_text, entries
    restored_text, _placements, _shifts = insert_passages(cleaned_text, selected)
    remaining = [entry for entry in entries if choice_key(entry.text) not in kept_keys]
    return restored_text, remaining


def _write_new_file(artifacts: ArtifactService, relative_path: str, content: str) -> Path:
    destination = artifacts.paths.managed_path(relative_path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(content, encoding="utf-8", newline="\n")
    return destination


def _share(remaining: list[LeftOut], source_words: int) -> float:
    if not source_words:
        return 0.0
    return round(min(1.0, words_left_out(remaining) / source_words), 4)


def put_back_left_out(
    session,
    session_id: str,
    artifact_id: str,
    *,
    artifacts: ArtifactService,
    entry_ids: list[str] | None = None,
    reason: str | None = None,
    expected_clean_text_artifact_id: str | None = None,
    expected_content_hash: str | None = None,
    take_back: bool = False,
) -> dict[str, Any]:
    """Put selected passages back by ID or by a whole reason, or take a choice back."""
    clean, left_list = resolve_left_out_artifacts(session, session_id, artifact_id)
    if expected_clean_text_artifact_id and expected_clean_text_artifact_id != clean.id:
        raise LeftOutRevisionConflict(
            "Someone else has already changed the cleaned text. Reload the left-out list."
        )
    if expected_content_hash and expected_content_hash != clean.content_hash:
        raise LeftOutRevisionConflict(
            "The cleaned text changed while the left-out list was open. Reload it."
        )
    if reason is not None and reason not in LEFT_OUT_REASONS:
        raise LeftOutError(f"Unknown left-out reason: {reason}")
    selected_ids = set(entry_ids or [])
    choices = get_choices(session, session_id)

    if take_back:
        removed = [
            item
            for item in choices
            if item["key"] in selected_ids or (reason and item.get("reason") == reason)
        ]
        if not removed:
            raise LeftOutError("No matching choice was found to take back.")
        removed_keys = {item["key"] for item in removed}
        set_choices(session, session_id, [item for item in choices if item["key"] not in removed_keys])
        return {
            "taken_back": sorted(removed_keys),
            "message": "The next cleaning will leave this passage out again.",
            "clean_text_artifact_id": clean.id,
        }

    entries = read_left_out(Path(artifacts.paths.managed_path(left_list.relative_path)))
    entries = [
        replace(entry, order=entry.order if entry.order is not None else position)
        for position, entry in enumerate(entries)
    ]
    matched = [
        entry
        for entry in entries
        if (selected_ids and entry.entry_id in selected_ids) or (reason and entry.reason == reason)
    ]
    # Words cut from a passage that was kept, such as the mark of a note, have no
    # place of their own to return to. A whole reason goes on without them.
    selected = [entry for entry in matched if not entry.part]
    if len(selected) != len(matched) and (not selected or not reason):
        raise LeftOutError("These words stood inside a passage that is in the text already.")
    if not selected:
        raise LeftOutError("No matching passage was found in the left-out list.")
    selected_entry_ids = {entry.entry_id for entry in selected}
    old_text = Path(artifacts.paths.managed_path(clean.relative_path)).read_text(encoding="utf-8")
    new_text, placements, shifts = insert_passages(old_text, selected)
    remaining = shift_entries(
        [entry for entry in entries if entry.entry_id not in selected_entry_ids],
        shifts,
        new_text,
    )
    source_words = int(
        (clean.metadata_json or {}).get("left_out_source_words")
        or len(new_text.split()) + words_left_out(
            [entry for entry in entries if not entry.replaces]
        )
    )
    counts = counts_by_reason(remaining)
    share = _share(remaining, source_words)

    suffix = uuid4().hex[:12]
    clean_path = artifacts.paths.managed_path(clean.relative_path)
    new_clean_path = clean_path.with_name(f"{clean_path.stem}-restored-{suffix}.txt")
    left_path = Path(artifacts.paths.managed_path(left_list.relative_path))
    new_left_path = left_path.with_name(f"{left_path.stem}-restored-{suffix}.json")
    written: list[Path] = []
    try:
        _write_new_file(
            artifacts,
            str(new_clean_path.relative_to(artifacts.paths.root)),
            new_text,
        )
        written.append(new_clean_path)
        write_left_out(
            _write_new_file(
                artifacts,
                str(new_left_path.relative_to(artifacts.paths.root)),
                "",
            ),
            remaining,
        )
        written.append(new_left_path)
        new_clean = artifacts.register_in_session(
            session,
            new_clean_path,
            kind="text",
            role="clean_text",
            session_id=session_id,
            parent_ids=[clean.id],
            metadata={
                "extraction": (clean.metadata_json or {}).get("extraction", "clean_text"),
                "left_out_counts": counts,
                "left_out_word_share": share,
                "left_out_source_words": source_words,
                "left_out_reasons": LEFT_OUT_REASONS,
                "restored_from_artifact_id": clean.id,
            },
        )
        new_left = artifacts.register_in_session(
            session,
            new_left_path,
            kind="json",
            role="left_out_list",
            session_id=session_id,
            parent_ids=[new_clean.id],
            metadata={
                "clean_text_artifact_id": new_clean.id,
                "reasons": LEFT_OUT_REASONS,
                "counts": counts,
                "word_share": share,
            },
        )
        selected_stages = session.scalars(
            select(SessionStageSelection).where(
                SessionStageSelection.session_id == session_id,
                SessionStageSelection.artifact_id == clean.id,
            )
        ).all()
        for selection in selected_stages:
            selection.artifact_id = new_clean.id
            selection.revision = int(selection.revision or 1) + 1
            selection.updated_at = utcnow()
        set_choices(
            session,
            session_id,
            choices + [choice_for(entry) for entry in selected],
        )
    except Exception:
        for path in written:
            path.unlink(missing_ok=True)
        raise
    return {
        "artifact_id": new_clean.id,
        "clean_text_artifact_id": new_clean.id,
        "left_out_list_artifact_id": new_left.id,
        "restored": sorted(selected_entry_ids),
        "restored_count": len(selected),
        "remaining_count": len(remaining),
        "left_out_counts": counts,
        "left_out_word_share": share,
        "placements": placements,
        "selected_stages_updated": [selection.stage_key for selection in selected_stages],
    }
