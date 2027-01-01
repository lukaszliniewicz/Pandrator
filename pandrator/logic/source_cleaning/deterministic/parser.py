from __future__ import annotations

import collections
import os
import re
import urllib.parse
import xml.etree.ElementTree as ET
import zipfile
from html.parser import HTMLParser

from ..epub_archive import EpubArchive, EpubTooLarge

BLOCK_TAGS = frozenset(
    {
        "p",
        "div",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "li",
        "dd",
        "dt",
        "blockquote",
        "aside",
        "section",
        "article",
        # Older EPUBs frequently use tables for page layout. Treat cells, not
        # table/row containers, as blocks so their text is retained once without
        # duplicating nested paragraph content.
        "td",
        "th",
    }
)

PAGE_LABEL_TEXT_RE = re.compile(
    r"^\s*(?:p(?:age)?[.\s]*)?(?:\d{1,6}|[ivxlcdm]{1,12})[.)]?"
    r"(?:\s+of\s+\d{1,6})?\s*$",
    re.IGNORECASE,
)


# Helper to find an XML element in a namespace-agnostic way
def find_elem(element, tag_name):
    if element is None:
        return None
    curr_tag = element.tag.split("}")[-1]
    if curr_tag == tag_name:
        return element
    for child in element:
        res = find_elem(child, tag_name)
        if res is not None:
            return res
    return None


# Helper to find all XML elements in a namespace-agnostic way
def find_all_elems(element, tag_name):
    results = []
    if element is None:
        return results

    def recurse(el):
        curr_tag = el.tag.split("}")[-1]
        if curr_tag == tag_name:
            results.append(el)
        for child in el:
            recurse(child)

    recurse(element)
    return results


class EPUBHTMLParser(HTMLParser):
    def __init__(self, href: str):
        super().__init__()
        self.href = href
        self.blocks = []  # list of dicts (Block models)
        self.ids = {}  # map id -> block_index
        self.classes = collections.defaultdict(int)

        # Tag stack to track parents and inherited structural semantics.
        self.tag_stack = []

        # Block-level tag stack to track nested blocks
        self.block_stack = []
        self.block_element_count = 0

        # Current block accumulator
        self.current_block_tag = None
        self.current_block_id = ""
        self.current_block_classes = []
        self.current_block_nested_ids = []
        self.current_block_role = ""
        self.current_block_epub_type = ""
        self.current_block_roles = []
        self.current_block_epub_types = []
        self.current_block_aria_label = ""
        self.current_block_narration_kind = ""
        self.pending_ids = []

        # Accumulating plain text vs anchor elements inside block
        self.current_parts = []

        # Track anchor tags stack to support nested tags inside anchor
        self.anchor_stack = []

    def handle_starttag(self, tag, attrs):
        attr_dict = dict(attrs)
        id_val = attr_dict.get("id", "")
        if not id_val and tag == "a" and "name" in attr_dict:
            id_val = attr_dict["name"]
        class_val = attr_dict.get("class", "")
        href_val = attr_dict.get("href", "")
        epub_type = attr_dict.get("epub:type", "")
        role_val = attr_dict.get("role", "")
        aria_label = attr_dict.get("aria-label", "")
        narration_kind = attr_dict.get("data-pandrator-kind", "")
        if narration_kind and tag not in BLOCK_TAGS and self.current_block_tag is not None:
            self.current_block_narration_kind = narration_kind
            if self.block_stack:
                self.block_stack[-1]["narration_kind"] = narration_kind

        if tag == "br":
            # A line break separates words; repeated spaces collapse later.
            self.handle_data(" ")

        self.tag_stack.append((tag, class_val, id_val, role_val, epub_type, aria_label))

        if class_val:
            for c in class_val.split():
                self.classes[c] += 1

        # Block-level tag start
        if tag in BLOCK_TAGS:
            inherited_narration_kind = (
                self.block_stack[-1].get("narration_kind", "") if self.block_stack else ""
            )
            # If there's an existing block, close it
            self._close_current_block()
            self.block_element_count += 1

            block_info = {
                "tag": tag,
                "id": id_val,
                "classes": [c for c in class_val.split() if c] if class_val else [],
                "nested_ids": list(self.pending_ids),
                "role": role_val,
                "epub_type": epub_type,
                "roles": self._inherited_attr_values("role"),
                "epub_types": self._inherited_attr_values("epub:type"),
                "aria_label": aria_label,
                "narration_kind": narration_kind or inherited_narration_kind,
                "element_index": self.block_element_count,
            }
            if id_val:
                block_info["nested_ids"].append(id_val)

            self.block_stack.append(block_info)
            self.pending_ids = []

            self.current_block_tag = tag
            self.current_block_id = id_val
            self.current_block_classes = block_info["classes"]
            self.current_block_nested_ids = block_info["nested_ids"]
            self.current_block_role = block_info["role"]
            self.current_block_epub_type = block_info["epub_type"]
            self.current_block_roles = block_info["roles"]
            self.current_block_epub_types = block_info["epub_types"]
            self.current_block_aria_label = block_info["aria_label"]
            self.current_block_narration_kind = block_info["narration_kind"]
            self.current_parts = []
        else:
            # If we are not in a block, store the ID in pending
            if id_val:
                if self.current_block_tag is not None:
                    self.current_block_nested_ids.append(id_val)
                else:
                    self.pending_ids.append(id_val)

        # Anchor tag start
        if tag == "a" and href_val:
            # We are entering an anchor
            anchor_info = {
                "href": href_val,
                "id": id_val,
                "class": class_val,
                "epub_type": epub_type,
                "role": role_val,
                "raised": any(item[0] == "sup" for item in self.tag_stack),
                "accumulator": [],
            }
            self.anchor_stack.append(anchor_info)
        elif tag == "sup" and self.anchor_stack:
            self.anchor_stack[-1]["raised"] = True

    def handle_data(self, data):
        if any(
            tag_name.lower() in {"rt", "rp", "rtc"} for tag_name, _, _, _, _, _ in self.tag_stack
        ):
            return

        # Suppress an inline page label, but retain prose inside a pagebreak
        # wrapper. Some commercial EPUBs put a complete chapter inside
        # ``<div class="pagebreak">…</div>``; treating every descendant as a
        # page number silently discards the book.
        page_label_classes = {"pagenum", "pagebreak", "pb"}
        for page_idx, (tag_name, c_val, _, _, _, _) in enumerate(self.tag_stack):
            classes = {c.lower() for c in c_val.split()} if c_val else set()
            if not classes.intersection(page_label_classes):
                continue
            has_structural_descendant = any(
                descendant[0].lower() in BLOCK_TAGS for descendant in self.tag_stack[page_idx + 1 :]
            )
            if has_structural_descendant:
                continue
            # Inline page-number elements remain suppressed. A block carrying
            # a misleading pagebreak class can still contain ordinary prose;
            # suppress it only when the text itself is a standalone page label.
            if tag_name.lower() not in BLOCK_TAGS or PAGE_LABEL_TEXT_RE.match(data):
                return

        if self.current_block_tag is not None:
            if self.anchor_stack:
                # Accumulate text inside the active anchor
                self.anchor_stack[-1]["accumulator"].append(data)
            else:
                # Normal text outside anchors
                if self.current_parts and self.current_parts[-1]["type"] == "text":
                    self.current_parts[-1]["content"] += data
                else:
                    self.current_parts.append({"type": "text", "content": data})

    def handle_endtag(self, tag):
        # Anchor tag end
        if tag == "a" and self.anchor_stack:
            anchor_info = self.anchor_stack.pop()
            anchor_content = "".join(anchor_info["accumulator"])

            # Add the anchor as a part
            self.current_parts.append(
                {
                    "type": "anchor",
                    "href": anchor_info["href"],
                    "id": anchor_info["id"],
                    "class": anchor_info["class"],
                    "epub_type": anchor_info["epub_type"],
                    "role": anchor_info["role"],
                    "raised": anchor_info["raised"],
                    "content": anchor_content,
                }
            )

        # Block tag end
        if tag in BLOCK_TAGS:
            tag_index = -1
            for idx in range(len(self.block_stack) - 1, -1, -1):
                if self.block_stack[idx]["tag"] == tag:
                    tag_index = idx
                    break

            if tag_index != -1:
                self._close_current_block()
                self.block_stack = self.block_stack[:tag_index]
                if self.block_stack:
                    parent = self.block_stack[-1]
                    self.current_block_tag = parent["tag"]
                    self.current_block_id = parent["id"]
                    self.current_block_classes = parent["classes"]
                    self.current_block_nested_ids = parent["nested_ids"]
                    self.current_block_role = parent["role"]
                    self.current_block_epub_type = parent["epub_type"]
                    self.current_block_roles = parent["roles"]
                    self.current_block_epub_types = parent["epub_types"]
                    self.current_block_aria_label = parent["aria_label"]
                    self.current_block_narration_kind = parent["narration_kind"]
                    self.current_parts = []
                else:
                    self.current_block_tag = None
                    self.current_parts = []

        if self.tag_stack:
            self.tag_stack.pop()

    def _close_current_block(self):
        if self.current_block_tag is None:
            return

        # Normalize and construct plain text of the block
        parts_clean = []
        for p in self.current_parts:
            if p["type"] == "text":
                content = p["content"]
                if content:
                    parts_clean.append(p)
            else:
                parts_clean.append(p)

        # Collapse whitespaces inside each part
        for p in parts_clean:
            p["content"] = re.sub(r"\s+", " ", p["content"])

        # Build plain text representation
        plain_text = re.sub(r"\s+", " ", "".join(p["content"] for p in parts_clean)).strip()

        # Only save block if it contains actual content or has anchors/ids
        if (
            plain_text
            or self.current_block_id
            or self.current_block_nested_ids
            or any(p["type"] == "anchor" for p in parts_clean)
        ):
            block_idx = len(self.blocks)
            block = {
                "tag": self.current_block_tag,
                "id": self.current_block_id,
                "nested_ids": list(dict.fromkeys(self.current_block_nested_ids)),
                "element_path": tuple(item["element_index"] for item in self.block_stack),
                "classes": self.current_block_classes,
                "role": self.current_block_role,
                "epub_type": self.current_block_epub_type,
                "roles": self.current_block_roles,
                "epub_types": self.current_block_epub_types,
                "aria_label": self.current_block_aria_label,
                "narration_kind": self.current_block_narration_kind,
                "parts": parts_clean,
                "text": plain_text,
                "href": self.href,
                "block_index": block_idx,
            }
            self.blocks.append(block)

            # Map ID to block index
            if self.current_block_id:
                self.ids.setdefault(self.current_block_id, block_idx)
            for nid in self.current_block_nested_ids:
                self.ids.setdefault(nid, block_idx)
            # IDs identify their source position. A resumed outer container
            # must not attach already-emitted inline anchors to later blocks.
            if self.block_stack:
                self.block_stack[-1]["nested_ids"] = []

        # Reset current block state
        self.current_block_tag = None
        self.current_parts = []
        self.current_block_role = ""
        self.current_block_epub_type = ""
        self.current_block_roles = []
        self.current_block_epub_types = []
        self.current_block_aria_label = ""
        self.current_block_narration_kind = ""

    def _inherited_attr_values(self, attr_name: str) -> list[str]:
        values = []
        stack_index = {"role": 3, "epub:type": 4}[attr_name]
        for stack_item in self.tag_stack:
            raw_value = stack_item[stack_index]
            if not raw_value:
                continue
            values.extend(str(raw_value).split())
        return values

    def close(self):
        # Force closing any open blocks
        self._close_current_block()
        super().close()


def parse_single_document(
    z: zipfile.ZipFile,
    opf_dir: str,
    rel_path: str,
    *,
    epub_table_mode: str | None = None,
    epub_image_mode: str | None = None,
    language: str = "en",
) -> dict:
    """Parses a single HTML document from the EPUB zip and returns its structural dict."""
    zip_path = os.path.normpath(os.path.join(opf_dir, rel_path)).replace("\\", "/")

    # Try case-insensitive zip file name lookup
    zip_match = None
    for name in z.namelist():
        if name.lower() == zip_path.lower():
            zip_match = name
            break

    if not zip_match:
        if zip_path in z.namelist():
            zip_match = zip_path
        else:
            return {"size": 0, "blocks": [], "ids": {}, "classes": {}, "error": "Missing zip file"}

    try:
        html_data = z.read(zip_match).decode("utf-8", errors="ignore")
        # Remove comments to avoid parser confusion
        html_data = re.sub(r"<!--.*?-->", "", html_data, flags=re.DOTALL)
    except (KeyError, OSError, RuntimeError, UnicodeError) as error:
        return {
            "size": 0,
            "blocks": [],
            "ids": {},
            "classes": {},
            "error": str(error),
        }

    if epub_table_mode is not None or epub_image_mode is not None:
        from ..epub_narration import prepare_narration_html

        html_data = prepare_narration_html(
            html_data,
            table_mode="headers" if epub_table_mode is None else epub_table_mode,
            image_mode="descriptions" if epub_image_mode is None else epub_image_mode,
            language=language,
        )
    parser = EPUBHTMLParser(rel_path)
    parse_error = None
    try:
        parser.feed(html_data)
        parser.close()
    except Exception as error:  # noqa: BLE001 - isolate one malformed EPUB resource
        parse_error = str(error)

    return {
        "size": len(html_data),
        "blocks": parser.blocks,
        "ids": parser.ids,
        "classes": dict(parser.classes),
        "error": parse_error,
    }


def unpack_epub_structure(
    epub_path: str,
    *,
    epub_table_mode: str | None = None,
    epub_image_mode: str | None = None,
) -> dict:
    """Unpacks EPUB structure, returning metadata, manifest, ordered spine and parsed docs."""
    if epub_table_mode is not None or epub_image_mode is not None:
        from ..epub_narration import validate_narration_modes

        validate_narration_modes(
            "headers" if epub_table_mode is None else epub_table_mode,
            "descriptions" if epub_image_mode is None else epub_image_mode,
        )
    if not os.path.exists(epub_path):
        raise FileNotFoundError(f"EPUB file not found at: {epub_path}")

    with EpubArchive(epub_path) as z:
        if "META-INF/container.xml" not in z.namelist():
            raise ValueError("Corrupted EPUB: Missing container.xml")

        container_data = z.read("META-INF/container.xml")
        root = ET.fromstring(container_data)
        rootfile = find_elem(root, "rootfile")
        if rootfile is None or "full-path" not in rootfile.attrib:
            raise ValueError("Corrupted EPUB: Missing full-path in container.xml")

        opf_path = rootfile.attrib["full-path"]
        opf_dir = os.path.dirname(opf_path)

        if opf_path not in z.namelist():
            raise ValueError(f"Corrupted EPUB: Missing OPF file at {opf_path}")

        opf_data = z.read(opf_path)
        opf_root = ET.fromstring(opf_data)

        # Extract metadata
        metadata = {}
        meta_elem = find_elem(opf_root, "metadata")
        if meta_elem is not None:
            for elem in meta_elem:
                tag = elem.tag.split("}")[-1]
                if tag in ["title", "creator", "publisher", "language"]:
                    metadata[tag] = elem.text or ""

        # Extract manifest
        manifest = {}
        manifest_elem = find_elem(opf_root, "manifest")
        if manifest_elem is not None:
            for item in find_all_elems(manifest_elem, "item"):
                item_id = item.attrib.get("id")
                href = item.attrib.get("href")
                media_type = item.attrib.get("media-type")
                if item_id and href:
                    manifest[item_id] = {
                        "href": urllib.parse.unquote(href),
                        "media_type": media_type,
                        "properties": item.attrib.get("properties", "").split(),
                    }

        # Extract spine
        spine_items = []
        spine_elem = find_elem(opf_root, "spine")
        if spine_elem is not None:
            for itemref in find_all_elems(spine_elem, "itemref"):
                idref = itemref.attrib.get("idref")
                linear = itemref.attrib.get("linear", "yes")
                if idref in manifest:
                    spine_items.append(
                        {
                            "id": idref,
                            "href": manifest[idref]["href"],
                            "media_type": manifest[idref]["media_type"],
                            "properties": manifest[idref].get("properties", []),
                            "linear": linear,
                        }
                    )

        # Parse document structures
        parsed_docs = {}
        for item in spine_items:
            href = item["href"]
            if not item["media_type"] or "html" not in item["media_type"].lower():
                continue
            doc_struct = parse_single_document(
                z,
                opf_dir,
                href,
                epub_table_mode=epub_table_mode,
                epub_image_mode=epub_image_mode,
                language=metadata.get("language", "en"),
            )
            parsed_docs[href] = doc_struct

        # Parse NCX TOC mapping if available
        ncx_toc = {}
        ncx_href = None
        for _item_id, item in manifest.items():
            if item.get("media_type") == "application/x-dtbncx+xml":
                ncx_href = item["href"]
                break
        if ncx_href:
            ncx_zip_path = os.path.normpath(os.path.join(opf_dir, ncx_href)).replace("\\", "/")
            ncx_match = None
            for name in z.namelist():
                if name.lower() == ncx_zip_path.lower():
                    ncx_match = name
                    break
            if ncx_match:
                try:
                    ncx_data = z.read(ncx_match)
                    ncx_root = ET.fromstring(ncx_data)
                    ncx_dir = os.path.dirname(ncx_href)

                    def parse_navpoint(elem):
                        src_elem = find_elem(elem, "content")
                        label_elem = find_elem(elem, "text")
                        if src_elem is not None and "src" in src_elem.attrib:
                            src = urllib.parse.unquote(src_elem.attrib["src"])
                            title = ""
                            if label_elem is not None:
                                title = (label_elem.text or "").strip()
                            if src and title:
                                resolved_href = os.path.normpath(
                                    os.path.join(ncx_dir, src)
                                ).replace("\\", "/")
                                ncx_toc[resolved_href] = title
                        for child in elem:
                            if child.tag.split("}")[-1] == "navPoint":
                                parse_navpoint(child)

                    for nav_point in find_all_elems(ncx_root, "navPoint"):
                        parse_navpoint(nav_point)
                except EpubTooLarge:
                    raise
                except (ET.ParseError, KeyError, OSError, UnicodeError, ValueError):
                    pass

        # EPUB 3 names its navigation document in the manifest with the 'nav'
        # property. It is often outside the spine, so parse it explicitly and
        # let build_global_toc_map read its links (skipping page lists and
        # landmarks).
        nav_hrefs: list[str] = []
        for _item_id, item in manifest.items():
            properties = item.get("properties") or []
            if isinstance(properties, str):
                properties = properties.split()
            if "nav" not in properties:
                continue
            nav_href = item["href"]
            parsed_docs[nav_href] = parse_single_document(
                z,
                opf_dir,
                nav_href,
                epub_table_mode=epub_table_mode,
                epub_image_mode=epub_image_mode,
                language=metadata.get("language", "en"),
            )
            nav_hrefs.append(nav_href)
            break

        return {
            "metadata": metadata,
            "spine": spine_items,
            "parsed_documents": parsed_docs,
            "ncx_toc": ncx_toc,
            "nav_hrefs": nav_hrefs,
        }
