"""Text and caption files saved in older Windows encodings can be imported."""

from __future__ import annotations

import io
import threading
from uuid import uuid4

import pytest

from pandrator.logic import text_reading
from pandrator.logic.dubbing.srt_utils import read_caption_text
from pandrator.logic.text_reading import TextRead, decode_text_bytes
from pandrator.web.accounts.auth import BootstrapTokenStore
from pandrator.web.api import create_app
from pandrator.web.artifacts.artifacts import ArtifactService
from pandrator.web.db.database import Database
from pandrator.web.db.models import Artifact
from pandrator.web.sessions.sessions import SessionService
from pandrator.web.subtitles.subtitle_sources import parse_subtitle_source
from pandrator.web.workflow.workflow_handlers import WorkflowHandlers
from tests.web_test_support import prepare_web_test_data_root

POLISH_PAGE = (
    "Dzień dobry. Wczoraj poszedłem do księgarni i kupiłem nową powieść "
    "o Warszawie, którą czytaliśmy jeszcze w zimie.\n\n"
    "Książka opowiada o rodzinie, która wróciła nad rzekę po wielu latach "
    "i odnalazła dawnych przyjaciół w małym mieście."
)
FRENCH_SRT = (
    "1\n00:00:00,000 --> 00:00:03,000\n"
    "Le café était calme et la naïve élève résumé son étude.\n\n"
    "2\n00:00:03,000 --> 00:00:07,000\n"
    "Elle a préparé des crêpes pour toute la famille avant le départ.\n"
)

# Seventeen languages and the 27 code pages they were saved in (single and
# repeated text). Every case must come back letter for letter.
ENCODING_CASES = [
    (
        "pl",
        "Zażółć gęślą jaźń. Pani Łucja poszła na dworzec, ponieważ pociąg miał przyjechać o świcie; nikt jednak nie wiedział, czy śnieg go nie zatrzyma.",
        ("cp1250", "iso8859_2"),
    ),
    (
        "cs",
        "Posadila se na kufr a počítala světla. Zítra, slečno, řekl nosič docela vlídně, vlak přijede zítra; žádný sníh ho nezastaví.",
        ("cp1250", "iso8859_2"),
    ),
    (
        "hu",
        "Leült a bőröndjére, és megszámolta a lámpákat. Holnap, kisasszony, mondta a hordár, a vonat holnap jön; őszintén.",
        ("cp1250", "iso8859_2"),
    ),
    (
        "ru",
        "Она села на свой сундук и пересчитала фонари. Завтра, барышня, сказал носильщик не без доброты, поезд придёт завтра.",
        ("cp1251", "koi8_r", "cp866", "iso8859_5"),
    ),
    (
        "uk",
        "Вона сіла на свою валізу й порахувала ліхтарі. Завтра, панно, сказав носій, поїзд прийде завтра, їй-богу.",
        ("cp1251", "koi8_u"),
    ),
    (
        "ja",
        "彼女はトランクに腰を下ろし、駅の灯りを数えた。明日ですよ、お嬢さん、と赤帽が言った。列車は明日来ます。",
        ("cp932", "euc_jp"),
    ),
    (
        "zh",
        "她坐在箱子上，数着车站的灯。明天，小姐，搬运工和气地说，火车明天才来。没有人知道雪会不会停。",
        ("gb18030",),
    ),
    (
        "zt",
        "她坐在箱子上，數著車站的燈。明天，小姐，搬運工和氣地說，火車明天才來。沒有人知道雪會不會停。",
        ("big5",),
    ),
    (
        "ko",
        "그녀는 트렁크 위에 앉아 역의 등불을 세었다. 내일입니다, 아가씨, 하고 짐꾼이 친절하게 말했다.",
        ("cp949",),
    ),
    (
        "de",
        "Sie setzte sich auf ihren Koffer und zählte die Laternen. Morgen, gnädiges Fräulein, sagte der Träger, nicht unfreundlich; für heute ist Schluß.",
        ("cp1252", "cp850"),
    ),
    (
        "fr",
        "Elle s’assit sur sa malle et compta les réverbères. Demain, mademoiselle, dit le porteur, l’été dernier déjà… c’était pareil.",
        ("cp1252",),
    ),
    (
        "es",
        "Se sentó sobre su baúl y contó las farolas. Mañana, señorita, dijo el mozo, ¿no lo sabía usted? El tren llegará mañana.",
        ("cp1252",),
    ),
    (
        "el",
        "Κάθισε πάνω στο μπαούλο της και μέτρησε τα φώτα. Αύριο, δεσποινίς, είπε ο αχθοφόρος, όχι χωρίς καλοσύνη.",
        ("cp1253", "iso8859_7"),
    ),
    (
        "tr",
        "Sandığının üstüne oturdu ve ışıkları saydı. Yarın, küçük hanım, dedi hamal, tren yarın gelecek; şimdi değil.",
        ("cp1254",),
    ),
    (
        "he",
        "היא ישבה על המזוודה וספרה את האורות. מחר, גברתי, אמר הסבל, הרכבת תבוא מחר.",
        ("cp1255",),
    ),
    (
        "ar",
        "جلست على حقيبتها وعدت المصابيح. غدا يا آنسة قال الحمال بلطف، سيأتي القطار غدا.",
        ("cp1256",),
    ),
    (
        "lt",
        "Ji atsisėdo ant savo lagamino ir suskaičiavo žibintus. Rytoj, panele, tarė nešikas, traukinys atvyks rytoj.",
        ("cp1257",),
    ),
]


def test_decode_text_bytes_prefers_bom_and_strict_utf8():
    assert decode_text_bytes(POLISH_PAGE.encode("utf-8"), "a.txt") == TextRead(
        POLISH_PAGE, "utf-8", False
    )
    assert decode_text_bytes(POLISH_PAGE.encode("utf-8-sig"), "a.txt") == TextRead(
        POLISH_PAGE, "utf-8-sig", False
    )
    assert decode_text_bytes(POLISH_PAGE.encode("utf-16"), "a.txt") == TextRead(
        POLISH_PAGE, "utf-16", False
    )


def test_decode_text_bytes_guesses_windows_code_pages_and_names_them():
    polish = decode_text_bytes(POLISH_PAGE.encode("cp1250"), "polish.txt")
    assert polish.text == POLISH_PAGE
    assert polish.guessed is True
    assert polish.encoding.lower() == "cp1250"
    assert polish.report == {"text_encoding": polish.encoding, "text_encoding_guessed": True}

    french = decode_text_bytes(FRENCH_SRT.encode("cp1252"), "french.srt")
    assert french.encoding.lower() == "cp1252"
    assert "crêpes" in french.text
    assert french.guessed is True


@pytest.mark.parametrize(
    ("language", "text", "encodings"),
    ENCODING_CASES,
    ids=[case[0] for case in ENCODING_CASES],
)
def test_seventeen_languages_in_every_code_page(language, text, encodings):
    for encoding in encodings:
        for repeats in (1, 30):
            raw = "\n".join([text] * repeats).encode(encoding)
            decoded = decode_text_bytes(raw, f"{language}-{encoding}.txt")
            assert decoded.text == raw.decode(encoding)
            assert decoded.guessed is True
            assert decoded.report["text_encoding_guessed"] is True


def test_table_text_length_equals_the_decoded_file_length():
    for language, text, encodings in ENCODING_CASES:
        for encoding in encodings:
            raw = "\n".join([text] * 30).encode(encoding)
            decoded = decode_text_bytes(raw, f"{language}-{encoding}.txt")
            assert len(decoded.text) == len(raw.decode(encoding))
            assert decoded.damaged == 0


def test_a_stray_byte_after_three_hundred_kilobytes_does_not_cut_the_book():
    from pandrator.logic.text_reading import decode_text_bytes

    page = ENCODING_CASES[0][1]
    base = "\n".join([page] * 4000).encode("cp1250")
    raw = base[:300_000] + b"\x81" + base[300_000:]
    decoded = decode_text_bytes(raw, "long-polish.txt")
    assert decoded.encoding == "cp1250"
    assert len(decoded.text) == len(raw)
    assert decoded.damaged == 1
    assert decoded.report["text_encoding_damaged"] == 1


def test_a_single_bad_byte_is_reported_next_to_the_encoding():
    page = ENCODING_CASES[0][1]
    base = "\n".join([page] * 4000).encode("utf-8")
    raw = base[:100_000] + b"\x81" + base[100_000:]
    decoded = decode_text_bytes(raw, "damaged-utf8.txt")
    assert decoded.encoding == "utf-8"
    assert decoded.guessed is False
    assert decoded.damaged == 1
    assert decoded.report["text_encoding_damaged"] == 1

    cp1250 = "\n".join([page] * 4000).encode("cp1250")
    damaged_cp = cp1250[:100_000] + b"\x81" + cp1250[100_000:]
    from_cp = decode_text_bytes(damaged_cp, "damaged-cp1250.txt")
    assert from_cp.encoding == "cp1250"
    assert from_cp.damaged == 1
    assert from_cp.report["text_encoding_damaged"] == 1


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16", "utf-32"])
def test_a_damaged_byte_behind_a_byte_order_mark_keeps_the_named_encoding(encoding):
    text = "A short book about a café.\n" * 100
    raw = text.encode(encoding) + b"\x81"

    decoded = decode_text_bytes(raw, "marked.txt")

    assert decoded.text == text + "\ufffd"
    assert decoded.encoding == encoding
    assert decoded.damaged == 1


@pytest.mark.parametrize(
    ("text", "encoding"),
    [
        # Each of these is also valid in a multibyte encoding.
        ("Bonjour, ça va ?", "cp1252"),
        ("Łódź czeka.", "iso8859_2"),
        ("Őszintén.", "cp1250"),
        ("Где ты?", "cp1251"),
        ("Była", "cp1250"),
        ("ПРИВЕТ", "cp1251"),
    ],
)
def test_a_short_caption_is_not_read_as_an_east_asian_one(text, encoding):
    raw = f"1\n00:00:01,000 --> 00:00:03,000\n{text}\n".encode(encoding)

    assert decode_text_bytes(raw, "short.srt").text == raw.decode(encoding)


@pytest.mark.parametrize(
    ("text", "encoding"),
    [
        ("こんにちは。", "cp932"),
        ("どこですか？", "euc_jp"),
        ("明日来ます", "cp932"),
        ("她坐在箱子上，数着车站的灯。", "gb18030"),
        ("我們走吧", "big5"),
        ("안녕하세요", "cp949"),
        ("謝謝", "big5"),
        ("警察署", "cp932"),
    ],
)
def test_a_short_east_asian_caption_is_still_read(text, encoding):
    raw = f"1\n00:00:01,000 --> 00:00:03,000\n{text}\n".encode(encoding)

    assert decode_text_bytes(raw, "short.srt").text == raw.decode(encoding)


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16", "utf-32"])
def test_the_old_line_separator_is_no_damage(encoding):
    text = "First line\x85Second line."

    assert decode_text_bytes(text.encode(encoding), "lines.txt").text == text


def test_a_very_large_upload_is_judged_by_its_beginning(tmp_path, monkeypatch):
    monkeypatch.setattr(text_reading, "_UPLOAD_CHECK_BYTES", 4_000)
    seen: list[int] = []
    decode = text_reading.decode_text_bytes
    monkeypatch.setattr(
        text_reading,
        "decode_text_bytes",
        lambda raw, name: seen.append(len(raw)) or decode(raw, name),
    )
    book = tmp_path / "upload.part"
    book.write_bytes("\n".join([ENCODING_CASES[0][1]] * 500).encode("cp1250"))

    read = text_reading.validate_text_source(book, "large.txt")

    assert (read.encoding, read.damaged) == ("cp1250", 0)
    assert seen and seen[0] <= 4_000
    book.write_bytes(bytes(range(256)) * 100)
    with pytest.raises(ValueError, match="large.txt.*Save the file as UTF-8"):
        text_reading.validate_text_source(book, "large.txt")


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "utf-16", "utf-32"])
@pytest.mark.parametrize(
    "text",
    ["Zażółć gęślą 謝謝.\n", "Zażółć gęślą 謝謝. ", "話"],
    ids=["lines", "one-line", "signs"],
)
def test_the_beginning_of_a_large_upload_ends_with_a_whole_character(
    tmp_path, monkeypatch, encoding, text
):
    book = tmp_path / "upload.part"
    book.write_bytes((text * 2_000).encode(encoding))
    for limit in range(1_000, 1_009):
        monkeypatch.setattr(text_reading, "_UPLOAD_CHECK_BYTES", limit)

        read = text_reading.validate_text_source(book, "large.txt")

        assert (read.encoding, read.damaged) == (encoding, 0)


@pytest.mark.parametrize(
    ("encoding", "text"),
    [
        ("cp932", "警察署の前で待っていました。"),
        ("big5", "他在警察局前面等了很久。"),
        ("gb18030", "他在警察局前面等了很久。"),
        ("cp949", "그는 경찰서 앞에서 기다렸다."),
    ],
)
def test_one_long_line_is_judged_in_the_encoding_of_the_whole_file(
    tmp_path, monkeypatch, encoding, text
):
    book = tmp_path / "upload.part"
    book.write_bytes((text * 200).encode(encoding))
    whole = text_reading.read_text_file(book)
    assert whole.text == text * 200
    for limit in range(1_000, 1_006):
        monkeypatch.setattr(text_reading, "_UPLOAD_CHECK_BYTES", limit)

        read = text_reading.validate_text_source(book, "large.txt")

        assert text.startswith(read.text[:5]) and read.damaged == 0


def test_a_file_of_all_byte_values_is_refused():
    with pytest.raises(ValueError, match="Save the file as UTF-8"):
        decode_text_bytes(bytes(range(256)), "binary.txt")


def test_a_clean_megabyte_of_utf8_never_goes_through_the_guess(monkeypatch):
    from pandrator.logic import text_reading

    def no_guess(*_args, **_kwargs):
        raise AssertionError("clean UTF-8 must not be guessed")

    monkeypatch.setattr(text_reading, "_choose_code_page", no_guess)
    raw = ("\n".join([ENCODING_CASES[0][1]] * 8000)).encode("utf-8")
    assert len(raw) > 1_000_000
    decoded = text_reading.decode_text_bytes(raw, "clean.txt")
    assert decoded.encoding == "utf-8"
    assert decoded.guessed is False
    assert decoded.damaged == 0
    assert decoded.report == {}


def test_unreadable_file_asks_for_utf8(tmp_path):
    path = tmp_path / "broken.txt"
    path.write_bytes(bytes([0xFF, 0xFE, 0x00, 0x01, 0x81, 0x00, 0x8D, 0x00, 0x00, 0xC3, 0x28]))
    with pytest.raises(ValueError, match="broken.txt.*Save the file as UTF-8"):
        read_caption_text(path)


@pytest.fixture(scope="module")
def prepared_text(tmp_path_factory):
    paths = prepare_web_test_data_root(tmp_path_factory.mktemp("encodings"))
    database = Database(paths.database)

    def prepare(raw: bytes, filename: str) -> tuple[list[str], dict]:
        project = SessionService(database).create("Encoding book")
        (paths.sessions / project.storage_key).mkdir(exist_ok=True)
        path = paths.uploads / f"{uuid4()}-{filename}"
        path.write_bytes(raw)
        source = ArtifactService(database, paths).register(
            path, kind="source", role="upload", session_id=project.id
        )
        handlers = WorkflowHandlers(database, paths)
        clean = handlers.clean_source(
            {
                "session_id": project.id,
                "source_artifact_id": source.id,
                "settings": {},
            },
            lambda *_args: None,
            threading.Event(),
        )
        plan = handlers.prepare_text(
            {
                "session_id": project.id,
                "source_artifact_id": clean["artifact_id"],
                "settings": {"language": "pl"},
            },
            lambda *_args: None,
            threading.Event(),
        )
        import json

        rows = json.loads(paths.managed_path(plan["path"]).read_text(encoding="utf-8"))
        return [row["original_sentence"] for row in rows], clean["report"]

    yield prepare
    database.dispose()


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "utf-16", "cp1250"])
def test_polish_page_reaches_prepared_text_in_every_encoding(prepared_text, encoding):
    sentences, report = prepared_text(POLISH_PAGE.encode(encoding), f"polish-{encoding}.txt")
    assert sentences
    assert " ".join(sentences).startswith("Dzień dobry.")
    assert "Warszawie" in " ".join(sentences)
    if encoding == "cp1250":
        assert report["text_encoding_guessed"] is True
        assert report["text_encoding"].lower() == "cp1250"
    else:
        assert "text_encoding_guessed" not in report


@pytest.mark.parametrize("ending", ["\r\n", "\r"], ids=["windows", "old-mac"])
def test_a_text_with_the_line_ends_of_another_system_keeps_its_paragraphs(
    tmp_path, prepared_text, ending
):
    book = "The first paragraph.\n\nThe second one\ngoes on here.\n\nThe third."
    plain, _report = prepared_text(book.encode(), "plain.txt")

    other, _report = prepared_text(book.replace("\n", ending).encode(), "other.txt")

    assert other == plain
    assert len(plain) >= 3
    path = tmp_path / "read.txt"
    path.write_bytes(book.replace("\n", ending).encode("cp1252"))
    assert text_reading.read_text_file(path).text == book


def test_preparing_narration_says_that_characters_were_damaged(tmp_path):
    paths = prepare_web_test_data_root(tmp_path)
    database = Database(paths.database)
    project = SessionService(database).create("Damaged book")
    (paths.sessions / project.storage_key).mkdir(exist_ok=True)
    path = paths.uploads / "damaged.txt"
    path.write_bytes(("A short book about a café.\n" * 100).encode("utf-8") + b"\x81")
    source = ArtifactService(database, paths).register(
        path, kind="source", role="upload", session_id=project.id
    )
    messages: list[str] = []

    result = WorkflowHandlers(database, paths).prepare_text(
        {"session_id": project.id, "source_artifact_id": source.id, "settings": {}},
        lambda _fraction, message: messages.append(message),
        threading.Event(),
    )

    assert result["report"]["text_encoding_damaged"] == 1
    assert "could not be read" in result["warnings"][0]
    assert "could not be read" in messages[-1]
    with database.session() as session:
        metadata = session.get(Artifact, result["artifact_id"]).metadata_json
    assert metadata["text_encoding_damaged"] == 1
    database.dispose()


@pytest.fixture
def web(tmp_path):
    bootstrap = BootstrapTokenStore()
    app = create_app(data_root=str(tmp_path / "data"), testing=True, bootstrap_tokens=bootstrap)
    client = app.test_client()
    token = client.post("/api/v1/auth/bootstrap", json={"token": bootstrap.issue()})
    headers = {"X-CSRF-Token": token.get_json()["csrf_token"]}
    database = app.extensions["pandrator"]["database"]
    yield client, headers, database
    database.dispose()


def _multipart(client, headers, data: bytes, name: str):
    return client.post("/api/v1/uploads", data={"file": (io.BytesIO(data), name)}, headers=headers)


def _chunked(client, headers, data: bytes, name: str):
    started = client.post(
        "/api/v1/uploads/init",
        json={"filename": name, "size_bytes": len(data)},
        headers=headers | {"Idempotency-Key": f"read-{uuid4()}"},
    ).get_json()
    client.put(
        f"/api/v1/uploads/{started['id']}/chunks/0",
        data=data,
        content_type="application/octet-stream",
        headers=headers,
    )
    return client.post(f"/api/v1/uploads/{started['id']}/complete", headers=headers)


@pytest.mark.parametrize("upload", [_multipart, _chunked])
def test_an_uploaded_text_file_is_read_and_reported_under_its_own_name(web, upload):
    client, headers, database = web

    refused = upload(client, headers, bytes(range(256)), "binary.txt")

    assert refused.status_code in {409, 422}, refused.get_json()
    assert "Save the file as UTF-8" in str(refused.get_json())

    accepted = upload(client, headers, POLISH_PAGE.encode("cp1250"), "polish.txt")

    assert accepted.status_code == 201, accepted.get_json()
    with database.session() as session:
        metadata = session.get(Artifact, accepted.get_json()["artifact_id"]).metadata_json
    assert metadata["text_encoding"] == "cp1250"
    assert metadata["text_encoding_guessed"] is True


def test_windows_1252_srt_reaches_prepared_captions(tmp_path):
    path = tmp_path / "napisy.srt"
    path.write_bytes(FRENCH_SRT.encode("cp1252"))
    text = read_caption_text(path)
    cues = parse_subtitle_source(text, "srt")
    assert [cue.text for cue in cues] == [
        "Le café était calme et la naïve élève résumé son étude.",
        "Elle a préparé des crêpes pour toute la famille avant le départ.",
    ]


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16"])
def test_earlier_damage_does_not_keep_a_cut_character_in_a_marked_upload(
    tmp_path, monkeypatch, encoding
):
    # A stray byte, or half a surrogate pair, near the start of one long line.
    stray = b"\x81" if encoding == "utf-8-sig" else b"\x00\xd8"
    mark = "".encode(encoding)
    rest = ("\U0001d11e" * 2_000).encode(encoding)[len(mark) :]
    book = tmp_path / "upload.part"
    book.write_bytes(mark + "a".encode(encoding)[len(mark) :] * 600 + stray + rest)
    for limit in range(2_000, 2_005):
        monkeypatch.setattr(text_reading, "_UPLOAD_CHECK_BYTES", limit)

        read = text_reading.validate_text_source(book, "large.txt")

        assert (read.encoding, read.damaged) == (encoding, 1), limit
