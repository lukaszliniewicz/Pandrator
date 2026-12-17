"""Exact pause overrides, frozen casting and bounded fake-audio acceptance."""

from copy import deepcopy

import pytest
from pydub import AudioSegment
from sqlalchemy import select

from pandrator.web import models as m
from pandrator.web import plan_blocks
from pandrator.web.generation_audio_identity import AudioIdentityContext
from pandrator.web.generation_cast_runtime import freeze_cast_snapshot, segment_render_parts
from pandrator.web.generation_rendering import build_render_parts, execute_render_parts
from pandrator.web.global_settings import GlobalSettingsService
from pandrator.web.settings_policy import BUILTIN_DEFAULTS, validate_audio_pause_settings
from pandrator.web.speech_boundaries import assembly_pause, freeze_boundaries
from pandrator.web.workflow_handlers import _default_silence_after_ms
from tests.test_audiobook_resegmentation import rows, topology
from tests.test_generation_rendering import CONTROLS
from tests.test_performance_plans import case as case

PAUSE_KEYS = (
    "sentence_silence_ms",
    "paragraph_silence_ms",
    "clause_silence_ms",
    "voice_change_silence_ms",
    "in_segment_voice_change_silence_ms",
    "chapter_silence_ms",
    "chapter_title_silence_ms",
    "scene_silence_ms",
    "scene_heading_silence_ms",
)


@pytest.mark.parametrize("key", PAUSE_KEYS)
@pytest.mark.parametrize("value", [True, False, "100", 1.5, -1, 10001, None])
def test_pause_validation_rejects_non_integer_or_out_of_range(key, value):
    with pytest.raises(ValueError, match="integer from 0 to 10000"):
        validate_audio_pause_settings({key: value, "unrelated": "kept"})


@pytest.mark.parametrize("value", [0, 10000])
def test_pause_validation_accepts_bounds_and_preserves_unrelated(value):
    settings = {key: value for key in PAUSE_KEYS} | {"unrelated": "kept"}
    validate_audio_pause_settings(settings)
    assert settings["unrelated"] == "kept"


@pytest.mark.parametrize("value", [True, False, "100", 1.5, -1, 5001, None])
def test_minimum_block_gap_rejects_non_integer_or_out_of_range(value):
    with pytest.raises(ValueError, match="synchronization_min_block_gap_ms.*0 to 5000"):
        validate_audio_pause_settings({"synchronization_min_block_gap_ms": value})


@pytest.mark.parametrize("value", [0, 100, 5000])
def test_minimum_block_gap_accepts_bounds_and_preserves_other_settings(value):
    settings = {"synchronization_min_block_gap_ms": value, "unrelated": "kept"}
    validate_audio_pause_settings(settings)
    assert settings == {"synchronization_min_block_gap_ms": value, "unrelated": "kept"}


@pytest.mark.parametrize("value", [0, 1, "true", None, 1.5])
def test_trim_silence_rejects_non_boolean_values(value):
    with pytest.raises(ValueError, match="synchronization_trim_silence.*boolean"):
        validate_audio_pause_settings({"synchronization_trim_silence": value})


@pytest.mark.parametrize("value", [True, False])
def test_trim_silence_defaults_on_and_accepts_both_booleans(case, value):
    assert BUILTIN_DEFAULTS["audio"]["synchronization_trim_silence"] is True
    settings = {"synchronization_trim_silence": value, "unrelated": "kept"}
    validate_audio_pause_settings(settings)
    assert settings["unrelated"] == "kept"

    workspace = case["services"]["workspace_settings"]
    session_id = case["session_id"]
    workspace.update(session_id, "audio", 0, {"synchronization_trim_silence": value})
    resolved, _ = workspace.resolve(session_id, sections=["audio"])
    assert resolved["audio"]["synchronization_trim_silence"] is value


def test_breath_removal_discovery_patch_and_workflow_scope(case):
    key = "trailing_breath_removal_enabled"
    client = case["client"]
    session_id = case["session_id"]
    workspace = case["services"]["workspace_settings"]
    for kind in ("audiobook", "voiceover", "media_edit", "subtitles"):
        response = client.get(
            "/api/v1/parameter-definitions", query_string={"workflow_kind": kind, "name": key}
        )
        assert response.status_code == 200
        items = response.get_json()["items"]
        if kind == "audiobook":
            [item] = items
            assert item["default"] is False and item["value_type"] == "boolean"
            assert "Reassemble" in item["description"]
        else:
            assert items == []

    url = f"/api/v1/sessions/{session_id}/settings/audio"
    assert client.get(url).get_json()["effective"][key] is False
    headers = {**case["headers"], "If-Match": '"0"'}
    for index, value in enumerate(("false", 0, 1, None)):
        rejected = client.patch(
            url, json={"value": {key: value}},
            headers={**headers, "Idempotency-Key": f"breath-invalid-{index}"},
        )
        assert rejected.status_code == 422
        assert "true or false" in rejected.get_json()["error"]["message"]
    patched = client.patch(
        url, json={"value": {key: True}}, headers={**headers, "Idempotency-Key": "breath-on"}
    )
    assert patched.status_code == 200
    assert workspace.resolve(session_id, ["audio"])[0]["audio"][key] is True
    for section in ("audio", " Audio ", "AUDIO"):
        with pytest.raises(ValueError, match="true or false"):
            workspace.resolve(session_id, [section], {section: {key: "false"}})
    with case["services"]["database"].session() as session:
        session.get(m.SessionRecord, session_id).workflow_kind = "voiceover"
    assert key not in client.get(url).get_json()["effective"]
    for section in ("audio", " Audio ", "AUDIO"):
        assert key not in workspace.resolve(session_id, [section], {section: {key: True}})[0][section]


def test_minimum_block_gap_default_validation_and_explicit_zero_round_trip(case):
    services = case["services"]
    workspace = services["workspace_settings"]
    session_id = case["session_id"]
    resolved, _ = workspace.resolve(session_id, sections=["audio"])
    assert resolved["audio"]["synchronization_min_block_gap_ms"] == 100
    with pytest.raises(ValueError, match="synchronization_min_block_gap_ms"):
        workspace.update(session_id, "audio", 0, {"synchronization_min_block_gap_ms": True})
    workspace.update(session_id, "audio", 0, {"synchronization_min_block_gap_ms": 0})
    resolved, _ = workspace.resolve(session_id, sections=["audio"])
    assert resolved["audio"]["synchronization_min_block_gap_ms"] == 0

    globals_service = GlobalSettingsService(services["database"], services["paths"])
    current = globals_service.defaults("audio")
    revision = "*" if current["revision"] == 0 else str(current["revision"])
    with pytest.raises(ValueError, match="synchronization_min_block_gap_ms"):
        globals_service.replace(
            "defaults.audio", {"synchronization_min_block_gap_ms": 5001}, revision
        )
    assert globals_service.defaults("audio") == current
    globals_service.replace("defaults.audio", {"synchronization_min_block_gap_ms": 0}, revision)
    assert globals_service.defaults("audio")["value"]["synchronization_min_block_gap_ms"] == 0


def test_pause_validation_runs_on_session_and_global_saves(case):
    services = case["services"]
    resolved, _ = services["workspace_settings"].resolve(case["session_id"], sections=["audio"])
    assert resolved["audio"]["in_segment_voice_change_silence_ms"] == 100
    assert resolved["audio"]["voice_change_silence_ms"] == 0
    with pytest.raises(ValueError, match="integer"):
        services["workspace_settings"].update(
            case["session_id"], "audio", 0, {"in_segment_voice_change_silence_ms": True}
        )
    globals_service = GlobalSettingsService(services["database"], services["paths"])
    current = globals_service.defaults("audio")
    with pytest.raises(ValueError, match="integer"):
        globals_service.replace(
            "defaults.audio",
            {"in_segment_voice_change_silence_ms": "40"},
            "*" if current["revision"] == 0 else str(current["revision"]),
        )
    assert globals_service.defaults("audio") == current


def test_default_clause_sentence_paragraph_explicit_zero_and_legacy_fallback():
    settings = {"sentence_silence_ms": 300, "paragraph_silence_ms": 900, "clause_silence_ms": 40}
    assert _default_silence_after_ms({"sentence_continues_after": True}, settings) == 40
    assert _default_silence_after_ms({}, settings) == 300
    assert _default_silence_after_ms({"paragraph": "yes"}, settings) == 900
    assert _default_silence_after_ms({"paragraph": "yes", "silence_after_ms": 0}, settings) == 0
    assert (
        _default_silence_after_ms({"sentence_continues_after": True}, {"sentence_silence_ms": 300})
        == 100
    )
    assert _default_silence_after_ms({}, settings, is_subtitle=True) == 0
    assert BUILTIN_DEFAULTS["audio"]["clause_silence_ms"] == 83
    assert BUILTIN_DEFAULTS["audio"]["voice_change_silence_ms"] == 0
    assert BUILTIN_DEFAULTS["audio"]["in_segment_voice_change_silence_ms"] == 100


@pytest.mark.parametrize("boundary", ["continuation", "paragraph", "dialogue_turn"])
@pytest.mark.parametrize("pause", [0, 123])
def test_manual_pause_survives_xml_and_performance_boundary_and_freezes(case, boundary, pause):
    with case["services"]["database"].session() as session:
        row = plan_blocks.block_by_id(session, case["segment_ids"][0])
        case["services"]["generation"]._apply_segment_changes(
            session, row, {"silence_after_ms": pause}
        )
        xml = f'<segment id="{row.id}" boundary_after="{boundary}">{row.text}</segment>'
        row.speech_plan_json = {**row.speech_plan_json, "speech_xml": xml}
        snapshot = {
            "audio": {"sentence_silence_ms": 250, "paragraph_silence_ms": 700},
            "performance_snapshot": {"annotations": {row.id: {"annotation": {"_speech_xml": xml}}}},
        }
        freeze_boundaries(session, case["revision_id"], snapshot)
        assert assembly_pause(row, snapshot) == pause
        snapshot["audio"]["paragraph_silence_ms"] = 900
        row.speech_plan_json = {}
        row.silence_after_ms = 999
        assert assembly_pause(row, snapshot) == pause


def test_freeze_boundaries_accepts_bounded_ordered_segment_rows(case):
    with case["services"]["database"].session() as session:
        segments = list(
            session.scalars(
                select(m.GenerationSegment)
                .where(
                    m.GenerationSegment.plan_revision_id == case["revision_id"],
                    m.GenerationSegment.removed.is_(False),
                )
                .order_by(m.GenerationSegment.ordinal)
            )
        )
        snapshot = {"audio": {}}
        freeze_boundaries(session, case["revision_id"], snapshot, segments=segments[:2])
    assert set(snapshot["speech_boundaries"]) == {segment.id for segment in segments[:2]}


def test_frozen_empty_character_dictionary_does_not_read_current_controls(case, monkeypatch):
    def fail_if_read(*_args, **_kwargs):
        pytest.fail("frozen character dictionary should avoid current control lookup")

    monkeypatch.setattr(
        "pandrator.web.speech_boundaries.get_generation_controls", fail_if_read
    )
    with case["services"]["database"].session() as session:
        snapshot = {
            "audio": {},
            "performance_snapshot": {"character_dictionary": {}},
        }
        freeze_boundaries(session, case["revision_id"], snapshot)
    assert set(snapshot["speech_boundaries"]) == set(case["segment_ids"])


def test_source_explicit_pause_and_clause_classification_are_stored(case):
    plan = case["services"]["generation"].create_plan(
        case["session_id"],
        source_revision_id=None,
        settings={"clause_silence_ms": 41},
        segments=[
            {"text": "A clause,", "sentence_continues_after": True},
            {"text": "End.", "silence_after_ms": 0, "paragraph": "yes"},
        ],
    )
    segments = rows(case, plan["active_revision_id"])
    assert segments[0].speech_plan_json["pause_kind"] == "clause"
    assert segments[1].speech_plan_json["silence_override_ms"] == 0
    with case["services"]["database"].session() as session:
        snapshot = {"audio": {"clause_silence_ms": 42}}
        freeze_boundaries(session, plan["active_revision_id"], snapshot)
        assert assembly_pause(segments[0], snapshot) == 42
        assert assembly_pause(segments[1], snapshot) == 0


def _store_markup_plan(case, settings, segments):
    return case["services"]["workflow_handlers"]._store_generation_plan(
        case["session_id"], segments, settings=settings
    )


def test_tag_only_dialogue_turn_overrides_legacy_paragraph_on_create_and_freeze(case):
    revision_id, _segment_ids = _store_markup_plan(
        case,
        {"sentence_silence_ms": 250, "paragraph_silence_ms": 700},
        [
            {
                "text": "Hello.",
                "paragraph": "yes",
                "speech_xml": '<segment id="source-guid"><dialogue>Hello.</dialogue></segment>',
            }
        ],
    )
    segment = rows(case, revision_id)[0]
    assert segment.silence_after_ms == 250
    assert segment.paragraph_break_after is False
    assert segment.speech_plan_json["pause_kind"] == "sentence"

    with case["services"]["database"].session() as session:
        snapshot = {
            "audio": {"sentence_silence_ms": 250, "paragraph_silence_ms": 700}
        }
        freeze_boundaries(session, revision_id, snapshot)
    assert snapshot["speech_boundaries"][segment.id]["boundary_after"] == "dialogue_turn"
    assert assembly_pause(segment, snapshot) == 250


def test_explicit_paragraph_and_continuation_boundaries_beat_legacy_paragraph(case):
    revision_id, _segment_ids = _store_markup_plan(
        case,
        {"sentence_silence_ms": 250, "paragraph_silence_ms": 700},
        [
            {
                "text": "Paragraph.",
                "paragraph": "yes",
                "speech_xml": (
                    '<segment id="source-guid" boundary_after="paragraph">'
                    "Paragraph.</segment>"
                ),
            },
            {
                "text": "Continue,",
                "paragraph": "yes",
                "speech_xml": (
                    '<segment id="source-guid" boundary_after="continuation">'
                    "Continue,</segment>"
                ),
            },
        ],
    )
    segments = rows(case, revision_id)
    assert [segment.silence_after_ms for segment in segments] == [700, 0]
    assert segments[0].paragraph_break_after is True
    assert segments[0].speech_plan_json["pause_kind"] == "paragraph"
    assert segments[1].paragraph_break_after is False
    assert segments[1].speech_plan_json["pause_kind"] == "clause"

    with case["services"]["database"].session() as session:
        snapshot = {
            "audio": {"sentence_silence_ms": 250, "paragraph_silence_ms": 700}
        }
        freeze_boundaries(session, revision_id, snapshot)
    assert [assembly_pause(segment, snapshot) for segment in segments] == [700, 0]


def test_explicit_silence_override_wins_and_old_frozen_snapshot_stays_fixed(case):
    revision_id, _segment_ids = _store_markup_plan(
        case,
        {"sentence_silence_ms": 250, "paragraph_silence_ms": 700},
        [
            {
                "text": "Hello.",
                "paragraph": "yes",
                "silence_after_ms": 37,
                "speech_xml": (
                    '<segment id="source-guid" boundary_after="paragraph">'
                    "Hello.</segment>"
                ),
            },
            {
                "text": "Dialogue.",
                "paragraph": "yes",
                "speech_xml": (
                    '<segment id="source-guid"><dialogue>Dialogue.</dialogue></segment>'
                ),
            },
        ],
    )
    segments = rows(case, revision_id)
    assert segments[0].silence_after_ms == 37
    assert segments[0].speech_plan_json["silence_override_ms"] == 37
    assert segments[1].silence_after_ms == 250
    with case["services"]["database"].session() as session:
        old_snapshot = {
            "audio": {"sentence_silence_ms": 250, "paragraph_silence_ms": 700}
        }
        freeze_boundaries(session, revision_id, old_snapshot)
        new_snapshot = {
            "audio": {"sentence_silence_ms": 900, "paragraph_silence_ms": 1200}
        }
        freeze_boundaries(session, revision_id, new_snapshot)
    assert [assembly_pause(segment, old_snapshot) for segment in segments] == [37, 250]
    assert [assembly_pause(segment, new_snapshot) for segment in segments] == [37, 900]
    assert old_snapshot["speech_boundaries"][segments[0].id]["silence_after_ms"] == 37
    assert old_snapshot["speech_boundaries"][segments[1].id]["silence_after_ms"] == 250


def test_manual_pause_survives_text_reset_split_and_merge(case):
    generation = case["services"]["generation"]
    with case["services"]["database"].session() as session:
        row = plan_blocks.block_by_id(session, case["segment_ids"][0])
        generation._apply_segment_changes(
            session, row, {"text": "A long sentence.", "silence_after_ms": 0}
        )
        assert row.speech_plan_json["silence_override_ms"] == 0
    response = topology(
        case, case["revision_id"], action="split", segment_id=case["segment_ids"][0], cursor=6
    )
    assert response.status_code == 201, response.get_json()
    revision = response.get_json()["plan_revision_id"]
    split_rows = rows(case, revision)
    assert "silence_override_ms" not in split_rows[0].speech_plan_json
    assert split_rows[1].speech_plan_json["silence_override_ms"] == 0
    response = topology(
        case,
        revision,
        action="merge",
        left_segment_id=split_rows[0].id,
        right_segment_id=split_rows[1].id,
    )
    assert response.status_code == 201, response.get_json()
    merged = rows(case, response.get_json()["plan_revision_id"])[0]
    assert merged.speech_plan_json["silence_override_ms"] == 0


def test_voice_change_floor_uses_actual_voice_and_explicit_pause_wins(case):
    with case["services"]["database"].session() as session:
        segments = list(
            session.scalars(
                select(m.GenerationSegment)
                .where(m.GenerationSegment.plan_revision_id == case["revision_id"])
                .order_by(m.GenerationSegment.ordinal)
            )
        )
        for row, voice in zip(segments, ["one", "two", "two"], strict=True):
            row.voice = voice
            row.speaker = "different-label" if voice == "two" else "label"
            row.silence_after_ms = 100
            row.speech_plan_json = {}
        snapshot = {
            "audio": {"voice_change_silence_ms": 200},
            "tts": {"performance_enabled": False},
        }
        freeze_boundaries(session, case["revision_id"], snapshot)
        assert [assembly_pause(row, snapshot) for row in segments] == [200, 100, 100]
        old = deepcopy(snapshot)
        segments[0].speech_plan_json = {"silence_override_ms": 0}
        segments[1].voice = "three"
        snapshot["audio"]["voice_change_silence_ms"] = 500
        freeze_boundaries(session, case["revision_id"], snapshot)
        assert assembly_pause(segments[0], snapshot) == 0
        assert assembly_pause(segments[0], old) == 200
        segments[0].speech_plan_json = {"silence_override_ms": 700}
        freeze_boundaries(session, case["revision_id"], snapshot)
        assert assembly_pause(segments[0], snapshot) == 700
        segments[0].speech_plan_json = {
            "speech_xml": f'<segment id="{segments[0].id}" boundary_after="paragraph">{segments[0].text}</segment>'
        }
        snapshot["audio"]["paragraph_silence_ms"] = 700
        freeze_boundaries(session, case["revision_id"], snapshot)
        assert assembly_pause(segments[0], snapshot) == 700


CHAPTER_AUDIO = {
    "sentence_silence_ms": 250,
    "paragraph_silence_ms": 700,
    "clause_silence_ms": 83,
    "chapter_silence_ms": 3000,
    "chapter_title_silence_ms": 1750,
}


def _chapter_rows(session, case, kinds=("speech", "chapter_marker", "speech")):
    """The case's three blocks with the given kinds, all stored at 700 ms."""
    segments = list(
        session.scalars(
            select(m.GenerationSegment)
            .where(m.GenerationSegment.plan_revision_id == case["revision_id"])
            .order_by(m.GenerationSegment.ordinal)
        )
    )
    for row, kind in zip(segments, kinds, strict=True):
        row.node_kind = kind
        row.silence_after_ms = 700
        row.speech_plan_json = {}
    session.flush()
    return segments


def _frozen_pauses(session, case, audio, segments=None):
    snapshot = {"audio": dict(audio), "tts": {"performance_enabled": False}}
    rows_ = list(
        session.scalars(
            select(m.GenerationSegment)
            .where(m.GenerationSegment.plan_revision_id == case["revision_id"])
            .order_by(m.GenerationSegment.ordinal)
        )
    )
    freeze_boundaries(session, case["revision_id"], snapshot, segments=segments)
    return [assembly_pause(row, snapshot) for row in rows_], snapshot


def test_chapter_defaults_and_bounds():
    assert BUILTIN_DEFAULTS["audio"]["chapter_silence_ms"] == 3000
    assert BUILTIN_DEFAULTS["audio"]["chapter_title_silence_ms"] == 1750


@pytest.mark.parametrize("key", ["chapter_silence_ms", "chapter_title_silence_ms"])
@pytest.mark.parametrize("value", [-1, 10001, "100", 1.5, True, None])
def test_chapter_pause_save_names_the_key(case, key, value):
    with pytest.raises(ValueError, match=f"{key} must be an integer from 0 to 10000"):
        case["services"]["workspace_settings"].update(
            case["session_id"], "audio", 0, {key: value}
        )


def test_chapter_pauses_resolve_through_settings_by_default(case):
    resolved, _ = case["services"]["workspace_settings"].resolve(
        case["session_id"], sections=["audio"]
    )
    assert resolved["audio"]["chapter_silence_ms"] == 3000
    assert resolved["audio"]["chapter_title_silence_ms"] == 1750


def test_chapter_marker_gets_before_and_after_pauses_and_others_keep_theirs(case):
    with case["services"]["database"].session() as session:
        _chapter_rows(session, case)
        pauses, snapshot = _frozen_pauses(session, case, CHAPTER_AUDIO)
        assert pauses == [3000, 1750, 700]
        assert snapshot["speech_boundaries"][case["segment_ids"][0]]["silence_after_ms"] == 3000
        # Away from a break nothing changes.
        _chapter_rows(session, case, kinds=("speech", "speech", "speech"))
        assert _frozen_pauses(session, case, CHAPTER_AUDIO)[0] == [700, 700, 700]


def test_longer_regular_pause_beats_the_chapter_pause(case):
    with case["services"]["database"].session() as session:
        _chapter_rows(session, case)
        audio = CHAPTER_AUDIO | {"chapter_silence_ms": 500, "chapter_title_silence_ms": 100}
        assert _frozen_pauses(session, case, audio)[0] == [700, 700, 700]


def test_chapter_boundary_after_markup_gets_the_chapter_pause_without_title_pause(case):
    with case["services"]["database"].session() as session:
        segments = _chapter_rows(session, case, kinds=("speech", "speech", "speech"))
        row = segments[0]
        row.speech_plan_json = {
            "speech_xml": f'<segment id="{row.id}" boundary_after="chapter">{row.text}</segment>'
        }
        assert _frozen_pauses(session, case, CHAPTER_AUDIO)[0] == [3000, 700, 700]
        # Both marks on one block: one pause, the longest.
        segments[1].node_kind = "chapter_marker"
        assert _frozen_pauses(session, case, CHAPTER_AUDIO)[0] == [3000, 1750, 700]
        # A marker whose own markup ends a chapter gets the title pause, not the chapter
        # pause: the chapter pause already falls before the title.
        segments[1].speech_plan_json = {
            "speech_xml": (
                f'<segment id="{segments[1].id}" boundary_after="chapter">'
                f"{segments[1].text}</segment>"
            )
        }
        assert _frozen_pauses(session, case, CHAPTER_AUDIO)[0] == [3000, 1750, 700]
        # The same markup on a block that is not a marker still gets the chapter pause.
        segments[1].node_kind = "speech"
        assert _frozen_pauses(session, case, CHAPTER_AUDIO)[0] == [3000, 3000, 700]
        # The title pause is raised by the paragraph pause, the longest wins.
        segments[1].node_kind = "chapter_marker"
        audio = CHAPTER_AUDIO | {"paragraph_silence_ms": 2200}
        assert _frozen_pauses(session, case, audio)[0] == [3000, 2200, 700]
        # Followed by another marker (a part title, then a chapter title), it gets the
        # chapter pause that falls before the next title.
        segments[2].node_kind = "chapter_marker"
        assert _frozen_pauses(session, case, CHAPTER_AUDIO)[0] == [3000, 3000, 1750]


def test_voice_change_minimum_still_applies_after_the_chapter_rule(case):
    with case["services"]["database"].session() as session:
        segments = _chapter_rows(session, case)
        for row, voice in zip(segments, ["one", "two", "three"], strict=True):
            row.voice = voice
        audio = CHAPTER_AUDIO | {"voice_change_silence_ms": 3500}
        assert _frozen_pauses(session, case, audio)[0] == [3500, 3500, 700]
        audio = CHAPTER_AUDIO | {"voice_change_silence_ms": 2000}
        assert _frozen_pauses(session, case, audio)[0] == [3000, 2000, 700]


def test_manual_pause_overrides_the_chapter_pauses(case):
    with case["services"]["database"].session() as session:
        segments = _chapter_rows(session, case)
        segments[0].speech_plan_json = {"silence_override_ms": 400}
        segments[1].speech_plan_json = {"silence_override_ms": 0}
        for row, voice in zip(segments, ["one", "two", "three"], strict=True):
            row.voice = voice
        audio = CHAPTER_AUDIO | {"voice_change_silence_ms": 3500}
        assert _frozen_pauses(session, case, audio)[0] == [400, 0, 700]


def test_snapshot_without_chapter_keys_applies_no_chapter_rule(case):
    with case["services"]["database"].session() as session:
        _chapter_rows(session, case)
        old_audio = {key: value for key, value in CHAPTER_AUDIO.items() if "chapter" not in key}
        assert _frozen_pauses(session, case, old_audio)[0] == [700, 700, 700]
        # A frozen snapshot keeps what it froze when the setting changes later.
        _, frozen = _frozen_pauses(session, case, CHAPTER_AUDIO)
        frozen["audio"]["chapter_silence_ms"] = 9000
        rows_ = _chapter_rows(session, case)
        assert [assembly_pause(row, frozen) for row in rows_] == [3000, 1750, 700]


def test_subset_freeze_and_removed_blocks_find_the_marker_successor(case):
    with case["services"]["database"].session() as session:
        segments = _chapter_rows(session, case)
        # Only the block before the marker is given; its successor is not.
        snapshot = {"audio": dict(CHAPTER_AUDIO)}
        freeze_boundaries(session, case["revision_id"], snapshot, segments=[segments[0]])
        assert set(snapshot["speech_boundaries"]) == {segments[0].id}
        assert assembly_pause(segments[0], snapshot) == 3000
        # The marker alone gets its title pause.
        snapshot = {"audio": dict(CHAPTER_AUDIO)}
        freeze_boundaries(session, case["revision_id"], snapshot, segments=[segments[1]])
        assert assembly_pause(segments[1], snapshot) == 1750
        # A removed block between them does not hide the marker.
        segments = _chapter_rows(session, case, kinds=("speech", "speech", "chapter_marker"))
        segments[1].removed = True
        session.flush()
        snapshot = {"audio": dict(CHAPTER_AUDIO)}
        freeze_boundaries(session, case["revision_id"], snapshot, segments=[segments[0]])
        assert assembly_pause(segments[0], snapshot) == 3000


def test_chapter_freeze_reads_successor_kinds_with_one_bounded_query(case):
    from sqlalchemy import event

    statements: list[str] = []

    def capture(_connection, _cursor, statement, _parameters, _context, _many):
        normalized = " ".join(statement.lower().split())
        # A block is the join of its revision listing and its content row.
        if "from generation_revision_blocks" in normalized:
            statements.append(normalized)

    with case["services"]["database"].session() as session:
        segments = _chapter_rows(session, case)
        engine = case["services"]["database"].engine
        snapshot = {"audio": dict(CHAPTER_AUDIO)}
        event.listen(engine, "before_cursor_execute", capture)
        try:
            freeze_boundaries(session, case["revision_id"], snapshot, segments=segments[:1])
        finally:
            event.remove(engine, "before_cursor_execute", capture)
        # The successor of the last given row is read, and the answer is right.
        assert assembly_pause(segments[0], snapshot) == 3000
    reads = [sql for sql in statements if "node_kind" in sql and ">=" in sql]
    assert len(reads) == 1 and " limit " in reads[0] and "lead(" not in reads[0], statements
    assert len(statements) == 1, statements


def test_chapter_rule_skips_subtitle_cues(case):
    with case["services"]["database"].session() as session:
        segments = _chapter_rows(session, case)
        segments[0].node_kind = "subtitle_cue"
        segments[1].node_kind = "chapter_marker"
        session.flush()
        pauses, _ = _frozen_pauses(session, case, CHAPTER_AUDIO)
        assert pauses[0] == 700  # a subtitle cue before a marker gets no chapter pause
        segments[0].node_kind = "speech"
        segments[1].node_kind = "subtitle_cue"
        segments[2].node_kind = "chapter_marker"
        session.flush()
        pauses, _ = _frozen_pauses(session, case, CHAPTER_AUDIO)
        assert pauses[1] == 700  # a cue gets no chapter pause


def test_consecutive_chapter_markers_each_take_the_longest_pause(case):
    with case["services"]["database"].session() as session:
        _chapter_rows(session, case, kinds=("chapter_marker", "chapter_marker", "speech"))
        # The first marker is both a title and the block before a marker.
        assert _frozen_pauses(session, case, CHAPTER_AUDIO)[0] == [3000, 1750, 700]
        audio = CHAPTER_AUDIO | {"chapter_silence_ms": 1000}
        assert _frozen_pauses(session, case, audio)[0] == [1750, 1750, 700]


SCENE_AUDIO = CHAPTER_AUDIO | {"scene_silence_ms": 2000, "scene_heading_silence_ms": 1000}


def _scene_end(row):
    row.speech_plan_json = {
        "speech_xml": f'<segment id="{row.id}" boundary_after="scene">{row.text}</segment>'
    }


def test_scene_defaults_and_bounds():
    assert BUILTIN_DEFAULTS["audio"]["scene_silence_ms"] == 2000
    assert BUILTIN_DEFAULTS["audio"]["scene_heading_silence_ms"] == 1000


@pytest.mark.parametrize("key", ["scene_silence_ms", "scene_heading_silence_ms"])
@pytest.mark.parametrize("value", [-1, 10001, "100", 1.5, True, None])
def test_scene_pause_save_names_the_key(case, key, value):
    with pytest.raises(ValueError, match=f"{key} must be an integer from 0 to 10000"):
        case["services"]["workspace_settings"].update(
            case["session_id"], "audio", 0, {key: value}
        )


def test_scene_pauses_resolve_through_settings_by_default(case):
    resolved, _ = case["services"]["workspace_settings"].resolve(
        case["session_id"], sections=["audio"]
    )
    assert resolved["audio"]["scene_silence_ms"] == 2000
    assert resolved["audio"]["scene_heading_silence_ms"] == 1000


def test_scene_break_gets_the_scene_pause_and_others_keep_theirs(case):
    with case["services"]["database"].session() as session:
        segments = _chapter_rows(session, case, kinds=("speech", "speech", "speech"))
        _scene_end(segments[0])
        pauses, snapshot = _frozen_pauses(session, case, SCENE_AUDIO)
        assert pauses == [2000, 700, 700]
        assert snapshot["speech_boundaries"][segments[0].id]["boundary_after"] == "scene"


def test_heading_alone_gets_the_heading_pause(case):
    with case["services"]["database"].session() as session:
        _chapter_rows(session, case, kinds=("speech", "heading", "speech"))
        assert _frozen_pauses(session, case, SCENE_AUDIO)[0] == [700, 1000, 700]


def test_heading_that_opens_a_scene_gets_both_pauses(case):
    with case["services"]["database"].session() as session:
        segments = _chapter_rows(session, case, kinds=("speech", "heading", "speech"))
        _scene_end(segments[0])
        assert _frozen_pauses(session, case, SCENE_AUDIO)[0] == [2000, 1000, 700]


def test_chapter_and_scene_meet_at_the_longest_pause(case):
    with case["services"]["database"].session() as session:
        segments = _chapter_rows(session, case)
        _scene_end(segments[0])
        assert _frozen_pauses(session, case, SCENE_AUDIO)[0] == [3000, 1750, 700]
        audio = SCENE_AUDIO | {"chapter_silence_ms": 1500, "scene_silence_ms": 2600}
        assert _frozen_pauses(session, case, audio)[0] == [2600, 1750, 700]


def test_heading_that_ends_a_scene_takes_the_longest_pause(case):
    with case["services"]["database"].session() as session:
        segments = _chapter_rows(session, case, kinds=("speech", "heading", "speech"))
        _scene_end(segments[1])
        assert _frozen_pauses(session, case, SCENE_AUDIO)[0] == [700, 2000, 700]
        audio = SCENE_AUDIO | {"scene_heading_silence_ms": 2500}
        assert _frozen_pauses(session, case, audio)[0] == [700, 2500, 700]


def test_longer_regular_pause_beats_the_scene_pauses(case):
    with case["services"]["database"].session() as session:
        segments = _chapter_rows(session, case, kinds=("speech", "heading", "speech"))
        _scene_end(segments[0])
        audio = SCENE_AUDIO | {"paragraph_silence_ms": 2500, "scene_heading_silence_ms": 100}
        # The scene block's boundary resolves to the paragraph pause (2500), and the
        # heading's paragraph pause_kind does too: both beat the shorter break settings.
        segments[1].speech_plan_json = {"pause_kind": "paragraph"}
        assert _frozen_pauses(session, case, audio)[0] == [2500, 2500, 700]


def test_a_heading_at_a_chapter_break_takes_the_longest_pause(case):
    with case["services"]["database"].session() as session:
        segments = _chapter_rows(session, case, kinds=("heading", "chapter_marker", "speech"))
        # A heading before a chapter marker: the chapter pause (3000) beats the heading
        # pause (1000); a heading that ends a chapter takes the same one pause.
        assert _frozen_pauses(session, case, SCENE_AUDIO)[0][0] == 3000
        segments[1].node_kind = "speech"
        segments[0].speech_plan_json = {
            "speech_xml": f'<segment id="{segments[0].id}" boundary_after="chapter">'
            f"{segments[0].text}</segment>"
        }
        session.flush()
        assert _frozen_pauses(session, case, SCENE_AUDIO)[0][0] == 3000


def test_manual_pause_overrides_the_scene_pauses(case):
    with case["services"]["database"].session() as session:
        segments = _chapter_rows(session, case, kinds=("speech", "heading", "speech"))
        _scene_end(segments[0])
        segments[0].speech_plan_json["silence_override_ms"] = 300
        segments[1].speech_plan_json = {"silence_override_ms": 0}
        for row, voice in zip(segments, ["one", "two", "three"], strict=True):
            row.voice = voice
        audio = SCENE_AUDIO | {"voice_change_silence_ms": 3500}
        assert _frozen_pauses(session, case, audio)[0] == [300, 0, 700]


def test_voice_change_minimum_still_applies_after_the_scene_rule(case):
    with case["services"]["database"].session() as session:
        segments = _chapter_rows(session, case, kinds=("speech", "speech", "speech"))
        _scene_end(segments[0])
        for row, voice in zip(segments, ["one", "two", "three"], strict=True):
            row.voice = voice
        audio = SCENE_AUDIO | {"voice_change_silence_ms": 2600}
        assert _frozen_pauses(session, case, audio)[0] == [2600, 2600, 700]


def test_snapshot_without_scene_keys_applies_no_scene_rule(case):
    with case["services"]["database"].session() as session:
        segments = _chapter_rows(session, case, kinds=("speech", "heading", "speech"))
        _scene_end(segments[0])
        # Chapter keys alone: the scene break and the heading keep the paragraph pause.
        assert _frozen_pauses(session, case, CHAPTER_AUDIO)[0] == [700, 700, 700]


def test_scene_rules_skip_subtitle_cues(case):
    with case["services"]["database"].session() as session:
        # A cue carries no scene markup, and marked as a heading it gets no heading pause.
        _chapter_rows(session, case, kinds=("speech", "subtitle_cue", "speech"))
        assert _frozen_pauses(session, case, SCENE_AUDIO)[0] == [700, 700, 700]


# Epic 7 story 1: a block's scene marks in its speech plan, set in place on a voiced book.


def _mark(row, **marks):
    row.speech_plan_json = {**(row.speech_plan_json or {}), **marks}


def test_scene_marks_get_the_scene_and_heading_pauses(case):
    with case["services"]["database"].session() as session:
        segments = _chapter_rows(session, case, kinds=("speech", "speech", "speech"))
        _mark(segments[0], scene_break_after=True)
        _mark(segments[1], scene_heading=True)
        assert _frozen_pauses(session, case, SCENE_AUDIO)[0] == [2000, 1000, 700]
        # A heading block keeps its paragraph kind; the mark alone gives its pause.
        assert segments[1].node_kind == "speech"
        # Cleared marks give the pause the rules give without them.
        segments[0].speech_plan_json = {"scene_break_after": False}
        segments[1].speech_plan_json = {}
        assert _frozen_pauses(session, case, SCENE_AUDIO)[0] == [700, 700, 700]
        # Only a JSON true is a mark.
        segments[0].speech_plan_json = {"scene_break_after": 1}
        segments[1].speech_plan_json = {"scene_heading": "true"}
        assert _frozen_pauses(session, case, SCENE_AUDIO)[0] == [700, 700, 700]


def test_scene_marks_meet_the_other_rules_at_the_longest_pause(case):
    with case["services"]["database"].session() as session:
        segments = _chapter_rows(session, case, kinds=("speech", "chapter_marker", "speech"))
        _mark(segments[0], scene_break_after=True)
        # Before a chapter marker the chapter pause wins when longer, the scene pause otherwise.
        assert _frozen_pauses(session, case, SCENE_AUDIO)[0] == [3000, 1750, 700]
        audio = SCENE_AUDIO | {"chapter_silence_ms": 1500}
        assert _frozen_pauses(session, case, audio)[0] == [2000, 1750, 700]

        segments = _chapter_rows(session, case, kinds=("speech", "speech", "speech"))
        _mark(segments[0], scene_break_after=True, pause_kind="paragraph")
        _mark(segments[1], scene_heading=True, pause_kind="paragraph")
        # A longer regular pause wins over both marks.
        audio = SCENE_AUDIO | {"paragraph_silence_ms": 2500}
        assert _frozen_pauses(session, case, audio)[0] == [2500, 2500, 700]
        # Both marks on one block: the longer of the two pauses.
        _mark(segments[0], scene_heading=True)
        assert _frozen_pauses(session, case, SCENE_AUDIO)[0] == [2000, 1000, 700]
        audio = SCENE_AUDIO | {"scene_heading_silence_ms": 2600}
        assert _frozen_pauses(session, case, audio)[0] == [2600, 2600, 700]


def test_manual_pause_overrides_the_scene_marks(case):
    with case["services"]["database"].session() as session:
        segments = _chapter_rows(session, case, kinds=("speech", "speech", "speech"))
        _mark(segments[0], scene_break_after=True, silence_override_ms=300)
        _mark(segments[1], scene_heading=True, silence_override_ms=0)
        assert _frozen_pauses(session, case, SCENE_AUDIO)[0] == [300, 0, 700]


def test_scene_marks_skip_subtitle_cues_and_need_the_scene_settings(case):
    with case["services"]["database"].session() as session:
        segments = _chapter_rows(session, case, kinds=("subtitle_cue", "subtitle_cue", "speech"))
        _mark(segments[0], scene_break_after=True)
        _mark(segments[1], scene_heading=True)
        assert _frozen_pauses(session, case, SCENE_AUDIO)[0] == [700, 700, 700]
        segments = _chapter_rows(session, case, kinds=("speech", "speech", "speech"))
        _mark(segments[0], scene_break_after=True)
        _mark(segments[1], scene_heading=True)
        # A snapshot without the scene keys applies no scene rule.
        assert _frozen_pauses(session, case, CHAPTER_AUDIO)[0] == [700, 700, 700]


def test_run_resolution_reads_the_marks_as_a_row_does(case):
    from pandrator.web.speech_boundaries import BoundaryBlock, _revision_blocks

    with case["services"]["database"].session() as session:
        segments = _chapter_rows(session, case, kinds=("speech", "speech", "speech"))
        _mark(segments[0], scene_break_after=True)
        _mark(segments[1], scene_heading=True, scene_break_after=False)
        _mark(segments[2], scene_break_after=1)
        session.flush()
        read = _revision_blocks(session, case["revision_id"])
        assert read == [BoundaryBlock.from_row(row) for row in segments]
        assert [(block.scene_break_after, block.scene_heading) for block in read] == [
            (True, False),
            (False, True),
            (False, False),
        ]


def test_boundary_pause_gives_the_longer_of_paragraph_and_scene_pause():
    from pandrator.web.speech_boundaries import boundary_pause

    assert boundary_pause("scene", 700, SCENE_AUDIO) == 2000
    assert boundary_pause("scene", 700, SCENE_AUDIO | {"paragraph_silence_ms": 2500}) == 2500
    assert boundary_pause("scene", 700, CHAPTER_AUDIO) == 700
    assert boundary_pause("paragraph", 700, SCENE_AUDIO) == 700


def test_boundary_pause_gives_the_longer_of_paragraph_and_chapter_pause():
    from pandrator.web.speech_boundaries import boundary_pause

    # Chapter and scene set apart, so a swapped setting key shows.
    audio = SCENE_AUDIO | {"chapter_silence_ms": 3000, "scene_silence_ms": 2000}
    assert boundary_pause("chapter", 700, audio) == 3000
    assert boundary_pause("scene", 700, audio) == 2000
    assert boundary_pause("chapter", 700, audio | {"paragraph_silence_ms": 3500}) == 3500
    assert boundary_pause("chapter", 700, audio | {"chapter_silence_ms": 0}) == 700
    # No boundary: the stored pause.
    assert boundary_pause(None, 450, audio) == 450


@pytest.mark.parametrize(
    "same_voice,subtitle,gap,expected_gaps,expected_duration",
    [
        (False, False, 50, [0, 50], 200),
        (False, False, 100, [0, 100], 200),
        (True, False, 100, [0], 100),
        (False, True, 100, [0, 0], 200),
        (False, False, 0, [0, 0], 200),
    ],
)
def test_render_parts_defer_requested_voice_gap_to_assembly(
    same_voice, subtitle, gap, expected_gaps, expected_duration
):
    controls = deepcopy(CONTROLS)
    if same_voice:
        controls["cast"]["characters"]["c-two"] = {"voice": "one"}
    markup = (
        '<segment id="s"><speaker ref="c-one">A</speaker><speaker ref="c-two">B</speaker></segment>'
    )
    parts = build_render_parts(
        "AB",
        {
            "casting_enabled": True,
            "performance_enabled": False,
            "voice_change_silence_ms": 500,
            "in_segment_voice_change_silence_ms": gap,
            "_subtitle_timed": subtitle,
        },
        speech_xml=markup,
        segment_id="s",
        controls=controls,
    )
    combined, manifest = execute_render_parts(
        parts,
        synthesize=lambda text, settings: AudioSegment.silent(100),
        cancelled=lambda: False,
    )
    assert len(combined) == expected_duration
    assert [row["silence_before_ms"] for row in manifest] == expected_gaps
    assert [row["silence_policy"] for row in manifest] == [
        "assembly-v1"
    ] * len(manifest)
    assert sum(row["duration_ms"] for row in manifest) == expected_duration


def test_voice_gap_settings_do_not_change_multi_voice_provider_request_identity(
    case, monkeypatch
):
    from pandrator.web import generation_cast_runtime as casting

    monkeypatch.setattr(casting, "get_generation_controls", lambda session, sid: deepcopy(CONTROLS))
    monkeypatch.setattr(
        casting,
        "resolve_binding",
        lambda session, binding, settings, cache, **kwargs: dict(binding),
    )
    with case["services"]["database"].session() as session:
        row = plan_blocks.block_by_id(session, case["segment_ids"][0])
        first, rest = row.text[:3], row.text[3:]
        row.speech_plan_json = {
            "speech_xml": f'<segment id="{row.id}"><speaker ref="c-one">{first}</speaker><speaker ref="c-two">{rest}</speaker></segment>'
        }
        snapshot = {
            "audio": {"voice_change_silence_ms": 0, "in_segment_voice_change_silence_ms": 0},
            "tts": {
                "service": "openai",
                "model": "tts-1",
                "voice": "alloy",
                "casting_enabled": True,
                "performance_enabled": False,
            },
        }
        freeze_cast_snapshot(session, case["revision_id"], snapshot, snapshot["tts"])
        before = AudioIdentityContext(session, snapshot).for_segment(row)
        padded = deepcopy(snapshot)
        padded["audio"]["in_segment_voice_change_silence_ms"] = 50
        after = AudioIdentityContext(session, padded).for_segment(row)
        assert before["settings_hash"] == after["settings_hash"]
        assert before["voice_reference_hash"] == after["voice_reference_hash"]
        assert before["performance_request_hash"] == after["performance_request_hash"]
        for enabled in (False, True):
            toggled = deepcopy(padded)
            toggled["audio"]["trailing_breath_removal_enabled"] = enabled
            assert AudioIdentityContext(session, toggled).for_segment(row) == after
        only_assembly = deepcopy(padded)
        only_assembly["audio"].update(
            sentence_silence_ms=999,
            clause_silence_ms=99,
            paragraph_silence_ms=1234,
            voice_change_silence_ms=500,
        )
        assert AudioIdentityContext(session, only_assembly).for_segment(row) == after
        incoming = {
            **padded["tts"],
            "voice_change_silence_ms": 500,
            "in_segment_voice_change_silence_ms": 100,
        }
        parts = segment_render_parts(incoming, padded, row.id, row.text)
        assert parts[1]["silence_before_ms"] == 50
        zero_parts = segment_render_parts(incoming, snapshot, row.id, row.text)
        assert zero_parts[1]["silence_before_ms"] == 0
        assert [
            part["silence_before_ms"]
            for part in segment_render_parts(incoming, only_assembly, row.id, row.text)
        ] == [0, 50]
        # Old snapshots preserve exactly the padding selected by their legacy key.
        for legacy_gap in (0, 80):
            legacy = deepcopy(snapshot)
            legacy["audio"].pop("in_segment_voice_change_silence_ms")
            legacy["audio"]["voice_change_silence_ms"] = legacy_gap
            legacy_parts = segment_render_parts(incoming, legacy, row.id, row.text)
            assert legacy_parts[1]["silence_before_ms"] == legacy_gap
            modern_equivalent = deepcopy(legacy)
            modern_equivalent["audio"]["in_segment_voice_change_silence_ms"] = legacy_gap
            assert AudioIdentityContext(session, legacy).for_segment(row) == AudioIdentityContext(
                session, modern_equivalent
            ).for_segment(row)
        missing = deepcopy(snapshot)
        missing["audio"] = {}
        assert (
            segment_render_parts(incoming, missing, row.id, row.text)[1]["silence_before_ms"] == 0
        )
        # Fixed subtitle timing excludes audible padding for either schema.
        for audio in (
            {"voice_change_silence_ms": 80},
            {
                "voice_change_silence_ms": 500,
                "in_segment_voice_change_silence_ms": 100,
            },
        ):
            subtitle = deepcopy(snapshot)
            subtitle["audio"] = audio
            subtitle["generation_control_snapshot"]["segments"][row.id]["subtitle_timed"] = True
            assert AudioIdentityContext(session, subtitle).for_segment(row) == before
        row.speech_plan_json = {}
        freeze_cast_snapshot(session, case["revision_id"], snapshot, snapshot["tts"])
        padded = deepcopy(snapshot)
        padded["audio"].update(voice_change_silence_ms=500, in_segment_voice_change_silence_ms=100)
        assert AudioIdentityContext(session, padded).for_segment(row) == AudioIdentityContext(
            session, snapshot
        ).for_segment(row)


def test_segment_parts_preserve_legacy_and_explicit_zero_gap_metadata():
    markup = (
        '<segment id="s"><speaker ref="c-one">A</speaker><speaker ref="c-two">B</speaker></segment>'
    )
    settings = {
        "casting_enabled": True,
        "performance_enabled": False,
        "voice_change_silence_ms": 80,
    }
    legacy = build_render_parts(
        "AB", settings, speech_xml=markup, segment_id="s", controls=CONTROLS
    )
    explicit_zero = build_render_parts(
        "AB",
        {**settings, "in_segment_voice_change_silence_ms": 0},
        speech_xml=markup,
        segment_id="s",
        controls=CONTROLS,
    )
    assert [part["silence_before_ms"] for part in legacy] == [0, 80]
    assert [part["silence_before_ms"] for part in explicit_zero] == [0, 0]


def test_api_omitted_pause_follows_defaults_but_explicit_zero_survives_split(case):
    response = case["client"].post(
        f"/api/v1/sessions/{case['session_id']}/generation-plan",
        json={
            "settings": {"sentence_silence_ms": 444},
            "segments": [
                {"text": "Automatic sentence."},
                {"text": "Explicit zero pause.", "silence_after_ms": 0},
            ],
        },
        headers=case["headers"],
    )
    assert response.status_code == 201, response.get_json()
    revision = response.get_json()["active_revision_id"]
    segments = rows(case, revision)
    assert segments[0].silence_after_ms == 444
    assert segments[0].speech_plan_json["pause_kind"] == "sentence"
    assert "silence_override_ms" not in segments[0].speech_plan_json
    assert segments[1].speech_plan_json["silence_override_ms"] == 0
    response = topology(case, revision, action="split", segment_id=segments[1].id, cursor=8)
    assert response.status_code == 201, response.get_json()
    descendants = rows(case, response.get_json()["plan_revision_id"])[1:]
    assert "silence_override_ms" not in descendants[0].speech_plan_json
    assert descendants[1].speech_plan_json["silence_override_ms"] == 0


def test_api_plan_creation_takes_the_manual_pause_ceiling(case):
    def create(silence_after_ms):
        return case["client"].post(
            f"/api/v1/sessions/{case['session_id']}/generation-plan",
            json={"segments": [{"text": "A pause given at creation.", "silence_after_ms": silence_after_ms}]},
            headers=case["headers"],
        )

    for refused in (60_001, 2**31):
        response = create(refused)
        assert response.status_code == 422, response.get_json()
        assert "60000" in str(response.get_json())
    response = create(60_000)
    assert response.status_code == 201, response.get_json()
    (segment,) = rows(case, response.get_json()["active_revision_id"])
    assert segment.speech_plan_json["silence_override_ms"] == 60_000


def test_resegmentation_retains_only_terminal_explicit_pause(case):
    with case["services"]["database"].session() as session:
        terminal = plan_blocks.block_by_id(session, case["segment_ids"][1])
        case["services"]["generation"]._apply_segment_changes(
            session,
            terminal,
            {"silence_after_ms": 0},
        )
    response = topology(
        case,
        case["revision_id"],
        action="resegment",
        segment_ids=case["segment_ids"][:2],
        boundaries=[11],
    )
    assert response.status_code == 201, response.get_json()
    descendants = rows(case, response.get_json()["plan_revision_id"])[:2]
    assert "silence_override_ms" not in descendants[0].speech_plan_json
    assert descendants[1].speech_plan_json["silence_override_ms"] == 0
    assert rows(case, case["revision_id"])[1].speech_plan_json["silence_override_ms"] == 0


def _voice_gap_book(case, *, voice_gap: int = 300) -> list[str]:
    """Three blocks, Scrooge on the first two and the narrator on the third.

    ``voice_gap`` sets the run's voice-change pause; 0 is the same book
    without one, where a start of some blocks is narrowed and takes the
    boundaries an earlier run found.
    """
    from pandrator.web.generation_controls import save_generation_controls
    from tests.test_performance_plans import adopt, create, get
    from tests.test_performance_segment_validity import cast_settings

    ids = case["segment_ids"]
    texts = ["“Bah!”", "“Humbug!”", "He left."]
    with case["services"]["database"].session() as session:
        save_generation_controls(
            session, case["session_id"], expected_revision=0,
            characters=[{"id": "c-scrooge", "display_name": "Scrooge", "voice_category": "male"}],
            cast={"narrator": {"voice": "Kore"}, "characters": {"c-scrooge": {"voice": "Puck"}}},
        )
        for segment_id, text in zip(ids, texts, strict=True):
            plan_blocks.block_by_id(session, segment_id).text = text
    plan = create(case, annotation_format="xml")
    edited = case["post"](
        "/" + plan["id"],
        {
            "expected_version": plan["version"],
            "items": [
                {
                    "segment_id": segment_id,
                    "speech_xml": (
                        f'<segment id="{segment_id}"><dialogue>'
                        f'<speaker ref="c-scrooge">{text}</speaker></dialogue></segment>'
                    ),
                }
                for segment_id, text in zip(ids[:2], texts[:2], strict=True)
            ],
        },
        method="patch",
    )
    assert edited.status_code == 200, edited.get_json()
    adopt(case, get(case, plan))
    cast_settings(case)
    settings = case["services"]["workspace_settings"]
    current = settings.get(case["session_id"], "audio")
    settings.patch(case["session_id"], "audio", current["revision"], {"voice_change_silence_ms": voice_gap})
    return ids


def test_a_run_of_some_blocks_freezes_the_voice_gaps_of_the_whole_book(case):
    """A voice-change gap belongs between neighbours in the book, not in the run."""
    from tests.test_performance_segment_validity import start_run

    ids = _voice_gap_book(case)
    database = case["services"]["database"]
    started = start_run(case, [ids[0], ids[2]])
    assert started.status_code == 202, started.get_json()
    with database.session() as session:
        snapshot = deepcopy(
            session.get(m.GenerationRun, started.get_json()["id"]).settings_snapshot_json
        )
        run_boundaries = snapshot.pop("speech_boundaries")
        # What a start of every block freezes, from the same snapshot.
        freeze_boundaries(session, case["revision_id"], snapshot)
    book = snapshot["speech_boundaries"]
    assert [book[segment_id]["silence_after_ms"] for segment_id in ids[:2]] == [250, 300]
    # The run froze the whole book, not the blocks it renders: same keys, same
    # entries, so assembly of either reads the pauses of real neighbours.
    assert run_boundaries == book
    # The voice-change pause keeps both per-block maps whole as well, with no
    # scope, because the gap compares the voices of neighbours.
    cast = snapshot["generation_control_snapshot"]
    assert set(cast["segments"]) == set(ids)
    assert "scope" not in cast
    assert "scope" not in snapshot["performance_snapshot"]


def _paragraph_boundary_book(case) -> list[str]:
    """Three narration blocks whose adopted annotation breaks after the first.

    The block rows hold no markup of their own, so only the adopted plan's
    annotation gives the first block its boundary.
    """
    from pandrator.web.generation_controls import save_generation_controls
    from tests.test_performance_plans import adopt, create, get
    from tests.test_performance_segment_validity import cast_settings

    ids = case["segment_ids"]
    texts = ["First paragraph.", "Second paragraph.", "Third paragraph."]
    with case["services"]["database"].session() as session:
        save_generation_controls(
            session, case["session_id"], expected_revision=0,
            characters=[], cast={"narrator": {"voice": "Kore"}},
        )
        for segment_id, text in zip(ids, texts, strict=True):
            block = plan_blocks.block_by_id(session, segment_id)
            block.text = text
            block.speech_plan_json = {}
    plan = create(case, annotation_format="xml")
    edited = case["post"](
        "/" + plan["id"],
        {
            "expected_version": plan["version"],
            "items": [
                {
                    "segment_id": ids[0],
                    "speech_xml": (
                        f'<segment id="{ids[0]}" boundary_after="paragraph">'
                        "First paragraph.</segment>"
                    ),
                }
            ],
        },
        method="patch",
    )
    assert edited.status_code == 200, edited.get_json()
    adopt(case, get(case, plan))
    cast_settings(case)
    return ids


def test_a_partial_start_builds_the_pause_map_before_it_cuts_the_annotations(case):
    """A kept block's boundary comes from the run's adopted plan, not its row."""
    from tests.test_performance_segment_validity import start_run

    ids = _paragraph_boundary_book(case)
    database = case["services"]["database"]
    with database.session() as session:
        row = plan_blocks.block_by_id(session, ids[0])
        assert not (row.speech_plan_json or {}).get("speech_xml")
    partial = start_run(case, [ids[2]])
    assert partial.status_code == 202, partial.get_json()
    with database.session() as session:
        snapshot = deepcopy(
            session.get(m.GenerationRun, partial.get_json()["id"]).settings_snapshot_json
        )
    every = start_run(case)
    assert every.status_code == 202, every.get_json()
    with database.session() as session:
        whole = deepcopy(
            session.get(m.GenerationRun, every.get_json()["id"]).settings_snapshot_json
        )
    # The block the start keeps takes the 700 ms paragraph break the adopted
    # annotation gives it, as a start of every block does.
    kept = snapshot["speech_boundaries"][ids[0]]
    assert kept["boundary_after"] == "paragraph"
    assert kept["silence_after_ms"] == 700
    assert kept == whole["speech_boundaries"][ids[0]]
    # And it stores no annotation of its own.
    assert snapshot["performance_snapshot"]["scope"] == [ids[2]]
    assert ids[0] not in snapshot["performance_snapshot"]["annotations"]


def test_a_kept_block_whose_voices_fail_is_left_out_of_the_voice_pairing(
    case, monkeypatch
):
    """A kept block whose voices cannot resolve cannot refuse the start.

    No voice-change gap is judged on either side of it; the start that renders
    it still refuses.
    """
    from pandrator.web import generation_cast_runtime
    from tests.test_performance_segment_validity import start_run

    ids = _voice_gap_book(case)
    real = generation_cast_runtime.segment_render_parts

    def failing(settings, snapshot, segment_id, text, **options):
        # Only the boundary freeze asks without the identity pass's own
        # binding check; the run's own blocks must still resolve as they
        # always did.
        if segment_id == ids[1] and "_validate_binding" not in options:
            raise ValueError("these voices are unavailable")
        return real(settings, snapshot, segment_id, text, **options)

    monkeypatch.setattr(generation_cast_runtime, "segment_render_parts", failing)
    started = start_run(case, [ids[2]])
    assert started.status_code == 202, started.get_json()
    with case["services"]["database"].session() as session:
        boundaries = session.get(
            m.GenerationRun, started.get_json()["id"]
        ).settings_snapshot_json["speech_boundaries"]
    # Without the failure block 2 would take the 300 ms gap before the
    # narrator; neither block 1 nor block 2 is paired across it here.
    assert [boundaries[segment_id]["silence_after_ms"] for segment_id in ids[:2]] == [250, 250]


def test_a_freeze_with_a_voice_gap_builds_the_context_windows_once(
    case, monkeypatch
):
    """Every block's windows are built once for the freeze, not once per block."""
    from pandrator.web import generation_performance_snapshot, speech_boundaries
    from pandrator.web.speech_plan_workspace import freeze_speech_snapshot
    from tests.test_performance_plans import adopt, create
    from tests.test_performance_segment_validity import cast_settings, live_snapshot

    adopt(case, create(case))
    cast_settings(case, tts_context_mode="before")
    settings = case["services"]["workspace_settings"]
    current = settings.get(case["session_id"], "audio")
    settings.patch(case["session_id"], "audio", current["revision"], {"voice_change_silence_ms": 300})
    snapshot = live_snapshot(case)
    with case["services"]["database"].session() as session:
        freeze_speech_snapshot(session, case["revision_id"], snapshot, explicit=True)
    assert snapshot["semantic_context_snapshot"]["units"]
    assert len(case["segment_ids"]) >= 3

    calls = []
    real = generation_performance_snapshot.frozen_semantic_contexts

    def counted(value):
        calls.append(1)
        return real(value)

    monkeypatch.setattr(generation_performance_snapshot, "frozen_semantic_contexts", counted)
    book = deepcopy(snapshot)
    with case["services"]["database"].session() as session:
        speech_boundaries.freeze_boundaries(session, case["revision_id"], book)
    assert len(book["speech_boundaries"]) == len(case["segment_ids"])
    assert len(calls) == 1


def test_a_rendered_block_whose_voices_fail_refuses_the_start(case, monkeypatch):
    from pandrator.web import generation_cast_runtime
    from tests.test_performance_segment_validity import start_run

    ids = _voice_gap_book(case)
    real = generation_cast_runtime.segment_render_parts

    def failing(settings, snapshot, segment_id, text, **options):
        if segment_id == ids[2] and "_validate_binding" not in options:
            raise ValueError("these voices are unavailable")
        return real(settings, snapshot, segment_id, text, **options)

    monkeypatch.setattr(generation_cast_runtime, "segment_render_parts", failing)
    refused = start_run(case, [ids[2]])
    assert refused.status_code == 409, refused.get_json()
    assert "these voices are unavailable" in refused.get_json()["error"]["message"]


def test_a_freeze_builds_the_context_windows_once_whatever_blocks_it_names(
    case, monkeypatch
):
    """The language pass asks once for every block's windows, not once a block."""
    from pandrator.web import generation_performance_snapshot
    from pandrator.web.speech_plan_workspace import freeze_speech_snapshot
    from tests.test_performance_plans import adopt, create
    from tests.test_performance_segment_validity import cast_settings, live_snapshot

    adopt(case, create(case))
    cast_settings(case, tts_context_mode="before")
    assert len(case["segment_ids"]) > 1

    calls: list[int] = []
    real = generation_performance_snapshot.semantic_context_window

    def counted(*args, **kwargs):
        calls.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(
        generation_performance_snapshot, "semantic_context_window", counted
    )
    with case["services"]["database"].session() as session:
        one = live_snapshot(case)
        freeze_speech_snapshot(
            session, case["revision_id"], one, explicit=True,
            segment_ids=[case["segment_ids"][0]],
        )
    assert one["semantic_context_snapshot"]["units"]
    one_block_builds = len(calls)
    assert one_block_builds
    assert set(one["tts_language_snapshot"]["bindings"]) == {case["segment_ids"][0]}
    calls.clear()
    with case["services"]["database"].session() as session:
        every = live_snapshot(case)
        freeze_speech_snapshot(session, case["revision_id"], every, explicit=True)
    assert every["semantic_context_snapshot"]["units"]
    # The same number of builds for one block and for the whole book.
    assert len(calls) == one_block_builds
    assert set(every["tts_language_snapshot"]["bindings"]) == set(case["segment_ids"])


def _count_markup_parses(monkeypatch) -> list[str]:
    """Count every XML parse below ``parse_speech_markup``."""
    from pandrator.logic import speech_markup

    parsed: list[str] = []
    real = speech_markup._parse_xml

    def counted(xml):
        parsed.append(xml)
        return real(xml)

    monkeypatch.setattr(speech_markup, "_parse_xml", counted)
    return parsed


def test_a_start_of_every_block_parses_each_blocks_markup_once(case, monkeypatch):
    from tests.test_performance_segment_validity import start_run

    ids = _voice_gap_book(case)
    parsed = _count_markup_parses(monkeypatch)
    started = start_run(case)
    assert started.status_code == 202, started.get_json()
    assert len(parsed) == len(ids)


def test_a_start_of_one_block_still_parses_each_blocks_markup_once(case, monkeypatch):
    from tests.test_performance_segment_validity import start_run

    ids = _voice_gap_book(case)
    parsed = _count_markup_parses(monkeypatch)
    started = start_run(case, [ids[0]])
    assert started.status_code == 202, started.get_json()
    # The cast freeze and the whole-book pause map still read every block.
    assert len(parsed) == len(ids)


def test_a_starting_pause_map_matches_a_standalone_boundary_freeze(case):
    from tests.test_performance_segment_validity import start_run

    ids = _voice_gap_book(case)
    started = start_run(case, [ids[0]])
    assert started.status_code == 202, started.get_json()
    with case["services"]["database"].session() as session:
        snapshot = deepcopy(
            session.get(m.GenerationRun, started.get_json()["id"]).settings_snapshot_json
        )
        from_run = snapshot.pop("speech_boundaries")
        freeze_boundaries(session, case["revision_id"], snapshot)
    assert from_run == snapshot["speech_boundaries"]


def test_a_character_edit_between_plan_and_cast_costs_one_more_parse(case, monkeypatch):
    """The plan's dictionary and the current characters may differ.

    The boundary freeze then reads with its own characters, so it parses each
    block once more; the cast freeze's records still serve the render planning
    and the identity pass, and the pauses an unedited start froze are the same.
    """
    from pandrator.web.generation_controls import (
        get_generation_controls,
        save_generation_controls,
    )
    from tests.test_performance_segment_validity import start_run

    ids = _voice_gap_book(case)
    with case["services"]["database"].session() as session:
        controls = get_generation_controls(session, case["session_id"])
        characters = deepcopy(controls["characters"])
        characters[0]["notes"] = "A note added after the plan was adopted."
        save_generation_controls(
            session, case["session_id"],
            expected_revision=controls["revision"], characters=characters,
        )
    parsed = _count_markup_parses(monkeypatch)
    started = start_run(case)
    assert started.status_code == 202, started.get_json()
    assert len(parsed) == 2 * len(ids)
    with case["services"]["database"].session() as session:
        snapshot = deepcopy(
            session.get(m.GenerationRun, started.get_json()["id"]).settings_snapshot_json
        )
        from_run = snapshot.pop("speech_boundaries")
        freeze_boundaries(session, case["revision_id"], snapshot)
    assert from_run == snapshot["speech_boundaries"]


def _finish_run(database, run_id: str) -> None:
    """Make a queued run idle, so a speaker plan can be adopted again."""
    from pandrator.web.models import GenerationRun, Job

    with database.immediate_session() as session:
        run = session.get(GenerationRun, run_id)
        run.status = "completed"
        if run.job_id:
            session.get(Job, run.job_id).status = "succeeded"


def _stored_snapshot(database, run_id: str) -> dict:
    with database.session() as session:
        return deepcopy(session.get(m.GenerationRun, run_id).settings_snapshot_json)


def test_a_kept_block_takes_the_boundary_the_last_run_found(case, monkeypatch):
    """A start of one block parses that block and reuses the rest."""
    from tests.test_performance_segment_validity import start_run

    ids = _voice_gap_book(case, voice_gap=0)
    database = case["services"]["database"]
    first = start_run(case)
    assert first.status_code == 202, first.get_json()
    parsed = _count_markup_parses(monkeypatch)
    second = start_run(case, [ids[0]])
    assert second.status_code == 202, second.get_json()
    # The cast freeze and the pause map share the rendered block's one parse.
    assert len(parsed) == 1
    earlier = _stored_snapshot(database, first.get_json()["id"])
    kept = _stored_snapshot(database, second.get_json()["id"])
    oracle = start_run(case)
    assert oracle.status_code == 202, oracle.get_json()
    whole = _stored_snapshot(database, oracle.get_json()["id"])
    assert kept["speech_boundaries"] == whole["speech_boundaries"]
    # Every block of this book carries markup, so every block has a key; the
    # start that parsed them all stores the same keys.
    assert set(kept["speech_boundary_keys"]) == set(ids)
    assert kept["speech_boundary_keys"] == earlier["speech_boundary_keys"]


def test_a_changed_markup_parses_its_block_and_takes_its_new_boundary(
    case, monkeypatch
):
    """The block whose adopted markup changed is parsed; its neighbours are not."""
    from tests.test_performance_plans import adopt, create, get
    from tests.test_performance_segment_validity import start_run

    ids = _voice_gap_book(case, voice_gap=0)
    database = case["services"]["database"]
    first = start_run(case)
    assert first.status_code == 202, first.get_json()
    _finish_run(database, first.get_json()["id"])
    with database.session() as session:
        adopted_id = session.scalar(
            select(m.PerformancePlan.id).where(
                m.PerformancePlan.plan_revision_id == case["revision_id"],
                m.PerformancePlan.status == "adopted",
            )
        )
    copied = create(case, annotation_format="xml", copy_from_id=adopted_id)
    edited = case["post"](
        "/" + copied["id"],
        {
            "expected_version": copied["version"],
            "items": [
                {
                    "segment_id": ids[1],
                    "speech_xml": (
                        f'<segment id="{ids[1]}" boundary_after="paragraph">'
                        "“Humbug!”</segment>"
                    ),
                }
            ],
        },
        method="patch",
    )
    assert edited.status_code == 200, edited.get_json()
    adopt(case, get(case, copied))
    parsed = _count_markup_parses(monkeypatch)
    second = start_run(case, [ids[0]])
    assert second.status_code == 202, second.get_json()
    # The rendered block and the one whose markup changed.
    assert len(parsed) == 2
    assert ids[2] not in "".join(parsed)
    kept = _stored_snapshot(database, second.get_json()["id"])
    assert kept["speech_boundaries"][ids[1]]["boundary_after"] == "paragraph"
    assert kept["speech_boundaries"][ids[1]]["silence_after_ms"] == 700
    oracle = start_run(case)
    assert oracle.status_code == 202, oracle.get_json()
    whole = _stored_snapshot(database, oracle.get_json()["id"])
    assert kept["speech_boundaries"] == whole["speech_boundaries"]


def test_a_text_edit_forks_the_book_and_the_kept_blocks_are_still_reused(
    case, monkeypatch
):
    """An edit gives its block a new ID; the others keep their run's boundaries.

    ``GenerationService.update_segment`` writes an edit copy of a used
    revision, so the edited block is a new block in the revision the next start
    prepares. It has no earlier key and is parsed; the blocks that kept their
    IDs are reused from the earlier run, which belongs to the earlier revision.
    """
    from pandrator.web import plan_blocks
    from tests.test_performance_segment_validity import start_run

    ids = _voice_gap_book(case, voice_gap=0)
    database = case["services"]["database"]
    first = start_run(case)
    assert first.status_code == 202, first.get_json()
    _finish_run(database, first.get_json()["id"])
    earlier = _stored_snapshot(database, first.get_json()["id"])
    generation = case["services"]["generation"]
    with database.session() as session:
        revision = plan_blocks.block_by_id(session, ids[2]).revision
    edited = generation.update_segment(ids[2], revision, {"text": "He had gone."})
    assert edited["previous_segment_id"] == ids[2]
    assert edited["id"] != ids[2]
    case["revision_id"] = edited["plan_revision_id"]
    parsed = _count_markup_parses(monkeypatch)
    second = start_run(case, [ids[0]])
    assert second.status_code == 202, second.get_json()
    # The rendered block once, and the edited one once by the pause map: the
    # carried plan followed the edit and fits, so its blocks are not judged.
    assert len(parsed) == 2
    kept = _stored_snapshot(database, second.get_json()["id"])
    assert kept["speech_boundary_keys"][ids[1]] == earlier["speech_boundary_keys"][ids[1]]
    assert kept["speech_boundaries"][ids[1]] == earlier["speech_boundaries"][ids[1]]
    assert edited["id"] in kept["speech_boundary_keys"]
    oracle = start_run(case)
    assert oracle.status_code == 202, oracle.get_json()
    whole = _stored_snapshot(database, oracle.get_json()["id"])
    assert kept["speech_boundaries"] == whole["speech_boundaries"]


def test_a_character_edit_and_a_new_plan_parse_every_block_again(case, monkeypatch):
    """Characters are part of the key: another dictionary parses every block."""
    from pandrator.web.generation_controls import (
        get_generation_controls,
        save_generation_controls,
    )
    from tests.test_performance_plans import adopt, create, get
    from tests.test_performance_segment_validity import start_run

    ids = _voice_gap_book(case, voice_gap=0)
    database = case["services"]["database"]
    first = start_run(case)
    assert first.status_code == 202, first.get_json()
    _finish_run(database, first.get_json()["id"])
    with database.session() as session:
        controls = get_generation_controls(session, case["session_id"])
        characters = deepcopy(controls["characters"])
        characters[0]["notes"] = "A note added after the plan was adopted."
        save_generation_controls(
            session, case["session_id"],
            expected_revision=controls["revision"], characters=characters,
        )
        adopted_id = session.scalar(
            select(m.PerformancePlan.id).where(
                m.PerformancePlan.plan_revision_id == case["revision_id"],
                m.PerformancePlan.status == "adopted",
            )
        )
    copied = create(case, annotation_format="xml", copy_from_id=adopted_id)
    adopt(case, get(case, copied))
    parsed = _count_markup_parses(monkeypatch)
    second = start_run(case, [ids[0]])
    assert second.status_code == 202, second.get_json()
    assert len(parsed) == len(ids)
    kept = _stored_snapshot(database, second.get_json()["id"])
    oracle = start_run(case)
    assert oracle.status_code == 202, oracle.get_json()
    whole = _stored_snapshot(database, oracle.get_json()["id"])
    assert kept["speech_boundaries"] == whole["speech_boundaries"]


def test_a_kept_block_whose_markup_cannot_be_read_stores_no_key(case, monkeypatch):
    """Unreadable kept markup never refuses a start and is never remembered.

    ``test_a_kept_block_whose_markup_cannot_be_read_keeps_its_pause_kind``
    builds the state at ``freeze_boundaries``. Here the same state is reached
    through a start: a character deleted while nothing names it, then a kept
    block whose markup names it. Its parse fails leniently, so the start
    stores no key for it; the next start parses it again and still prepares,
    and its pause is its pause kind's.
    """
    from pandrator.web import plan_blocks
    from pandrator.web.generation_controls import save_generation_controls
    from tests.test_performance_segment_validity import start_run

    ids = case["segment_ids"]
    database = case["services"]["database"]
    with database.session() as session:
        save_generation_controls(
            session, case["session_id"], expected_revision=0,
            characters=[{"id": "c-scrooge", "display_name": "Scrooge"}],
            cast={"narrator": {"voice": "Kore"}, "characters": {"c-scrooge": {"voice": "Puck"}}},
        )
        # Nothing names Scrooge yet, so the deletion is allowed.
        save_generation_controls(
            session, case["session_id"], expected_revision=1, characters=[],
            cast={"narrator": {"voice": "Kore"}, "characters": {}},
        )
        row = plan_blocks.block_by_id(session, ids[1])
        row.speech_plan_json = {
            "pause_kind": "paragraph",
            "speech_xml": (
                f'<segment id="{ids[1]}"><dialogue>'
                '<speaker ref="c-scrooge">“Bah!”</speaker></dialogue></segment>'
            ),
        }
    first = start_run(case, [ids[2]])
    assert first.status_code == 202, first.get_json()
    first_map = _stored_snapshot(database, first.get_json()["id"])
    assert ids[1] not in first_map["speech_boundary_keys"]
    assert first_map["speech_boundaries"][ids[1]]["boundary_after"] is None
    assert first_map["speech_boundaries"][ids[1]]["silence_after_ms"] == 700
    parsed = _count_markup_parses(monkeypatch)
    second = start_run(case, [ids[0]])
    assert second.status_code == 202, second.get_json()
    assert ids[1] in "".join(parsed)
    second_map = _stored_snapshot(database, second.get_json()["id"])
    assert ids[1] not in second_map["speech_boundary_keys"]
    assert second_map["speech_boundaries"][ids[1]] == first_map["speech_boundaries"][ids[1]]


def test_a_voice_gap_run_keeps_a_key_for_every_block_it_parsed(case):
    """With a voice-change pause everything is parsed, so every block gets a key."""
    from tests.test_performance_segment_validity import start_run

    ids = _voice_gap_book(case)
    started = start_run(case, [ids[0]])
    assert started.status_code == 202, started.get_json()
    snapshot = _stored_snapshot(case["services"]["database"], started.get_json()["id"])
    assert set(snapshot["speech_boundary_keys"]) == set(ids)


def test_a_run_without_a_key_map_parses_every_block_and_stores_one(
    case, monkeypatch
):
    """A run stored before key maps existed gives nothing to reuse."""
    from tests.test_performance_segment_validity import start_run

    ids = _voice_gap_book(case, voice_gap=0)
    database = case["services"]["database"]
    first = start_run(case)
    assert first.status_code == 202, first.get_json()
    stored = _stored_snapshot(database, first.get_json()["id"])
    with database.session() as session:
        run = session.get(m.GenerationRun, first.get_json()["id"])
        snapshot = dict(run.settings_snapshot_json)
        snapshot.pop("speech_boundary_keys")
        run.settings_snapshot_json = snapshot
    parsed = _count_markup_parses(monkeypatch)
    second = start_run(case, [ids[0]])
    assert second.status_code == 202, second.get_json()
    assert len(parsed) == len(ids)
    kept = _stored_snapshot(database, second.get_json()["id"])
    assert set(kept["speech_boundary_keys"]) == set(ids)
    assert kept["speech_boundaries"] == stored["speech_boundaries"]


@pytest.mark.parametrize("key", ["speech_boundary_keys", "speech_boundaries"])
@pytest.mark.parametrize("value", [[], "x", None])
def test_a_run_whose_maps_are_not_objects_parses_every_block(
    case, monkeypatch, key, value
):
    from tests.test_performance_segment_validity import start_run

    ids = _voice_gap_book(case, voice_gap=0)
    database = case["services"]["database"]
    first = start_run(case)
    assert first.status_code == 202, first.get_json()
    with database.session() as session:
        run = session.get(m.GenerationRun, first.get_json()["id"])
        snapshot = dict(run.settings_snapshot_json)
        snapshot[key] = value
        run.settings_snapshot_json = snapshot
    parsed = _count_markup_parses(monkeypatch)
    second = start_run(case, [ids[0]])
    assert second.status_code == 202, second.get_json()
    assert len(parsed) == len(ids)
    kept = _stored_snapshot(database, second.get_json()["id"])
    assert set(kept["speech_boundary_keys"]) == set(ids)
    oracle = start_run(case)
    assert oracle.status_code == 202, oracle.get_json()
    whole = _stored_snapshot(database, oracle.get_json()["id"])
    assert kept["speech_boundaries"] == whole["speech_boundaries"]


def test_a_pause_entry_that_is_not_a_mapping_is_parsed_again(case, monkeypatch):
    from tests.test_performance_segment_validity import start_run

    ids = _voice_gap_book(case, voice_gap=0)
    database = case["services"]["database"]
    first = start_run(case)
    assert first.status_code == 202, first.get_json()
    with database.session() as session:
        run = session.get(m.GenerationRun, first.get_json()["id"])
        snapshot = dict(run.settings_snapshot_json)
        snapshot["speech_boundaries"] = {
            **snapshot["speech_boundaries"], ids[1]: []
        }
        run.settings_snapshot_json = snapshot
    parsed = _count_markup_parses(monkeypatch)
    second = start_run(case, [ids[0]])
    assert second.status_code == 202, second.get_json()
    assert len(parsed) == 2
    kept = _stored_snapshot(database, second.get_json()["id"])
    oracle = start_run(case)
    assert oracle.status_code == 202, oracle.get_json()
    whole = _stored_snapshot(database, oracle.get_json()["id"])
    assert kept["speech_boundaries"] == whole["speech_boundaries"]


def test_a_freeze_without_store_keys_leaves_no_key_map_behind(case):
    from pandrator.web import plan_blocks

    database = case["services"]["database"]
    with database.session() as session:
        row = plan_blocks.block_by_id(session, case["segment_ids"][0])
        row.speech_plan_json = {
            **(row.speech_plan_json or {}),
            "speech_xml": f'<segment id="{row.id}">{row.text}</segment>',
        }
        snapshot = {"audio": {}, "speech_boundary_keys": {"stale": "key"}}
        freeze_boundaries(session, case["revision_id"], snapshot)
        assert "speech_boundary_keys" not in snapshot
        snapshot["speech_boundary_keys"] = {"stale": "key"}
        freeze_boundaries(session, case["revision_id"], snapshot, store_keys=True)
    assert set(snapshot["speech_boundary_keys"]) == {case["segment_ids"][0]}


def test_a_start_from_a_runs_saved_settings_begins_without_a_key_map(case):
    from pandrator.web.workspace import GenerationService

    prepared = {
        "run_override": {},
        "selected_segment_override": {},
        "settings_source_mode": "run",
        "settings_source_snapshot": {
            "audio": {},
            "speech_boundaries": {"block": {"boundary_after": None}},
            "speech_boundary_keys": {"block": "key"},
        },
    }
    snapshot = GenerationService._start_snapshot(prepared, None)
    assert "speech_boundary_keys" not in snapshot
    assert "speech_boundaries" not in snapshot


_BOUNDARY_CORPUS = (
    ("none", '<segment id="s"/>', "", None),
    ("sentence", '<segment id="s">A plain sentence.</segment>', "A plain sentence.", None),
    (
        "clause",
        '<segment id="s" boundary_after="continuation">A clause,</segment>',
        "A clause,",
        "continuation",
    ),
    (
        "paragraph",
        '<segment id="s" boundary_after="paragraph">A paragraph.</segment>',
        "A paragraph.",
        "paragraph",
    ),
    ("scene", '<segment id="s" boundary_after="scene">A scene.</segment>', "A scene.", "scene"),
    (
        "chapter",
        '<segment id="s" boundary_after="chapter">A chapter.</segment>',
        "A chapter.",
        "chapter",
    ),
    (
        "dialogue turn",
        '<segment id="s"><dialogue>“Bah!”</dialogue></segment>',
        "“Bah!”",
        "dialogue_turn",
    ),
    (
        "explicit after dialogue",
        '<segment id="s" boundary_after="paragraph"><dialogue>“Bah!”</dialogue></segment>',
        "“Bah!”",
        "paragraph",
    ),
)


@pytest.mark.parametrize(
    "label,xml,text,expected", _BOUNDARY_CORPUS, ids=[row[0] for row in _BOUNDARY_CORPUS]
)
def test_the_boundary_of_unchanged_markup_is_pinned(label, xml, text, expected):
    """A change to the parser's rules must raise BOUNDARY_RULES_VERSION."""
    from pandrator.web.generation_cast_runtime import remapped_markup
    from pandrator.web.speech_boundaries import effective_speech_boundary

    parsed = remapped_markup(xml, "block", text, [])
    assert effective_speech_boundary(parsed) == expected, (
        "the boundary of unchanged markup changed: raise BOUNDARY_RULES_VERSION"
    )


def test_a_boundary_key_changes_with_each_input_and_the_rules_version(monkeypatch):
    from pandrator.web import speech_boundaries
    from pandrator.web.speech_boundaries import boundary_key

    base = boundary_key("<segment/>", "block", "text", "characters")
    assert len(base) == 16
    assert base == boundary_key("<segment/>", "block", "text", "characters")
    assert base != boundary_key("<segment id='b'/>", "block", "text", "characters")
    assert base != boundary_key("<segment/>", "other", "text", "characters")
    assert base != boundary_key("<segment/>", "block", "other", "characters")
    assert base != boundary_key("<segment/>", "block", "text", "other")
    monkeypatch.setattr(speech_boundaries, "BOUNDARY_RULES_VERSION", 2)
    assert base != boundary_key("<segment/>", "block", "text", "characters")


def test_a_preparation_reads_the_plans_signature_once(case, monkeypatch):
    """The guard, the speaker plan's fit and the snapshot share one read."""
    from pandrator.web import speech_plan_context
    from tests.test_performance_plans import adopt, create
    from tests.test_performance_segment_validity import cast_settings

    adopt(case, create(case))
    cast_settings(case)
    generation = case["services"]["generation"]
    database = case["services"]["database"]
    real = speech_plan_context._signature_inputs
    calls: list[int] = []

    def counted(*args, **kwargs):
        calls.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(speech_plan_context, "_signature_inputs", counted)
    prepared = generation.prepare_start(case["session_id"], missing_only=True)
    try:
        assert len(calls) == 1
        with database.immediate_session() as session:
            generation.start_in_session(session, case["session_id"], prepared=prepared)
        # The guard under the writer reads its own, as the check.
        assert len(calls) == 2
    finally:
        generation.cleanup_prepared_start(prepared)


def test_a_plan_edit_between_the_read_and_the_write_refuses_the_start(case):
    """The guard under the writer reads the signature again."""
    from pandrator.web import plan_blocks
    from pandrator.web.generation_start_preparation import (
        SNAPSHOT_GUARD_CONFLICT,
        snapshot_guard,
    )
    from pandrator.web.settings_policy import RevisionConflict

    generation = case["services"]["generation"]
    database = case["services"]["database"]
    prepared = generation.prepare_start(case["session_id"])
    try:
        with database.session() as session:
            revision = plan_blocks.block_by_id(
                session, case["segment_ids"][0]
            ).revision
        generation.update_segment(
            case["segment_ids"][0], revision, {"text": "The request was granted."}
        )
        with database.session() as session:
            assert (
                snapshot_guard(session, case["session_id"], case["revision_id"])
                != prepared["snapshot_guard"]
            )
        with database.immediate_session() as session:
            with pytest.raises(RevisionConflict) as raised:
                generation.start_in_session(
                    session, case["session_id"], prepared=prepared
                )
        assert str(raised.value) == SNAPSHOT_GUARD_CONFLICT
    finally:
        generation.cleanup_prepared_start(prepared)
