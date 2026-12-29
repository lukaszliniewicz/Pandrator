from __future__ import annotations

import difflib
import json
import os
import re
from collections import Counter
from typing import Any

from .left_out import (
    BEFORE_CHARS,
    LeftOut,
    cleaned_paragraphs,
    counts_by_reason,
    finalize_left_out,
    human_place,
    reason_code,
    slot_before,
    word_share_left_out,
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
                applied.append(
                    _applied(index, operation, {"metadata_keys": sorted(updates)})
                )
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
                range_targets = document.blocks_in_line_range(
                    int(start_line), int(end_line)
                )
                if not range_targets:
                    skipped.append(
                        {
                            "index": index,
                            "operation": operation,
                            "reason": "line range matched no blocks",
                        }
                    )
                    continue
                refusal = "" if index <= trusted_operations else _deletion_refusal(
                    document, deleted_block_ids, replacements, range_targets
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
                applied.append(
                    _applied(index, operation, {"deleted_blocks": len(range_targets)})
                )
                continue

            if op == "delete_blocks":
                requested_ids = [
                    str(block_id) for block_id in operation.get("block_ids") or []
                ]
                target_ids = [
                    block_id for block_id in requested_ids if block_id in block_ids
                ]
                missing = [
                    block_id for block_id in requested_ids if block_id not in block_ids
                ]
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
                refusal = "" if index <= trusted_operations else _deletion_refusal(
                    document,
                    deleted_block_ids,
                    replacements,
                    [block for block in document.blocks if block.block_id in wanted],
                    tenths=9,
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
                refusal = "" if index <= trusted_operations else _deletion_refusal(
                    document, deleted_block_ids, replacements, selector_targets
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
                title = (
                    str(operation.get("title") or "").strip() or resolved_block.text.strip()
                )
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
                range_targets = document.blocks_in_line_range(
                    int(start_line), int(end_line)
                )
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

    cleaned_lines: list[str] = []
    paragraph_by_block_id: dict[str, int] = {}
    last_output_block_id = ""
    last_output_was_chapter = False
    joined_page_continuations = 0
    joined_layout_continuations = 0
    for block in document.blocks:
        if block.block_id in deleted_block_ids:
            continue
        text = replacements.get(block.block_id, block.text).strip()
        if not text:
            continue
        is_chapter = block.block_id in chapter_marks
        if is_chapter:
            title = chapter_marks[block.block_id].strip() or text
            text = title if title.startswith("[[Chapter]]") else f"[[Chapter]]{title}"
        continuation_from = str(
            block.attributes.get("continuation_from_block_id") or ""
        )
        continuation_mode = str(block.attributes.get("continuation_join") or "")
        layout_continuation_from = str(
            block.attributes.get("layout_continuation_from_block_id") or ""
        )
        layout_continuation_mode = str(
            block.attributes.get("layout_continuation_join") or ""
        )
        if (
            not is_chapter
            and not last_output_was_chapter
            and continuation_from
            and continuation_from == last_output_block_id
            and cleaned_lines
        ):
            cleaned_lines[-1] = _join_page_continuation(
                cleaned_lines[-1], text, continuation_mode
            )
            joined_page_continuations += 1
            paragraph_by_block_id[block.block_id] = len(cleaned_lines) - 1
        elif (
            not is_chapter
            and not last_output_was_chapter
            and layout_continuation_from
            and layout_continuation_from == last_output_block_id
            and cleaned_lines
        ):
            cleaned_lines[-1] = _join_page_continuation(
                cleaned_lines[-1], text, layout_continuation_mode
            )
            joined_layout_continuations += 1
            paragraph_by_block_id[block.block_id] = len(cleaned_lines) - 1
        else:
            cleaned_lines.append(text)
            paragraph_by_block_id[block.block_id] = len(cleaned_lines) - 1
        last_output_block_id = block.block_id
        last_output_was_chapter = is_chapter

    original_lines = document.plain_lines()
    cleaned_text = "\n\n".join(cleaned_lines)
    paragraphs = cleaned_paragraphs(cleaned_text)
    kept_paragraph = {
        position: paragraph_by_block_id[block.block_id]
        for position, block in enumerate(document.blocks)
        if block.block_id in paragraph_by_block_id
    }
    slot_before_index = slot_before(list(range(len(document.blocks))), kept_paragraph)

    def place_for_index(index: int | None, page: int | None, *, chapter: str = "") -> str:
        if index is not None and index < len(paragraphs):
            if paragraphs[index].startswith("[[Chapter]]"):
                return human_place(
                    chapter_title="before " + paragraphs[index].removeprefix("[[Chapter]]").strip(),
                    page=page,
                )
            for pos in range(index - 1, -1, -1):
                if paragraphs[pos].startswith("[[Chapter]]"):
                    return human_place(
                        chapter_title=paragraphs[pos].removeprefix("[[Chapter]]").strip(),
                        page=page,
                    )
            return human_place(at_start=True, page=page)
        if chapter:
            return human_place(chapter_title=chapter, page=page)
        return human_place(at_end=True, page=page)

    left_out_entries = _collect_left_out(
        document,
        deleted_block_ids,
        delete_reasons,
        replacements,
        chapter_marks,
        slot_before_index,
        kept_paragraph,
        paragraphs,
        place_for_index,
    )
    left_out_counts = counts_by_reason(left_out_entries)
    left_out_share = word_share_left_out(document.plain_text(), left_out_entries)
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
        "chapter_count": sum(
            1 for line in cleaned_lines if line.startswith("[[Chapter]]")
        ),
        "page_continuation_join_count": joined_page_continuations,
        "layout_continuation_join_count": joined_layout_continuations,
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


def _collect_left_out(
    document: SourceDocument,
    deleted_block_ids: set[str],
    delete_reasons: dict[str, str],
    replacements: dict[str, str],
    chapter_marks: dict[str, str],
    slot_before_index: dict[int, int | None],
    kept_paragraph: dict[int, int],
    paragraphs: list[str],
    place_for_index,
) -> list[LeftOut]:
    """Build one entry for each passage removed by the operations."""
    entries: list[LeftOut] = []
    chapter = ""
    blocks = document.blocks
    for position, block in enumerate(blocks):
        if block.block_id in chapter_marks:
            chapter = (
                chapter_marks[block.block_id].strip().removeprefix("[[Chapter]]").strip()
            )
        file_name = str(block.href or document.filename or "the source")
        page = block.page
        if block.block_id in deleted_block_ids:
            text = block.text.strip()
            if text:
                index = slot_before_index.get(position)
                entries.append(
                    LeftOut(
                        text=text,
                        reason=delete_reasons.get(block.block_id, "model_left_out"),
                        place=place_for_index(index, page, chapter=chapter),
                        page=page,
                        file=file_name,
                        before=paragraphs[index][:BEFORE_CHARS]
                        if index is not None and index < len(paragraphs)
                        else "",
                        before_index=index,
                        block_index=position,
                    )
                )
        elif block.block_id in replacements:
            original = block.text.strip()
            shorter = replacements[block.block_id].strip()
            removed_words = len(
                Counter(_word_tokens(original)) - Counter(_word_tokens(shorter))
            )
            if removed_words:
                index = kept_paragraph.get(position, slot_before_index.get(position))
                entries.append(
                    LeftOut(
                        text=original,
                        reason=delete_reasons.get(block.block_id, "model_left_out"),
                        place=place_for_index(index, page, chapter=chapter),
                        page=page,
                        file=file_name,
                        before=shorter[:BEFORE_CHARS],
                        before_index=index,
                        replaces=True,
                        word_count=removed_words,
                        block_index=position,
                    )
                )
    return finalize_left_out(entries, "\n\n".join(paragraphs))


def _word_tokens(text: str) -> list[str]:
    return re.findall(r"[^\W\d_]+", str(text or "").lower(), re.UNICODE)


def _word_count(block: SourceBlock, replacements: dict[str, str]) -> int:
    return len(replacements.get(block.block_id, block.text).split())


def oversized_deletions(result: CleaningResult) -> list[dict[str, Any]]:
    """The skipped operations that would have taken too much of the text."""
    return [
        skipped
        for skipped in result.skipped_operations
        if str(skipped.get("reason") or "").startswith(_DELETION_REFUSED)
    ]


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


def _applied(
    index: int, operation: dict[str, Any], details: dict[str, Any]
) -> dict[str, Any]:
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
