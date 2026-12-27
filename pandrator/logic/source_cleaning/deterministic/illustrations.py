from __future__ import annotations

import re

from ..prose import ends_sentence, is_protected_prose
from .chapters import HEADING_TAGS

VISUAL_TAGS = {"figure", "figcaption", "img"}
CAPTION_VALUES = {"caption", "figcaption", "image-caption", "figure-caption"}

VISUAL_SEMANTIC_VALUES = {
    "caption",
    "doc-cover",
    "cover",
    "figure",
    "image",
    "img",
    "illustration",
    "illustrations",
}

VISUAL_SELECTOR_VALUES = {
    "artwork",
    "caption",
    "captioned",
    "cover",
    "coverimage",
    "diagram",
    "fig",
    "figcaption",
    "figcenter",
    "figleft",
    "figure",
    "figright",
    "frontis",
    "frontispiece",
    "graphic",
    "graphics",
    "ill",
    "illo",
    "illus",
    "illustration",
    "illustrations",
    "image",
    "images",
    "img",
    "map",
    "photo",
    "photograph",
    "pic",
    "picture",
    "plate",
}

VISUAL_SELECTOR_RE = re.compile(
    r"^(?:"
    r"caption|caption\d+|"
    r"cover(?:[-_\s]?(?:fig|image|img|illustration))?|"
    r"fig|fig\d+|fig[-_\s]?\d+|fig(?:caption|center|left|right)|"
    r"figure|figure\d+|"
    r"frontis(?:piece)?|"
    r"ill|illo\d*|illus(?:t|tration|trations?)?|illustrations?|"
    r"image\d*|img\d*|"
    r"plate\d*|"
    r"photo(?:graph)?|picture|pic|artwork|graphics?|map|diagram"
    r")$",
    re.IGNORECASE,
)


def visual_block_indexes(blocks: list[dict], protected_indexes: set[int] | None = None) -> set[int]:
    protected = protected_indexes or set()
    return {
        idx
        for idx, block in enumerate(blocks)
        if idx not in protected and is_visual_material_block(block)
    }


def is_visual_material_block(block: dict) -> bool:
    """Return True for EPUB blocks that are clearly illustration/caption material."""
    if block.get("narration_kind") in {"image_caption", "image_description", "table", "table_row"}:
        return False
    tag = str(block.get("tag", "") or "").strip().lower()
    if tag in VISUAL_TAGS:
        return True

    classes = _values_from_block(block, ("classes",))
    semantic_values = _values_from_block(block, ("role", "roles", "epub_type", "epub_types"))
    if tag in {"td", "th"}:
        # A cell may be styled like a caption and is still part of the text.
        classes = [value for value in classes if value not in CAPTION_VALUES]
    elif CAPTION_VALUES.intersection(classes + semantic_values):
        return True

    # Everything else is a hint about the element, not about its text: "map"
    # may name a picture as well as the chapter called "The Map".
    text = str(block.get("text") or "").strip()
    if is_protected_prose(text):
        return False
    if any(_is_visual_semantic_value(value) for value in semantic_values):
        return True
    if tag in HEADING_TAGS:
        return False
    label = str(block.get("aria_label") or "").strip().lower()
    whole_values = [*classes, *_values_from_block(block, ("id",)), label]
    if any(VISUAL_SELECTOR_RE.match(value) for value in whole_values):
        return True
    return not ends_sentence(text) and any(
        VISUAL_SELECTOR_VALUES.intersection(_split_value(value)) for value in classes
    )


def _is_visual_semantic_value(value: str) -> bool:
    if value in VISUAL_SEMANTIC_VALUES:
        return True
    parts = set(_split_value(value))
    return bool(parts.intersection(VISUAL_SEMANTIC_VALUES))


def _values_from_block(block: dict, keys: tuple[str, ...]) -> list[str]:
    values: list[str] = []
    for key in keys:
        raw_value = block.get(key)
        if not raw_value:
            continue
        if isinstance(raw_value, str):
            raw_items = raw_value.split()
        else:
            raw_items = raw_value
        for item in raw_items:
            normalized = str(item or "").strip().lower()
            if normalized:
                values.append(normalized)
    return values


def _split_value(value: str) -> list[str]:
    return [
        part
        for part in re.split(r"[^0-9a-z]+", value.lower())
        if part
    ]
