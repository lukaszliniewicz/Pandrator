"""Resolve note bodies within their source container without crossing notes."""

from __future__ import annotations

import re
from urllib.parse import unquote

_MARKER = re.compile(r"(?:\[?\(?\d+[.)\]]?|[A-Za-z]|[*†‡↩↑])")


_LABEL = re.compile(r"[(\[]\d{1,4}[)\]]|\d{1,4}[.)]|[*†‡]")


_NOTE_CONTAINER = re.compile(r"(?:doc-)?(?:foot|end|rear)?-?notes?")


def _backlink(part: dict) -> bool:
    if "backlink" in str(part.get("epub_type") or "").split():
        return True
    identity = re.sub(r"[^\w]", "", str(part.get("id") or "").casefold())
    fragment = unquote(str(part.get("href") or "").partition("#")[2]).casefold()
    target = re.sub(r"[^\w]", "", fragment)
    return (
        bool(identity)
        and target != identity
        and re.sub(
            r"backlink|anchor|back|ref",
            "",
            target,
        )
        == identity
    )


def is_marker_only(block: dict) -> bool:
    """Whether a block holds a note's number or its link back, but not its text."""
    parts = block.get("parts") or []
    visible = [part for part in parts if str(part.get("content") or "").strip()]
    return (
        bool(visible)
        and all(part.get("type") == "anchor" for part in visible)
        and (
            all(_backlink(part) for part in visible)
            or bool(_MARKER.fullmatch(str(block.get("text") or "").strip()))
        )
    )


def _id_series(block: dict) -> set[str]:
    """The IDs of a block without their numbers: fn12 and fn13 belong together."""
    ids = [block.get("id"), *(block.get("nested_ids") or [])]
    ids.extend(part.get("id") for part in block.get("parts") or [])
    return {re.sub(r"\d+", "#", str(value)) for value in ids if value}


def _opens_like_a_note(block: dict) -> bool:
    """Whether a block is an empty anchor, a marker, or opens with one: p1 and p2
    may as well be the paragraphs of a story."""
    text = str(block.get("text") or "").strip()
    return not text or is_marker_only(block) or bool(_LABEL.match(text))


def _in_note_container(blocks: list[dict], block: dict) -> bool:
    """Whether what surrounds a block is there for notes; a chapter's section is not."""
    inherited = [*(block.get("epub_types") or []), *(block.get("roles") or [])]
    if any(_NOTE_CONTAINER.fullmatch(str(value).lower()) for value in inherited):
        return True
    path = tuple(block.get("element_path") or ())
    return any(
        str(other.get("tag") or "").lower() in {"aside", "li", "dd"}
        or any(_NOTE_CONTAINER.fullmatch(value.lower()) for value in other.get("classes") or [])
        for other in blocks
        if (outer := tuple(other.get("element_path") or ()))
        and len(outer) < len(path)
        and path[: len(outer)] == outer
    )


def get_footnote_text_multi_block(
    blocks: list[dict],
    start_idx: int,
    *,
    among_text: bool = False,
) -> tuple[str, list[int]]:
    """Read a wrapper's descendants, or an unwrapped note up to the next ID.

    Parser element paths distinguish sibling note containers even when their
    IDs live on inline backlink anchors. A leaf marker's continuation stays
    inside its enclosing block. Legacy blocks without paths retain the
    original ID-delimited fallback. ``among_text`` says that the note stands
    in a file that is read aloud: where no wrapper for notes and no further
    note closes it, the story may go on, so only its first passage is taken.
    """
    start = blocks[start_idx]
    start_text = str(start.get("text") or "").strip()
    path = tuple(start.get("element_path") or ())
    end = start_idx + 1
    descendants = False
    if path:
        while end < len(blocks):
            following_path = tuple(blocks[end].get("element_path") or ())
            if following_path[: len(path)] != path:
                break
            descendants |= len(following_path) > len(path)
            end += 1
    if not descendants:
        if start_text and not is_marker_only(start):
            return start_text, [start_idx]
        end = start_idx + 1
        parent_path = path[:-1]
        closed = _in_note_container(blocks, start)
        while end < len(blocks):
            following = blocks[end]
            following_path = tuple(following.get("element_path") or ())
            if parent_path and following_path[: len(parent_path)] != parent_path:
                break
            if str(following.get("tag") or "").lower() in {"h1", "h2", "h3", "h4", "h5", "h6"}:
                break
            if following.get("id") or following.get("nested_ids"):
                # The next note closes this one; the ID of a paragraph does not.
                closed = closed or bool(
                    _id_series(start) & _id_series(following) and _opens_like_a_note(following)
                )
                break
            end += 1
        if among_text and not closed:
            end = next(
                (
                    index + 1
                    for index in range(start_idx + 1, end)
                    if str(blocks[index].get("text") or "").strip()
                    and not is_marker_only(blocks[index])
                ),
                end,
            )

    consumed = list(range(start_idx, end))
    body = [
        str(blocks[index].get("text") or "").strip()
        for index in consumed
        if not is_marker_only(blocks[index])
    ]
    text = " ".join(part for part in body if part)
    return text or start_text, consumed
