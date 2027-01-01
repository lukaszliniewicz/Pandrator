from __future__ import annotations

import difflib
import json
import os
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, replace
from typing import Any

from .left_out import (
    LeftOut,
    cleaned_paragraphs,
    counts_by_reason,
    finalize_left_out,
    reason_code,
    slot_before,
    word_share_left_out,
    word_tokens,
    write_left_out,
)
from .models import CleaningResult, SourceBlock, SourceDocument
from .selectors import blocks_matching_selector, selector_refusal, selector_summary

ALLOWED_METADATA_KEYS = {
    "title",
    "album",
    "artist",
    "author",
    "genre",
    "language",
    "series",
    "publisher",
    "date",
}

_DELETION_REFUSED = "deletion would remove"
_MARKS_REFUSED = "a selector may mark at most half of a text"


def apply_cleaning_operations(
    document: SourceDocument,
    operations: list[dict[str, Any]],
    default_metadata: dict[str, str] | None = None,
    max_replace_lines: int = 5,
    max_replacement_chars: int = 1000,
    trusted_operations: int = 0,
) -> CleaningResult:
    """Applies targeted LLM-proposed operations deterministically.

    One deletion may take only a share of the text. That does not hold for the
    first ``trusted_operations``: they come from Pandrator's own rules or were
    checked when they were accepted.
    """
    metadata = dict(default_metadata or {})
    deleted_block_ids: set[str] = set()
    delete_reasons: dict[str, str] = {}
    chapter_marks: dict[str, str] = {}
    replacements: dict[str, str] = {}
    # The other blocks of a repaired range, each with the block that holds its text.
    range_heads: dict[str, str] = {}
    applied: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    warnings: list[str] = []

    block_ids = {block.block_id for block in document.blocks}

    for index, operation in enumerate(operations or [], start=1):
        try:
            if not isinstance(operation, dict):
                skipped.append(
                    {
                        "index": index,
                        "operation": operation,
                        "reason": "operation is not an object",
                    }
                )
                continue

            op = str(operation.get("op") or "").strip()
            if op == "set_metadata":
                updates = _metadata_updates(operation)
                if not updates:
                    skipped.append(
                        {
                            "index": index,
                            "operation": operation,
                            "reason": "no allowed metadata keys",
                        }
                    )
                    continue
                metadata.update(updates)
                applied.append(_applied(index, operation, {"metadata_keys": sorted(updates)}))
                continue

            if op == "delete_range":
                start_line = operation.get("start_line")
                end_line = operation.get("end_line")
                if start_line is None or end_line is None:
                    skipped.append(
                        {
                            "index": index,
                            "operation": operation,
                            "reason": "start_line/end_line required",
                        }
                    )
                    continue
                range_targets = document.blocks_in_line_range(int(start_line), int(end_line))
                if not range_targets:
                    skipped.append(
                        {
                            "index": index,
                            "operation": operation,
                            "reason": "line range matched no blocks",
                        }
                    )
                    continue
                refusal = (
                    ""
                    if index <= trusted_operations
                    else _deletion_refusal(document, deleted_block_ids, replacements, range_targets)
                )
                if refusal:
                    skipped.append(
                        {
                            "index": index,
                            "operation": operation,
                            "reason": refusal,
                        }
                    )
                    continue
                code = reason_code(operation.get("reason") or operation.get("cleaning_reason"))
                for target_block in range_targets:
                    deleted_block_ids.add(target_block.block_id)
                    delete_reasons[target_block.block_id] = code
                applied.append(_applied(index, operation, {"deleted_blocks": len(range_targets)}))
                continue

            if op == "delete_blocks":
                requested_ids = [str(block_id) for block_id in operation.get("block_ids") or []]
                target_ids = [block_id for block_id in requested_ids if block_id in block_ids]
                missing = [block_id for block_id in requested_ids if block_id not in block_ids]
                if not target_ids:
                    skipped.append(
                        {
                            "index": index,
                            "operation": operation,
                            "reason": "no valid block_ids",
                        }
                    )
                    continue
                wanted = set(target_ids)
                # Blocks named one by one may be the notes, more than half of a book.
                refusal = (
                    ""
                    if index <= trusted_operations
                    else _deletion_refusal(
                        document,
                        deleted_block_ids,
                        replacements,
                        [block for block in document.blocks if block.block_id in wanted],
                        tenths=9,
                    )
                )
                if refusal:
                    skipped.append(
                        {
                            "index": index,
                            "operation": operation,
                            "reason": refusal,
                        }
                    )
                    continue
                code = reason_code(operation.get("reason") or operation.get("cleaning_reason"))
                deleted_block_ids.update(target_ids)
                for target_id in target_ids:
                    delete_reasons[target_id] = code
                details: dict[str, Any] = {"deleted_blocks": len(target_ids)}
                if missing:
                    details["missing_block_ids"] = missing
                applied.append(_applied(index, operation, details))
                continue

            if op == "delete_by_selector":
                selector = operation.get("selector")
                refusal = selector_refusal(selector)
                # selector_refusal already rejects a non-object; isinstance narrows the type.
                if refusal or not isinstance(selector, dict):
                    skipped.append(
                        {
                            "index": index,
                            "operation": operation,
                            "reason": refusal,
                        }
                    )
                    continue
                selector_targets = blocks_matching_selector(document.blocks, selector)
                if not selector_targets:
                    skipped.append(
                        {
                            "index": index,
                            "operation": operation,
                            "reason": "selector matched no blocks",
                        }
                    )
                    continue
                refusal = (
                    ""
                    if index <= trusted_operations
                    else _deletion_refusal(
                        document, deleted_block_ids, replacements, selector_targets
                    )
                )
                if refusal:
                    skipped.append(
                        {
                            "index": index,
                            "operation": operation,
                            "reason": refusal,
                        }
                    )
                    continue
                code = reason_code(operation.get("reason") or operation.get("cleaning_reason"))
                for target_block in selector_targets:
                    deleted_block_ids.add(target_block.block_id)
                    delete_reasons[target_block.block_id] = code
                applied.append(
                    _applied(
                        index,
                        operation,
                        {
                            "deleted_blocks": len(selector_targets),
                            "selector": selector_summary(selector),
                            "first_line": selector_targets[0].line_start,
                            "last_line": selector_targets[-1].line_end,
                        },
                    )
                )
                continue

            if op == "mark_chapter":
                resolved_block = _resolve_operation_block(document, operation)
                if resolved_block is None:
                    skipped.append(
                        {
                            "index": index,
                            "operation": operation,
                            "reason": "chapter target not found",
                        }
                    )
                    continue
                title = str(operation.get("title") or "").strip() or resolved_block.text.strip()
                chapter_marks[resolved_block.block_id] = title
                applied.append(
                    _applied(
                        index,
                        operation,
                        {"block_id": resolved_block.block_id, "title": title},
                    )
                )
                continue

            if op == "unmark_chapter":
                resolved_block = _resolve_operation_block(document, operation)
                if resolved_block is None:
                    skipped.append(
                        {
                            "index": index,
                            "operation": operation,
                            "reason": "chapter target not found",
                        }
                    )
                    continue
                if resolved_block.block_id not in chapter_marks:
                    skipped.append(
                        {
                            "index": index,
                            "operation": operation,
                            "reason": "chapter target is not currently marked",
                        }
                    )
                    continue
                chapter_marks.pop(resolved_block.block_id, None)
                applied.append(
                    _applied(
                        index,
                        operation,
                        {"block_id": resolved_block.block_id, "unmarked_chapter": True},
                    )
                )
                continue

            if op == "mark_chapters_by_selector":
                selector = operation.get("selector")
                refusal = selector_refusal(selector)
                # selector_refusal already rejects a non-object; isinstance narrows the type.
                if refusal or not isinstance(selector, dict):
                    skipped.append(
                        {
                            "index": index,
                            "operation": operation,
                            "reason": refusal,
                        }
                    )
                    continue
                # A review sees the book without what was deleted before; so does this.
                left = [
                    block for block in document.blocks if block.block_id not in deleted_block_ids
                ]
                selector_targets = blocks_matching_selector(left, selector)
                if not selector_targets:
                    skipped.append(
                        {
                            "index": index,
                            "operation": operation,
                            "reason": "selector matched no blocks",
                        }
                    )
                    continue
                count, blocks = len(selector_targets), len(left)
                if index > trusted_operations and blocks > 20 and count * 2 > blocks:
                    skipped.append(
                        {
                            "index": index,
                            "operation": operation,
                            "reason": f"{count} of the {blocks} blocks would become chapters; "
                            f"{_MARKS_REFUSED}",
                        }
                    )
                    continue
                for target_block in selector_targets:
                    chapter_marks[target_block.block_id] = target_block.text.strip()
                applied.append(
                    _applied(
                        index,
                        operation,
                        {
                            "marked_chapters": len(selector_targets),
                            "selector": selector_summary(selector),
                            "first_line": selector_targets[0].line_start,
                            "last_line": selector_targets[-1].line_end,
                        },
                    )
                )
                continue

            if op == "replace_range":
                start_line = operation.get("start_line")
                end_line = operation.get("end_line")
                replacement = str(operation.get("replacement") or "")
                if start_line is None or end_line is None:
                    skipped.append(
                        {
                            "index": index,
                            "operation": operation,
                            "reason": "start_line/end_line required",
                        }
                    )
                    continue
                range_targets = document.blocks_in_line_range(int(start_line), int(end_line))
                if not range_targets:
                    skipped.append(
                        {
                            "index": index,
                            "operation": operation,
                            "reason": "line range matched no blocks",
                        }
                    )
                    continue
                if (
                    len(range_targets) > max_replace_lines
                    or len(replacement) > max_replacement_chars
                ):
                    skipped.append(
                        {
                            "index": index,
                            "operation": operation,
                            "reason": "replace_range exceeds guard limits",
                            "matched_lines": len(range_targets),
                            "replacement_chars": len(replacement),
                        }
                    )
                    continue
                first = range_targets[0]
                code = reason_code(operation.get("reason") or operation.get("cleaning_reason"))
                delete_reasons[first.block_id] = code
                replacements[first.block_id] = replacement.strip()
                for target_block in range_targets[1:]:
                    if target_block.block_id in deleted_block_ids:
                        # A page number between two lines keeps its own reason.
                        continue
                    if first.block_id not in deleted_block_ids:
                        range_heads[target_block.block_id] = first.block_id
                    deleted_block_ids.add(target_block.block_id)
                    delete_reasons[target_block.block_id] = code
                applied.append(
                    _applied(
                        index,
                        operation,
                        {
                            "replaced_blocks": len(range_targets),
                            "target_block_id": first.block_id,
                        },
                    )
                )
                continue

            if op == "replace_block":
                resolved_block = _resolve_operation_block(document, operation)
                replacement = str(operation.get("replacement") or "")
                if resolved_block is None:
                    skipped.append(
                        {
                            "index": index,
                            "operation": operation,
                            "reason": "replacement target not found",
                        }
                    )
                    continue
                if not replacement.strip():
                    skipped.append(
                        {
                            "index": index,
                            "operation": operation,
                            "reason": "replacement text is empty",
                        }
                    )
                    continue
                if len(replacement) > max_replacement_chars:
                    skipped.append(
                        {
                            "index": index,
                            "operation": operation,
                            "reason": "replace_block exceeds guard limits",
                            "replacement_chars": len(replacement),
                        }
                    )
                    continue
                delete_reasons[resolved_block.block_id] = reason_code(
                    operation.get("reason") or operation.get("cleaning_reason")
                )
                replacements[resolved_block.block_id] = replacement.strip()
                applied.append(
                    _applied(
                        index,
                        operation,
                        {
                            "replaced_blocks": 1,
                            "target_block_id": resolved_block.block_id,
                        },
                    )
                )
                continue

            skipped.append(
                {
                    "index": index,
                    "operation": operation,
                    "reason": f"unsupported operation: {op}",
                }
            )
        except (AttributeError, KeyError, OverflowError, TypeError, ValueError) as error:
            skipped.append(
                {
                    "index": index,
                    "operation": operation,
                    "reason": f"could not read operation: {error}",
                }
            )

    passages, joins = _passages(
        (block for block in document.blocks if block.block_id not in deleted_block_ids),
        replacements,
        chapter_marks,
    )
    original_lines = document.plain_lines()
    cleaned_lines = [passage.text for passage in passages]
    cleaned_text = "\n\n".join(cleaned_lines)
    left_out_entries = _collect_left_out(
        document,
        passages,
        delete_reasons,
        replacements,
        range_heads,
        cleaned_text,
    )
    left_out_counts = counts_by_reason(left_out_entries)
    left_out_share = word_share_left_out(document.source_word_count(), left_out_entries)
    if left_out_share > 0.15:
        warnings.append(
            f"About {round(left_out_share * 100)}% of the words of {document.filename} "
            "were left out of the narration; you can put passages back from the left-out list."
        )

    report = {
        "source_type": document.source_type,
        "source_path": document.source_path,
        "original_block_count": len(original_lines),
        "cleaned_block_count": len(cleaned_lines),
        "deleted_block_count": len(deleted_block_ids),
        "chapter_count": sum(1 for line in cleaned_lines if line.startswith("[[Chapter]]")),
        "page_continuation_join_count": joins["continuation"],
        "layout_continuation_join_count": joins["layout_continuation"],
        "applied_operation_count": len(applied),
        "skipped_operation_count": len(skipped),
        "left_out_counts": left_out_counts,
        "left_out_word_share": left_out_share,
        "metadata": metadata,
        "warnings": warnings,
    }

    result = CleaningResult(
        cleaned_text=cleaned_text,
        metadata=metadata,
        applied_operations=applied,
        skipped_operations=skipped,
        warnings=warnings,
        deleted_block_ids=sorted(deleted_block_ids),
        report=report,
        left_out=left_out_entries,
        chapter_block_ids=[
            block_id for block_id in chapter_marks if block_id not in deleted_block_ids
        ],
    )

    return result


def write_cleaning_artifacts(
    document: SourceDocument,
    operations: list[dict[str, Any]],
    result: CleaningResult,
    output_dir: str,
) -> dict[str, str]:
    os.makedirs(output_dir, exist_ok=True)
    paths = {
        "raw_text": os.path.join(output_dir, "raw_text.txt"),
        "cleaned_text": os.path.join(output_dir, "cleaned_text.txt"),
        "cleaning_rules": os.path.join(output_dir, "cleaning_rules.json"),
        "cleaning_report": os.path.join(output_dir, "cleaning_report.json"),
        "left_out": os.path.join(output_dir, "left_out.json"),
        "diff": os.path.join(output_dir, "diff.patch"),
    }

    _write_text(paths["raw_text"], document.plain_text())
    _write_text(paths["cleaned_text"], result.cleaned_text)
    _write_json(
        paths["cleaning_rules"],
        {
            "operations": operations,
            "applied_operations": result.applied_operations,
            "skipped_operations": result.skipped_operations,
        },
    )
    _write_json(paths["cleaning_report"], result.report)
    write_left_out(paths["left_out"], result.left_out)
    _write_text(
        paths["diff"],
        _build_diff(
            document.plain_lines(),
            result.cleaned_text.split("\n\n") if result.cleaned_text else [],
        ),
    )
    return paths


@dataclass
class _Passage:
    """One piece of the cleaned text and the source blocks it was made of."""

    text: str
    blocks: list[SourceBlock]
    is_chapter: bool


def _passages(
    blocks: Iterable[SourceBlock],
    replacements: dict[str, str],
    chapter_marks: dict[str, str],
) -> tuple[list[_Passage], Counter[str]]:
    """Set blocks one after another, joining those that continue a paragraph."""
    passages: list[_Passage] = []
    joins: Counter[str] = Counter()
    for block in blocks:
        text = replacements.get(block.block_id, block.text).strip()
        if not text:
            continue
        is_chapter = block.block_id in chapter_marks
        if is_chapter:
            title = chapter_marks[block.block_id].strip() or text
            text = title if title.startswith("[[Chapter]]") else f"[[Chapter]]{title}"
        elif passages and not passages[-1].is_chapter:
            last = passages[-1]
            kind = next(
                (
                    kind
                    for kind in ("continuation", "layout_continuation")
                    if last.blocks[-1].block_id
                    == str(block.attributes.get(f"{kind}_from_block_id") or "")
                ),
                "",
            )
            if kind:
                last.text = _join_page_continuation(
                    last.text, text, str(block.attributes.get(f"{kind}_join") or "")
                )
                last.blocks.append(block)
                joins[kind] += 1
                continue
        passages.append(_Passage(text, [block], is_chapter))
    return passages, joins


def _collect_left_out(
    document: SourceDocument,
    passages: list[_Passage],
    delete_reasons: dict[str, str],
    replacements: dict[str, str],
    range_heads: dict[str, str],
    cleaned_text: str,
) -> list[LeftOut]:
    """List each block that has gone, and each passage that has lost words.

    A passage is compared as a whole: a page join or a repaired range makes one
    paragraph of several blocks, a repair can make several of one. Its entry
    exchanges what stands there now for all of what stood there in the source.
    """
    position = {block.block_id: number for number, block in enumerate(document.blocks)}
    standing = {block.block_id for passage in passages for block in passage.blocks}
    gone: dict[int, SourceBlock] = {}
    repaired: dict[str, list[SourceBlock]] = {}
    for number, block in enumerate(document.blocks):
        head = block.block_id
        while head not in standing and head in range_heads:
            head = range_heads[head]
        if head not in standing:
            gone[number] = block
        elif head != block.block_id:
            repaired.setdefault(head, []).append(block)

    entries: list[LeftOut] = []
    kept_paragraph: dict[int, int] = {}
    start = 0
    for passage in passages:
        count = len(cleaned_paragraphs(passage.text))
        for block in passage.blocks:
            kept_paragraph[position[block.block_id]] = start
        if passage.is_chapter or any(block.block_id in replacements for block in passage.blocks):
            own = [
                part
                for block in passage.blocks
                for part in (block, *repaired.get(block.block_id, []))
            ]
            now = Counter(word_tokens(passage.text))
            more = now - Counter(word_tokens(_source_text(own, passage)))
            for number in _gone_beside(gone, own, position) if more else ():
                # Its words may stand in the replacement: a title and the line
                # below it became one, or two halves of a broken paragraph.
                words = Counter(word_tokens(gone[number].text))
                if words and not words - more:
                    more -= words
                    own.append(gone.pop(number))
            own.sort(key=lambda block: position[block.block_id])
            source = _source_text(own, passage)
            lost = Counter(word_tokens(source)) - now
            if lost:
                first = passage.blocks[0]
                entries.append(
                    LeftOut(
                        text=source,
                        reason=next(
                            (
                                delete_reasons[block.block_id]
                                for block in own
                                if block.block_id in delete_reasons
                            ),
                            "model_left_out",
                        ),
                        place="",
                        page=first.page,
                        file=str(first.href or document.filename or "the source"),
                        before_index=start,
                        replaces=count,
                        word_count=sum(lost.values()),
                        block_index=position[first.block_id],
                    )
                )
        start += count

    slots = slot_before(list(range(len(document.blocks))), kept_paragraph)
    # What was left out before these blocks were made stands in front of them.
    passed_over = [
        *document.left_out,
        *(
            LeftOut(
                text=block.text,
                reason=delete_reasons.get(block.block_id, "model_left_out"),
                place="",
                page=block.page,
                file=str(block.href or document.filename or "the source"),
                block_index=number,
            )
            for number, block in gone.items()
            if block.text.strip()
        ),
    ]
    entries = [
        *(
            replace(
                entry,
                before_index=kept_paragraph.get(
                    entry.block_index or 0, slots.get(entry.block_index or 0)
                ),
            )
            for entry in passed_over
        ),
        *entries,
    ]
    entries.sort(key=lambda entry: entry.block_index or 0)
    return finalize_left_out(entries, cleaned_text)


def _source_text(blocks: list[SourceBlock], passage: _Passage) -> str:
    """The words of these blocks as they stood before anything was changed."""
    first = passage.blocks[0]
    marks = {first.block_id: first.text} if passage.is_chapter else {}
    return "\n\n".join(part.text for part in _passages(blocks, {}, marks)[0])


def _gone_beside(
    gone: dict[int, SourceBlock], own: list[SourceBlock], position: dict[str, int]
) -> list[int]:
    """The blocks that have gone right before these ones, between or after them."""
    numbers = [position[block.block_id] for block in own]
    first, last = min(numbers), max(numbers)
    while first - 1 in gone:
        first -= 1
    while last + 1 in gone:
        last += 1
    return [number for number in range(first, last + 1) if number in gone]


def _word_count(block: SourceBlock, replacements: dict[str, str]) -> int:
    return len(replacements.get(block.block_id, block.text).split())


def oversized_operations(result: CleaningResult) -> list[dict[str, Any]]:
    """The skipped operations that would have deleted or marked too much of the text."""
    return [
        skipped
        for skipped in result.skipped_operations
        if str(skipped.get("reason") or "").startswith(_DELETION_REFUSED)
        or str(skipped.get("reason") or "").endswith(_MARKS_REFUSED)
    ]


def standing_chapter_marks(
    document: SourceDocument, operations: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """The chapter marks among these operations whose heading is still in the document.

    A heading may be gone since: an earlier pass took it for a title page, say. Its
    mark has nothing to do any more, and a deletion has been carried out already.
    """
    standing = []
    for operation in operations:
        op = str(operation.get("op") or "").strip()
        if op == "mark_chapters_by_selector":
            selector = operation.get("selector")
            stands = isinstance(selector, dict) and bool(
                blocks_matching_selector(document.blocks, selector)
            )
        else:
            stands = (
                op in {"mark_chapter", "unmark_chapter"}
                and _resolve_operation_block(document, operation) is not None
            )
        if stands:
            standing.append(operation)
    return standing


def _deletion_refusal(
    document: SourceDocument,
    deleted_block_ids: set[str],
    replacements: dict[str, str],
    targets: list[SourceBlock],
    *,
    tenths: int = 5,
) -> str:
    """Refuse one deletion that would take more than its share of the text still left."""
    remaining = sum(
        _word_count(block, replacements)
        for block in document.blocks
        if block.block_id not in deleted_block_ids
    )
    removed = sum(
        _word_count(block, replacements)
        for block in targets
        if block.block_id not in deleted_block_ids
    )
    if remaining and removed * 10 > remaining * tenths:
        share = "half" if tenths == 5 else f"{tenths} tenths"
        return (
            f"{_DELETION_REFUSED} {removed} of {remaining} remaining words, "
            f"more than {share} of the text; split it into smaller operations, "
            "each confirmed by a preview"
        )
    return ""


def _metadata_updates(operation: dict[str, Any]) -> dict[str, str]:
    updates: dict[str, str] = {}
    metadata_payload = operation.get("metadata")
    if isinstance(metadata_payload, dict):
        items = metadata_payload.items()
    else:
        items = operation.items()

    for key, value in items:
        normalized_key = str(key or "").strip()
        if normalized_key not in ALLOWED_METADATA_KEYS:
            continue
        normalized_value = str(value or "").strip()
        if normalized_value:
            updates[normalized_key] = normalized_value

    if "author" in updates and "artist" not in updates:
        updates["artist"] = updates["author"]

    return updates


def _resolve_operation_block(
    document: SourceDocument, operation: dict[str, Any]
) -> SourceBlock | None:
    block_id = str(operation.get("block_id") or "").strip()
    if block_id:
        return document.block_by_id(block_id)

    line = operation.get("line")
    if line is None:
        line = operation.get("line_start")
    if line is None:
        line = operation.get("start_line")
    if line is None:
        return None

    blocks = document.blocks_in_line_range(int(line), int(line))
    return blocks[0] if blocks else None


def _applied(index: int, operation: dict[str, Any], details: dict[str, Any]) -> dict[str, Any]:
    return {
        "index": index,
        "operation": operation,
        "details": details,
    }


def _build_diff(original_lines: list[str], cleaned_lines: list[str]) -> str:
    return "\n".join(
        difflib.unified_diff(
            original_lines,
            cleaned_lines,
            fromfile="raw_text",
            tofile="cleaned_text",
            lineterm="",
        )
    )


def _write_json(path: str, payload: Any):
    with open(path, "w", encoding="utf-8") as file_handle:
        json.dump(payload, file_handle, indent=2, ensure_ascii=False)


def _write_text(path: str, text: str):
    with open(path, "w", encoding="utf-8", newline="\n") as file_handle:
        file_handle.write(text)


def _join_page_continuation(previous: str, current: str, mode: str) -> str:
    previous_text = str(previous or "").rstrip()
    current_text = str(current or "").lstrip()
    if mode == "remove_hyphen" and previous_text.endswith(("-", "\u00ad")):
        return f"{previous_text[:-1]}{current_text}"
    if mode == "keep_hyphen" and previous_text.endswith("-"):
        return f"{previous_text}{current_text}"
    return f"{previous_text} {current_text}".strip()
