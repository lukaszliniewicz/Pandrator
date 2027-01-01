"""One vocabulary of chapter labels and numbers for every source format.

EPUB, PDF, text and agent inspection all ask the same question: is this line a
chapter heading or an ordinary sentence that mentions one? Keeping the labels,
number words, Roman numeral check and CJK forms here stops the formats from
disagreeing with each other. The vocabulary is the union of the older lists,
including Albanian and Hindi.
"""

from __future__ import annotations

import re

CHAPTER_LABELS = (
    r"chapter|ch|part|section|sect|book|volume|vol|stave|appendi(?:x|ces)|act|"
    r"prologue|epilogue|preface|foreword|introduction|afterword|conclusion|postscript|"
    r"rozdzia[lł]|rozdz|cz[eę][sś][cć]|cz|ksi[eę]ga|ksi[eę]gi|tom|tomo|t|wst[eę]p|pos[lł]owie|"
    r"kapitel|kap|teil|abschnitt|band|bd|buch|prolog|epilog|vorwort|nachwort|einleitung|"
    r"danksagung|hoofdstuk|sectie|sekcja|hst|deel|boek|proloog|epiloog|inleiding|nawoord|"
    r"chapitre|chap|partie|livre|tome|pr[eé]face|[eé]pilogue|prologus|epilogus|avant-propos|postface|"
    r"cap[ií]tulo|cap|capitolo|secci[oó]n|sezione|se[cç][aã]o|secção|parte|libro|livro|"
    r"pr[oó]logo|ep[ií]logo|introducci[oó]n|introduzione|prefacio|pref[aá]cio|introdu[cç][aã]o|"
    r"posf[aá]cio|fejezet|fej|r[eé]sz|szakasz|k[oö]tet|k[oö]t|k[oö]nyv|"
    r"bevezet[eé]s|el[oő]sz[oó]|ut[oó]sz[oó]|"
    r"глава|гл|часть|ч|книга|кн|том|т|пролог|эпилог|введение|предисловие|послесловие|"
    r"अध्याय|भाग|खण्ड|सर्ग|भूमिका|प्रस्तावना|"
    r"kapitull|pjesë|seksion|vëllim|vël|libër|parathënie|pasthënie"
)

NUMBER_WORDS = (
    # English, up to thirty
    r"one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|"
    r"thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|"
    r"twenty[- ](?:one|two|three|four|five|six|seven|eight|nine|"
    r"first|second|third|fourth|fifth|sixth|seventh|eighth|ninth)|twenty|thirty|"
    r"first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth|eleventh|twelfth|"
    r"thirteenth|fourteenth|fifteenth|sixteenth|seventeenth|eighteenth|nineteenth|"
    r"twentieth|"
    r"thirtieth|"
    # Polish, up to thirty
    r"jeden|jedna|dwa|dwie|trzy|cztery|pi[eę][cć]|sze[sś][cć]|siedem|osiem|"
    r"dziewi[eę][cć]|dziesi[eę][cć]|jedena[sś]cie|dwana[sś]cie|trzyna[sś]cie|"
    r"czterna[sś]cie|pi[eę]tna[sś]cie|szesna[sś]cie|siedemna[sś]cie|osiemna[sś]cie|"
    r"dziewi[eę]tna[sś]cie|dwadzie[sś]cia\s+(?:jeden|jedna|dwa|trzy|"
    r"cztery|pi[eę][cć]|sze[sś][cć]|siedem|osiem|dziewi[eę][cć]|dziesi[eę][cć])|"
    r"dwadzie[sś]cia|trzydzie[sś]ci|"
    r"pierwsz[ay]|pierwszej|drug[ai]|drugiej|trzeci(?:a|e|ej)?|czwart[ay]|czwartej|"
    r"pi[aą]t[ay]|pi[aą]tej|sz[oó]st[ay]|sz[oó]stej|si[oó]dm[ay]|si[oó]dmej|"
    r"[oó]sm[ay]|[oó]smej|dziewi[aą]t[ay]|dziewi[aą]tej|dziesi[aą]t[ay]|dziesi[aą]tej|"
    r"jedenast[ay]|dwunast[ay]|trzynast[ay]|czternast[ay]|pi[eę]tnast[ay]|"
    r"szesnast[ay]|siedemnast[ay]|osiemnast[ay]|dziewi[eę]tnast[ay]|"
    r"dwudziest[ay]|trzydziest[ay]|"
    # German, up to thirty
    r"ein|eins|eine|zwei|drei|vier|f[uü]nf|sechs|sieben|acht|neun|zehn|"
    r"elf|zw[oö]lf|dreizehn|vierzehn|f[uü]nfzehn|sechzehn|siebzehn|achtzehn|"
    r"neunzehn|zwanzig|einundzwanzig|zweiundzwanzig|dreiundzwanzig|"
    r"vierundzwanzig|f[uü]nfundzwanzig|sechsundzwanzig|siebenundzwanzig|"
    r"achtundzwanzig|neunundzwanzig|drei[sß]ig|"
    r"erste[rsn]?|zweite[rsn]?|dritte[rsn]?|vierte[rsn]?|f[uü]nfte[rsn]?|"
    r"sechste[rsn]?|siebte[rsn]?|achte[rsn]?|neunte[rsn]?|zehnte[rsn]?|"
    r"elfte[rsn]?|zw[oö]lfte[rsn]?|dreizehnte[rsn]?|vierzehnte[rsn]?|"
    r"f[uü]nfzehnte[rsn]?|sechzehnte[rsn]?|siebzehnte[rsn]?|achtzehnte[rsn]?|"
    r"neunzehnte[rsn]?|zwanzigste[rsn]?|drei[sß]igste[rsn]?|"
    # French, up to thirty
    r"un|une|deux|trois|quatre|cinq|six|sept|huit|neuf|"
    r"dix[- ](?:septi[eè]me|huiti[eè]me|neuvi[eè]me|sept|huit|neuf)|dix|onze|douze|"
    r"treize|quatorze|quinze|seize|"
    r"vingt[- ]et[- ]un|vingt[- ](?:deux|trois|quatre|cinq|six|sept|huit|neuf)|vingt|trente|"
    r"premier|premi[eè]re|second|seconde|deuxi[eè]me|troisi[eè]me|quatri[eè]me|"
    r"cinqui[eè]me|sixi[eè]me|septi[eè]me|huiti[eè]me|neuvi[eè]me|dixi[eè]me|"
    r"onzi[eè]me|douzi[eè]me|treizi[eè]me|quatorzi[eè]me|quinzi[eè]me|seizi[eè]me|"
    r"vingti[eè]me|trenti[eè]me|"
    # Spanish, up to thirty
    r"uno|una|dos|tres|cuatro|cinco|seis|siete|ocho|nueve|diez|once|doce|"
    r"trece|catorce|quince|diecis[eé]is|diecisiete|dieciocho|diecinueve|veinte|"
    r"veinti[uú]n|veintiuna|veintid[oó]s|veintitr[eé]s|veinticuatro|veinticinco|"
    r"veintis[eé]is|veintisiete|veintiocho|veintinueve|treinta|"
    r"primero|primera|primo|segundo|segunda|tercero|tercera|cuarto|quinto|"
    r"d[eé]cimo|und[eé]cimo|duod[eé]cimo|vig[eé]simo|trig[eé]simo|"
    # Dutch, Hungarian, Russian
    r"een|twee|drie|vier|vijf|zes|zeven|acht|negen|tien|elf|twaalf|"
    r"eerste|tweede|derde|vierde|vijfde|"
    r"egy|k[eé]t|h[aá]rom|n[eé]gy|[oö]t|hat|h[eé]t|nyolc|kilenc|t[ií]z|"
    r"els[oő]|m[aá]sodik|harmadik|negyedik|[oö]t[oö]dik|"
    r"один|одна|два|две|три|четыре|пять|шесть|семь|восемь|девять|десять|"
    r"первый|первая|второй|вторая|третий|третья|четвертый|пятый"
)

# Words over a table of contents.
CONTENTS_LABELS = (
    r"contenido|contents|table\s+of\s+contents|spis\s+tre[sś]ci|inhaltsverzeichnis|"
    r"inhoudsopgave|inhoud|sommaire|table\s+des\s+mati[eè]res|indice|[ií]ndice|"
    r"sommario|oglavlenie|содержание|оглавление|tartalom|विषय-सूची"
)

STANDALONE_LABELS = (
    r"prologue|epilogue|prolog|epilog|preface|foreword|introduction|afterword|"
    r"acknowledg(?:e)?ments?|danksagung|podzi[eę]kowania|remerciements|"
    r"agradecimientos|ringraziamenti|k[oö]sz[oö]netnyilv[aá]n[ií]t[aá]s|благодарности|"
    rf"{CONTENTS_LABELS}|"
    r"wst[eę]p|przedmowa|pos[lł]owie|pr[eé]face|avant-propos|postface|"
    r"vorwort|einleitung|nachwort|inleiding|nawoord|dankwoord|"
    r"pr[oó]logo|ep[ií]logo|introducci[oó]n|introduzione|prefacio|pref[aá]cio|"
    r"introdu[cç][aã]o|posf[aá]cio|prefazione|bevezet[eé]s|el[oő]sz[oó]|ut[oó]sz[oó]|"
    r"введение|предисловие|послесловие|भूमिका|प्रस्तावना|आभार|"
    r"parathënie|pasthënie"
)

_ROMAN_CHARS = frozenset("ivxlcdm")
_WELL_FORMED_ROMAN_RE = re.compile(
    r"^M{0,3}(?:CM|CD|D?C{0,3})(?:XC|XL|L?X{0,3})(?:IX|IV|V?I{0,3})$",
    re.IGNORECASE,
)
_ARABIC_RE = re.compile(r"^\d{1,4}$")
# Words before numerals: "dix" spells a Roman number and begins "dix-sept".
_NUMBER_TOKEN = rf"(?:\d{{1,4}}|(?:{NUMBER_WORDS})\b|[ivxlcdm]{{1,12}})"

_LABEL_THEN_NUMBER_RE = re.compile(
    rf"^(?:{CHAPTER_LABELS})\s+(?P<number>{_NUMBER_TOKEN})\b", re.IGNORECASE
)
_NUMBER_THEN_LABEL_RE = re.compile(
    rf"^(?P<number>{NUMBER_WORDS})\s+(?:{CHAPTER_LABELS})\b", re.IGNORECASE
)
_EMBEDDED_LABEL_NUMBER_RE = re.compile(
    rf"\b(?:{CHAPTER_LABELS})\s+{_NUMBER_TOKEN}\b",
    re.IGNORECASE,
)
_STANDALONE_LABEL_RE = re.compile(rf"^(?:{STANDALONE_LABELS})\b", re.IGNORECASE)
_BARE_NUMERAL_RE = re.compile(r"^(?:\d{1,4}|[ivxlcdm]{1,12})[.)]?$", re.IGNORECASE)
_DELIMITED_NUMERAL_RE = re.compile(
    r"^(?P<number>\d{1,4}|[ivxlcdm]{1,12})\s*[.):\-–—]\s+\S", re.IGNORECASE
)
# A number, a space or dash and a capitalised word ("2 Methods",
# "12 – The storm"), but not "1914 nobody remembered" or "3 men came".
_PDF_NUMBERED_HEADING_RE = re.compile(
    r"^(?P<number>\d{1,4}|(?i:[ivxlcdm]{1,12}))"
    r"(?:\s*[-–—.:)]\s+|\s+)(?P<title>[A-ZÀ-ɏΑ-ωЀ-ӿ].*)$"
)
_INITIALS_RE = re.compile(r"^[CDLM]\.\s+")

# Chinese and Japanese chapter and section forms.
_CJK_DIGITS = "一二三四五六七八九十百千兩两零〇"
_CJK_COUNTERS = "章節节回话話卷巻部篇幕册冊"
CJK_CHAPTER_RE = re.compile(rf"^第\s*[{_CJK_DIGITS}\d]{{1,6}}\s*[{_CJK_COUNTERS}]")
_CJK_SECTION_RE = re.compile(rf"^[{_CJK_DIGITS}]{{1,6}}\s*[、.．]")
# Headings that are a word of their own, without a number.
_CJK_STANDALONE = (
    r"プロローグ|エピローグ|楔子|前言|序幕|尾声|尾聲|序|跋|序章|終章|まえがき|あとがき|"
    r"后记|後記|引言|绪论|緒論"
)
_CJK_STANDALONE_RE = re.compile(rf"(?:{_CJK_STANDALONE})")
_MINOR_SECTION_RE = re.compile(
    r"^(?:section|sectie|abschnitt|secci[oó]n|se[cç][aã]o|secção|szakasz|"
    r"seksion|sekcja|parte)\s+(?P<number>\d{1,4}|[ivxlcdm]{1,12}|"
    rf"{NUMBER_WORDS})\b",
    re.IGNORECASE,
)


def is_roman_numeral(value: str) -> bool:
    """Whether a token is a well-formed Roman numeral, not a word like 'did'."""
    token = str(value or "").strip().lower().rstrip(".)")
    return (
        bool(token) and set(token) <= _ROMAN_CHARS and bool(_WELL_FORMED_ROMAN_RE.fullmatch(token))
    )


def _valid_number_token(token: str) -> bool:
    lowered = token.strip().lower()
    if _ARABIC_RE.fullmatch(lowered):
        return True
    if set(lowered) <= _ROMAN_CHARS:
        return is_roman_numeral(lowered)
    return bool(re.match(rf"^(?:{NUMBER_WORDS})\b", lowered, re.IGNORECASE))


def match_label_and_number(text: str) -> re.Match[str] | None:
    """Match a chapter label followed by a valid Arabic, Roman or word number."""
    normalized = " ".join(str(text or "").split())
    for pattern in (_LABEL_THEN_NUMBER_RE, _NUMBER_THEN_LABEL_RE):
        match = pattern.match(normalized)
        if match and _valid_number_token(match.group("number")):
            return match
    return None


def _is_cjk_heading(text: str, *, chapter_only: bool = False) -> bool:
    """Recognise compact CJK chapter lines, not prose that opens with one."""
    if not text or len(text) > 40 or re.search(r"[。！？!?]", text):
        return False
    if CJK_CHAPTER_RE.match(text):
        return True
    if chapter_only:
        return False
    if _CJK_STANDALONE_RE.fullmatch(text):
        return True
    match = _CJK_SECTION_RE.match(text)
    if not match:
        return False
    tail = text[match.end() :].strip()
    # "一、二日で終わる" is prose; a bare "一、" or "一、Chapter" is a heading.
    return not tail or tail[0] not in _CJK_DIGITS and not tail[0].isdigit()


def is_explicit_chapter_heading_text(text: str) -> bool:
    """Whether a line is a chapter label, not prose that cites a chapter."""
    normalized = " ".join(str(text or "").split())
    if re.match(r"^appendi(?:x|ces)\s+[A-Z]\b", normalized, re.IGNORECASE):
        return True
    match = match_label_and_number(normalized)
    if match is None:
        return _is_cjk_heading(normalized, chapter_only=True)
    remainder = normalized[match.end() :].strip()
    if not remainder:
        return True
    return (
        remainder[0] in ".:;,-–—~"
        or normalized.isupper()
        or remainder[0].isdigit()
        or remainder[0].isupper()
    )


def is_numbered_heading(text: str) -> bool:
    """Recognise numbered headings for the agent tools and completeness guard."""
    normalized = " ".join(str(text or "").split())
    if not normalized or _INITIALS_RE.match(normalized):
        return False
    if _is_cjk_heading(normalized):
        return True
    if _BARE_NUMERAL_RE.fullmatch(normalized):
        token = normalized.rstrip(".)")
        return _ARABIC_RE.fullmatch(token) is not None or is_roman_numeral(token)
    delimited = _DELIMITED_NUMERAL_RE.match(normalized)
    if delimited:
        token = delimited.group("number")
        return _ARABIC_RE.fullmatch(token) is not None or is_roman_numeral(token)
    return is_explicit_chapter_heading_text(normalized)


def is_pdf_numbered_heading(text: str) -> bool:
    """A PDF numbered heading needs a number, a space or dash, and a title."""
    normalized = " ".join(str(text or "").split())
    if not normalized or _INITIALS_RE.match(normalized):
        return False
    match = _PDF_NUMBERED_HEADING_RE.match(normalized)
    if match:
        return _valid_number_token(match.group("number"))
    return is_explicit_chapter_heading_text(normalized)


def is_minor_section_heading(text: str) -> bool:
    """Recognise numbered subsections such as 'Section 3'."""
    match = _MINOR_SECTION_RE.match(" ".join(str(text or "").split()))
    return bool(match and _valid_number_token(match.group("number")))


def is_embedded_chapter_label(text: str) -> bool:
    """Whether a chapter label and number appear anywhere in a line."""
    normalized = " ".join(str(text or "").split())
    for match in _EMBEDDED_LABEL_NUMBER_RE.finditer(normalized):
        number = match.group(0).rsplit(None, 1)[-1]
        if _valid_number_token(number):
            return True
    return False


# Patterns re-exported for callers that build HTML selector descriptors.
EXPLICIT_CHAPTER_WORDS = CHAPTER_LABELS
NUMERIC_WORDS = NUMBER_WORDS
STANDALONE_CHAPTER_WORDS = STANDALONE_LABELS
EXPLICIT_CHAPTER_RE = re.compile(rf"^(?:{CHAPTER_LABELS})\s+(?:{_NUMBER_TOKEN})\b", re.IGNORECASE)
EMBEDDED_EXPLICIT_CHAPTER_RE = _EMBEDDED_LABEL_NUMBER_RE
STANDALONE_CHAPTER_RE = _STANDALONE_LABEL_RE
# Number words only after a label; a numeral only alone or before a delimiter.
NUMBERED_HEADING_PATTERN = (
    r"^(?!(?:[CDLM]\.)(?:\s|$))"
    rf"(?:(?:{CHAPTER_LABELS})\s+{_NUMBER_TOKEN}\b"
    # "First Chapter", but not "One part of the story was lost."
    rf"|(?:{NUMBER_WORDS})\s+(?:{CHAPTER_LABELS})\b(?!\s+(?-i:[a-zß-öø-ÿα-ωά-ώа-џ]))"
    rf"|(?:{_CJK_STANDALONE})$"
    r"|(?:\d{1,4}|(?-i:[IVXLCDM]){1,12})(?:[.:)]\s*|\s*[-–—]\s*|$)"
    rf"|[{_CJK_DIGITS}]{{1,6}}[、.．](?![{_CJK_DIGITS}\d])"
    rf"|第[{_CJK_DIGITS}\d]{{1,6}}[{_CJK_COUNTERS}])"
)
