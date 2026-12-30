"""Read text and caption files in the encoding they were saved in."""

from __future__ import annotations

import re
import unicodedata
from codecs import getincrementaldecoder
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path

from charset_normalizer import from_bytes

TEXT_SOURCE_SUFFIXES = frozenset({".txt", ".md", ".srt", ".vtt"})

# Windows code pages and ISO sets in order of how usual they are. When two
# pages give the same text, the earlier name wins (cp1252 before cp1256).
SINGLE_BYTE_ENCODINGS = (
    "cp1250",
    "cp1252",
    "cp1251",
    "cp1253",
    "cp1254",
    "cp1255",
    "cp1256",
    "cp1257",
    "iso8859_2",
    "koi8_u",
    "iso8859_5",
    "cp866",
    "cp850",
)
MULTI_BYTE_ENCODINGS = frozenset(
    {
        "cp932",
        "shift_jis",
        "shift_jis_2004",
        "euc_jp",
        "euc_jis_2004",
        "euc_jisx0213",
        "gb18030",
        "gbk",
        "gb2312",
        "big5",
        "big5hkscs",
        "cp950",
        "cp949",
        "euc_kr",
        "johab",
        "iso2022_jp",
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
# The characters most used in Chinese (both scripts) and Korean writing, and the
# punctuation of Chinese and Japanese. Japanese is known by its kana as well.
_EVERYDAY_CJK = frozenset(
    "的一是在不了有和人这中大为上个国我以要他时来用们生到作地于出就分对成会可主发年动"
    "同工也能下过子说产种面而方后多定行学法所民得经十三之进着等部度家电力里如水化高自"
    "二理起小物现实量都两体制机当使点从业本去把性好应开它合还因由其些然前外天政四日那"
    "社义事平形相全表间样与关各重新线内数正心反你明看原又么利比或但质气第向道命此变条"
    "只没结解问意建月公无系军很情者最立代想已通并提直题党程展五果料象员革位入常文总次"
    "品式活设及管特件长求老头基资边流路级少图山统接知较将组见计别她手角期根论运农指几"
    "九区强放决西被干做必战先回则任取据处队南给色光门即保治北造百规热领七海口东导器压"
    "志世金增争济阶油思术极交受联什认六共权收证改清己美再采转更单风切打白教速花带安场"
    "身车例真务具万每目至达走积示议声报斗完类八离华名确才科张信马节话米整空元况今集温"
    "传土许步群广石记需段研界拉林律叫且究观越织装影算低持音众书布复容儿须际商非验连断"
    "深难近矿千周委素技备半办青省列习响约支般史感劳便团往酸历市克何除消构府称太准精值"
    "号率族维划选标写存候毛亲快效斯院查江型眼王按格养易置派层片始却专状育厂京识适属圆"
    "包火住调满县局照参红细引听该铁价严這個國為們來時說對會過發經種麼還進與當點從業開"
    "現實體機應裡後學樣見問間長無關話車東兩樓買氣電頭頂"
    "이다는에하고가지서의기한은사리도자아나일인시대을를수해그어주상정게여거부장내보라"
    "전니로면히스요있습까네세없었했합안오말우마신무님녀들적것럼데만친절녕층째"
    "。、，？！：；「」『』（）《》…・ー"
)
# Real text has at least this share of them among its characters outside ASCII;
# accented or Cyrillic letters read as East Asian ones come out as rare signs.
_EVERYDAY_SHARE = 0.4
_QUOTES = set("’‘“”„–—…«»§°€©®·¿¡•‚‹›´")
_SAMPLE_BYTES = 200_000
# An upload larger than this is checked by its beginning; the job reads the rest.
_UPLOAD_CHECK_BYTES = 8_000_000
# Lead bytes of the everyday part of each national set: the first level, which is
# ordered by sound or strokes, and in Korean every syllable.
_FIRST_LEVELS = (
    ("gb2312", 0xB0, 0xD7),
    ("big5", 0xA4, 0xC6),
    ("shift_jis", 0x88, 0x98),
    ("euc_kr", 0xB0, 0xC8),
)
_VOWELS = frozenset("aeiouyæœøаеёиоуыэюяієαεηιουω")
# U+0085 is a line break.
_HIGH_CONTROL_RE = re.compile("[\x80-\x84\x86-\x9f]")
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


def _reads_as_east_asian(text: str, raw: bytes) -> bool:
    """Whether a multibyte decoding looks like Chinese, Japanese or Korean."""
    signs = [char for char in text[:_SAMPLE_BYTES] if not char.isascii() and not char.isspace()]
    everyday = sum(char in _EVERYDAY_CJK or "\u3041" <= char <= "\u30fa" for char in signs)
    if everyday >= len(signs) * _EVERYDAY_SHARE:
        return True
    # A caption of a word or two: common signs, and nonsense in a European page.
    if not all(_is_common_sign(char) for char in signs):
        return False
    chosen = _choose_code_page(raw[:_SAMPLE_BYTES])
    return chosen is None or not _reads_as_words(chosen[1], chosen[0])


@lru_cache(maxsize=8192)
def _is_common_sign(char: str) -> bool:
    if char in _EVERYDAY_CJK or "\u3041" <= char <= "\u30fa":
        return True
    for encoding, first, last in _FIRST_LEVELS:
        try:
            code = char.encode(encoding)
        except UnicodeEncodeError:
            continue
        if len(code) == 2 and first <= code[0] <= last:
            return True
    return False


def _reads_as_words(text: str, encoding: str) -> bool:
    """Whether a single-byte decoding could be words: usual signs, and vowels in them."""
    if _oddness(text, encoding):
        return False
    for word in _WORD_RE.findall(text):
        letters = unicodedata.normalize("NFD", word.lower())
        if len(word) >= 3 and not word.isascii() and _VOWELS.isdisjoint(letters):
            # Hebrew and Arabic write no vowels.
            return "\u0590" <= word[0] <= "\u06ff"
    return True


def _script_mixes(text: str) -> int:
    """Count words that mix writing systems, a sign of a wrong code page."""
    mixed = 0
    for word in _WORD_RE.findall(text):
        scripts = {unicodedata.name(char, "?").split()[0] for char in word}
        scripts = {
            "CJK"
            if name
            in {
                "HIRAGANA",
                "KATAKANA",
                "CJK",
                "HANGUL",
                "KATAKANA-HIRAGANA",
                "FULLWIDTH",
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
    rows: list[tuple[int, str, int]] = []
    for encoding in ("utf-8", *SINGLE_BYTE_ENCODINGS):
        whole = raw.decode(encoding, errors="replace")
        damaged = whole.count("\ufffd")
        if not _plausible_text(whole):
            continue
        score = _oddness(whole[:_SAMPLE_BYTES], encoding) + 10 * damaged
        rows.append((score, encoding, damaged))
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

    def rank(row: tuple[int, str, int]) -> tuple[float, bool, int]:
        _score, encoding, _damaged = row
        usual = (
            -SINGLE_BYTE_ENCODINGS.index(encoding) if encoding in SINGLE_BYTE_ENCODINGS else -1000
        )
        return (coherences.get(encoding, 0.0), encoding == "utf-8", usual)

    _score, encoding, damaged = max(candidates, key=rank)
    # Decoded again rather than kept: fourteen readings of a book are a lot of memory.
    return encoding, raw.decode(encoding, errors="replace"), damaged


# What a file may begin with to say its encoding, the longer ones first.
_MARKS = (
    (b"\xef\xbb\xbf", "utf-8-sig"),
    (b"\xff\xfe\x00\x00", "utf-32"),
    (b"\x00\x00\xfe\xff", "utf-32"),
    (b"\xff\xfe", "utf-16"),
    (b"\xfe\xff", "utf-16"),
)


def _whole_characters(raw: bytes) -> bytes:
    """The beginning of a file, cut after its last line break and never inside a character."""
    encoding = next((name for mark, name in _MARKS if raw.startswith(mark)), "")
    width = {"utf-32": 4, "utf-16": 2}.get(encoding, 1)
    raw = raw[: len(raw) - len(raw) % width]
    end = raw.rfind(b"\n") + 1
    if end:
        return raw[: end + -end % width]
    # One long line may end inside a letter of several bytes, which is left out.
    # A mark names the encoding, so damage earlier on cannot change the choice
    # and must not keep the cut letter in. Without one, only a strict reading
    # tells the encodings apart.
    errors = "replace" if encoding else "strict"
    for name in (encoding,) if encoding else ("utf-8", *sorted(MULTI_BYTE_ENCODINGS)):
        decoder = getincrementaldecoder(name)(errors)
        try:
            decoder.decode(raw)
        except UnicodeDecodeError:
            continue
        return raw[: len(raw) - len(decoder.getstate()[0])]
    return raw


def decode_text_bytes(raw: bytes, filename: str = "the file") -> TextRead:
    """Decode text bytes by BOM, strict UTF-8, charset_normalizer or code page.

    A file nobody can read is refused with a sentence telling the person to
    save it as UTF-8, rather than a codec traceback or garbled narration.
    """
    for bom, encoding in _MARKS:
        if raw.startswith(bom):
            text = raw.decode(encoding, errors="replace")
            damaged = text.count("\ufffd") - raw.decode(encoding, errors="ignore").count("\ufffd")
            # Control codes above ASCII beside damage mean this is no text.
            if (
                _plausible_text(text)
                and _few_damaged(text, damaged)
                and not _HIGH_CONTROL_RE.search(text)
            ):
                return TextRead(text, encoding, False, damaged)
            raise _unreadable(filename)
    try:
        return TextRead(raw.decode("utf-8"), "utf-8", False)
    except UnicodeDecodeError:
        pass
    best = from_bytes(raw).best()
    if best is not None and best.encoding in MULTI_BYTE_ENCODINGS:
        text = str(best)
        # A few bytes of a European code page also pass for a multibyte one.
        if _plausible_text(text) and _reads_as_east_asian(text, raw):
            return TextRead(text, str(best.encoding), True)
    chosen = _choose_code_page(raw)
    if chosen is not None:
        encoding, text, damaged = chosen
        if _few_damaged(text, damaged):
            return TextRead(
                text,
                encoding,
                guessed=encoding not in {"utf-8", "utf-8-sig", "utf-16", "utf-32"},
                damaged=damaged,
            )
    raise _unreadable(filename)


def _few_damaged(text: str, damaged: int) -> bool:
    """At most one character in a thousand, and always a single bad byte."""
    return damaged <= max(1, len(text) // 1000)


def _unreadable(filename: str) -> ValueError:
    return ValueError(f"Pandrator could not read {filename}. Save the file as UTF-8 and try again.")


def read_text_file(path: str | Path) -> TextRead:
    """Read a text or caption file in whatever encoding it was saved in.

    Line ends of every system become plain ones, as in Python's own reading of text.
    """
    source = Path(path)
    read = decode_text_bytes(source.read_bytes(), source.name)
    return replace(read, text=read.text.replace("\r\n", "\n").replace("\r", "\n"))


def validate_text_source(path: str | Path, name: str) -> TextRead:
    """Refuse an unreadable text or caption file before a job is started.

    ``name`` is the file's own name: an upload waits under a temporary one. A very
    large file is judged by its beginning, up to a line break.
    """
    if Path(name).suffix.lower() not in TEXT_SOURCE_SUFFIXES:
        return TextRead("", "utf-8", False)
    with Path(path).open("rb") as stream:
        raw = stream.read(_UPLOAD_CHECK_BYTES + 1)
    if len(raw) > _UPLOAD_CHECK_BYTES:
        raw = _whole_characters(raw)
    return decode_text_bytes(raw, name)
