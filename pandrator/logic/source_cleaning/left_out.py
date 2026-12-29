"""A list of every passage a cleaning rule left out of the narration."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable

# Codes with one sentence each, in the words of a reader.
LEFT_OUT_REASONS: dict[str, str] = {
    "table_of_contents": "table of contents",
    "publishing_details": "publishing details",
    "running_head": "running head",
    "page_number": "page number",
    "note": "note",
    "illustration_text": "illustration text",
    "model_left_out": "left out by the language model",
}

# Whole words or phrases; "note" must not match "another" and "toc" not "stock".
_REASON_HINTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("table_of_contents", (
        "table of contents", "contents", "toc", "spis treści",
        "inhaltsverzeichnis", "sommaire", "índice",
    )),
    ("page_number", ("page number", "page numbers", "folio", "page label", "pageno")),
    ("running_head", ("running head", "running heads", "header", "headers", "footer", "marginal")),
    ("illustration_text", ("illustration", "illustrations", "image", "caption", "figure", "visual")),
    ("note", ("footnote", "footnotes", "endnote", "endnotes", "note", "notes", "citation", "citations", "reference", "references", "backlink")),
    ("publishing_details", (
        "publishing", "publisher", "copyright", "imprint", "title page", "gutenberg",
        "isbn", "legal", "boilerplate", "colophon", "front matter", "end matter",
    )),
)

BEFORE_CHARS = 200


def reason_code(raw: Any) -> str:
    """Map a model's reason to one of the reader-facing codes.

    Pandrator's own rules already pass a code; only a model's free text is
    searched, and then only for whole words.
    """
    text = " ".join(str(raw or "").lower().split())
    if text in LEFT_OUT_REASONS:
        return text
    if not text:
        return "model_left_out"
    for code, hints in _REASON_HINTS:
        for hint in hints:
            if re.search(rf"(?<!\w){re.escape(hint)}(?!\w)", text):
                return code
    return "model_left_out"


@dataclass(frozen=True)
class LeftOut:
    """One passage removed from the narration, with where it stood and why."""

    text: str
    reason: str
    place: str
    page: int | None = None
    file: str = ""
    before: str = ""
    before_index: int | None = None
    replaces: bool = False
    word_count: int | None = None
    count: int = 1
    # Internal position of the block in its source document, never in the
    # public answer. It makes the next kept paragraph exact.
    block_index: int | None = None
    part: bool = False
    order: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "reason", reason_code(self.reason))
        object.__setattr__(self, "text", str(self.text or "").strip())
        object.__setattr__(self, "place", str(self.place or "").strip())
        object.__setattr__(self, "before", str(self.before or "").strip()[:BEFORE_CHARS])
        if self.word_count is None:
            object.__setattr__(self, "word_count", len(self.text.split()))
        object.__setattr__(self, "count", max(1, int(self.count or 1)))

    @property
    def entry_id(self) -> str:
        """An ID made of the passage's text and place, stable across cleanings."""
        basis = "\x1f".join((self.text, self.reason, self.place, str(self.before_index)))
        return hashlib.sha256(basis.encode("utf-8")).hexdigest()[:20]

    @property
    def first_words(self) -> str:
        words = self.text.split()
        return " ".join(words[:12]) + ("..." if len(words) > 12 else "")

    @property
    def left_out_words(self) -> int:
        """Words of one passage; ``count`` says how often it was met."""
        if self.word_count is not None:
            return int(self.word_count)
        return len(self.text.split())

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.entry_id,
            "text": self.text,
            "reason": self.reason,
            "reason_words": LEFT_OUT_REASONS[self.reason],
            "place": self.place,
            "page": self.page,
            "file": self.file,
            "before": self.before,
            "before_index": self.before_index,
            "replaces": self.replaces,
            "word_count": self.left_out_words,
            "count": self.count,
            "block_index": self.block_index,
            "part": self.part,
            "order": self.order,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "LeftOut":
        return cls(
            text=str(payload.get("text") or ""),
            reason=str(payload.get("reason") or "model_left_out"),
            place=str(payload.get("place") or ""),
            page=int(payload["page"]) if payload.get("page") is not None else None,
            file=str(payload.get("file") or ""),
            before=str(payload.get("before") or ""),
            before_index=int(payload["before_index"])
            if payload.get("before_index") is not None
            else None,
            replaces=bool(payload.get("replaces", False)),
            word_count=int(payload["word_count"])
            if payload.get("word_count") is not None
            else None,
            count=int(payload.get("count") or 1),
            block_index=int(payload["block_index"])
            if payload.get("block_index") is not None
            else None,
            part=bool(payload.get("part", False)),
            order=int(payload["order"]) if payload.get("order") is not None else None,
        )


def human_place(
    *,
    chapter_title: str = "",
    page: int | None = None,
    at_start: bool = False,
    at_end: bool = False,
    file: str = "",
) -> str:
    """A place in words a person understands, never a raw path in the EPUB."""
    if chapter_title:
        base = chapter_title.strip()
    elif at_start:
        base = "before Chapter 1"
    elif at_end:
        base = "at the end"
    else:
        base = Path(file).name or "the source"
    return f"{base}, page {page}" if page is not None else base


def _block_text(block: Any) -> str:
    if isinstance(block, dict):
        return str(block.get("text") or "")
    return str(getattr(block, "text", "") or "")


def _block_id(block: Any) -> str:
    if isinstance(block, dict):
        return str(block.get("block_id") or "")
    return str(getattr(block, "block_id", "") or "")


def _entry_key(entry: LeftOut) -> tuple[str, str, str, int | None, bool]:
    return (entry.text, entry.reason, entry.place, entry.before_index, entry.replaces)


def merge_left_out(entries: list[LeftOut]) -> list[LeftOut]:
    """One function that merges equal entries, summing their count only."""
    grouped: dict[tuple[str, str, str, int | None, bool], LeftOut] = {}
    for entry in entries:
        key = _entry_key(entry)
        if key not in grouped:
            grouped[key] = entry
        else:
            grouped[key] = replace(grouped[key], count=grouped[key].count + 1)
    return list(grouped.values())


def leave_out(
    blocks: list[Any],
    indexes: Any,
    reason: Any,
    *,
    page: int | None = None,
    file: str = "",
    before: str = "",
) -> tuple[list[Any], list[LeftOut]]:
    """Remove the selected blocks and return one entry for each."""
    removed = {
        index if isinstance(index, int) else next(
            (pos for pos, block in enumerate(blocks) if _block_id(block) == str(index)),
            -1,
        )
        for index in indexes
    }
    removed.discard(-1)
    kept = [block for pos, block in enumerate(blocks) if pos not in removed]
    next_text: dict[int, str] = {}
    following = before.strip()[:BEFORE_CHARS]
    for pos in range(len(blocks) - 1, -1, -1):
        if pos in removed:
            next_text[pos] = following
        else:
            candidate = str(_block_text(blocks[pos])).strip()
            if candidate:
                following = candidate[:BEFORE_CHARS]
    code = reason_code(reason)
    place = f"page {page}" if page else (file or "the source")
    entries: list[LeftOut] = []
    for pos in sorted(removed):
        text = str(_block_text(blocks[pos])).strip()
        if text:
            entries.append(
                LeftOut(
                    text=text,
                    reason=code,
                    place=place,
                    page=page,
                    file=file,
                    before=next_text[pos],
                    block_index=int(blocks[pos].get("block_index", pos))
                    if isinstance(blocks[pos], dict)
                    else pos,
                )
            )
    return kept, entries


def cleaned_paragraphs(cleaned_text: str) -> list[str]:
    return [
        paragraph.strip()
        for paragraph in re.split(r"\n\s*\n", str(cleaned_text or ""))
        if paragraph.strip()
    ]


def slot_before(
    ordered_keys: list[Any], kept_paragraph: dict[Any, int]
) -> dict[Any, int | None]:
    """One pass from the end: paragraph after each position, kept ones included.

    A left-out block gets the next kept paragraph; an entry standing behind a
    kept block, such as a removed note marker, gets the paragraph after it.
    """
    result: dict[Any, int | None] = {}
    following: int | None = None
    for key in reversed(ordered_keys):
        result[key] = following
        if key in kept_paragraph:
            following = kept_paragraph[key]
    return result


def finalize_left_out(
    entries: list[LeftOut],
    cleaned_text: str,
    *,
    slot_before_index: dict[Any, int | None] | None = None,
    place_for_index: Callable[[int | None, int | None], str] | None = None,
) -> list[LeftOut]:
    """Set ``before``, ``before_index`` and the place from known positions.

    No search by text is done: ``before_index`` comes from the single pass over
    source blocks, or from an already exact number on the entry.
    """
    paragraphs = cleaned_paragraphs(cleaned_text)
    finalized: list[LeftOut] = []
    for entry in entries:
        key = (entry.file, entry.block_index) if entry.block_index is not None else None
        if slot_before_index is not None and key is not None and key in slot_before_index:
            index = slot_before_index[key]
        else:
            index = entry.before_index
        if entry.replaces:
            # The shortened paragraph is the before of the exchange.
            before = str(entry.before or "")[:BEFORE_CHARS]
            index = entry.before_index
        else:
            before = (
                paragraphs[index][:BEFORE_CHARS]
                if index is not None and index < len(paragraphs)
                else ""
            )
        place = (
            place_for_index(index, entry.page)
            if place_for_index
            else entry.place
        )
        finalized.append(
            replace(entry, before=before, before_index=index, place=place)
        )
    merged = merge_left_out(finalized)
    for position, entry in enumerate(merged):
        merged[position] = replace(entry, order=position)
    return merged


def counts_by_reason(entries: list[LeftOut]) -> dict[str, int]:
    totals: Counter[str] = Counter()
    for entry in entries:
        totals[entry.reason] += entry.count
    return dict(totals)


def words_left_out(entries: list[LeftOut]) -> int:
    return sum(entry.left_out_words * entry.count for entry in entries)


def word_share_left_out(source_text: str, entries: list[LeftOut]) -> float:
    total = len(str(source_text or "").split())
    if not total:
        return 0.0
    return round(min(1.0, words_left_out(entries) / total), 4)


def write_left_out(path: str | Path, entries: list[LeftOut]) -> Path:
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "reasons": LEFT_OUT_REASONS,
        "entries": [entry.to_dict() for entry in entries],
    }
    with destination.open("w", encoding="utf-8", newline="\n") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=1)
    return destination


def read_left_out(path: str | Path) -> list[LeftOut]:
    source = Path(path)
    if not source.is_file():
        return []
    raw = source.read_text(encoding="utf-8").strip()
    if not raw:
        return []
    payload = json.loads(raw)
    items = payload.get("entries") if isinstance(payload, dict) else payload
    if isinstance(items, str):
        items = [items]
    return [LeftOut.from_dict(item) for item in (items or []) if isinstance(item, dict)]
