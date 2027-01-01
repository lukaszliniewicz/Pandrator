from __future__ import annotations

import collections
import os
import re
from collections.abc import Callable
from typing import Any, TypedDict
from urllib.parse import unquote

from ..left_out import LeftOut
from .note_content import get_footnote_text_multi_block as get_footnote_text_multi_block
from .note_content import is_marker_only
from .note_targets import NoteDocumentIndex
from .note_targets import normalize_archive_path as _normalize_archive_path

HEADING_TAGS = {"h1", "h2", "h3", "h4", "h5", "h6"}


class _LanguageConfig(TypedDict):
    citation_indicators: str
    exclude_words: set[str]
    chapter_patterns: str
    footnote_anchors: str
    verbs: set[str]
    connectors: set[str]
    max_true_lower_ratio: float
    is_cased: bool


# Centralized configurations for all 13 supported languages
LANGUAGE_REGISTRY: dict[str, _LanguageConfig] = {
    "en": {
        "citation_indicators": r"ibid|op\.\s*cit|loc\.\s*cit|see\s+also|see|cf\.?",
        "exclude_words": {
            "ibid",
            "op.cit",
            "loc.cit",
            "see",
            "cf",
            "p",
            "pp",
            "page",
            "pages",
            "vol",
            "vols",
            "ch",
            "chap",
            "trans",
            "ed",
            "eds",
            "press",
            "univ",
            "journal",
            "sec",
            "section",
        },
        "chapter_patterns": r"chapter|ch|part|section|book|prologue|epilogue|volume|vol",
        "footnote_anchors": r"fn|footnote|note|ref",
        "verbs": {
            "is",
            "are",
            "was",
            "were",
            "be",
            "been",
            "have",
            "has",
            "had",
            "do",
            "does",
            "did",
            "can",
            "could",
            "will",
            "would",
            "should",
        },
        "connectors": {
            "because",
            "although",
            "since",
            "however",
            "therefore",
            "but",
            "which",
            "that",
            "who",
            "whom",
            "whose",
        },
        "max_true_lower_ratio": 0.35,
        "is_cased": True,
    },
    "pl": {
        "citation_indicators": r"tamże|tamze|tam\.?|zob\.?|por\.?|patrz\.?|vide|vid",
        "exclude_words": {
            "tamże",
            "tamze",
            "tam",
            "zob",
            "por",
            "patrz",
            "vide",
            "vid",
            "s",
            "ss",
            "str",
            "t",
            "tom",
            "wyd",
            "przekł",
            "przekl",
            "red",
        },
        "chapter_patterns": r"rozdział|rozdz|część|cz|księga|księgi|wstęp|posłowie|tom|t",
        "footnote_anchors": r"przypis|przyp|prz|przypisy",
        "verbs": {
            "jest",
            "są",
            "był",
            "była",
            "było",
            "byli",
            "być",
            "ma",
            "mają",
            "miał",
            "miała",
            "mieć",
        },
        "connectors": {
            "ponieważ",
            "chociaż",
            "jednak",
            "dlatego",
            "ale",
            "który",
            "która",
            "które",
            "że",
            "bo",
        },
        "max_true_lower_ratio": 0.50,
        "is_cased": True,
    },
    "de": {
        "citation_indicators": r"ebd\.?|vgl\.?|siehe|s\.a\.?|ibid",
        "exclude_words": {
            "ebd",
            "vgl",
            "siehe",
            "ibid",
            "s",
            "seite",
            "seiten",
            "bd",
            "bde",
            "band",
            "kap",
            "kapitel",
        },
        "chapter_patterns": r"kapitel|kap|teil|abschnitt|buch|band|bd|prolog|epilog|vorwort|nachwort",
        "footnote_anchors": r"anm|anmerkung|fussnote|fußnote",
        "verbs": {
            "ist",
            "sind",
            "war",
            "waren",
            "sein",
            "haben",
            "hat",
            "hatte",
            "hatten",
            "wird",
            "werden",
            "wurde",
        },
        "connectors": {
            "weil",
            "obwohl",
            "da",
            "jedoch",
            "deshalb",
            "aber",
            "der",
            "die",
            "das",
            "dass",
        },
        "max_true_lower_ratio": 0.40,
        "is_cased": True,
    },
    "nl": {
        "citation_indicators": r"ibidem|ibid\.?|zie|zie\s+ook|vgl\.?|cf\.?",
        "exclude_words": {
            "ibidem",
            "ibid",
            "zie",
            "vgl",
            "cf",
            "p",
            "pp",
            "pag",
            "deel",
            "vol",
            "uitg",
            "vert",
        },
        "chapter_patterns": r"hoofdstuk|hst|deel|boek|inleiding|nawoord|proloog|epiloog",
        "footnote_anchors": r"voetnoot|note|ref",
        "verbs": {
            "is",
            "zijn",
            "was",
            "waren",
            "hebben",
            "heeft",
            "had",
            "hadden",
            "worden",
            "wordt",
            "werd",
        },
        "connectors": {
            "omdat",
            "hoewel",
            "aangezien",
            "echter",
            "daarom",
            "maar",
            "die",
            "dat",
            "wie",
            "wat",
        },
        "max_true_lower_ratio": 0.50,
        "is_cased": True,
    },
    "es": {
        "citation_indicators": r"ibíd|ibídem|ibid\.?|op\.\s*cit|véase|vease|cf\.?|cfr\.?",
        "exclude_words": {
            "ibíd",
            "ibídem",
            "ibid",
            "op.cit",
            "véase",
            "vease",
            "cf",
            "cfr",
            "p",
            "pp",
            "pág",
            "pag",
            "págs",
            "pags",
            "vol",
            "tomo",
            "t",
            "cap",
            "ed",
            "trad",
        },
        "chapter_patterns": r"capítulo|cap|sección|seccion|parte|libro|prólogo|epílogo|introducción|tomo|t",
        "footnote_anchors": r"nota|ref",
        "verbs": {
            "es",
            "son",
            "era",
            "eran",
            "ser",
            "sido",
            "haber",
            "ha",
            "han",
            "había",
            "habían",
            "hacer",
            "hace",
        },
        "connectors": {
            "porque",
            "aunque",
            "ya\\s+que",
            "sin\\s+embargo",
            "por\\s+lo\\s+tanto",
            "pero",
            "que",
            "quien",
            "el\\s+cual",
        },
        "max_true_lower_ratio": 0.50,
        "is_cased": True,
    },
    "it": {
        "citation_indicators": r"ibid\.?|op\.\s*cit|loc\.\s*cit|vedi|cfr\.?",
        "exclude_words": {
            "ibid",
            "op.cit",
            "loc.cit",
            "vedi",
            "cfr",
            "p",
            "pp",
            "pag",
            "pagg",
            "vol",
            "tomo",
            "t",
            "cap",
            "ed",
            "trad",
        },
        "chapter_patterns": r"capitolo|cap|sezione|parte|libro|prologo|epilogo|introduzione|tomo|t",
        "footnote_anchors": r"nota|ref",
        "verbs": {
            "è",
            "sono",
            "era",
            "erano",
            "essere",
            "stato",
            "avere",
            "ha",
            "hanno",
            "aveva",
            "avevano",
            "fare",
        },
        "connectors": {
            "perché",
            "anche\\s+se",
            "poiché",
            "tuttavia",
            "quindi",
            "ma",
            "che",
            "cui",
            "il\\s+quale",
        },
        "max_true_lower_ratio": 0.50,
        "is_cased": True,
    },
    "fr": {
        "citation_indicators": r"ibid\.?|op\.\s*cit|loc\.\s*cit|voir|voir\s+aussi|cf\.?|sq\.?",
        "exclude_words": {
            "ibid",
            "op.cit",
            "loc.cit",
            "voir",
            "cf",
            "sq",
            "p",
            "pp",
            "page",
            "pages",
            "t",
            "tome",
            "vol",
            "ch",
            "chap",
            "éd",
            "ed",
            "trad",
        },
        "chapter_patterns": r"chapitre|chap|partie|livre|tome|t|volume|vol|prologue|épilogue|préface|avant-propos",
        "footnote_anchors": r"note|ref",
        "verbs": {
            "est",
            "sont",
            "était",
            "étaient",
            "être",
            "été",
            "avoir",
            "a",
            "ont",
            "avait",
            "avaient",
            "faire",
        },
        "connectors": {
            "parce\\s+que",
            "bien\\s+que",
            "puisque",
            "pourtant",
            "donc",
            "mais",
            "qui",
            "que",
            "dont",
            "lequel",
        },
        "max_true_lower_ratio": 0.50,
        "is_cased": True,
    },
    "pt": {
        "citation_indicators": r"ibíd|ibídem|ibid\.?|op\.\s*cit|vide|cf\.?|cfr\.?",
        "exclude_words": {
            "ibíd",
            "ibídem",
            "ibid",
            "op.cit",
            "vide",
            "cf",
            "cfr",
            "p",
            "pp",
            "pág",
            "pag",
            "págs",
            "pags",
            "vol",
            "tomo",
            "t",
            "cap",
            "ed",
            "trad",
        },
        "chapter_patterns": r"capítulo|cap|secção|seção|parte|libro|livro|prólogo|epílogo|introdução|tomo|t",
        "footnote_anchors": r"nota|ref",
        "verbs": {
            "é",
            "são",
            "era",
            "eram",
            "ser",
            "sido",
            "haber",
            "há",
            "hão",
            "havia",
            "haviam",
            "ter",
            "tem",
        },
        "connectors": {
            "porque",
            "embora",
            "já\\s+que",
            "no\\s+entanto",
            "portanto",
            "mas",
            "que",
            "quem",
            "o\\s+qual",
        },
        "max_true_lower_ratio": 0.50,
        "is_cased": True,
    },
    "hu": {
        "citation_indicators": r"uon\.?|uo\.?|ibidem|lásd|vö\.?|cf\.?",
        "exclude_words": {
            "uon",
            "uo",
            "ibidem",
            "lásd",
            "vö",
            "cf",
            "o",
            "old",
            "oldal",
            "köt",
            "kötet",
            "fej",
        },
        "chapter_patterns": r"fejezet|fej|rész|szakasz|kötet|köt|könyv|bevezetés|előszó|utószó",
        "footnote_anchors": r"jegyzet|jegy",
        "verbs": {"van", "volt", "voltak", "lesz", "lesznek", "lenni", "szól", "tartalmaz"},
        "connectors": {
            "mert",
            "bár",
            "mivel",
            "azonban",
            "ezért",
            "de",
            "amely",
            "amelyik",
            "hogy",
        },
        "max_true_lower_ratio": 0.50,
        "is_cased": True,
    },
    "ru": {
        "citation_indicators": r"там\s+же|тамже|см\.?|ср\.?|указ\.\s*соч",
        "exclude_words": {
            "тамже",
            "см",
            "ср",
            "указ",
            "соч",
            "с",
            "стр",
            "т",
            "том",
            "вып",
            "изд",
            "ред",
            "пер",
        },
        "chapter_patterns": r"глава|гл|часть|ч|книга|кн|том|т|пролог|эпилог|введение|предисловие",
        "footnote_anchors": r"prim|primech|primechanie|сноска|прим",
        "verbs": {"является", "являются", "был", "была", "было", "были", "есть", "имеет", "имеют"},
        "connectors": {
            "потому\\s+что",
            "хотя",
            "так\\s+как",
            "однако",
            "поэтому",
            "но",
            "который",
            "которая",
            "которое",
            "что",
        },
        "max_true_lower_ratio": 0.50,
        "is_cased": True,
    },
    "hi": {
        "citation_indicators": r"यथैव|पूर्ववत्|देखें|तुलना",
        "exclude_words": {"यथैव", "पूर्ववत्", "देखें", "तुलना", "पृ", "पृष्ठ", "भाग", "संस्करण"},
        "chapter_patterns": r"अध्याय|भाग|खण्ड|सर्ग|भूमिका|प्रस्तावना",
        "footnote_anchors": r"टिप्पणी|टिप",
        "verbs": {"है", "हैं", "था", "थी", "थे", "होना", "होता", "होते"},
        "connectors": {"क्योंकि", "यद्यपि", "इसलिए", "लेकिन", "जो", "कि"},
        "max_true_lower_ratio": 0.0,
        "is_cased": False,
    },
    "zh": {
        "citation_indicators": r"同上|见|參見|参见",
        "exclude_words": {"同上", "见", "參見", "参见", "页", "頁", "卷", "册", "冊"},
        "chapter_patterns": r"第?\s*(?:[0-9]+|[一二三四五六七八九十百千]+)\s*(?:章|部|节|節|卷|册|冊|页|頁)",
        "footnote_anchors": r"注|脚注|尾注",
        "verbs": set(),
        "connectors": set(),
        "max_true_lower_ratio": 0.0,
        "is_cased": False,
    },
    "ja": {
        "citation_indicators": r"同上|書参照|参照",
        "exclude_words": {"同上", "書参照", "参照", "頁", "ページ", "巻"},
        "chapter_patterns": r"第?\s*(?:[0-9]+|[一二三四五六七八九十百千]+)\s*(?:章|部|節|巻|冊|頁)|プロローグ|エピローグ",
        "footnote_anchors": r"注|脚注",
        "verbs": set(),
        "connectors": set(),
        "max_true_lower_ratio": 0.0,
        "is_cased": False,
    },
}


def detect_book_language(metadata: dict, parsed_documents: dict) -> str:
    """Detects the language of the book from metadata with a robust stopword fallback."""
    lang = (metadata.get("language") or "").strip().lower()

    # 1. Normalize metadata language code
    if lang:
        lang_map = {
            "en": "en",
            "eng": "en",
            "de": "de",
            "deu": "de",
            "ger": "de",
            "nl": "nl",
            "nld": "nl",
            "dut": "nl",
            "pl": "pl",
            "pol": "pl",
            "es": "es",
            "spa": "es",
            "it": "it",
            "ita": "it",
            "pt": "pt",
            "por": "pt",
            "fr": "fr",
            "fra": "fr",
            "fre": "fr",
            "zh": "zh",
            "zho": "zh",
            "chi": "zh",
            "ja": "ja",
            "jpn": "ja",
            "hu": "hu",
            "hun": "hu",
            "ru": "ru",
            "rus": "ru",
            "hi": "hi",
            "hin": "hi",
        }
        for k, v in lang_map.items():
            if lang.startswith(k):
                return v

    # 2. Text-based detection fallback
    raw_sample = ""
    for doc in parsed_documents.values():
        for block in doc.get("blocks", []):
            text = block.get("text", "")
            if text:
                raw_sample += text + " "
                if len(raw_sample) > 5000:
                    break
        if len(raw_sample) > 5000:
            break

    if not raw_sample.strip():
        return "en"  # Fallback default

    # Check CJK / non-Latin scripts
    if re.search(r"[\u3040-\u309F\u30A0-\u30FF]", raw_sample):
        return "ja"
    if re.search(r"[\u4E00-\u9FFF]", raw_sample):
        return "zh"
    if re.search(r"[\u0400-\u04FF]", raw_sample):
        return "ru"
    if re.search(r"[\u0900-\u097F]", raw_sample):
        return "hi"

    # Count stop words
    words = re.findall(r"\b\w+\b", raw_sample.lower())
    word_counts = collections.Counter(words)

    scores: dict[str, int] = {}
    for lang_code, config in LANGUAGE_REGISTRY.items():
        words_set = config["verbs"] | config["connectors"]
        if words_set:
            score = sum(word_counts[w] for w in words_set)
            scores[lang_code] = score

    if scores:
        best_lang = max(scores, key=scores.__getitem__)
        if scores[best_lang] > 10:
            return best_lang

    return "en"


# The text of a link that only points to a note: 12, [12], (3), *, [A], a, 注3.
_NOTE_MARKER_RE = re.compile(
    r"[(\[（［〔]?\s*(?:"
    r"(?:注|註|脚注|※)?\s*\d{1,4}|[¹²³⁰⁴-⁹]{1,4}|[*＊†‡§¶※]{1,4}|[A-Za-z]"
    r")\s*[)\]）］〕]?[.:]?|"
    r"[(\[（［〔]\s*(?:[A-Za-z]|[ivxlc]{1,6})\s*[)\]）］〕]"
)
# An anchor at a page of the printed book, as in "see page 12".
_PAGE_TARGET_RE = re.compile(r"^(?:pages?|pag|pg|p|seite|strona|str|s)[-_.]?\d+$", re.IGNORECASE)


# Word names a note _ftn1 or _edn1, its number in the text _ftnref1, and any other
# passage that the text refers to _Ref51234567.
_WORD_NOTE_RE = re.compile(r"_?(?:ftn|edn)\d+", re.IGNORECASE)
_WORD_REFERENCE_RE = re.compile(r"_ref\d{5,}", re.IGNORECASE)
# "n1" may be a note, a figure or a chapter.
_SHORT_NOTE_RE = re.compile(r"n\d{1,4}", re.IGNORECASE)

# Names of files that hold notes: footnotes.xhtml, fn.html, przypisy.html.
NOTES_FILE_PATTERN = r"note|fn|przypis|anm|jegy|prim|сноск"


_ROMAN = r"(?:xc|xl|l?x{0,3})(?:ix|iv|v?i{0,3})"
_ROMAN_MARKER_RE = re.compile(rf"(?=\w)(?:{_ROMAN}|{_ROMAN.upper()})[.:]?")


def is_note_marker(text: str) -> bool:
    marker = str(text or "").strip()
    return bool(_NOTE_MARKER_RE.fullmatch(marker) or _ROMAN_MARKER_RE.fullmatch(marker))


def _class_tokens(anchor: dict) -> set[str]:
    return set((anchor.get("class") or "").lower().split())


def _has_noteref_semantics(anchor: dict) -> bool:
    """Whether the publisher says that this link points to a note."""
    values = f"{anchor.get('epub_type') or ''} {anchor.get('role') or ''}".lower()
    if "noteref" in values or "footnote" in values:
        return True
    return any(
        re.search(r"footnote|endnote|note-?ref", token) and not re.search(r"back", token)
        for token in _class_tokens(anchor)
    )


def _is_cross_reference(anchor: dict) -> bool:
    """A link back from a note, or one the book marks as a cross-reference."""
    values = f"{anchor.get('epub_type') or ''} {anchor.get('role') or ''}".lower()
    tokens = _class_tokens(anchor)
    if "backlink" in values or any(re.search(r"back-?(?:ref|link)", token) for token in tokens):
        return True
    if _has_noteref_semantics(anchor):
        return False
    return "xref" in (anchor.get("id") or "").lower() or any(
        "xref" in token or "reference" in token for token in tokens
    )


def is_footnote_ref(anchor: dict, lang: str = "en") -> bool:
    """
    Checks if an anchor block part is a footnote reference, using language-specific configurations.
    Always includes English anchor patterns (fn, footnote, note, ref) as a baseline.

    The name of a target alone is not enough: "#ref-ch2" may be a chapter. Unless
    the book marks the link as a note, its text must look like a note marker.
    """
    href = anchor.get("href", "")
    if not href:
        return False
    if _has_noteref_semantics(anchor):
        return True
    if not is_note_marker(anchor.get("content") or ""):
        return False
    cls = (anchor.get("class") or "").lower()
    id_val = (anchor.get("id") or "").lower()

    target_file = os.path.basename(href.split("#", 1)[0]).lower()
    if "#" not in href:
        target_stem = os.path.splitext(target_file)[0]
        strong_target = bool(
            re.fullmatch(
                r"(?:footnotes?|endnotes?|fn|notes?|przypis(?:y)?|anm|jegy|prim|сноск)[-_]?\d*",
                target_stem,
                re.IGNORECASE,
            )
        )
        strong_identity = bool(
            re.search(r"(?:footnote|endnote|noteref|note-ref|(?:^|[_-])fn\d*)", f"{cls} {id_val}")
        )
        return strong_target or strong_identity

    frag = href.split("#", 1)[1].lower()
    if _PAGE_TARGET_RE.match(frag):
        # The first note on a printed page may share the anchor of the page:
        # marker 14 leads to "notes.html#page_352". A link "352" is a page.
        return bool(
            re.search(NOTES_FILE_PATTERN, target_file)
            and re.findall(r"\d+", str(anchor.get("content") or "")) != re.findall(r"\d+", frag)
        )

    if _WORD_REFERENCE_RE.fullmatch(frag):
        return False
    if _WORD_NOTE_RE.fullmatch(frag):
        return True

    en_pattern = LANGUAGE_REGISTRY["en"]["footnote_anchors"]
    if lang != "en" and lang in LANGUAGE_REGISTRY:
        lang_pattern = LANGUAGE_REGISTRY[lang]["footnote_anchors"]
        keywords_pattern = f"{en_pattern}|{lang_pattern}"
    else:
        keywords_pattern = en_pattern

    # 1. Target file name check (e.g. przypisy.html, note.html)
    if re.search(NOTES_FILE_PATTERN, target_file) and re.search(r"\d+", frag):
        return True

    # 2. Fragment or ID patterns
    if re.search(r"(?:^|_|-)(?:" + keywords_pattern + r")[-_a-zA-Z]*?\d+", frag):
        return True
    if re.search(r"(?:^|_|-)(?:" + keywords_pattern + r")[-_a-zA-Z]*?\d+", id_val):
        return True

    # Universal fallback
    if "footnote" in frag or "footnote" in id_val:
        return True

    # 3. Class/ID keyword matching
    if re.search(r"\b(?:" + keywords_pattern + r")\b", cls):
        return True
    if re.search(r"\b(?:" + keywords_pattern + r")\b", id_val):
        return True

    return False


def _may_lead_to_short_note(anchor: dict) -> bool:
    """Whether a link like "#n1" has the looks of a note's number."""
    fragment = str(anchor.get("href") or "").partition("#")[2]
    return bool(
        _SHORT_NOTE_RE.fullmatch(fragment) and is_note_marker(str(anchor.get("content") or ""))
    )


def _is_short_note(
    block: dict,
    anchor: dict,
    note_text: str,
    target: list[dict],
    leads_back_here: Callable[[str], bool],
) -> bool:
    """Whether what "#n1" leads to is a note and no figure, step or chapter.

    A note repeats its number, and its number in the text is raised, in brackets
    or the place to which the note leads back.
    """
    marker = str(anchor.get("content") or "").strip()
    if strip_note_label(note_text, marker) == note_text:
        return False
    if anchor.get("raised") or marker[:1] in _MARKER_OPENING:
        return True
    places = {str(block.get("id") or ""), *map(str, block.get("nested_ids") or [])} - {""}
    for other in target:
        for part in other.get("parts", []):
            target_file, _, fragment = str(part.get("href") or "").partition("#")
            if unquote(fragment) in places and leads_back_here(target_file):
                return True
    return False


def clean_footnote_text(text: str, marker: str = "") -> str:
    """
    Cleans leading markers (e.g. [1], 1., *, etc.) from footnote text for natural TTS flow.
    The arrow that leads back to the text goes as well.

    Only one label goes: "1. 1 January 1900 was a Monday" begins with a date.
    """
    cleaned = re.sub(r"\s*[↩↑⏎⤴][\ufe0e\ufe0f]?\s*$", "", text.strip())
    unlabelled = strip_note_label(cleaned, marker)
    if unlabelled != cleaned:
        return unlabelled.strip()
    # Four digits that are not the marker are a year: "1914. The war had begun."
    cleaned = re.sub(r"^(?:\[(?:fn)?\d{1,3}\]|\d{1,3}[\.)]|[*†‡])\s*", "", cleaned)
    return cleaned.strip()


def strip_note_label(note_text: str, marker: str) -> str:
    """Drop the number a note repeats in front of its text, as in "12 See ..."."""
    label = re.sub(r"[\W_]+", "", marker or "")
    if not label:
        return note_text
    bracketed = rf"[(\[（［〔]\s*{re.escape(label)}\s*[)\]）］〕][.:]?"
    plain = rf"|{re.escape(label)}(?:[.):]|(?=\s))" if any(char.isdigit() for char in label) else ""
    stripped = re.sub(rf"^(?:{bracketed}{plain})\s*", "", note_text)
    if stripped == note_text and label.isdecimal() and note_text.startswith(label):
        # A raised number may stand close to its text, "1See ...", "1A man",
        # "1I'm", "1NASA"; "1st", "3 men", "3D models" and "5GHz" are words.
        rest = note_text[len(label) :]
        word = rest[:1].isupper() and (
            rest[1:2].islower()
            or (rest[:1] in "AI" and rest[1:2] in tuple(" '’"))
            or (rest[:3].isalpha() and rest[:3].isupper() and len(rest) > 3)
        )
        if word or rest[:1] in tuple("“„«\"'(["):
            return rest
    return stripped or note_text


def split_sentences_regex(text: str) -> list[str]:
    """
    Fast sentence splitter that handles common abbreviations without look-behind errors.
    """
    pattern = re.compile(
        r"([.!?…])[\"\'”’“»«)\]]*\s+"
        r"(?=[\"\'“‘„«»¿¡(\[—–-]*\s?[A-ZÀ-ÖØ-Þ\u0100-\u017f\u0400-\u04ff\u4e00-\u9fff])"
        r"|([。！？｡])(?=[^」』”’）)\]\s])|(?<=[。！？｡])([」』”’）)\]])(?=[「『])"
    )
    abbreviations = {
        "mr",
        "st",
        "dr",
        "mrs",
        "ms",
        "jr",
        "sr",
        "prof",
        "gen",
        "capt",
        "col",
        "lt",
        "m",
        "mlle",
        "mme",
        "vs",
        "ca",
        "eg",
        "ie",
        "etc",
        "rozdzia",
        "rozdz",
    }

    sentences = []
    last_idx = 0

    for match in pattern.finditer(text):
        split_idx = match.start() + 1
        prev_text = text[max(0, split_idx - 15) : split_idx - 1]
        words = re.findall(r"\b\w+\b$", prev_text)
        if words:
            prev_word = words[0].lower()
            if prev_word in abbreviations:
                continue

        sentences.append(text[last_idx : match.end()].strip())
        last_idx = match.end()

    if last_idx < len(text):
        sentences.append(text[last_idx:].strip())

    return [s for s in sentences if s]


def _resolve_target_document(
    referencing_href: str,
    target_file: str,
    parsed_documents: dict,
    document_index: NoteDocumentIndex | None = None,
) -> str | None:
    """Resolve an EPUB link by archive path; use basename only when unique."""
    index = document_index or NoteDocumentIndex(parsed_documents)
    return index.resolve(referencing_href, target_file)


class _NoteTargets:
    """The notes of one target document, indexed so that each note finds its block quickly.

    A note names a fragment, and the blocks that carry that ID (as their own,
    as a nested ID, or in the document's ID map) are collected in one walk of
    the document. Each call that reads notes makes its own index, so a change
    made between two calls is seen by the second.
    """

    def __init__(self, target_doc: dict) -> None:
        self._doc = target_doc
        self._blocks = target_doc.get("blocks") or []
        self._by_fragment: dict[str, list[Any]] | None = None
        self._unfragmented: int | None = None
        self._unfragmented_read = False

    def _fragments(self) -> dict[str, list[Any]]:
        if self._by_fragment is None:
            by_fragment: dict[str, list[Any]] = {}
            for key, value in dict(self._doc.get("ids") or {}).items():
                by_fragment.setdefault(str(key).casefold(), []).append(value)
            for block in self._blocks:
                block_ids = [block.get("id", ""), *(block.get("nested_ids") or [])]
                for value in block_ids:
                    if value:
                        by_fragment.setdefault(str(value).casefold(), []).append(
                            block.get("block_index", -1)
                        )
            self._by_fragment = by_fragment
        return self._by_fragment

    def resolve(self, fragment: str) -> int | None:
        casefolded = unquote(str(fragment or "")).casefold()
        blocks = self._blocks
        candidates = {int(value) for value in self._fragments().get(casefolded, ())}
        candidates = {idx for idx in candidates if 0 <= idx < len(blocks)}
        if not candidates:
            return None

        def candidate_score(index: int) -> tuple[int, int, int]:
            # The arrow behind a note carries the ID of the note as well.
            direct_text = str(blocks[index].get("text") or "").strip() and not is_marker_only(
                blocks[index]
            )
            resolved_text, _ = get_footnote_text_multi_block(blocks, index)
            return (bool(direct_text), bool(resolved_text.strip()), -index)

        return max(candidates, key=candidate_score)

    def unfragmented(self) -> int | None:
        if not self._unfragmented_read:
            self._unfragmented = _resolve_unfragmented_footnote_index(self._doc)
            self._unfragmented_read = True
        return self._unfragmented


def _resolve_unfragmented_footnote_index(target_doc: dict) -> int | None:
    """Resolve a fragmentless note file only when it has one text body."""
    candidates = [
        int(block.get("block_index", idx))
        for idx, block in enumerate(target_doc.get("blocks") or [])
        if str(block.get("text") or "").strip()
    ]
    return candidates[0] if len(candidates) == 1 else None


def build_backlink_map(
    parsed_documents: dict,
    *,
    document_index: NoteDocumentIndex | None = None,
) -> dict[tuple[str, str], dict]:
    """
    Builds a pre-indexed backlink map for the entire EPUB.
    Maps (resolved referencing document, number string) to a footnote body.
    """
    backlink_map = {}
    index = document_index or NoteDocumentIndex(parsed_documents)
    for doc_href, doc in parsed_documents.items():
        for block in doc.get("blocks", []):
            for part in block.get("parts", []):
                if part.get("type") == "anchor":
                    href = part.get("href", "")
                    if "#" in href:
                        target_file, target_frag = href.split("#", 1)
                        target_frag_lower = target_frag.lower()

                        num_match = re.search(r"\d+", target_frag_lower)
                        if num_match:
                            num = num_match.group(0)
                            # A note opens or closes with the link back; a link in
                            # the middle of a passage does not make it a note.
                            text = str(block.get("text") or "")
                            position = _anchor_position_in_block(block, part)
                            content = str(part.get("content") or "").strip()
                            at_edge = (
                                position is None
                                or _opens_block(block, part)
                                or (
                                    not is_note_marker(content)
                                    and not text[position:]
                                    .strip()
                                    .removeprefix(content)
                                    .strip(" .)]")
                                )
                            )
                            if at_edge and any(
                                kw in target_frag_lower for kw in ["ref", "anchor", "back"]
                            ):
                                target_doc = _resolve_target_document(
                                    doc_href,
                                    target_file,
                                    parsed_documents,
                                    document_index=index,
                                )
                                if target_doc:
                                    backlink_map.setdefault(
                                        (_normalize_archive_path(target_doc), num),
                                        block,
                                    )
    return backlink_map


def find_gutenberg_fallback_footnote(
    referencing_href: str, frag_id: str, backlink_map: dict
) -> dict | None:
    """
    O(1) fallback lookup using the pre-built backlink map.
    """
    num_match = re.search(r"\d+", frag_id)
    if not num_match:
        return None
    num = num_match.group(0)
    return backlink_map.get((_normalize_archive_path(referencing_href), num))


EDITORIAL_APPARATUS_RE = re.compile(
    r"^(?:[a-z]+\s+\d{1,2},\s+\d{4}\.\s+)?"
    r"(?:the\s+)?"
    r"(?:(?:corrected|edited|handwritten|typed|original|published|revised|"
    r"copy-edited)\s+)*"
    r"(?:draft|manuscript|edition|translation|text|copy|black\s+book\s+\d+)\s+"
    r"(?:has|have|had|reads?|continues?|adds?|substitutes?|omits?|deletes?|"
    r"replaces?|gives?|states?|notes?)\b",
    re.IGNORECASE,
)


_PAGE_REFERENCE_RE = re.compile(
    r"\b(?:pp?|pages?|ss?|str|seiten?|strona|strony|pagg?|págs?|pág|blz|с|стр)\b\.?\s*(?:\d+|[ivxlc]+\b(?=\.|$))|"
    r"\d\.\s*(?:o|old)\.|"
    # A bare page number closes the note: Rawls, A Theory of Justice, 102.
    r",\s*\d{1,3}(?:\s*[-–]\s*\d{1,3})?\.?$",
    re.IGNORECASE,
)
_VOLUME_REFERENCE_RE = re.compile(
    r"\b(?:vols?|bde?|nr|no|t|tom|tome|tomo|т|вып)\.\s*(?:\d+|[ivxlc]+\b)", re.IGNORECASE
)
# A place in a classical or sacred text: XXII, 74 or Mt 5, 17 or John 3:16 or 80A,
# but not a date behind the name of a king: George V, 12 May 1910.
_LOCUS_RE = re.compile(
    r"\b[IVXLC]{1,6}[.,:]\s*\d{1,3}\b(?!\.?\s+[^\W\d_]+\.?,?\s+\d{4})|\b\d{1,3}:\d{1,3}\b|"
    r"\b[^\W\d_]{2,5}\.?\s\d{1,3},\s?\d{1,2}\b|(?:§|\bsec\.)\s*\d+|"
    r"\b\d{2,4}[A-Ea-e]\b"
)
_IBIDEM_RE = re.compile(
    r"\b(?:ibid|ibidem|ibíd|ibídem|idem|op\.\s*cit|loc\.\s*cit|a\.\s*a\.\s*o|"
    r"tamże|tamze|ebd|ebenda|uo|uon|там\s+же|тамже|указ\.\s*соч)\b",
    re.IGNORECASE,
)
# (London, 1950), looked at one bracket at a time and never across a whole note.
_BRACKETS_RE = re.compile(r"[(\[]([^()\[\]]{3,200})[)\]]")
_ENDS_IN_YEAR_RE = re.compile(r"\s(?:1[5-9]|20)\d{2}[a-z]?$")
_PUBLISHER_RE = re.compile(
    r"\b(?:press|publish(?:ers?|ing)|verlag|wydawnictwo|wyd\.|éditions?|uitgeverij|editorial|"
    r"издательство|изд\.|univ\.|journal\s+of|quarterly|doi)\b|"
    # "Faber & Faber" behind its city: London: Faber, 1950.
    r"\b[^\W\d_]{3,}\s*:\s*[^\W\d_][^,:;.]{1,60},\s*(?:1[5-9]|20)\d{2}\b",
    re.IGNORECASE,
)
_COMPARE_RE = re.compile(
    r"^(?:see(?:\s+also)?|cf|cfr|vgl|siehe|por|zob|patrz|zie|voir|véase|vedi|vö|lásd|см|ср)\b\.?"
    r".*\b(?:1[5-9]|20)\d{2}\b",
    re.IGNORECASE | re.DOTALL,
)
# These abbreviations point to a source with or without a year.
_COMPARE_ABBREVIATION_RE = re.compile(r"^cfr?\b|\b(?:cfr?|vgl|zob|por)\.(?=\s)", re.IGNORECASE)


def _names_place_and_year(text: str) -> bool:
    return any(
        _ENDS_IN_YEAR_RE.search(content) and re.search(r"[^\W\d_]{2}", content)
        for content in _BRACKETS_RE.findall(text)
    )


def has_citation_sign(text: str) -> bool:
    """Whether a note names a source: names and a year alone may tell a story."""
    return any(
        pattern.search(text)
        for pattern in (
            _PAGE_REFERENCE_RE,
            _VOLUME_REFERENCE_RE,
            _LOCUS_RE,
            _IBIDEM_RE,
            _PUBLISHER_RE,
            _COMPARE_RE,
            _COMPARE_ABBREVIATION_RE,
        )
    ) or _names_place_and_year(text)


def classify_footnote_improved(text: str, lang: str) -> dict:
    """Language-aware footnote citation classifier that protects quotes and grammatical clauses."""
    text_clean = text.strip()
    words = text_clean.split()
    word_count = len(words)
    if word_count == 0:
        return {"class": "reference", "reason": "empty"}
    lower_text = text_clean.lower()

    config = LANGUAGE_REGISTRY.get(lang, LANGUAGE_REGISTRY["en"])

    # 1. Quoted Text Override (Quotes containing 3+ words are considered narrative quotes)
    quote_matches = re.findall(r'["“«„]([^"”»“„]{10,})["”»“„]', text_clean)
    for qm in quote_matches:
        q_words = qm.strip().split()
        if len(q_words) >= 3:
            return {"class": "narrative", "reason": "quoted_text_override"}

    # CJK Script check
    has_cjk = bool(re.search(r"[\u4e00-\u9fff\u3040-\u309F\u30A0-\u30FF]", text_clean))

    # Translation / Explanation keyword markers
    explanation_keywords = [
        r"\bmeans\b",
        r"\bliterally\b",
        r"\btranslates\s+to\b",
        r"\btranslates\s+as\b",
        r"\bstands\s+for\b",
        r"\bsignifies\b",
        r"\bdenotes\b",
        r"\bliteral\s+meaning\b",
        r"\brefers\s+to\s+the\b",
        r"\bmeaning\b",
        r"\brepresent\b",
        r"\brepresents\b",
        r"\btranslation\b",
        r"\bfrom\s+\w+\s+meaning\b",
        r"\boznacza\b",
        r"\bznaczy\b",
        r"\bdosłownie\b",
        r"\bprzekład\b",
        r"\btłumaczenie\b",
        r"\bczyli\b",
        r"\bbedeutet\b",
        r"\bwörtlich\b",
        r"\bheißt\b",
        r"\bübersetzt\b",
    ]
    has_explanation = any(re.search(pat, lower_text) for pat in explanation_keywords)

    if has_cjk or has_explanation:
        return {"class": "narrative", "reason": "explanation_override"}

    # Variant readings and manuscript notes are editorial content, even when
    # their short, capitalized form resembles a bibliography entry.
    if EDITORIAL_APPARATUS_RE.match(text_clean):
        return {"class": "narrative", "reason": "editorial_apparatus_override"}

    # Check for strong citation indicators
    strong_cite_pat = config["citation_indicators"]
    latin_cite_pat = r"ibid|ibidem|op\.\s*cit|loc\.\s*cit|cf|cfr|sq|sqq|vide|vid"
    combined_cite_pat = f"(?:{strong_cite_pat})|(?:{latin_cite_pat})"

    has_strong_cite = bool(re.search(r"\b(?:" + combined_cite_pat + r")\b", lower_text))

    # If it has no digits and no strong citation indicators, it is narrative
    has_digits = any(c.isdigit() for c in text_clean)
    if not has_digits and not has_strong_cite:
        return {"class": "narrative", "reason": "no_digit_no_cite_override"}

    if not has_citation_sign(text_clean):
        return {"class": "narrative", "reason": "no_citation_sign"}

    # Calculate True Lowercase Word Ratio
    clean_words = [re.sub(r"^\W+|\W+$", "", w) for w in words]
    clean_words = [w for w in clean_words if w and not w.isdigit()]

    exclude_words = config.get("exclude_words", set())

    true_lower_words = []
    for w in clean_words:
        if w[0].islower() and w.lower() not in exclude_words:
            true_lower_words.append(w)

    true_lower_ratio = len(true_lower_words) / len(clean_words) if clean_words else 0.0

    # Verbs and connectors checks
    verb_hits = sum(
        1 for v in config.get("verbs", set()) if re.search(r"\b" + v + r"\b", lower_text)
    )
    connector_hits = sum(
        1 for c in config.get("connectors", set()) if re.search(r"\b" + c + r"\b", lower_text)
    )
    narrative_score = verb_hits + connector_hits

    # Grammar clause override
    if verb_hits >= 1 and connector_hits >= 1:
        return {"class": "narrative", "reason": "grammar_check_override"}

    if config["is_cased"]:
        max_ratio = config.get("max_true_lower_ratio", 0.35)
        if true_lower_ratio >= max_ratio:
            return {"class": "narrative", "reason": "true_lowercase_ratio"}

        cap_words = [w for w in clean_words if w[0].isupper()]
        cap_word_ratio = len(cap_words) / len(clean_words) if clean_words else 0.0

        if cap_word_ratio >= 0.45 and narrative_score <= 1 and word_count <= 22:
            return {"class": "reference", "reason": "high_cap_low_narr"}

    # Size limits
    if word_count > 30:
        return {"class": "narrative", "reason": "too_long"}
    if has_strong_cite and word_count <= 8:
        return {"class": "reference", "reason": "short_strong_cite"}

    page_regex = r"\b(?:p\.|pp\.|page|pages|s\.|ss\.)\s*\d+"
    has_page_ref = bool(re.search(page_regex, lower_text))
    years = re.findall(r"\b(1[789]\d{2}|20\d{2})\b", text_clean)
    has_year = len(years) > 0

    if (has_page_ref or has_year) and narrative_score == 0 and word_count <= 22:
        return {"class": "reference", "reason": "no_narrative_cite"}

    digit_chars = sum(c.isdigit() for c in text_clean)
    if word_count <= 12 and digit_chars > 0 and narrative_score == 0:
        return {"class": "reference", "reason": "short_digits_no_narr"}

    return {"class": "narrative", "reason": "default_narrative"}


def is_backlink_fragment(frag: str) -> bool:
    frag = frag.lower()
    if any(
        k in frag
        for k in ["backlink", "back", "fnanchor", "refanchor", "fnref", "ftnref", "ednref"]
    ):
        return True
    if frag.endswith("-ref") or frag.endswith("_ref") or frag.endswith("ref"):
        if re.search(r"\w+-ref\d*$", frag) or re.search(r"\w+_ref\d*$", frag):
            return True
        if frag.endswith("-ref") or frag.endswith("_ref"):
            return True
    if re.match(
        r"^r(?:fn|note|ref|appfn|memfn|pgfn|pgixfn|pgvi|bmfn|chfn|ch_fn|intfn|prefacefn)\d*", frag
    ):
        return True
    return False


def _anchor_position_in_block(block: dict, anchor: dict) -> int | None:
    """Locate the actual anchor part, rather than an earlier matching digit.

    Chapter formatting may prepend a marker while retaining original parts.
    Callers keep the old search fallback for genuinely rewritten blocks.
    """
    parts = block.get("parts", [])
    joined = "".join(part.get("content", "") for part in parts)
    normalized = re.sub(r"\s+", " ", joined).strip()
    text_start = block.get("text", "").find(normalized) if normalized else -1
    if text_start < 0:
        return None
    prefix = ""
    for part in parts:
        if part is anchor:
            return text_start + len(re.sub(r"\s+", " ", prefix).lstrip())
        prefix += part.get("content", "")
    return None


_MARKER_OPENING = "([（［〔"
_MARKER_CLOSING = ")]）］〕"


def _cut_markers(text: str, spans: list[tuple[int, int]]) -> tuple[str, list[int]]:
    """Take note markers out of a block and say where each of them stood.

    Only the text of the links goes, with brackets that hold nothing else and
    the commas between neighbouring markers. A digit that belongs to a word,
    as in H2O, is not a link and stays.
    """

    def without_brackets(start: int, end: int) -> tuple[int, int]:
        before = text[:start].rstrip()
        after = len(text) - len(text[end:].lstrip())
        if (
            before
            and after < len(text)
            and before[-1] in _MARKER_OPENING
            and text[after] in _MARKER_CLOSING
            and _MARKER_OPENING.index(before[-1]) == _MARKER_CLOSING.index(text[after])
        ):
            return len(before) - 1, after + 1
        return start, end

    # Neighbouring markers go together, [1][2] as well as [1, 2] and [1–3].
    groups: list[tuple[int, int, int]] = []
    for span in spans:
        start, end = without_brackets(*span)
        count = 1
        if groups and re.fullmatch(r"[\s,;–-]*", text[groups[-1][1] : start]):
            start, _end, count = groups.pop()
            count += 1
        groups.append((start, end, count))

    result = ""
    cursor = 0
    positions: list[int] = []
    for start, end, count in groups:
        start, end = without_brackets(start, end)
        result += text[cursor:start]
        # Do not leave the space in front of a marker before a comma or a space.
        if result[-1:].isspace() and not re.match(r"[^\s,.;:!?)\]…。、，]", text[end:]):
            result = result.rstrip()
        cursor = end
        positions.extend([len(result)] * count)
    return result + text[cursor:], positions


def _holds_heading(blocks: list[dict]) -> bool:
    return any(
        str(block.get("tag") or "").lower() in HEADING_TAGS
        and str(block.get("text") or "").strip()
        and not is_note_marker(str(block.get("text")))
        for block in blocks
    )


_NOTES_WORDS = (
    r"(?:notes?|foot\s?notes?|end\s?notes?|przypisy?|(?:end|fuß|fuss)noten|anmerkungen|"
    r"noten|voetnoten|eindnoten|notas?|примечания|сноски|注|註|注釈|脚注|尾注)"
)
_NOTES_HEADING_RE = re.compile(rf"{_NOTES_WORDS}[.:]?", re.IGNORECASE)
# "Notes — Chapter 2" over the notes of one chapter.
_NOTES_GROUP_RE = re.compile(rf"{_NOTES_WORDS}\s*(?:[—–:-].*)?", re.IGNORECASE | re.DOTALL)


def _chapter_words(lang: str) -> str:
    own = LANGUAGE_REGISTRY.get(lang, LANGUAGE_REGISTRY["en"])["chapter_patterns"]
    return f"{LANGUAGE_REGISTRY['en']['chapter_patterns']}|{own}"


def _opens_chapter(block: dict, lang: str) -> bool:
    """Whether a paragraph is set as the title of a chapter: "Chapter 2"."""
    text = str(block.get("text") or "").strip()
    classes = " ".join(block.get("classes") or []).lower()
    if text and "note" not in classes and re.search(r"chap|heading|title", classes):
        return True
    return bool(
        re.fullmatch(
            rf"(?:{_chapter_words(lang)})(?:[\s.]*(?:\d+|[ivxlc]+))?[.:]?", text, re.IGNORECASE
        )
    )


def _is_running_text_number(block: dict, anchor: dict, lang: str) -> bool:
    """Whether a linked number belongs to its sentence: "see chapter 2"."""
    position = _anchor_position_in_block(block, anchor)
    number = str(anchor.get("content") or "").strip()
    if position is None or not (number.isalnum() and is_note_marker(number)):
        return False
    return bool(
        re.search(
            rf"(?<!\w)(?:{_chapter_words(lang)}|chapters|sections|parts|pages?|figures?|fig|tables?|notes?)\.?\s+$",
            str(block.get("text") or "")[:position],
            re.IGNORECASE,
        )
    )


def _opens_block(block: dict, anchor: dict) -> bool:
    position = _anchor_position_in_block(block, anchor)
    if position is None:
        return False
    before = str(block.get("text") or "")[:position].removeprefix("[[Chapter]]")
    return not before.strip(f" \t\n{_MARKER_OPENING}")


def _leads_to_notes_file(doc_href: str, anchor: dict) -> bool:
    """Whether a link goes from the text to a file that is named for its notes."""
    own_file = os.path.basename(doc_href).lower()
    target_file = os.path.basename(str(anchor.get("href") or "").partition("#")[0]).lower()
    return bool(
        target_file
        and target_file != own_file
        and re.search(NOTES_FILE_PATTERN, target_file)
        and not re.search(NOTES_FILE_PATTERN, own_file)
    )


def _links_back(doc_href: str, block: dict, anchor: dict, target: list[dict]) -> bool:
    """Whether this link stands in a note and leads back to the text.

    A note opens with its number, and the number often links to the sentence
    it belongs to. Taking that sentence for a note would move or delete it.
    """
    if not _opens_block(block, anchor):
        return False
    own_ids = {str(block.get("id") or ""), *map(str, block.get("nested_ids") or [])} - {""}
    own_ids.update(str(part["id"]) for part in block.get("parts", []) if part.get("id"))
    own_file = os.path.basename(doc_href).lower()
    for other in target:
        for part in other.get("parts", []):
            target_file, _, fragment = str(part.get("href") or "").partition("#")
            if unquote(fragment) in own_ids and os.path.basename(target_file).lower() in {
                "",
                own_file,
            }:
                # In the text the number follows a word. A note opens with it, or
                # ends with an arrow or "Back".
                return (
                    is_note_marker(part.get("content") or "") or _has_noteref_semantics(part)
                ) and not _opens_block(other, part)
    if _has_noteref_semantics(anchor) or _leads_to_notes_file(doc_href, anchor):
        return False
    # Nothing leads back. The target is a note only if it repeats the number.
    note_text = " ".join(str(other.get("text") or "").strip() for other in target).strip()
    marker = str(anchor.get("content") or "")
    return strip_note_label(note_text, marker) == note_text


def _word_tokens(text: str) -> list[str]:
    """The words of a note, without its number; four digits are a year, not a number."""
    return re.findall(r"[^\W\d_]+|\d{4,}", str(text or "").lower(), re.UNICODE)


def _note_entries(
    unlisted: list[dict],
    headings: list[dict],
    kept_text: str | None,
    *,
    note_file: str,
    marker_file: str,
    marker_block: int,
) -> list[LeftOut]:
    """What the list says of a note: all of it, or what a kept one has lost."""
    if kept_text is None:
        # As it stood in the book, with its number and its heading.
        text = "".join(
            f"{block['text']}\n\n" if block in headings else f"{block['text']} "
            for block in unlisted
            if block["text"].strip()
        )
        return (
            [LeftOut(text, "note", marker_file, file=marker_file, block_index=marker_block)]
            if text
            else []
        )
    entries = [
        LeftOut(block["text"], "note", note_file, file=note_file, block_index=block["block_index"])
        for block in headings
        if block in unlisted
    ]
    # Its own number is a sign; "[a]" and "Back" are words.
    lost = collections.Counter(
        _word_tokens(" ".join(block["text"] for block in unlisted if block not in headings))
    ) - collections.Counter(_word_tokens(kept_text))
    if lost:
        entries.append(
            LeftOut(
                " ".join(lost.elements()),
                "note",
                note_file,
                file=note_file,
                block_index=unlisted[0]["block_index"],
                part=True,
            )
        )
    return entries


def _emptied_note_headings(
    doc_href: str, blocks: list[dict], consumed: set[tuple[str, int]]
) -> set[int]:
    """Find "Notes" headings, with their subheadings, when every note has moved."""

    def level(block: dict) -> int:
        tag = str(block.get("tag") or "").lower()
        return int(tag[1]) if tag in HEADING_TAGS else 7

    emptied: set[int] = set()
    for start, block in enumerate(blocks):
        text = str(block.get("text") or "").removeprefix("[[Chapter]]").strip()
        if not _NOTES_HEADING_RE.fullmatch(text):
            continue
        subheadings = [start]
        moved = 0
        for position in range(start + 1, len(blocks)):
            following = blocks[position]
            if (doc_href, following["block_index"]) in consumed:
                moved += 1
            elif level(following) < 7:
                if level(following) <= level(block):
                    break
                subheadings.append(position)
            elif str(following.get("text") or "").strip():
                moved = 0
                break
        if moved:
            emptied.update(subheadings)
    return emptied


def reposition_footnotes_in_document(
    doc_href: str,
    blocks: list[dict],
    parsed_documents: dict,
    repositioned_block_ids: set[tuple[str, int]],
    remove_footnotes: bool = False,
    filter_citations: bool = True,
    detected_lang: str = "en",
    backlink_map: dict | None = None,
    document_index: NoteDocumentIndex | None = None,
    left_out: list | None = None,
    lines_by_href: dict[str, dict[int, int]] | None = None,
) -> list[str]:
    """
    Repositions footnotes in a document inline, immediately following their marker sentences.
    Modifies repositioned_block_ids to track which blocks have been consumed.
    If remove_footnotes is True, resolves and consumes footnotes without injecting them.
    If filter_citations is True, bibliographic citation references are stripped (skipped) deterministically.
    """
    index = document_index or NoteDocumentIndex(parsed_documents)
    cleaned_lines: list[str] = []
    line_of_block: dict[int, int] = {}
    lines_by_href = lines_by_href if lines_by_href is not None else {}
    line_of_index = lines_by_href.setdefault(doc_href, {})

    note_targets: dict[str, _NoteTargets] = {}
    for position, block in enumerate(blocks):
        block_idx = block["block_index"]
        if (doc_href, block_idx) in repositioned_block_ids:
            continue

        line_of_block[position] = line_of_index[block_idx] = len(cleaned_lines)
        parts = block.get("parts", [])

        # Filter anchors to reject backlinks and cross-references (xref)
        anchors = []
        for p in parts:
            if p["type"] == "anchor" and (
                is_footnote_ref(p, detected_lang) or _may_lead_to_short_note(p)
            ):
                if _is_cross_reference(p):
                    continue
                href_val = p.get("href", "")
                frag_val = href_val.split("#")[-1] if "#" in href_val else ""
                if is_backlink_fragment(frag_val):
                    continue
                if not _has_noteref_semantics(p) and _is_running_text_number(
                    block, p, detected_lang
                ):
                    continue
                anchors.append(p)

        if not anchors:
            cleaned_lines.append(block["text"])
            continue

        plain_text = block["text"]

        # Resolve target footnote blocks
        resolved_footnotes: list[tuple[dict, str | None]] = []
        for anchor in anchors:
            href = anchor.get("href", "")
            target_file_rel, frag_id = href.split("#", 1) if "#" in href else (href, "")

            matched_doc_key = _resolve_target_document(
                doc_href,
                target_file_rel,
                parsed_documents,
                document_index=index,
            )

            target_block = None
            consumed_idxs = []
            target_doc_key_resolved = ""

            if matched_doc_key:
                target_doc = parsed_documents[matched_doc_key]
                targets = note_targets.get(matched_doc_key)
                if targets is None:
                    targets = note_targets[matched_doc_key] = _NoteTargets(target_doc)
                block_idx_target = targets.resolve(frag_id) if frag_id else targets.unfragmented()
                if block_idx_target is not None:
                    target_block_text, consumed_idxs = get_footnote_text_multi_block(
                        target_doc["blocks"],
                        block_idx_target,
                        among_text=matched_doc_key == doc_href,
                    )
                    target_block = {
                        "text": target_block_text,
                        "href": matched_doc_key,
                        "block_index": block_idx_target,
                    }
                    target_doc_key_resolved = matched_doc_key
                else:
                    if backlink_map is None:
                        backlink_map = build_backlink_map(
                            parsed_documents,
                            document_index=index,
                        )
                    fallback = find_gutenberg_fallback_footnote(doc_href, frag_id, backlink_map)
                    if fallback:
                        target_block = fallback
                        consumed_idxs = [fallback["block_index"]]
                        target_doc_key_resolved = fallback["href"]

            if target_block is None:
                continue
            note_blocks = [
                parsed_documents[target_doc_key_resolved]["blocks"][c_idx]
                for c_idx in consumed_idxs
            ]
            lines_read = [
                line_of_index[c_idx]
                for c_idx in consumed_idxs
                if target_doc_key_resolved == doc_href and c_idx in line_of_index
            ]
            if (
                # A note does not hold its own marker.
                (target_doc_key_resolved == doc_href and block_idx in consumed_idxs)
                # The start of a chapter or a section is never a note, unless
                # the book itself calls it one.
                or (_holds_heading(note_blocks) and not _has_noteref_semantics(anchor))
                or (
                    any(_opens_chapter(note_block, detected_lang) for note_block in note_blocks)
                    and not _has_noteref_semantics(anchor)
                )
                or _links_back(doc_href, block, anchor, note_blocks)
                # Text that came before is a note only if the book says so.
                or (lines_read and not _has_noteref_semantics(anchor))
            ):
                continue
            marker = str(anchor.get("content") or "").strip()
            note_text = str(target_block["text"])
            if not is_footnote_ref(anchor, detected_lang) and (
                not _is_short_note(
                    block,
                    anchor,
                    note_text,
                    note_blocks,
                    lambda back, note_file=target_doc_key_resolved: (
                        _resolve_target_document(note_file, back, parsed_documents, index)
                        == doc_href
                    ),
                )
                # It was read with the file before this one.
                or target_block["block_index"] in lines_by_href.get(target_doc_key_resolved, {})
            ):
                continue
            headings = []
            for note_block in note_blocks:
                heading = str(note_block.get("text") or "").strip()
                if (
                    str(note_block.get("tag") or "").lower() in HEADING_TAGS
                    and (_NOTES_GROUP_RE.fullmatch(heading))
                    and note_text.startswith(heading)
                ):
                    note_text = note_text.removeprefix(heading).lstrip()
                    headings.append(note_block)
            fn_text: str | None = clean_footnote_text(note_text, marker)
            if not fn_text:
                continue
            # A second marker may lead to the same note. A file read before this
            # one has the note in the text.
            unlisted = [
                note_block
                for c_idx, note_block in zip(consumed_idxs, note_blocks, strict=True)
                if (target_doc_key_resolved, c_idx) not in repositioned_block_ids
                and (
                    target_doc_key_resolved == doc_href
                    or c_idx not in lines_by_href.get(target_doc_key_resolved, {})
                )
            ]
            for c_idx in consumed_idxs:
                repositioned_block_ids.add((target_doc_key_resolved, c_idx))
            for line in lines_read:
                cleaned_lines[line] = ""
            removed = remove_footnotes or (
                filter_citations
                and classify_footnote_improved(fn_text, detected_lang)["class"] == "reference"
            )
            if left_out is not None:
                left_out.extend(
                    _note_entries(
                        unlisted,
                        headings,
                        None if removed else fn_text,
                        note_file=target_doc_key_resolved,
                        marker_file=doc_href,
                        marker_block=block_idx,
                    )
                )
            if removed:
                # The note goes, and its marker with it.
                fn_text = None
            resolved_footnotes.append((anchor, fn_text))

        if not resolved_footnotes:
            cleaned_lines.append(plain_text)
            continue

        # Take the markers out of the text and remember where they stood.
        spans = []
        notes_with_place: list[tuple[int, str | None]] = []
        unplaced: list[tuple[str, int, str]] = []
        search_start = 0
        for anchor, fn_text in resolved_footnotes:
            anchor_content = re.sub(r"\s+", " ", anchor.get("content", "")).strip()
            part_position = _anchor_position_in_block(block, anchor) if anchor_content else None
            if part_position is not None:
                part_position = plain_text.find(anchor_content, part_position)
            if part_position is not None and part_position >= 0 and is_note_marker(anchor_content):
                spans.append((part_position, part_position + len(anchor_content)))
                notes_with_place.append((len(spans) - 1, fn_text))
                search_start = spans[-1][1]
                continue
            found = (
                part_position
                if part_position is not None
                else (plain_text.find(anchor_content, search_start) if anchor_content else -1)
            )
            if fn_text is not None:
                unplaced.append((anchor_content if found >= 0 else "", found, fn_text))

        marked_text = plain_text
        if left_out is not None and spans:
            markers = " ".join(
                marked_text[start:end]
                for start, end in spans
                if re.search(r"[^\W\d_]", marked_text[start:end])
            )
            if markers:
                left_out.append(
                    LeftOut(
                        markers,
                        "note",
                        doc_href,
                        file=doc_href,
                        block_index=block_idx,
                        part=True,
                    )
                )
        plain_text, marker_positions = _cut_markers(marked_text, spans)
        placed = [
            (marker_positions[span_index], fn_text)
            for span_index, fn_text in notes_with_place
            if fn_text is not None
        ]
        for anchor_content, found, fn_text in unplaced:
            if found < 0:
                placed.append((len(plain_text), fn_text))
                continue
            # A link on words keeps its text; allow for the markers cut before it.
            shortened, _positions = _cut_markers(
                marked_text[:found], [span for span in spans if span[1] <= found]
            )
            placed.append((min(len(plain_text), len(shortened) + len(anchor_content)), fn_text))
        placed.sort(key=lambda item: item[0])

        # Insert every note behind the sentence it belongs to
        sentence_ends = []
        cursor = 0
        for sentence in split_sentences_regex(plain_text):
            cursor = plain_text.index(sentence, cursor) + len(sentence)
            sentence_ends.append(cursor)
        rebuilt = ""
        cursor = 0
        for place, fn_text in placed:
            end = next((value for value in sentence_ends if value >= place), len(plain_text))
            rebuilt += plain_text[cursor:end] + f" [Footnote: {fn_text}]"
            cursor = end
        rest = plain_text[cursor:]
        if placed and rest and not rest[0].isspace():
            rest = " " + rest
        cleaned_lines.append((rebuilt + rest).strip())

    for position in _emptied_note_headings(doc_href, blocks, repositioned_block_ids):
        if (doc_href, blocks[position]["block_index"]) in repositioned_block_ids:
            continue  # It went with its first note.
        if position in line_of_block:
            cleaned_lines[line_of_block[position]] = ""
            if left_out is not None:
                heading = str(blocks[position].get("text") or "").strip()
                if heading:
                    left_out.append(
                        LeftOut(
                            heading,
                            "note",
                            doc_href,
                            file=doc_href,
                            block_index=blocks[position]["block_index"],
                        )
                    )
    return cleaned_lines


def _looks_like_dedicated_note_document(parsed_doc: dict | None) -> bool:
    """Require local note evidence before trusting a generic ``notes`` name."""
    if not parsed_doc:
        return False

    evidence = 0
    note_id_re = re.compile(
        r"(?:^|[-_:.])(?:fn|ftn|edn|footnote|endnote|note|noteref|przypis|nts)[-_:.]?\d*\b",
        re.IGNORECASE,
    )
    for block in parsed_doc.get("blocks", []):
        values = [block.get("id", ""), *block.get("nested_ids", [])]
        if any(note_id_re.search(str(value or "")) for value in values):
            evidence += 1
        for part in block.get("parts", []):
            epub_type = str(part.get("epub_type", "")).lower()
            href_value = str(part.get("href", "")).lower()
            if "footnote" in epub_type or "noteref" in epub_type or "backlink" in href_value:
                evidence += 1
        if evidence >= 2:
            return True
    return False


def is_footnote_file(
    href: str,
    size: int,
    parsed_doc: dict | None = None,
    spine_item: dict | None = None,
) -> bool:
    """
    Determines if a file in the spine is a dedicated footnote/endnote container file.
    """
    properties = {str(value).lower() for value in (spine_item or {}).get("properties", [])}
    if properties.intersection({"footnotes", "endnotes", "doc-footnotes", "doc-endnotes"}):
        return True

    base_name = os.path.splitext(os.path.basename(href).lower())[0]
    # Specific note names are useful filename signals. Deliberately exclude
    # generic ``notes`` here: a title like ``Notes_Off_The_Cuff`` is ordinary
    # narrative content.
    if re.search(
        r"(?:^|[_\-.])(?:fns?|footnotes?|endnotes?|przypisy?|nts)(?:\d+)?(?:$|[_\-.])",
        base_name,
    ):
        return True

    if re.fullmatch(r"(?:notes?|endnotes?|przypisy?|przypis)(?:[_\-.]?\d+)?", base_name):
        return _looks_like_dedicated_note_document(parsed_doc)

    return False


_NAVIGATION_NOTE_SECTION_RE = re.compile(
    r"^(?:notes?|footnotes?|endnotes?|przypisy?|anmerkungen|noten|notas?)$",
    re.IGNORECASE,
)
_NAVIGATION_NOTE_SUBHEADING_RE = re.compile(
    r"^(?:(?:chapter|part|book)\s+(?:\d+|[ivxlcdm]+)|(?:\d+|[ivxlcdm]+)[.)]?)$",
    re.IGNORECASE,
)


def navigation_note_section_hrefs(
    spine: list[dict],
    toc_map: dict[str, str],
) -> set[str]:
    """Return a navigation-declared note range without deleting its text.

    Some converted books split endnotes into hundreds of generic XHTML files
    whose internal headings repeat source chapter labels. The navigation marks
    only the beginning of the note range. Suppressing chapter markers across
    that range preserves every note while avoiding audiobook chapter pollution.
    """
    note_hrefs: set[str] = set()
    inside_note_section = False
    for item in spine:
        href = str(item.get("href") or "").lower().replace("\\", "/")
        title = re.sub(r"\s+", " ", str(toc_map.get(href) or "")).strip()
        if title:
            if _NAVIGATION_NOTE_SECTION_RE.fullmatch(title):
                inside_note_section = True
            elif inside_note_section and not _NAVIGATION_NOTE_SUBHEADING_RE.fullmatch(title):
                inside_note_section = False
        if inside_note_section:
            note_hrefs.add(href)
    return note_hrefs
