"""Title, authors, language and cover of an EPUB, read from its package file."""

from __future__ import annotations

import io
import posixpath
import re
import zipfile
import zlib
from dataclasses import dataclass
from urllib.parse import unquote
from xml.etree import ElementTree

from PIL import Image

_CONTAINER = "{urn:oasis:names:tc:opendocument:xmlns:container}"
_DC = "{http://purl.org/dc/elements/1.1/}"
_OPF = "{http://www.idpf.org/2007/opf}"

# A book is somebody's file: an entry can unpack to far more than its size.
_TEXT_LIMIT = 8 * 1024 * 1024
_COVER_LIMIT = 20 * 1024 * 1024
_COVER_PIXELS = 40_000_000
# An entry that is missing, too large or does not unpack.
_UNREADABLE = (KeyError, ValueError, OSError, EOFError, zipfile.BadZipFile, zlib.error)
_COVER_SUFFIXES = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp", "GIF": ".gif"}

_IMAGE_IN_PAGE = re.compile(
    r"""<(?:img|image)\b[^>]*?\b(?:src|href)\s*=\s*["']([^"']+)["']""", re.IGNORECASE
)


@dataclass(frozen=True)
class EpubDetails:
    title: str = ""
    author: str = ""
    language: str = ""
    cover: bytes | None = None
    cover_suffix: str = ""


@dataclass(frozen=True)
class _Item:
    path: str
    is_image: bool
    properties: frozenset[str]


def _words(value: str | None) -> str:
    return " ".join(str(value or "").split())


def _path(folder: str, address: str | None) -> str:
    """The name of an entry that a file in ``folder`` names by its address."""
    plain = unquote(str(address or "").partition("#")[0]).replace("\\", "/")
    return posixpath.normpath(posixpath.join(folder, plain)) if plain else ""


def _authors(metadata: ElementTree.Element) -> str:
    """Everybody who wrote the book, without its illustrators and translators."""
    roles = {
        str(meta.get("refines") or "").lstrip("#"): _words(meta.text).lower()
        for meta in metadata.iter(f"{_OPF}meta")
        if meta.get("property") == "role"
    }
    names = []
    for creator in metadata.iter(f"{_DC}creator"):
        role = _words(creator.get(f"{_OPF}role")).lower() or roles.get(str(creator.get("id") or ""), "")
        name = _words(creator.text)
        if name and role in {"", "aut"} and name not in names:
            names.append(name)
    return ", ".join(names)


class _Package:
    def __init__(self, archive: zipfile.ZipFile) -> None:
        self.archive = archive
        container = ElementTree.fromstring(self.read("META-INF/container.xml", _TEXT_LIMIT))
        root = container.find(f".//{_CONTAINER}rootfile")
        self.file = str(root.get("full-path") or "") if root is not None else ""
        self.folder = posixpath.dirname(self.file)
        self.root = ElementTree.fromstring(self.read(self.file, _TEXT_LIMIT))
        self.items: dict[str, _Item] = {}
        for item in self.root.iterfind(f"{_OPF}manifest/{_OPF}item"):
            self.items[str(item.get("id") or "")] = _Item(
                path=_path(self.folder, item.get("href")),
                is_image=str(item.get("media-type") or "").startswith("image/"),
                properties=frozenset(str(item.get("properties") or "").split()),
            )

    def read(self, name: str, limit: int) -> bytes:
        with self.archive.open(name) as entry:
            content = entry.read(limit + 1)
        if len(content) > limit:
            raise ValueError(f"{name} is larger than expected.")
        return content

    def images_in(self, page: str) -> list[str]:
        """The pictures a page of the book shows, in their order."""
        try:
            text = self.read(page, _TEXT_LIMIT).decode("utf-8", errors="replace")
        except _UNREADABLE:
            return []
        folder = posixpath.dirname(page)
        return [_path(folder, address) for address in _IMAGE_IN_PAGE.findall(text)]

    def cover_candidates(self) -> list[str]:
        """Where the cover may be, the plainest statement first."""
        found = [item.path for item in self.items.values() if "cover-image" in item.properties]
        for meta in self.root.iterfind(f"{_OPF}metadata/{_OPF}meta"):
            named = self.items.get(str(meta.get("content") or ""))
            if meta.get("name") == "cover" and named is not None:
                found.append(named.path)
        for reference in self.root.iterfind(f"{_OPF}guide/{_OPF}reference"):
            if str(reference.get("type") or "").lower() == "cover":
                found += self.images_in(_path(self.folder, reference.get("href")))[:1]
        first = self.root.find(f"{_OPF}spine/{_OPF}itemref")
        page = self.items.get(str(first.get("idref") or "")) if first is not None else None
        if page is not None:
            found += self.images_in(page.path)[:1]
        for key, item in self.items.items():
            stem = posixpath.splitext(posixpath.basename(item.path))[0]
            if item.is_image and "cover" in {stem.lower(), key.lower()}:
                found.append(item.path)
        return list(dict.fromkeys(found))

    def cover(self) -> tuple[bytes | None, str]:
        """The first candidate that is a picture of a sensible size."""
        for name in self.cover_candidates():
            try:
                content = self.read(name, _COVER_LIMIT)
                with Image.open(io.BytesIO(content)) as image:
                    suffix = _COVER_SUFFIXES.get(str(image.format))
                    width, height = image.size
                    if suffix is None or width * height > _COVER_PIXELS:
                        continue
                    image.load()
                return content, suffix
            except (*_UNREADABLE, SyntaxError, Image.DecompressionBombError):
                # Named and missing, damaged, or no picture at all.
                continue
        return None, ""


def read_epub_details(epub_path: str) -> EpubDetails:
    """Read the package alone. Raises when it cannot be read at all."""
    with zipfile.ZipFile(epub_path) as archive:
        package = _Package(archive)
        metadata = package.root.find(f"{_OPF}metadata")
        if metadata is None:
            return EpubDetails()
        cover, suffix = package.cover()

        def first(name: str) -> str:
            return next((_words(item.text) for item in metadata.iter(f"{_DC}{name}") if _words(item.text)), "")

        return EpubDetails(
            title=first("title"),
            author=_authors(metadata),
            language=first("language"),
            cover=cover,
            cover_suffix=suffix,
        )
