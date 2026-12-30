"""Pure render planning and in-memory assembly contract tests."""

from __future__ import annotations

import pytest
from pydub import AudioSegment

from pandrator.logic.speech_markup import parse_speech_markup
from pandrator.logic.speech_performance import compile_performance
from pandrator.web.cast.generation_rendering import (
    build_render_parts,
    execute_render_parts,
)

CHARACTERS = [
    {"id": "c-one", "display_name": "One", "voice_category": "male"},
    {"id": "c-two", "display_name": "Two", "voice_category": "female"},
]
CONTROLS = {
    "characters": CHARACTERS,
    "cast": {
        "narrator": {"voice": "narrator"},
        "characters": {"c-one": {"voice": "one"}, "c-two": {"voice": "two"}},
        "categories": {"male": {"voice": "male"}, "female": {"voice": "female"}},
        "source_speakers": {"S1": {"voice": "source"}},
    },
}


def xml(text: str) -> str:
    return (
        '<segment id="s"><dialogue><speaker ref="c-one">' + text + "</speaker></dialogue></segment>"
    )


def test_character_delivery_merges_before_projection_without_voice_splits():
    controls = {
        "characters": [
            {
                "id": "c-one",
                "display_name": "One",
                "voice_category": "male",
                "delivery": {
                    "instruction": "Character default",
                    "emotion": "calm",
                    "pace": "slower",
                },
            }
        ],
        "cast": {},
    }
    markup = (
        '<segment id="s"><speaker ref="c-one">A</speaker>'
        '<speaker ref="c-one"><ins>Text direction</ins><pace>brisk</pace>B</speaker></segment>'
    )
    settings = {
        "casting_enabled": False,
        "performance_enabled": True,
        "voice_mode_version": 1,
        "generation_prompt": "Project direction",
        "service": "unknown",
        "model": "unknown",
    }
    parts = build_render_parts("AB", settings, speech_xml=markup, segment_id="s", controls=controls)
    assert len(parts) == 1
    annotation = parts[0]["settings"]["_performance"]
    assert annotation["spans"][0]["delivery"]["instruction"] == "Character default"
    assert annotation["spans"][1]["delivery"]["instruction"] == "Character default\nText direction"
    assert annotation["spans"][1]["delivery"]["emotion"] == "calm"
    assert annotation["spans"][1]["delivery"]["pace"] == "brisk"
    compiled = compile_performance("AB", parts[0]["settings"])
    assert compiled.instructions.count("Project direction") <= 1
    assert "Character default" not in compiled.instructions
    assert "Text direction" not in compiled.instructions

    disabled = build_render_parts(
        "AB",
        {**settings, "performance_enabled": False},
        speech_xml=markup,
        segment_id="s",
        controls=controls,
    )
    assert "_performance" not in disabled[0]["settings"]
    assert "_performance_markup_scope" not in disabled[0]["settings"]
    without_xml = build_render_parts(
        "AB",
        {
            **settings,
            "_performance_markup_scope": {
                "root_delivery": {"instruction": "stale"},
                "spans": [],
            },
        },
    )
    assert "_performance_markup_scope" not in without_xml[0]["settings"]
    old_controls = {"characters": [{"id": "c-one", "display_name": "One"}], "cast": {}}
    old = build_render_parts(
        "AB", settings, speech_xml=markup, segment_id="s", controls=old_controls
    )
    assert (
        old[0]["settings"]["_performance"]["spans"][0]["delivery"]["instruction"]
        == "Text direction"
    )


def test_character_delivery_combined_instruction_bound_is_actionable():
    controls = {
        "characters": [
            {
                "id": "c-one",
                "display_name": "One",
                "delivery": {"instruction": "a" * 1200},
            }
        ],
        "cast": {},
    }
    with pytest.raises(ValueError, match="c-one.*shorten its default or the text direction"):
        build_render_parts(
            "A",
            {"performance_enabled": True},
            speech_xml='<segment id="s"><speaker ref="c-one"><ins>x</ins>A</speaker></segment>',
            segment_id="s",
            controls=controls,
        )


def test_gemini_compiles_book_character_and_text_directions_once_in_order():
    controls = {
        "characters": [
            {
                "id": "c-one",
                "display_name": "One",
                "delivery": {"instruction": "Character default"},
            }
        ],
        "cast": {},
    }
    parts = build_render_parts(
        "Hello",
        {
            "service": "gemini",
            "model": "gemini-2.5-flash-tts",
            "casting_enabled": False,
            "performance_enabled": True,
            "generation_prompt": "Book instruction",
        },
        speech_xml='<segment id="s"><speaker ref="c-one"><ins>Text direction</ins>Hello</speaker></segment>',
        segment_id="s",
        controls=controls,
    )
    assert len(parts) == 1
    compiled = compile_performance(parts[0]["text"], parts[0]["settings"])
    assert compiled.input.count("Book instruction") == 1
    assert compiled.input.count("Character default") == 1
    assert compiled.input.count("Text direction") == 1
    assert compiled.input.index("Book instruction") < compiled.input.index("Character default")
    assert compiled.input.index("Character default") < compiled.input.index("Text direction")


def test_character_defaults_do_not_replace_legacy_plain_source_annotation():
    controls = {
        "characters": [
            {
                "id": "c-one",
                "display_name": "One",
                "delivery": {"instruction": "Character default"},
            }
        ],
        "cast": {},
    }
    legacy = {"decision": "steer", "delivery": {"instruction": "Legacy direction"}}
    parts = build_render_parts(
        "Hello",
        {"performance_enabled": True, "_performance": legacy},
        source_speaker="c-one",
        controls=controls,
    )
    assert parts[0]["settings"]["_performance"] == legacy


def test_two_voices_preserve_one_logical_text_and_precedence():
    markup = '<segment id="s"><dialogue><speaker ref="c-one">A</speaker><speaker ref="c-two">B</speaker></dialogue></segment>'
    parts = build_render_parts(
        "AB",
        {"casting_enabled": True, "performance_enabled": False},
        speech_xml=markup,
        segment_id="s",
        controls=CONTROLS,
    )
    assert [part["text"] for part in parts] == ["A", "B"]
    assert [part["settings"]["voice"] for part in parts] == ["one", "two"]
    assert "_performance" not in parts[0]["settings"]
    assert "".join(part["text"] for part in parts) == "AB"
    assert parts[0]["speaker_ids"] == ["c-one"]
    assert parts[1]["speaker_ids"] == ["c-two"]
    assert [part["speaker_labels"] for part in parts] == [["One"], ["Two"]]
    _audio, manifest = execute_render_parts(
        parts,
        synthesize=lambda *_: AudioSegment.silent(duration=20),
        cancelled=lambda: False,
    )
    assert [part["speaker_labels"] for part in manifest] == [["One"], ["Two"]]


def test_read_only_controls_plan_the_same_parts_and_leave_the_controls_untouched():
    from copy import deepcopy

    controls = deepcopy(CONTROLS)
    controls["characters"][0]["delivery"] = {"instruction": "Character default", "pace": "slower"}
    unchanged = deepcopy(controls)
    markup = (
        '<segment id="s"><dialogue><speaker ref="c-one"><ins>Text direction</ins>A</speaker>'
        '<speaker ref="c-two">B</speaker></dialogue> C</segment>'
    )
    settings = {"casting_enabled": True, "performance_enabled": True, "voice": "base"}
    copied = build_render_parts(
        "AB C", settings, speech_xml=markup, segment_id="s", controls=controls
    )
    validated: dict = {}
    for _attempt in range(2):
        shared = build_render_parts(
            "AB C",
            settings,
            speech_xml=markup,
            segment_id="s",
            controls=controls,
            _read_only_controls=True,
            _validated_controls=validated,
        )
        assert shared == copied
        assert controls == unchanged
        # The planned parts own their values: changing them leaves the controls alone.
        for part in shared:
            for value in part["settings"].values():
                if isinstance(value, (dict, list)):
                    value.clear()
        assert controls == unchanged
    assert validated


def test_parsed_markup_memo_is_reused_only_for_the_same_parser_inputs(monkeypatch):
    from copy import deepcopy

    from pandrator.web.cast import generation_rendering

    parses: list[str] = []
    real_parse = generation_rendering.parse_speech_markup

    def parse(*args, **kwargs):
        parses.append(kwargs["expected_segment_id"])
        return real_parse(*args, **kwargs)

    monkeypatch.setattr(generation_rendering, "parse_speech_markup", parse)
    controls = deepcopy(CONTROLS)
    controls["characters"][0]["delivery"] = {"instruction": "Character default"}
    markup = (
        '<segment id="s"><dialogue><speaker ref="c-one"><ins>Text direction</ins>A</speaker>'
        '<speaker ref="c-two">B</speaker></dialogue> C</segment>'
    )
    settings = {"casting_enabled": True, "performance_enabled": True, "voice": "base"}
    expected = build_render_parts(
        "AB C", settings, speech_xml=markup, segment_id="s", controls=controls
    )
    assert parses == ["s"]
    memo: dict = {}

    def plan(plan_controls, *, text="AB C", xml=markup, read_only=True):
        return build_render_parts(
            text,
            settings,
            speech_xml=xml,
            segment_id="s",
            controls=plan_controls,
            _read_only_controls=read_only,
            _parsed_markup=memo,
        )

    assert plan(controls) == expected and parses == ["s", "s"]
    [(_key, (_characters, parsed))] = memo.items()
    pristine = deepcopy(parsed)
    # An equal but separate characters list (a pinned snapshot's copy) reuses it.
    assert plan(deepcopy(controls)) == expected and len(parses) == 2
    assert parsed == pristine
    # Different characters, text or XML parse again.
    renamed = deepcopy(controls)
    renamed["characters"][1]["display_name"] = "Second"
    labels = [label for part in plan(renamed) for label in part["speaker_labels"]]
    assert "Second" in labels and len(parses) == 3
    plain = deepcopy(controls)
    plain["characters"][0].pop("delivery")
    assert plan(plain) != expected and len(parses) == 4
    with pytest.raises(ValueError):
        plan(controls, text="AB D")
    with pytest.raises(ValueError):
        plan(controls, text="AB D")
    assert len(parses) == 6  # a failed parse is never remembered
    # Without read-only controls the memo is ignored, as with _validated_controls.
    assert plan(controls, read_only=False) == expected and len(parses) == 7
    assert parsed == pristine


def test_category_only_speaker_uses_category_cast_without_character_dictionary():
    markup = '<segment id="s"><speaker g="female">Hello</speaker></segment>'
    controls = {
        "characters": [],
        "cast": {"categories": {"female": {"voice": "category-female"}}},
    }
    parts = build_render_parts(
        "Hello",
        {"casting_enabled": True},
        speech_xml=markup,
        segment_id="s",
        controls=controls,
    )
    assert parts[0]["settings"]["voice"] == "category-female"
    assert parts[0]["voice_source"] == "category"
    assert parts[0]["speaker_ids"] == []


def test_explicit_narrator_inside_dialogue_ignores_source_and_category_fallbacks():
    markup = '<segment id="s"><dialogue><narrator>Aside</narrator></dialogue></segment>'
    controls = {
        "characters": [],
        "cast": {
            "narrator": {"voice": "narrator"},
            "categories": {"female": {"voice": "category-female"}},
            "source_speakers": {"S1": {"voice": "source"}},
        },
    }
    parts = build_render_parts(
        "Aside",
        {"casting_enabled": True},
        speech_xml=markup,
        segment_id="s",
        controls=controls,
        source_speaker="S1",
    )
    assert parts[0]["settings"]["voice"] == "narrator"
    assert parts[0]["voice_source"] == "narrator"
    assert parts[0]["speaker_ids"] == []


def test_same_voice_coalesces_even_when_delivery_and_speaker_differ():
    markup = '<segment id="s"><dialogue><speaker ref="c-one"><emphasis>light</emphasis>A</speaker><speaker ref="c-two"><pace>brisk</pace>B</speaker></dialogue></segment>'
    controls = {
        **CONTROLS,
        "cast": {
            **CONTROLS["cast"],
            "characters": {"c-one": {"voice": "same"}, "c-two": {"voice": "same"}},
        },
    }
    parts = build_render_parts(
        "AB",
        {"casting_enabled": True, "performance_enabled": True},
        speech_xml=markup,
        segment_id="s",
        controls=controls,
    )
    assert len(parts) == 1
    assert parts[0]["text"] == "AB"
    assert parts[0]["settings"]["_performance"]["decision"] == "steer"


def test_root_and_scoped_directions_project_inside_one_same_voice_part():
    markup = (
        '<segment id="s"><ins>root direction</ins>A<span><em>local emotion</em>B</span></segment>'
    )
    controls = {**CONTROLS, "cast": {**CONTROLS["cast"], "narrator": {"voice": "one"}}}
    parts = build_render_parts(
        "AB",
        {"casting_enabled": True, "performance_enabled": True},
        speech_xml=markup,
        segment_id="s",
        controls=controls,
    )
    assert len(parts) == 1
    annotation = parts[0]["settings"]["_performance"]
    assert annotation["decision"] == "steer"
    assert annotation["spans"][0]["anchor"]["quote"] == "A"
    assert annotation["spans"][0]["delivery"]["instruction"] == "root direction"
    assert annotation["spans"][1]["anchor"]["quote"] == "B"
    assert annotation["spans"][1]["delivery"]["instruction"] == "root direction"
    scope = parts[0]["settings"]["_performance_markup_scope"]
    assert scope["root_delivery"]["instruction"] == "root direction"
    assert [(span["start"], span["end"]) for span in scope["spans"]] == [(0, 1), (1, 2)]
    parsed = parse_speech_markup(markup, expected_segment_id="s", expected_text="AB")
    assert parsed.root_delivery["instruction"] == "root direction"
    assert "root_delivery" not in parsed.public()


def test_xml_directions_project_to_each_part_and_events_choose_one_boundary():
    markup = '<segment id="s"><dialogue><speaker ref="c-one">A<event kind="pause" duration_ms="100"/></speaker><speaker ref="c-two"><emphasis>strong</emphasis>B<event kind="sigh"/></speaker></dialogue></segment>'
    parts = build_render_parts(
        "AB",
        {"casting_enabled": True, "performance_enabled": True},
        speech_xml=markup,
        segment_id="s",
        controls=CONTROLS,
    )
    assert [part["text"] for part in parts] == ["A", "B"]
    assert parts[0]["settings"]["_performance"]["events"] == []
    assert len(parts[1]["settings"]["_performance"]["events"]) == 2
    assert parts[1]["settings"]["_performance"]["events"][0]["position"] == "before"
    assert parts[1]["settings"]["_performance"]["events"][1]["position"] == "after"


def test_cast_parts_keep_root_scope_and_assign_boundary_events_without_timing_changes():
    markup = (
        '<segment id="s"><ins>Whisper.</ins><dialogue>'
        '<speaker ref="c-one">A<event kind="pause" duration_ms="300" '
        'affinity="previous"/></speaker>'
        '<event kind="sigh" affinity="following"/>'
        '<speaker ref="c-two"><ins>say this</ins>B</speaker>'
        "</dialogue></segment>"
    )
    parts = build_render_parts(
        "AB",
        {
            "service": "gemini",
            "model": "gemini-3.8-flash-tts",
            "casting_enabled": True,
            "performance_enabled": True,
        },
        speech_xml=markup,
        segment_id="s",
        controls=CONTROLS,
    )
    assert [part["text"] for part in parts] == ["A", "B"]
    assert [part["settings"]["voice"] for part in parts] == ["one", "two"]
    assert all(
        part["settings"]["_performance_markup_scope"]["root_delivery"]["instruction"] == "Whisper."
        for part in parts
    )
    first_events = parts[0]["settings"]["_performance"]["events"]
    second_events = parts[1]["settings"]["_performance"]["events"]
    assert first_events == [
        {
            "kind": "pause",
            "anchor": None,
            "position": "after",
            "duration_ms": 300,
        }
    ]
    assert second_events == [
        {
            "kind": "sigh",
            "anchor": None,
            "position": "before",
            "duration_ms": None,
        }
    ]
    endpoint = {
        "id": "gemini",
        "provider": "gemini",
        "adapter": "openai_compatible",
        "models": ["gemini-3.8-flash-tts"],
    }
    compiled_parts = [
        compile_performance(part["text"], part["settings"], endpoint) for part in parts
    ]
    assert [compiled.transcript for compiled in compiled_parts] == ["A", "B"]
    assert compiled_parts[0].instructions == "Whisper."
    assert compiled_parts[1].instructions == "Whisper.\nsay this"
    assert compiled_parts[0].instructions.count("Whisper.") == 1
    assert compiled_parts[1].instructions.count("Whisper.") == 1


def test_whitespace_folds_without_empty_provider_requests():
    markup = '<segment id="s"><speaker ref="c-one">A</speaker> <speaker ref="c-two">B</speaker></segment>'
    parts = build_render_parts(
        "A B",
        {"casting_enabled": True},
        speech_xml=markup,
        segment_id="s",
        controls=CONTROLS,
    )
    assert [part["text"] for part in parts] == ["A ", "B"]
    assert all(part["text"] for part in parts)


def test_punctuation_only_narrator_after_dialogue_uses_previous_speakable_voice():
    markup = '<segment id="s"><dialogue><speaker ref="c-one">Hello</speaker><narrator>.</narrator></dialogue></segment>'
    parts = build_render_parts(
        "Hello.",
        {"casting_enabled": True},
        speech_xml=markup,
        segment_id="s",
        controls=CONTROLS,
    )
    assert len(parts) == 1
    assert parts[0]["text"] == "Hello."
    assert parts[0]["settings"]["voice"] == "one"
    assert parts[0]["voice_source"] == "character"
    assert parts[0]["start"] == 0
    assert parts[0]["end"] == len("Hello.")


def test_leading_orphan_punctuation_uses_following_speakable_voice():
    markup = '<segment id="s"><narrator>…</narrator><dialogue><speaker ref="c-two">你好</speaker></dialogue></segment>'
    parts = build_render_parts(
        "…你好",
        {"casting_enabled": True},
        speech_xml=markup,
        segment_id="s",
        controls=CONTROLS,
    )
    assert len(parts) == 1
    assert parts[0]["text"] == "…你好"
    assert parts[0]["settings"]["voice"] == "two"
    assert parts[0]["voice_source"] == "character"


def test_punctuation_control_and_event_are_projected_once_when_folded():
    markup = '<segment id="s"><speaker ref="c-one"><emphasis>strong</emphasis>.<event kind="pause" duration_ms="100"/></speaker><speaker ref="c-two">word</speaker></segment>'
    controls = {
        **CONTROLS,
        "cast": {
            **CONTROLS["cast"],
            "characters": {"c-one": {"voice": "same"}, "c-two": {"voice": "same"}},
        },
    }
    parts = build_render_parts(
        ".word",
        {"casting_enabled": True, "performance_enabled": True},
        speech_xml=markup,
        segment_id="s",
        controls=controls,
    )
    assert len(parts) == 1
    assert parts[0]["text"] == ".word"
    assert parts[0]["settings"]["voice"] == "same"
    events = parts[0]["settings"]["_performance"]["events"]
    assert len(events) == 1
    assert events[0]["kind"] == "pause"


@pytest.mark.parametrize("text", ["...", "!!!", "、？！"])
def test_punctuation_only_segments_fail_instead_of_synthesizing(text):
    with pytest.raises(ValueError, match="speakable|punctuation"):
        build_render_parts(text, {})


def test_event_only_segments_fail_explicitly():
    markup = '<segment id="s"><event kind="pause" duration_ms="100"/></segment>'
    with pytest.raises(ValueError, match="vocal events|event-only"):
        build_render_parts(
            "",
            {},
            speech_xml=markup,
            segment_id="s",
        )


def test_no_xml_preserves_existing_request_and_does_not_leak_markup():
    settings = {
        "voice": "base",
        "generation_prompt": "direction",
        "performance_enabled": True,
        "_performance": {"decision": "none"},
        "secret": "retain in settings only",
    }
    parts = build_render_parts("Plain text", settings)
    assert len(parts) == 1
    assert parts[0]["text"] == "Plain text"
    assert parts[0]["settings"]["voice"] == "base"
    assert "speech_xml" not in parts[0]["settings"]
    assert parts[0]["settings"]["_performance"]["decision"] == "none"
    assert parts[0]["settings"] == settings


def test_casting_and_directions_are_independent():
    markup = '<segment id="s"><speaker ref="c-one"><emphasis>strong</emphasis>A</speaker></segment>'
    parts = build_render_parts(
        "A",
        {"casting_enabled": True, "performance_enabled": False},
        speech_xml=markup,
        segment_id="s",
        controls=CONTROLS,
    )
    assert parts[0]["settings"]["voice"] == "one"
    assert parts[0]["settings"]["performance_enabled"] is False
    assert "_performance" not in parts[0]["settings"]


def test_strict_single_voice_ignores_bindings_but_preserves_speaker_metadata():
    markup = '<segment id="s"><dialogue><speaker ref="c-one">A</speaker> B</dialogue></segment>'
    settings = {
        "voice": "base",
        "casting_enabled": False,
        "voice_mode_version": 1,
        "performance_enabled": False,
    }
    original = dict(settings)
    binding = {"voice": "block"}
    calls = []

    def apply(value, prepared):
        calls.append(value)
        prepared["voice"] = value["voice"]
        return prepared

    parts = build_render_parts(
        "A B",
        settings,
        speech_xml=markup,
        segment_id="s",
        controls=CONTROLS,
        source_speaker="S1",
        voice_binding=binding,
        apply_binding=apply,
    )

    assert len(parts) == 1
    assert parts[0]["text"] == "A B"
    assert parts[0]["settings"]["voice"] == "base"
    assert parts[0]["voice_source"] == "base"
    assert parts[0]["speaker_ids"] == ["c-one", "S1"]
    assert calls == []
    assert settings == original
    assert binding == {"voice": "block"}


def test_strict_single_voice_ignores_source_speaker_cast_without_markup():
    parts = build_render_parts(
        "Cue",
        {"voice": "base", "casting_enabled": False, "voice_mode_version": 1},
        controls=CONTROLS,
        source_speaker="S1",
    )

    assert parts[0]["settings"]["voice"] == "base"
    assert parts[0]["voice_source"] == "base"
    assert parts[0]["speaker_ids"] == ["S1"]


def test_legacy_single_voice_keeps_explicit_no_xml_binding_behavior():
    calls = []

    def apply(binding, prepared):
        calls.append(binding)
        prepared["voice"] = binding["voice"]
        return prepared

    parts = build_render_parts(
        "Cue",
        {"voice": "base", "casting_enabled": False, "voice_mode_version": 0},
        controls=CONTROLS,
        source_speaker="S1",
        voice_binding={"voice": "block"},
        apply_binding=apply,
    )

    assert parts[0]["settings"]["voice"] == "block"
    assert parts[0]["voice_source"] == "segment"
    assert parts[0]["speaker_ids"] == ["S1"]
    assert calls == [{"voice": "block"}]


def test_strict_multi_voice_still_uses_explicit_segment_binding():
    parts = build_render_parts(
        "Cue",
        {"voice": "base", "casting_enabled": True, "voice_mode_version": 1},
        voice_binding={"voice": "block"},
    )

    assert parts[0]["settings"]["voice"] == "block"
    assert parts[0]["voice_source"] == "segment"


def test_source_speaker_applies_only_to_unnamed_dialogue_or_no_xml():
    narrator_markup = '<segment id="s"><narrator>Aside</narrator></segment>'
    narrator = build_render_parts(
        "Aside",
        {"casting_enabled": True},
        speech_xml=narrator_markup,
        segment_id="s",
        controls=CONTROLS,
        source_speaker="S1",
    )
    assert narrator[0]["settings"]["voice"] == "narrator"
    assert narrator[0]["voice_source"] == "narrator"

    plain = build_render_parts(
        "Cue",
        {"casting_enabled": True},
        controls=CONTROLS,
        source_speaker="S1",
    )
    assert plain[0]["settings"]["voice"] == "source"
    assert plain[0]["voice_source"] == "source_speaker"


def test_unknown_managed_voice_requires_callback():
    controls = {"characters": [], "cast": {"narrator": {"voice_id": "managed"}}}
    with pytest.raises(ValueError, match="voice_id"):
        build_render_parts("Text", {"casting_enabled": True}, controls=controls)

    seen = []

    def apply(binding, prepared):
        seen.append(binding)
        prepared["voice"] = f"resolved:{binding['voice_id']}"
        return prepared

    parts = build_render_parts(
        "Text",
        {"casting_enabled": True},
        controls=controls,
        apply_binding=apply,
    )
    assert seen == [
        {
            "voice": "",
            "voice_id": "managed",
            "service": None,
            "model": None,
            "voice_description": "",
        }
    ]
    assert parts[0]["settings"]["voice"] == "resolved:managed"


def test_context_preserved_and_other_voice_sibling_labeled():
    markup = '<segment id="s"><dialogue><speaker ref="c-one">A</speaker><speaker ref="c-two">B</speaker></dialogue></segment>'
    settings = {
        "casting_enabled": True,
        "tts_context_mode": "both",
        "_semantic_context": {"before": "external before", "after": "external after"},
    }
    parts = build_render_parts("AB", settings, speech_xml=markup, segment_id="s", controls=CONTROLS)
    assert "external before" in parts[0]["settings"]["_semantic_context"]["before"]
    assert "[Other speaker: c-two] B" in parts[0]["settings"]["_semantic_context"]["after"]
    assert "[Other speaker: c-one] A" in parts[1]["settings"]["_semantic_context"]["before"]
    assert parts[1]["settings"]["_semantic_context"]["after"] == "external after"


def test_execution_is_contiguous_and_failure_or_cancel_returns_no_partial_result():
    parts = [
        {
            "index": 0,
            "start": 0,
            "end": 1,
            "text": "A",
            "settings": {},
            "voice_source": "base",
            "fallback": False,
            "speaker_ids": [],
        },
        {
            "index": 1,
            "start": 1,
            "end": 2,
            "text": "B",
            "settings": {},
            "voice_source": "base",
            "fallback": False,
            "speaker_ids": [],
        },
    ]
    combined, manifest = execute_render_parts(
        parts,
        synthesize=lambda text, _settings: AudioSegment.silent(duration=10 if text == "A" else 20),
        cancelled=lambda: False,
    )
    assert len(combined) == 30
    assert [item["duration_ms"] for item in manifest] == [10, 20]
    assert set(manifest[0]) == {
        "index",
        "range",
        "voice",
        "source",
        "fallback",
        "speaker_ids",
        "duration_ms",
        "silence_before_ms",
        "silence_policy",
        "start_frame",
        "end_frame",
        "sample_rate_hz",
    }
    assert manifest[0]["range"] == [0, 1]

    calls = 0

    def cancel_after_first():
        nonlocal calls
        calls += 1
        return calls > 1

    with pytest.raises(RuntimeError, match="cancelled"):
        execute_render_parts(
            parts,
            synthesize=lambda _text, _settings: AudioSegment.silent(duration=10),
            cancelled=cancel_after_first,
        )

    def fail(text, _settings):
        if text == "B":
            raise RuntimeError("failed")
        return AudioSegment.silent(duration=10)

    with pytest.raises(RuntimeError, match="failed"):
        execute_render_parts(parts, synthesize=fail, cancelled=lambda: False)


def test_execution_rejects_missing_audio_without_returning_a_partial_result():
    parts = [
        {"text": "First.", "settings": {}},
        {"text": "Second.", "settings": {}},
    ]
    synthesized = []

    def synthesize(text, _settings):
        synthesized.append(text)
        return AudioSegment.silent(duration=10) if text == "First." else None

    with pytest.raises(RuntimeError, match=r"Speech part 1 produced no audio\."):
        execute_render_parts(parts, synthesize=synthesize, cancelled=lambda: False)
    assert synthesized == ["First.", "Second."]


def test_the_planner_copies_nested_settings_like_deepcopy():
    """The default copy is ``copy_record``; it must isolate nested values."""
    from copy import deepcopy

    settings = {
        "casting_enabled": True,
        "performance_enabled": False,
        "voice": "base",
        "_nested": {"a": [1, {"b": 2}]},
        "extra_list": [{"x": 1}],
    }
    markup = (
        '<segment id="s"><speaker g="female">Hello </speaker>'
        '<speaker g="male">world</speaker></segment>'
    )
    planned = build_render_parts(
        "Hello world", settings, speech_xml=markup, segment_id="s", controls=CONTROLS
    )
    expected = build_render_parts(
        "Hello world",
        settings,
        speech_xml=markup,
        segment_id="s",
        controls=CONTROLS,
        _settings_copy=deepcopy,
    )
    assert planned == expected
    assert len(planned) == 2
    first, second = planned
    # No part shares a nested object with the input or with another part.
    assert first["settings"]["_nested"] is not settings["_nested"]
    assert first["settings"]["extra_list"] is not settings["extra_list"]
    assert second["settings"]["_nested"] is not first["settings"]["_nested"]
    # Changing one part's nested value leaves the input and the other part.
    first["settings"]["_nested"]["a"][1]["b"] = 99
    first["settings"]["extra_list"][0]["x"] = 99
    assert settings["_nested"] == {"a": [1, {"b": 2}]}
    assert settings["extra_list"] == [{"x": 1}]
    assert second["settings"]["_nested"] == {"a": [1, {"b": 2}]}
    assert second["settings"]["extra_list"] == [{"x": 1}]
