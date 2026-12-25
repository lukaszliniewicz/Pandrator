from copy import deepcopy

import pytest

from pandrator.logic.dubbing.timing_diagnostics import diagnose_timed_cues
from pandrator.logic.media_edit import (
    KeepRange,
    MediaCue,
    MediaEditWordCoverageError,
    MediaWord,
    align_cues_to_words,
    caption_to_srt,
    keep_ranges_from_cuts,
    media_cue_word_coverage,
    media_cues_to_transcript,
    media_word_coverage_summary,
    normalize_keep_ranges,
    parse_caption_text,
    refine_boundary,
    retime_cues,
    validate_retime_word_coverage,
)


def test_parse_vtt_sniffs_content_and_preserves_overlap_and_speakers():
    cues = parse_caption_text(
        """WEBVTT

00:00:01 --> 00:00:03
<v Alice>Hello
there</v>

second-cue
00:00:02.500 --> 00:00:04
Name: overlapping cue
"""
    )

    assert [cue.id for cue in cues] == ["cue-000001", "cue-000002"]
    assert cues[0].speaker == "Alice"
    assert cues[0].text == "Hello there"
    assert cues[1].speaker == "Name"
    assert cues[1].text == "overlapping cue"
    assert cues[0].end_ms > cues[1].start_ms


def test_parse_srt_accepts_comma_milliseconds_and_long_hours():
    cues = parse_caption_text(
        "1\n24:00:01,250 --> 24:00:02,500\nA sentence: with punctuation.\n"
    )

    assert cues[0].start_ms == 86_401_250
    assert cues[0].end_ms == 86_402_500
    assert cues[0].speaker is None
    assert cues[0].text == "A sentence: with punctuation."


def test_parse_repeated_lowercase_speaker_but_reject_one_off_lowercase_prose():
    cues = parse_caption_text(
        """1
00:00:01,000 --> 00:00:02,000
wytsk: First repeated utterance.

2
00:00:03,000 --> 00:00:04,000
WYTSK: Second repeated utterance.

3
00:00:05,000 --> 00:00:06,000
note: this is ordinary content.

4
00:00:07,000 --> 00:00:08,000
Name: One-off title-like label.
"""
    )

    assert [cue.speaker for cue in cues] == ["wytsk", "WYTSK", None, "Name"]
    assert [cue.text for cue in cues] == [
        "First repeated utterance.",
        "Second repeated utterance.",
        "note: this is ordinary content.",
        "One-off title-like label.",
    ]


def test_parse_unicode_speaker_label():
    cues = parse_caption_text(
        "1\n00:00:01,000 --> 00:00:02,000\nŁukasz Żółć: Dzień dobry.\n"
    )

    assert cues[0].speaker == "Łukasz Żółć"
    assert cues[0].text == "Dzień dobry."


def test_alignment_handles_offset_and_punctuation_differences():
    cue = MediaCue("caption", 0, 2_000, "Hello, world!")
    words = (
        MediaWord("HELLO", 1_500, 1_700),
        MediaWord("world", 1_800, 2_000),
    )

    aligned = align_cues_to_words((cue,), words)[0]

    assert (aligned.start_ms, aligned.end_ms) == (1_500, 2_000)
    assert [word.text for word in aligned.words] == ["Hello,", "world!"]
    assert [(word.start_ms, word.end_ms) for word in aligned.words] == [
        (word.start_ms, word.end_ms) for word in words
    ]
    assert aligned.timing_source == "asr_alignment"
    assert aligned.timing_confidence == 1


def test_alignment_preserves_caption_surfaces_and_does_not_fabricate_edges():
    cue = MediaCue("caption", 0, 2_000, "Hello, world! trailing")
    words = (
        MediaWord("HELLO", 500, 800),
        MediaWord("WORLD", 900, 1_200),
    )

    aligned = align_cues_to_words((cue,), words)[0]

    assert [word.text for word in aligned.words] == ["Hello,", "world!"]
    assert (aligned.start_ms, aligned.end_ms) == (500, 2_000)
    assert [(word.start_ms, word.end_ms) for word in aligned.words] == [
        (500, 800),
        (900, 1_200),
    ]


def test_media_cues_to_transcript_is_canonical_and_cue_authoritative():
    payload = media_cues_to_transcript(
        (
            MediaCue(
                "cue-1",
                100,
                500,
                "Hello,",
                speaker="Alice",
                timing_source="asr_alignment",
                timing_confidence=0.75,
                words=(MediaWord("Hello,", 120, 300, 0.9),),
            ),
        )
    )

    segment = payload["segments"][0]
    word = segment["words"][0]
    assert payload["schema"] == "pandrator.transcript.v1"
    assert segment["text"] == "Hello,"
    assert segment["speaker"] == "Alice"
    assert segment["metadata"] == {
        "timing_source": "asr_alignment",
        "timing_confidence": 0.75,
    }
    assert word["text"] == "Hello,"
    assert word["speaker"] == "Alice"
    assert word["start_ms"] == 120
    assert word["end_ms"] == 300
    assert word["confidence"] == 0.9
    assert word["metadata"] == {
        "source_cue_id": "cue-1",
        "timing_source": "asr_alignment",
    }


def test_alignment_reuses_anchor_for_overlapping_cues():
    cues = (
        MediaCue("one", 0, 2_000, "hello world"),
        MediaCue("two", 1_000, 3_000, "world again"),
    )
    words = (
        MediaWord("hello", 3_000, 3_300),
        MediaWord("world", 3_400, 3_700),
        MediaWord("again", 3_800, 4_100),
    )

    aligned = align_cues_to_words(cues, words)

    assert aligned[1].start_ms == cues[1].start_ms
    assert aligned[1].end_ms == words[2].end_ms
    assert aligned[0].end_ms > aligned[1].start_ms


def test_partial_alignment_preserves_unanchored_caption_edges():
    cues = (
        MediaCue("missing-leading", 1_000, 2_000, "leading middle trailing"),
        MediaCue("missing-trailing", 4_000, 6_000, "leading middle trailing"),
    )
    words = (
        MediaWord("middle", 1_500, 1_700),
        MediaWord("trailing", 1_800, 2_000),
        MediaWord("leading", 4_500, 4_700),
        MediaWord("middle", 4_800, 5_000),
    )

    missing_leading, missing_trailing = align_cues_to_words(cues, words)

    assert (missing_leading.start_ms, missing_leading.end_ms) == (1_000, 2_000)
    assert (missing_trailing.start_ms, missing_trailing.end_ms) == (4_500, 6_000)


def test_fully_anchored_alignment_moves_both_caption_edges():
    cue = MediaCue("fully-anchored", 1_000, 3_000, "hello world")

    aligned = align_cues_to_words(
        (cue,),
        (
            MediaWord("hello", 1_500, 1_700),
            MediaWord("world", 2_500, 2_700),
        ),
    )[0]

    assert aligned.timing_source == "asr_alignment"
    assert (aligned.start_ms, aligned.end_ms) == (1_500, 2_700)


def test_alignment_failed_cue_does_not_drift_cursor_for_following_cue():
    cues = (
        MediaCue("missing", 0, 1_000, "absent"),
        MediaCue("following", 20_000, 21_000, "nearby"),
    )
    words = (
        MediaWord("absent", 30_000, 30_200),
        MediaWord("nearby", 20_100, 20_300),
    )

    failed, following = align_cues_to_words(cues, words)

    assert failed.timing_source == "caption"
    assert failed.words == ()
    assert following.timing_source == "asr_alignment"
    assert following.start_ms == 20_100


def test_alignment_rejects_overlong_raw_word():
    cue = MediaCue("cue", 1_000, 2_000, "hello")

    aligned = align_cues_to_words(
        (cue,),
        (MediaWord("hello", 1_000, 7_000),),
    )[0]

    assert aligned.timing_source == "caption"
    assert aligned.words == ()
    assert aligned.timing_confidence == 0


def test_alignment_exact_half_match_has_no_applied_confidence_or_words():
    cues = (
        MediaCue("one", 1_000, 2_000, "alpha missing"),
        MediaCue("two", 2_000, 3_000, "beta missing"),
    )
    words = (
        MediaWord("alpha", 1_100, 1_300),
        MediaWord("beta", 2_100, 2_300),
    )

    aligned = align_cues_to_words(cues, words)

    assert all(cue.timing_source == "caption" for cue in aligned)
    assert all(cue.timing_confidence == 0.0 for cue in aligned)
    assert all(cue.words == () for cue in aligned)


def test_alignment_rejects_sparse_or_distant_lexical_coincidence():
    sparse = MediaCue("sparse", 1_000, 2_000, "alpha missing words here")
    distant = MediaCue("distant", 3_000, 4_000, "target")
    words = (
        MediaWord("alpha", 10, 20),
        *(
            MediaWord(f"word-{index}", 30 + index * 10, 35 + index * 10)
            for index in range(450)
        ),
        MediaWord("target", 10_000, 10_100),
    )

    aligned_sparse, aligned_distant = align_cues_to_words((sparse, distant), words)

    assert aligned_sparse.timing_source == "caption"
    assert aligned_sparse.start_ms == sparse.start_ms
    assert aligned_sparse.timing_confidence == 0.0
    assert aligned_distant.timing_source == "caption"
    assert aligned_distant.start_ms == distant.start_ms


def test_keep_ranges_normalize_clamp_merge_and_label():
    ranges = normalize_keep_ranges(
        (
            KeepRange("a", 900, 1_500, "intro"),
            KeepRange("b", 1_450, 2_100, "body"),
            KeepRange("c", 2_150, 2_500, "tail"),
        ),
        2_300,
        merge_gap_ms=100,
    )

    assert ranges == (KeepRange("keep-000001", 900, 2_300, "intro / body / tail"),)


def test_keep_ranges_from_cuts_returns_complement():
    ranges = keep_ranges_from_cuts(((2_000, 3_000), (2_500, 4_000)), 10_000)

    assert [(item.start_ms, item.end_ms) for item in ranges] == [
        (0, 2_000),
        (4_000, 10_000),
    ]
    assert keep_ranges_from_cuts((), 1_000)[0].end_ms == 1_000
    assert [
        (item.start_ms, item.end_ms)
        for item in keep_ranges_from_cuts(((-10, 50),), 1_000)
    ] == [(50, 1_000)]


@pytest.mark.parametrize("text", ["missing hello world", "hello world missing"])
def test_retime_partial_cues_preserves_full_caption_without_claiming_word_precision(text):
    cue = MediaCue(
        "partial", 1000, 3000, text,
        words=(MediaWord("hello", 1500, 1800), MediaWord("world", 1800, 2200)),
        timing_confidence=0.8, timing_source="asr_alignment",
    )
    assert media_cue_word_coverage(cue)["status"] == "partial"
    assert "missing" in media_cue_word_coverage(cue)["missing_text"]
    retimed, = retime_cues((cue,), (KeepRange("keep", 500, 3500),))
    assert (retimed.text, retimed.start_ms, retimed.end_ms) == (text, 500, 2500)
    assert retimed.words == ()
    assert retimed.timing_source == "caption"
    assert retimed.timing_confidence is None
    assert len(cue.words) == 2


@pytest.mark.parametrize("words", [(), (MediaWord("middle", 1200, 1600),)])
@pytest.mark.parametrize("ranges", [
    (KeepRange("left", 0, 1500),),
    (KeepRange("right", 1500, 4000),),
    (KeepRange("left", 0, 1500), KeepRange("right", 2000, 4000)),
])
def test_incomplete_word_coverage_rejects_interior_edges(words, ranges):
    cue = MediaCue("incomplete", 1000, 3000, "leading middle trailing", words=words)
    with pytest.raises(MediaEditWordCoverageError) as captured:
        validate_retime_word_coverage((cue,), ranges)
    assert captured.value.details["issues"][0]["cue_id"] == "incomplete"
    assert captured.value.details["issues_total"] == 1
    with pytest.raises(MediaEditWordCoverageError):
        retime_cues((cue,), ranges)
    # Exact whole-cue removal and touching kept intervals remain safe.
    assert retime_cues((cue,), (KeepRange("before", 0, 1000), KeepRange("after", 3000, 4000))) == ()
    kept, = retime_cues((cue,), (KeepRange("a", 0, 1500), KeepRange("b", 1500, 4000)))
    assert kept.text == cue.text


@pytest.mark.parametrize(("text", "words"), [
    ("Hello, world!", ("Hello,", "world!")),
    ('He said: "Hello world".', ("He", "said:", '"', "Hello", "world", '".')),
    ("日本語。次の言葉", ("日本語。", "次の", "言葉")),
    # Whether a space stands before such a word depends on language and version.
    ("dis'n boom", ("dis", "'n", "boom")),
    ("dis 'n boom", ("dis", "'n", "boom")),
    ("in\n's avonds", ("in", "'s", "avonds")),
    ("it's fine", ("it", "'s", "fine")),
])
def test_word_coverage_uses_subtitle_layout_and_punctuation_semantics(text, words):
    cue = MediaCue("layout", 0, 1000, text, words=tuple(
        MediaWord(word, index * 40, index * 40 + 30) for index, word in enumerate(words)
    ))
    assert media_cue_word_coverage(cue)["status"] == "complete"


def test_wordless_whole_cue_and_bounded_coverage_evidence():
    cue = MediaCue("wordless", 1000, 2000, "caption retained")
    assert retime_cues((cue,), (KeepRange("full", 0, 3000),)) == (cue,)
    many = tuple(MediaCue(str(index) * 200, index * 3000, index * 3000 + 2000, "lost " * 200)
                 for index in range(30))
    summary = media_word_coverage_summary(many)
    assert summary["unavailable"] == summary["issues_total"] == 30
    assert summary["truncated"]
    assert len(summary["issues"]) == 20
    assert len(summary["issues"][0]["cue_id"]) <= 160
    assert len(summary["issues"][0]["missing_text"]) <= 256


def test_retime_cues_splits_cue_and_words_across_kept_ranges():
    cue = MediaCue(
        "cue-1",
        0,
        4_000,
        "one two three",
        words=(
            MediaWord("one", 0, 1_000),
            MediaWord("two", 1_000, 2_000),
            MediaWord("three", 3_000, 4_000),
        ),
    )
    ranges = (
        KeepRange("left", 0, 1_500),
        KeepRange("right", 2_500, 4_000),
    )

    retimed = retime_cues((cue,), ranges)

    assert [(item.start_ms, item.end_ms) for item in retimed] == [
        (0, 1_500),
        (1_500, 3_000),
    ]
    assert [item.text for item in retimed] == ["one two", "three"]
    assert [word.text for word in retimed[0].words] == ["one", "two"]
    assert [word.text for word in retimed[1].words] == ["three"]
    assert [item.id for item in retimed] == ["cue-1-part-001", "cue-1-part-002"]


def test_boundary_refinement_uses_silence_and_never_cuts_inside_word():
    words = (MediaWord("first", 0, 100), MediaWord("second", 300, 400))

    start = refine_boundary(250, words, side="start")
    end = refine_boundary(250, words, side="end")
    inside = refine_boundary(350, words, side="start")
    clamped = refine_boundary(-50, words, side="start")

    assert 100 <= start.refined_ms <= 300
    assert 100 <= end.refined_ms <= 300
    assert start.method == "word_gap_start"
    assert end.method == "word_gap_end"
    assert inside.refined_ms == 300
    assert inside.warnings
    assert clamped.original_ms == 0


def test_caption_to_srt_keeps_native_speaker_out_of_text():
    cue = MediaCue("cue", 3_600_000, 3_601_250, "Hello", speaker="Alice")

    assert caption_to_srt((cue,)) == ("1\n01:00:00,000 --> 01:00:01,250\nHello\n")


def test_invalid_caption_and_keep_duration_are_rejected():
    with pytest.raises(ValueError):
        parse_caption_text("not a caption")
    with pytest.raises(ValueError):
        normalize_keep_ranges((KeepRange("x", 0, 1),), 0)


def test_timing_diagnostics_reports_overlap_and_source_order_without_mutation():
    cues = [
        {
            "id": "cue-a",
            "start_ms": 0,
            "end_ms": 580,
            "speaker": "Alice",
            "text": "how we hate.",
            "words": [
                {"text": "how", "start_ms": 0, "end_ms": 80},
                {"text": "we", "start_ms": 100, "end_ms": 180},
                {"text": "hate.", "start_ms": 500, "end_ms": 580},
            ],
        },
        {
            "id": "cue-b",
            "start_ms": 300,
            "end_ms": 680,
            "speaker": "Bob",
            "text": "We have",
            "words": [
                {"text": "We", "start_ms": 300, "end_ms": 380},
                {"text": "have", "start_ms": 600, "end_ms": 680},
            ],
        },
    ]
    original = deepcopy(cues)

    result = diagnose_timed_cues(cues)

    assert cues == original
    assert result.summary["cue_overlap_events"] == 1
    assert result.summary["word_overlap_events"] == 0
    assert result.summary["word_order_conflicts"] == 1
    assert result.summary["issues_total"] == 2
    assert result.summary["issues_truncated"] is False
    assert result.cue_flags == {
        "cue-a": ["cue_overlap", "word_order_conflict"],
        "cue-b": ["cue_overlap", "word_order_conflict"],
    }
    order_conflict, cue_overlap = result.summary["issues"]
    assert order_conflict["code"] == "word_order_conflict"
    assert cue_overlap["code"] == "cue_overlap"
    assert (cue_overlap["start_ms"], cue_overlap["end_ms"], cue_overlap["overlap_ms"]) == (
        300,
        580,
        280,
    )
    assert (order_conflict["left_word_index"], order_conflict["right_word_index"]) == (
        3,
        1,
    )
    assert (order_conflict["start_ms"], order_conflict["end_ms"]) == (300, 500)
    assert order_conflict["backward_ms"] == 200
    assert all("text" not in issue for issue in result.summary["issues"])


def test_timing_diagnostics_detects_nested_spans_but_not_touching_or_wordless_cues():
    cues = [
        {
            "id": "outer",
            "start_ms": 0,
            "end_ms": 100,
            "words": [{"text": "outer", "start_ms": 0, "end_ms": 100}],
        },
        {
            "id": "nested-a",
            "start_ms": 10,
            "end_ms": 20,
            "words": [{"text": "nested-a", "start_ms": 10, "end_ms": 20}],
        },
        {
            "id": "nested-b",
            "start_ms": 30,
            "end_ms": 40,
            "words": [{"text": "nested-b", "start_ms": 30, "end_ms": 40}],
        },
        {
            "id": "later",
            "start_ms": 50,
            "end_ms": 200,
            "words": [{"text": "later", "start_ms": 50, "end_ms": 200}],
        },
        {
            "id": "touching",
            "start_ms": 200,
            "end_ms": 250,
            "words": [{"text": "touching", "start_ms": 200, "end_ms": 250}],
        },
        {"id": "wordless", "start_ms": 300, "end_ms": 400, "words": []},
    ]

    result = diagnose_timed_cues(cues)

    assert result.summary["cue_overlap_events"] == 3
    assert result.summary["word_overlap_events"] == 3
    assert result.summary["word_order_conflicts"] == 0
    assert result.summary["issues_total"] == 6
    assert result.cue_flags["outer"] == ["cue_overlap", "word_overlap"]
    assert result.cue_flags["nested-a"] == ["cue_overlap", "word_overlap"]
    assert result.cue_flags["nested-b"] == ["cue_overlap", "word_overlap"]
    assert result.cue_flags["later"] == ["cue_overlap", "word_overlap"]
    assert "touching" not in result.cue_flags
    assert "wordless" not in result.cue_flags


def test_timing_diagnostics_classifies_word_overlaps_by_trimmed_speaker():
    cues = [
        {
            "id": "same-a",
            "start_ms": 0,
            "end_ms": 100,
            "speaker": " Alice ",
            "words": [{"text": "a", "start_ms": 0, "end_ms": 100}],
        },
        {
            "id": "same-b",
            "start_ms": 50,
            "end_ms": 150,
            "speaker": "alice",
            "words": [{"text": "b", "start_ms": 50, "end_ms": 150}],
        },
        {
            "id": "different",
            "start_ms": 80,
            "end_ms": 120,
            "speaker": "Bob",
            "words": [{"text": "c", "start_ms": 80, "end_ms": 120}],
        },
        {
            "id": "unknown",
            "start_ms": 100,
            "end_ms": 180,
            "speaker": " ",
            "words": [{"text": "d", "start_ms": 100, "end_ms": 180}],
        },
    ]

    result = diagnose_timed_cues(cues)

    assert result.summary["word_overlap_events"] == 3
    assert result.summary["same_speaker_word_overlaps"] == 1
    assert result.summary["different_speaker_word_overlaps"] == 1
    assert result.summary["unknown_speaker_word_overlaps"] == 1
    assert [issue["speaker_relation"] for issue in result.summary["issues"] if issue["code"] == "word_overlap"] == [
        "same",
        "different",
        "unknown",
    ]


def test_timing_diagnostics_clamps_detail_limit_and_counts_invalid_spans():
    cues = [
        {
            "id": f"cue-{index}",
            "start_ms": index,
            "end_ms": index + 1_000,
            "words": [],
        }
        for index in range(102)
    ]
    capped = diagnose_timed_cues(cues, detail_limit=1_000)
    no_details = diagnose_timed_cues(cues, detail_limit=-1)
    invalid = diagnose_timed_cues(
        [
            {
                "id": "invalid",
                "start_ms": 10,
                "end_ms": 10,
                "words": [{"text": "bad", "start_ms": 0, "end_ms": 0}],
            }
        ]
    )

    assert capped.summary["cue_overlap_events"] == 101
    assert len(capped.summary["issues"]) == 100
    assert capped.summary["issues_truncated"] is True
    assert no_details.summary["issues"] == []
    assert no_details.summary["issues_total"] == 101
    assert no_details.summary["issues_truncated"] is True
    assert invalid.summary["invalid_cue_timings"] == 1
    assert invalid.summary["invalid_word_timings"] == 1
    assert invalid.summary["cue_overlap_events"] == 0
    assert invalid.summary["word_overlap_events"] == 0
