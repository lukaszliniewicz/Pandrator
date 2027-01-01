import re
import threading
import wave
from array import array
from dataclasses import replace

import pytest

from pandrator.logic.cancellable_process import ProcessCancelled
from pandrator.logic.dubbing import caption_alignment
from pandrator.logic.dubbing.caption_alignment import (
    CaptionAlignmentError,
    SpeechSpan,
    align_caption_cues,
    build_alignment_batches,
    build_alignment_windows,
    build_overlap_clusters,
    map_ctc_words_to_cues,
    normalize_alignment_settings,
    parse_ctc_words,
    parse_vad_export,
    validate_cue_words,
)
from pandrator.logic.dubbing.crispasr import CrispASRError
from pandrator.logic.dubbing.word_letters import letters
from pandrator.logic.media_edit import MediaCue, MediaWord, media_cue_word_coverage


def _cue(cue_id, start_ms, end_ms, text="word", speaker=None):
    return MediaCue(cue_id, start_ms, end_ms, text, speaker=speaker)


def _normalized_wav(path, duration_seconds=12):
    with wave.open(str(path), "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(16000)
        output.writeframes(b"\0\0" * 16000 * duration_seconds)
    return path


def test_alignment_settings_enforce_the_timing_quality_safety_floor():
    normalized = normalize_alignment_settings(
        {
            "caption_alignment_min_confidence": 0.1,
            "caption_alignment_fallback_coverage": 0.1,
        }
    )

    assert normalized["caption_alignment_min_confidence"] == 0.5
    assert normalized["caption_alignment_fallback_coverage"] == 0.1


def test_overlap_clusters_are_strict_and_keep_original_order_and_outside_cues():
    cues = (
        _cue("late", 100, 300),
        _cue("first", 0, 200),
        _cue("touching", 300, 450),
        _cue("outside", 1000, 1200),
    )

    clusters, outside = build_overlap_clusters(cues, duration_ms=1000)

    assert [[cue.id for cue in cluster] for cluster in clusters] == [
        ["late", "first"],
        ["touching"],
    ]
    assert [cue.id for cue in outside] == ["outside"]


def test_first_pass_requests_isolate_every_cue_and_enforce_bounds():
    overlap = (
        _cue("a", 1000, 3000, "a"),
        _cue("b", 2000, 4000, "b"),
    )
    second = (_cue("c", 7000, 8000, "c"),)
    third = (_cue("d", 12000, 13000, "d"),)
    oversized = (_cue("over", 20000, 21000, " ".join(f"w{i}" for i in range(161))),)

    batches = build_alignment_batches(
        (overlap, second, third, oversized),
        duration_ms=30000,
        padding_ms=1000,
        batch_seconds=10,
    )

    assert [batch.target_cue_id for batch in batches] == ["a", "b", "c", "d"]
    assert [[cue.id for cue in batch.cues] for batch in batches] == [
        ["a", "b", "c"],
        ["a", "b", "c"],
        ["c", "d"],
        ["d"],
    ]
    assert all("over" not in {cue.id for cue in batch.cues} for batch in batches)
    assert all(
        batch.end_ms - batch.start_ms <= 10000 and batch.token_count <= 160 for batch in batches
    )
    assert all(batch.target_cue_id in {cue.id for cue in batch.cues} for batch in batches)


def test_large_overlap_cluster_still_aligns_each_bounded_cue_once(tmp_path):
    normalized = _normalized_wav(tmp_path / "normalized.wav")
    first_tokens = " ".join(f"a{i}" for i in range(81))
    second_tokens = " ".join(f"b{i}" for i in range(81))
    cues = (
        _cue("first", 1000, 3000, first_tokens),
        _cue("second", 2000, 4000, second_tokens),
    )
    calls = []

    def runner(_clip, text_path, *_args, **_kwargs):
        tokens = text_path.read_text(encoding="utf-8").split()
        calls.append(tokens)
        return [
            {"word": token, "start": 1.0 + index * 0.01, "end": 1.005 + index * 0.01}
            for index, token in enumerate(tokens)
        ]

    result = align_caption_cues(normalized, cues, ctc_runner=runner)

    assert result.metrics["alignment_request_strategy"] == "windows_then_independent_targets"
    assert (
        result.metrics["alignment_endpoint_strategy"]
        == "ctc_onsets_with_shifted_caption_duration_cap"
    )
    assert result.diagnostics.first_pass_batch_count == 1
    assert result.diagnostics.ctc_request_count == 1
    assert result.diagnostics.oversized_cue_count == 0
    assert [len(tokens) for tokens in calls] == [162]
    assert result.diagnostics.accepted_cue_count == 2
    assert result.diagnostics.accepted_token_count == 162
    assert result.diagnostics.alignment_coverage == 1.0


def test_individual_cue_over_token_budget_is_rejected_without_ctc_invocation(tmp_path):
    normalized = _normalized_wav(tmp_path / "normalized.wav")
    cue = _cue("too-big", 1000, 3000, " ".join(f"w{i}" for i in range(161)))
    invoked = False

    def runner(*_args, **_kwargs):
        nonlocal invoked
        invoked = True
        return []

    result = align_caption_cues(normalized, (cue,), ctc_runner=runner)

    assert not invoked
    assert result.diagnostics.oversized_cue_count == 1
    assert set(result.diagnostics.failed_cue_ids) == {"too-big"}
    assert "cue_exceeds_ctc_limits" in result.diagnostics.failed_cue_ids["too-big"]
    assert result.diagnostics.accepted_cue_count == 0


def test_ctc_validation_enforces_surfaces_count_windows_spans_and_quality():
    cue = _cue("cue", 1000, 2000, "Hello world")
    valid = [
        {"word": "Hello", "start": 1.1, "end": 1.3},
        {"word": "world", "start": 1.5, "end": 1.8},
    ]

    accepted, reason, quality = validate_cue_words(
        cue,
        valid,
        padding_ms=200,
        vad_spans=(SpeechSpan(0, 2000),),
        vad_enabled=True,
        min_confidence=0.5,
        duration_ms=3000,
    )

    assert reason is None
    assert quality == 1.0
    assert accepted.timing_source == "ctc_alignment"
    assert [word.text for word in accepted.words] == ["Hello", "world"]
    assert (accepted.start_ms, accepted.end_ms) == (1100, 1800)
    assert all(word.confidence == 1.0 for word in accepted.words)

    tailed, reason, quality = validate_cue_words(
        cue,
        [
            {"word": "Hello", "start": 1.1, "end": 1.3},
            {"word": "world", "start": 1.5, "end": 3.9},
        ],
        padding_ms=200,
        vad_spans=(SpeechSpan(0, 3000),),
        vad_enabled=True,
        min_confidence=0.5,
        duration_ms=4000,
    )
    assert reason is None
    assert quality == 1.0
    assert tailed.words[-1].end_ms == 2100

    cases = (
        (valid[:1], "wrong_count"),
        ([{"word": "other", "start": 1.1, "end": 1.3}, valid[1]], "wrong_surface"),
        ([{"word": "Hello", "start": 0.7, "end": 1.0}, valid[1]], "out_of_window"),
        (
            [
                {"word": "Hello", "start": 1.3, "end": 1.7},
                {"word": "world", "start": 1.5, "end": 1.6},
            ],
            "nonmonotonic",
        ),
    )
    for words, expected_reason in cases:
        _rejected, rejected_reason, rejected_quality = validate_cue_words(
            cue,
            words,
            padding_ms=200,
            vad_spans=(SpeechSpan(0, 2000),),
            vad_enabled=True,
            min_confidence=0.5,
            duration_ms=3000,
        )
        assert rejected_reason == expected_reason
        assert rejected_quality == 0.0

    long_cue = _cue("long", 1000, 4500, "Hello world")
    _rejected, rejected_reason, rejected_quality = validate_cue_words(
        long_cue,
        [{"word": "Hello", "start": 1.0, "end": 3.6}, valid[1]],
        padding_ms=500,
        vad_spans=(SpeechSpan(0, 5000),),
        vad_enabled=True,
        min_confidence=0.5,
        duration_ms=6000,
    )
    assert rejected_reason == "overlong_word"
    assert rejected_quality == 0.0


def test_ctc_vad_tolerance_support_and_no_vad_quality_basis():
    cue = _cue("cue", 1000, 2000, "one two")
    words = [
        {"word": "one", "start": 1.0, "end": 1.2},
        {"word": "two", "start": 1.6, "end": 1.8},
    ]

    _accepted, reason, quality = validate_cue_words(
        cue,
        words,
        padding_ms=200,
        vad_spans=(SpeechSpan(1220, 1400),),
        vad_enabled=True,
        min_confidence=0.5,
        duration_ms=3000,
    )
    assert reason is None
    assert quality == 0.5  # first midpoint is supported by the 120 ms tolerance

    _rejected, reason, quality = validate_cue_words(
        cue,
        words,
        padding_ms=200,
        vad_spans=(SpeechSpan(1300, 1400),),
        vad_enabled=True,
        min_confidence=0.5,
        duration_ms=3000,
    )
    assert reason == "inadequate_speech_support"
    assert quality == 0.0

    _accepted, reason, quality = validate_cue_words(
        cue,
        words,
        padding_ms=200,
        vad_enabled=False,
        min_confidence=0.5,
        duration_ms=3000,
    )
    assert reason is None
    assert quality == 0.75


def test_ctc_parser_requires_the_crispasr_word_contract():
    with pytest.raises(CaptionAlignmentError):
        parse_ctc_words([{"text": "hello", "start": 0.0, "end": 0.2}])


def test_align_caption_cues_keeps_one_bad_cue_from_poisoning_neighbours(tmp_path):
    normalized = _normalized_wav(tmp_path / "normalized.wav")
    cues = (
        _cue("alpha", 1000, 2000, "Alpha", speaker="Pascal Schilling"),
        _cue("beta", 1500, 2500, "Beta"),
        _cue("gamma", 8000, 9000, "Gamma"),
    )
    calls = []

    def runner(_clip, text_path, _output, _settings, _event):
        text = text_path.read_text(encoding="utf-8")
        calls.append(text)
        if text == "Alpha Beta Gamma":
            return [
                {"word": "poison", "start": 1.1, "end": 1.3},
                {"word": "Beta", "start": 1.5, "end": 1.7},
                {"word": "Gamma", "start": 8.1, "end": 8.3},
            ]
        return [{"word": "Gamma", "start": 2.1, "end": 2.3}]

    result = align_caption_cues(
        normalized,
        cues,
        {"caption_alignment_batch_seconds": 30},
        ctc_runner=runner,
    )

    # All in one window, and the bad one once more on its own.
    assert calls == ["Alpha Beta Gamma", "Alpha Beta Gamma"]
    assert all("Pascal Schilling" not in text for text in calls)
    assert result.diagnostics.first_pass_batch_count == 1
    assert result.diagnostics.ctc_request_count == 2
    assert result.metrics["windowed_cue_count"] == 2
    assert result.diagnostics.overlap_cluster_count == 2
    assert result.diagnostics.accepted_cue_count == 2
    assert result.diagnostics.accepted_token_count == 2
    assert result.diagnostics.alignment_coverage == 2 / 3
    assert result.diagnostics.failed_cue_ids == {"alpha": ["wrong_surface"]}
    assert result.cues[0].speaker == "Pascal Schilling"
    assert [cue.timing_source for cue in result.cues] == [
        "caption",
        "ctc_alignment",
        "ctc_alignment",
    ]
    assert [word.text for cue in result.cues for word in cue.words] == [
        "Beta",
        "Gamma",
    ]


def test_align_caption_cues_pre_cancel_never_invokes_runner(tmp_path):
    normalized = _normalized_wav(tmp_path / "normalized.wav", duration_seconds=2)
    event = threading.Event()
    event.set()
    invoked = False

    def runner(*_args):
        nonlocal invoked
        invoked = True
        return []

    with pytest.raises(ProcessCancelled):
        align_caption_cues(
            normalized,
            (_cue("cue", 100, 500, "word"),),
            ctc_runner=runner,
            cancel_event=event,
        )
    assert not invoked


def test_one_crispasr_process_failure_rejects_only_its_target(tmp_path):
    normalized = _normalized_wav(tmp_path / "normalized.wav")
    cues = (
        _cue("first", 1000, 2000, "First"),
        _cue("second", 4000, 5000, "Second"),
    )
    calls = []

    def runner(_clip, text, _output, _settings, _event):
        calls.append(text.read_text(encoding="utf-8"))
        if "First" in calls[-1]:
            raise CrispASRError("synthetic process failure")
        return [{"word": "Second", "start": 2.1, "end": 2.4}]

    result = align_caption_cues(normalized, cues, ctc_runner=runner)

    assert calls == ["First Second", "First Second", "Second"]
    assert result.diagnostics.failed_cue_ids == {"first": ["synthetic process failure"]}
    assert [cue.timing_source for cue in result.cues] == [
        "caption",
        "ctc_alignment",
    ]


def test_parse_real_crispasr_vad_export_schema():
    payload = {
        "crispasr_vad": {
            "version": 1,
            "kind": "vad_segments",
            "sample_rate": 16000,
            "num_slices": 2,
            "slices": [
                {"start": 1600, "end": 4800, "t0_cs": 10, "t1_cs": 30},
                {"start": 6400, "end": 8000, "t0_cs": 40, "t1_cs": 50},
            ],
        }
    }

    spans = parse_vad_export(payload, duration_ms=1000)
    # The raw sample offsets are authoritative and are converted to absolute
    # half-open milliseconds.
    assert tuple((span.start_ms, span.end_ms) for span in spans) == (
        (100, 300),
        (400, 500),
    )


def test_parse_vad_export_rejects_unwrapped_schema():
    try:
        parse_vad_export(
            {
                "version": 1,
                "kind": "vad_segments",
                "sample_rate": 16000,
                "segments": [{"start": 0, "end": 1600}],
            },
            duration_ms=1000,
        )
    except CaptionAlignmentError:
        pass
    else:
        raise AssertionError("unwrapped VAD payload must not be accepted")


@pytest.mark.parametrize(
    "language,text,resolved,source",
    [
        ("pl", "Polski tekst", "pl", "explicit"),
        ("ja", "日本語字幕", "ja", "explicit"),
        ("auto", "Polski tekst", "auto", "unresolved"),
        ("auto", "日本語の字幕です", "ja", "caption_script_hint"),
        ("auto", "日本語字幕", "zh", "caption_script_hint"),
    ],
)
def test_alignment_language_resolution_is_explicit_hint_or_unresolved(
    tmp_path, language, text, resolved, source
):
    normalized = _normalized_wav(tmp_path / "normalized.wav", duration_seconds=2)
    result = align_caption_cues(
        normalized,
        (_cue("target", 100, 500, text),),
        {"stt_engine": "auto", "stt_language": language},
        ctc_runner=lambda *_args: [],
    )
    assert result.resolved_language == resolved
    assert result.language_resolution["source"] == source
    assert result.language_resolution["is_detection_proof"] is False
    metrics = result.metrics
    assert metrics["resolved_language"] == resolved
    metrics["language_resolution"]["source"] = "changed"
    assert result.language_resolution["source"] == source


@pytest.mark.parametrize("validator", [validate_cue_words])
@pytest.mark.parametrize("representation", ["records", "objects", "mixed"])
@pytest.mark.parametrize(
    "text, surfaces",
    [
        ("Hello world.", ("Hello", "world.")),
        ("日本語です。", ("日本語です。",)),
    ],
)
def test_qwen_validation_accepts_declared_media_words(validator, representation, text, surfaces):
    cue = _cue("qwen-admitted", 0, 1000, text)
    records = [
        {"word": surface, "start": (100 + index * 400) / 1000, "end": (400 + index * 400) / 1000}
        for index, surface in enumerate(surfaces)
    ]
    words = tuple(
        MediaWord(
            record["word"],
            round(record["start"] * 1000),
            round(record["end"] * 1000),
            confidence=0.1,
        )
        if representation == "objects" or (representation == "mixed" and index == 0)
        else dict(record)
        for index, record in enumerate(records)
    )
    original = tuple(words)
    expected = validate_cue_words(cue, records, padding_ms=0, qwen_units=True)
    actual = validator(cue, words, padding_ms=0, qwen_units=True)
    assert expected[1] is None
    assert actual == expected
    assert actual[0].timing_source == "qwen3_alignment"
    assert words == original


@pytest.mark.parametrize("sample_rate", [None, "invalid"])
def test_missing_vad_rate_retains_controlled_error(sample_rate):
    with pytest.raises(CaptionAlignmentError, match="VAD sample rate is invalid"):
        parse_vad_export(
            {
                "crispasr_vad": {
                    "version": 1,
                    "kind": "vad_segments",
                    "sample_rate": sample_rate,
                    "slices": [],
                }
            },
            duration_ms=1000,
        )


@pytest.mark.parametrize(
    "word, reason",
    [
        (MediaWord("Other", 100, 900), "wrong_surface"),
        (MediaWord("Hello", 1200, 1300), "out_of_window"),
    ],
)
def test_qwen_media_word_conversion_retains_surface_and_window_guards(word, reason):
    updated, actual_reason, quality = validate_cue_words(
        _cue("qwen-rejected", 0, 1000, "Hello"),
        (word,),
        padding_ms=0,
        qwen_units=True,
    )
    assert actual_reason == reason
    assert quality == 0.0
    assert updated.words == ()
    assert updated.timing_source == "caption"


# A stand-in that cuts a text as CrispASR 0.8.40 does (``tokenise_display_words``): at every
# mark but the plain apostrophe, which then stays with the word before it.
_MARK = re.compile("[!-&(-/:-@\\[-`{-~\u2000-\u206f]")


def _as_crispasr_cuts(text):
    units, prefix, fresh = [], "", True
    for character in text:
        if character.isspace():
            fresh = True
        elif _MARK.match(character):
            fresh = True
            if character in "([{\u2018\u201c" or not units:
                prefix += character
            else:
                units[-1] += character
        elif fresh:
            units.append(prefix + character)
            prefix, fresh = "", False
        else:
            units[-1] += character
    return units


class _Aligner:
    """Knows when each word of a recording is said, and hears one clip at a time."""

    def __init__(self, folder, said):
        # Each 10 ms of the recording holds its own number, so a clip knows where it is from.
        self.said, self.texts, self.seconds = [], [], []
        end = 0
        for start_ms, end_ms, text in said:
            units = _as_crispasr_cuts(text)
            step = (end_ms - start_ms) / len(units)
            self.said += [
                (
                    letters(unit),
                    (start_ms + at * step) / 1000,
                    (start_ms + (at + 0.8) * step) / 1000,
                )
                for at, unit in enumerate(units)
            ]
            end = max(end, end_ms)
        self.recording = folder / "recording.wav"
        with wave.open(str(self.recording), "wb") as output:
            output.setparams((1, 2, 16000, 0, "NONE", ""))
            for number in range(end // 10 + 300):
                output.writeframes(array("h", [number] * 160).tobytes())

    def __call__(self, clip, text, _output, _settings, _event):
        with wave.open(str(clip), "rb") as source:
            first = array("h", source.readframes(1))[0] / 100
            self.seconds.append(round(source.getnframes() / 16000, 2))
        self.texts.append(text.read_text(encoding="utf-8"))
        heard = [word for word in self.said if word[1] >= first]
        words, place, last = [], 0, 0.0
        for unit in _as_crispasr_cuts(self.texts[-1]):
            at = next(
                (at for at in range(place, len(heard)) if heard[at][0] == letters(unit)), None
            )
            if at is None:
                start, end = last, last  # Nobody says it.
            else:
                place = at + 1
                start, end = heard[at][1] - first, heard[at][2] - first
            words.append({"word": unit, "start": start, "end": end})
            last = end
        return words


def _captions(said, *, shift=0):
    return tuple(
        _cue(f"c{number:03}", max(0, start + shift), end + shift, text)
        for number, (start, end, text) in enumerate(said)
    )


@pytest.mark.parametrize("second", ["Yes.", "Oh, yes."])
def test_one_heard_answer_is_not_given_to_the_first_of_two_captions(tmp_path, second):
    cues = (_cue("first", 1000, 2000, "Yes."), _cue("second", 3000, 4000, second))

    def heard_once(clip, text, _output, _settings, _event):
        # Only the second "yes" is heard, whatever was asked for.
        with wave.open(str(clip), "rb") as source:
            length = source.getnframes() / 16000
        if "Yes. " in text.read_text(encoding="utf-8") and length > 4:
            return [{"word": "Yes.", "start": 3.1, "end": 3.5}]
        return []

    result = align_caption_cues(
        _normalized_wav(tmp_path / "audio.wav"), cues, ctc_runner=heard_once
    )
    assert [(cue.start_ms, cue.end_ms) for cue in result.cues] == [(1000, 2000), (3000, 4000)]


def test_a_caption_keeps_its_times_when_the_same_word_comes_much_later(tmp_path):
    cues = (_cue("first", 1000, 2000, "Yes."), _cue("second", 10_000, 11_000, "Oh, yes."))

    def heard_once(_clip, text, _output, _settings, _event):
        if text.read_text(encoding="utf-8").startswith("Yes."):
            return [{"word": "Yes.", "start": 1.1, "end": 1.5}]
        return []

    result = align_caption_cues(
        _normalized_wav(tmp_path / "audio.wav"), cues, ctc_runner=heard_once
    )
    assert [word.start_ms for word in result.cues[0].words] == [1100]


@pytest.mark.parametrize(
    ("text", "words"),
    [
        ("A clean-looking, well-made room.", ["A", "clean-looking,", "well-made", "room."]),
        ("The room \u2013 then the street", ["The", "room \u2013", "then", "the", "street"]),
        ("- Well... \u2026 yes", ["- Well... \u2026", "yes"]),
        ("It costs 1,000 or 3.5 in the U.S. now", "It costs 1,000 or 3.5 in the U.S. now".split()),
        ("Don't say it isn\u2019t", ["Don't", "say", "it", "isn\u2019t"]),
        ("\u201cZa\u017c\u00f3\u0142\u0107!\u201d (g\u0119\u015bl\u0105)", None),
        ("\u0395\u03bb\u03bb\u03ac\u03c2, \u03ba\u03b1\u03bb\u03b7\u03bc\u03ad\u03c1\u03b1", None),
        # The same accents, written apart.
        ("Cafe\u0301 ja\u0301rmu\u030bvel", None),
        ("R&D for 50% at http://a.b/c", ["R&D", "for", "50%", "at", "http://a.b/c"]),
    ],
)
def test_marks_inside_a_caption_cost_no_caption_its_time(tmp_path, text, words):
    said = [(1000, 3000, "We begin here."), (3000, 7000, text), (7000, 9000, "And end there.")]
    aligner = _Aligner(tmp_path, said)
    result = align_caption_cues(aligner.recording, _captions(said), ctc_runner=aligner)
    assert result.diagnostics.failed_cue_ids == {}
    assert result.diagnostics.alignment_coverage == 1.0
    cue = result.cues[1]
    assert [word.text for word in cue.words] == (words or text.split())
    assert media_cue_word_coverage(cue)["status"] == "complete"
    parts = _as_crispasr_cuts(text)
    step = 4000 / len(parts)
    assert (cue.start_ms, cue.end_ms) == (3000, round(7000 - 0.2 * step))
    # A word has the time from its first part to its last.
    place = 0
    for word in cue.words:
        count = len(_as_crispasr_cuts(word.text))
        assert abs(word.start_ms - (3000 + place * step)) <= 1
        assert abs(word.end_ms - (3000 + (place + count - 0.2) * step)) <= 1
        place += count


def test_the_words_of_the_real_aligner_are_found_in_their_captions():
    """The first two captions of a recording and what CrispASR 0.8.40 answered."""
    answer = [
        ("Welcome", 0.16, 0.48),
        ("back", 0.56, 0.64),
        ("to", 0.72, 0.8),
        ("the", 0.8, 0.88),
        ("workshop.", 0.96, 1.36),
        ("Today", 1.6, 1.76),
        ("we", 1.92, 2.0),
        ("are", 2.0, 2.08),
        ("planning", 2.24, 2.48),
        ("a", 2.56, 2.64),
        ("small", 2.72, 2.8),
        ("recording", 2.96, 3.28),
        ("studio", 3.36, 3.6),
        ("for", 3.76, 3.84),
        ("the", 3.92, 4.0),
        ("public", 4.0, 4.08),
        ("library.", 4.32, 4.72),
    ]
    raw = [{"word": word, "start": start, "end": end} for word, start, end in answer]
    cues = (
        _cue(
            "a", 130, 3410, "Welcome back to the workshop. Today we are planning a small recording"
        ),
        _cue("b", 3410, 4900, "studio for the public library."),
    )

    def mapped(words):
        reasons = {}
        found = map_ctc_words_to_cues(
            cues,
            words,
            clip_start_ms=0,
            padding_ms=2000,
            vad_spans=(),
            vad_enabled=False,
            min_confidence=0.5,
            failure_reasons=reasons,
        )
        return [(cue.start_ms, cue.end_ms, len(cue.words)) for cue in found], reasons

    assert mapped(raw) == ([(160, 3280, 12), (3360, 4720, 5)], {})
    # Where the letters are others, only that caption has no time.
    raw[3] = {**raw[3], "word": "another"}
    assert mapped(raw) == ([(130, 3410, 0), (3360, 4720, 5)], {"a": "wrong_surface"})
    assert mapped([]) == (
        [(130, 3410, 0), (3410, 4900, 0)],
        {"a": "wrong_surface", "b": "wrong_surface"},
    )


def _film(count):
    """Captions of three seconds with a second between them, no two alike."""
    return [
        (at * 4000, at * 4000 + 3000, f"Caption{at} number{at} says-this{at} here{at}.")
        for at in range(count)
    ]


def test_many_captions_are_aligned_in_few_runs_with_the_same_times(tmp_path, monkeypatch):
    said = _film(40)
    cues = _captions(said, shift=300)
    aligner = _Aligner(tmp_path, said)
    told = []
    result = align_caption_cues(
        aligner.recording,
        cues,
        ctc_runner=aligner,
        progress=lambda value, text: told.append((round(value, 3), text)),
    )
    diagnostics = result.diagnostics
    assert diagnostics.accepted_cue_count == diagnostics.windowed_cue_count == 40
    assert (diagnostics.first_pass_batch_count, diagnostics.ctc_request_count) == (3, 3)
    assert diagnostics.model_session_count == len(aligner.texts) == 3
    # A window ends with the caption that the next one begins with.
    for window, following in zip(aligner.texts, aligner.texts[1:], strict=False):
        assert window.split(". ")[-1].rstrip(".") == following.split(". ")[0]
    assert max(aligner.seconds) <= 60 + 4 + 4
    assert told == [
        (0.0, "Aligning captions 1 of 40"),
        (0.375, "Aligning captions 16 of 40"),
        (0.75, "Aligning captions 31 of 40"),
        (1.0, "Aligning captions 40 of 40"),
    ]

    monkeypatch.setattr(caption_alignment, "build_alignment_windows", lambda *_a, **_k: ())
    alone = align_caption_cues(aligner.recording, cues, ctc_runner=aligner)
    assert alone.diagnostics.ctc_request_count == 40
    assert alone.diagnostics.windowed_cue_count == 0
    assert alone.cues == result.cues


def test_a_caption_without_good_times_in_its_window_is_tried_alone(tmp_path):
    said = _film(14)
    cues = list(_captions(said))
    cues[5] = replace(cues[5], text="Subtitles by the evening club")
    aligner = _Aligner(tmp_path, said)
    told = []
    result = align_caption_cues(
        aligner.recording,
        cues,
        ctc_runner=aligner,
        progress=lambda value, _text: told.append(value),
    )
    assert list(result.diagnostics.failed_cue_ids) == ["c005"]
    assert result.diagnostics.windowed_cue_count == 13
    assert len(aligner.texts) == result.diagnostics.ctc_request_count == 2
    assert aligner.texts[1].startswith("Subtitles by the evening club Caption6")
    assert [cue.id for cue in result.cues if not cue.words] == ["c005"]
    assert result.cues[5] == replace(cues[5], timing_confidence=0.0)
    assert told == sorted(told) and told[-1] == 1.0


def test_a_window_that_fails_costs_no_caption(tmp_path):
    said = _film(10)
    aligner = _Aligner(tmp_path, said)

    def small_memory(clip, *arguments):
        with wave.open(str(clip), "rb") as source:
            if source.getnframes() > 31 * 16000:
                raise CrispASRError("out of memory")
        return aligner(clip, *arguments)

    result = align_caption_cues(aligner.recording, _captions(said), ctc_runner=small_memory)
    assert result.diagnostics.accepted_cue_count == 10
    assert result.diagnostics.failed_cue_ids == {}
    assert result.diagnostics.windowed_cue_count == 0
    assert result.diagnostics.ctc_request_count == 11


def test_impossible_times_of_one_word_cost_only_its_caption_the_window(tmp_path):
    said = _film(10)
    aligner = _Aligner(tmp_path, said)

    def stumbling(*arguments):
        words = aligner(*arguments)
        if len(aligner.texts) == 1:
            words[11] = {**words[11], "start": words[10]["start"]}
        return words

    result = align_caption_cues(aligner.recording, _captions(said), ctc_runner=stumbling)
    assert result.diagnostics.accepted_cue_count == 10
    assert result.diagnostics.windowed_cue_count == 9
    assert result.diagnostics.ctc_request_count == 2


def test_windows_keep_their_limits_and_never_cut_an_overlap():
    def windows(*groups, **limits):
        cues = [cue for group in groups for cue in group]
        batches = build_alignment_batches(groups, duration_ms=10**7)
        found = build_alignment_windows(
            groups,
            singles={batch.target_cue_id: batch for batch in batches},
            duration_ms=10**7,
            **limits,
        )
        assert len({cue.id for cue in cues}) == len(cues)
        return [
            ("".join(cue.id for cue in window.targets), "".join(cue.id for cue in window.context))
            for window in found
        ]

    def cue(name, start, end, count=3):
        return _cue(name, start * 1000, end * 1000, " ".join([name] * count))

    a, b, c = cue("a", 0, 20), cue("b", 21, 40), cue("c", 41, 58)
    overlapping = (cue("d", 59, 66), cue("e", 65, 70))
    last = cue("f", 71, 75)
    assert windows((a,), (b,), (c,), overlapping, (last,)) == [("abc", "d"), ("def", "")]
    # By the number of words.
    many = [(cue(name, at * 5, at * 5 + 4, 80),) for at, name in enumerate("abcde")]
    assert windows(*many) == [("abcd", "e")]
    # A caption far away is no help, and would bring all the silence before it along.
    assert windows((a,), (b,), (cue("z", 200, 203),)) == [("ab", "")]
    # What is too long for a run of its own is in no window, nor is its group.
    long = cue("x", 41, 90)
    assert windows((a,), (b,), (long,), (cue("y", 91, 94),), (cue("z", 95, 98),)) == [
        ("ab", ""),
        ("yz", ""),
    ]
    assert windows((a,)) == []


@pytest.mark.parametrize("when", ["between two runs", "in a run"])
def test_a_cancel_ends_the_windows(tmp_path, when):
    said = _film(40)
    aligner = _Aligner(tmp_path, said)
    event = threading.Event()

    def runner(*arguments):
        words = aligner(*arguments)
        event.set()
        if when == "in a run":
            raise ProcessCancelled("stopped")
        return words

    with pytest.raises(ProcessCancelled):
        align_caption_cues(
            aligner.recording, _captions(said), ctc_runner=runner, cancel_event=event
        )
    assert len(aligner.texts) == 1


def test_a_caption_of_marks_alone_keeps_its_time_and_costs_no_other(tmp_path):
    said = [(1000, 3000, "We begin here."), (7000, 9000, "And end there.")]
    aligner = _Aligner(tmp_path, said)
    cues = (
        _cue("first", 1000, 3000, "We begin here."),
        _cue("music", 3000, 7000, "\u266a \u2026 \u266a"),
        _cue("last", 7000, 9000, "And end there."),
    )
    result = align_caption_cues(aligner.recording, cues, ctc_runner=aligner)
    assert aligner.texts == ["We begin here. And end there."]
    assert result.diagnostics.failed_cue_ids == {"music": ["no_words"]}
    assert (result.cues[1].start_ms, result.cues[1].end_ms) == (3000, 7000)
    # There was nothing to hear, so nothing is missing either.
    assert result.diagnostics.alignment_coverage == 1.0
