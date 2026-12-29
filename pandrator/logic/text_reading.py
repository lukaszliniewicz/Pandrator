"""Read text and caption files in the encoding they were saved in."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from charset_normalizer import from_bytes

TEXT_SOURCE_SUFFIXES = frozenset({".txt", ".md", ".srt", ".vtt"})

# Windows code pages and ISO sets in order of how usual they are. When two
# pages give the same text, the earlier name wins (cp1252 before cp1256).
SINGLE_BYTE_ENCODINGS = (
    "cp1250", "cp1252", "cp1251", "cp1253", "cp1254", "cp1255", "cp1256", "cp1257",
    "iso8859_2", "koi8_u", "iso8859_5", "cp866", "cp850",
)
MULTI_BYTE_ENCODINGS = frozenset(
    {
        "cp932", "shift_jis", "shift_jis_2004", "euc_jp", "euc_jis_2004",
        "euc_jisx0213", "gb18030", "gbk", "gb2312", "big5", "big5hkscs",
        "cp950", "cp949", "euc_kr", "johab", "iso2022_jp",
    }
)
_OWN_LETTERS = {
    "cp1250": "áéíóúýčďěňřšťůžąćęłńśźżőűöüäßôîâăşţđëç",
    "iso8859_2": "áéíóúýčďěňřšťůžąćęłńśźżőűöüäßôîâăşţđëç",
    "cp1252": "àáâäãåæçèéêëìíîïñòóôöõøùúûüÿœßªº",
    "cp850": "àáâäãåæçèéêëìíîïñòóôöõøùúûüßªº",
    "cp1254": "ğışçöüâîûé",
    "cp1257": "ąčęėįšųūžāēģīķļņõäöü",
}
_QUOTES = set("’‘“”„–—…«»§°€©®·¿¡•‚‹›´")
_SAMPLE_BYTES = 200_000
_WORD_RE = re.compile(r"[^\W\d_]+", re.UNICODE)
_FOREIGN_SIGN_RE = re.compile(
    r"(?<=[^\W\d_])[^\w\s'’‘\-.,;:!?)\]»”“\"/…–—*_·(&@+\u0590-\u06ff](?=[^\W\d_])"
)


@dataclass(frozen=True)
class TextRead:
    """Text decoded from a file, with the encoding actually used."""

    text: str
    encoding: str
    guessed: bool
    damaged: int = 0

    @property
    def report(self) -> dict[str, str | bool | int]:
        """The import report entry naming a guessed or damaged encoding."""
        if not self.guessed and not self.damaged:
            return {}
        return {
            "text_encoding": self.encoding,
            "text_encoding_guessed": self.guessed,
            **({"text_encoding_damaged": self.damaged} if self.damaged else {}),
        }


def _plausible_text(text: str) -> bool:
    """Whether decoded bytes look like text rather than arbitrary binary data."""
    if not text or "\x00" in text:
        return False
    bad = sum(1 for char in text if ord(char) < 32 and char not in "\n\r\t\f\v")
    return bad == 0


def _script_mixes(text: str) -> int:
    """Count words that mix writing systems, a sign of a wrong code page."""
    mixed = 0
    for word in _WORD_RE.findall(text):
        scripts = {
            unicodedata.name(char, "?").split()[0] for char in word
        }
        scripts = {
            "CJK"
            if name
            in {
                "HIRAGANA", "KATAKANA", "CJK", "HANGUL",
                "KATAKANA-HIRAGANA", "FULLWIDTH",
            }
            else name
            for name in scripts
        }
        if len(scripts) > 1:
            mixed += 1
    return mixed


def _weird_case(text: str) -> int:
    """Count capitals inside words and signs between letters."""
    inside = sum(
        1
        for word in _WORD_RE.findall(text)
        for first, second in zip(word, word[1:], strict=False)
        if first.islower() and second.isupper()
    )
    return 3 * inside + 3 * len(_FOREIGN_SIGN_RE.findall(text))


def _oddness(text: str, encoding: str, damaged: int = 0) -> int:
    """Score how unlikely a decoded single-byte page is to be the real one."""
    oddities = _weird_case(text) + 10 * damaged
    own = set(_OWN_LETTERS.get(encoding, ""))
    for char in text:
        if char.isascii() or char in _QUOTES or char in {"\xa0", "\xad"}:
            continue
        codepoint = ord(char)
        if 0x80 <= codepoint <= 0x9F:
            oddities += 10
        elif encoding in _OWN_LETTERS:
            if char.lower() not in own:
                oddities += 1
        elif not char.isalpha() and not ("\u0590" <= char <= "\u06ff"):
            oddities += 1
    if encoding in _OWN_LETTERS:
        for word in _WORD_RE.findall(text):
            if len(word) >= 3 and sum(not char.isascii() for char in word) > len(word) * 0.6:
                oddities += 3
    return oddities + 5 * _script_mixes(text)


def _choose_code_page(raw: bytes) -> tuple[str, str, int] | None:
    """Choose among UTF-8 and the single-byte pages using oddness.

    Every candidate decodes the whole file, with replacement for bytes it does
    not know, so the returned text is never a truncated sample. Each U+FFFD
    costs ten points; coherence only breaks a tie between equally odd pages.
    """
    rows: list[tuple[int, str, str, int]] = []
    for encoding in ("utf-8", *SINGLE_BYTE_ENCODINGS):
        whole = raw.decode(encoding, errors="replace")
        damaged = whole.count("\ufffd")
        if not _plausible_text(whole):
            continue
        score = _oddness(whole[:_SAMPLE_BYTES], encoding) + 10 * damaged
        rows.append((score, encoding, whole, damaged))
    if not rows:
        return None
    lowest = min(row[0] for row in rows)
    candidates = [row for row in rows if row[0] == lowest]
    coherences: dict[str, float] = {}
    tied_pages = [row[1] for row in candidates if row[1] in SINGLE_BYTE_ENCODINGS]
    if len(tied_pages) > 1:
        coherences = {
            match.encoding: float(match.coherence)
            for match in from_bytes(raw[:_SAMPLE_BYTES], cp_isolation=tied_pages)
        }

    def rank(row: tuple[int, str, str, int]) -> tuple[float, bool, int]:
        _score, encoding, _text, _damaged = row
        usual = (
            -SINGLE_BYTE_ENCODINGS.index(encoding)
            if encoding in SINGLE_BYTE_ENCODINGS
            else -1000
        )
        return (coherences.get(encoding, 0.0), encoding == "utf-8", usual)

    _score, encoding, text, damaged = max(candidates, key=rank)
    return encoding, text, damaged


def decode_text_bytes(raw: bytes, filename: str = "the file") -> TextRead:
    """Decode text bytes by BOM, strict UTF-8, charset_normalizer or code page.

    A file nobody can read is refused with a sentence telling the person to
    save it as UTF-8, rather than a codec traceback or garbled narration.
    """
    for bom, encoding in (
        (b"\xef\xbb\xbf", "utf-8-sig"),
        (b"\xff\xfe\x00\x00", "utf-32"),
        (b"\x00\x00\xfe\xff", "utf-32"),
        (b"\xff\xfe", "utf-16"),
        (b"\xfe\xff", "utf-16"),
    ):
        if raw.startswith(bom):
            try:
                return TextRead(raw.decode(encoding), encoding, False)
            except UnicodeDecodeError:
                break
    try:
        return TextRead(raw.decode("utf-8"), "utf-8", False)
    except UnicodeDecodeError:
        pass
    best = from_bytes(raw).best()
    if best is not None and best.encoding in MULTI_BYTE_ENCODINGS:
        text = str(best)
        if _plausible_text(text):
            return TextRead(text, str(best.encoding), True)
    chosen = _choose_code_page(raw)
    if chosen is not None:
        encoding, text, damaged = chosen
        # At most one character in a thousand may be damaged, with at least
        # one allowed for a single bad byte in an otherwise readable file.
        if damaged <= max(1, len(text) // 1000):
            return TextRead(
                text,
                encoding,
                guessed=encoding not in {"utf-8", "utf-8-sig", "utf-16", "utf-32"},
                damaged=damaged,
            )
    raise ValueError(
        f"Pandrator could not read {filename}. Save the file as UTF-8 and try again."
    )


def read_text_file(path: str | Path) -> TextRead:
    """Read a text or caption file in whatever encoding it was saved in."""
    source = Path(path)
    return decode_text_bytes(source.read_bytes(), source.name)


def validate_text_source(path: str | Path) -> TextRead:
    """Refuse an unreadable text or caption file before a job is started."""
    source = Path(path)
    if source.suffix.lower() not in TEXT_SOURCE_SUFFIXES:
        return TextRead("", "utf-8", False)
    return read_text_file(source)
