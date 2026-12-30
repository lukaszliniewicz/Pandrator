"""Cross-stage passage identity and real speech timing, without model or TTS calls."""

from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import event, select

from pandrator.logic.dubbing.subtitle_projection import project_subtitle_display
from pandrator.web.db.models import (
    Artifact,
    AudioTake,
    DispatchRun,
    Document,
    DocumentRevision,
    GenerationRun,
    Segment,
    SegmentLineage,
    TimedWord,
)
from pandrator.web.repair.voiceover_repair import _load_groups
from pandrator.web.subtitles.logical_passages import (
    attach_passages,
    map_output_passages,
    materialize_speech_source,
    passage_srt,
    source_passages,
    stored_passages,
)
from tests import test_dubbing_llm_translation as translation_tests
from tests import test_web_dispatch as dispatch_tests


@pytest.fixture
def app_case():
    case = dispatch_tests.DispatchWebTests(methodName="runTest")
    case.setUp()
    try:
        yield case
    finally:
        case.tearDown()


def register_rows(case, session_id, rows, *, role="transcription", parent=None, name=None):
    record = case.extension["sessions"].get(session_id)
    path = case.extension["paths"].sessions / record.storage_key / (name or f"{role}.srt")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(passage_srt(rows), encoding="utf-8")
    artifact = case.extension["artifacts"].register(
        path,
        kind="srt",
        role=role,
        session_id=session_id,
        parent_ids=[parent.id] if parent else [],
    )
    case.extension["workflow_handlers"].subtitles.store_srt_document(
        session_id,
        artifact,
        role,
        language="de" if role == "translation" else "en",
        parent_artifact=parent,
        speaker_overrides={index + 1: row.get("speaker", "") for index, row in enumerate(rows)},
    )
    return case.extension["artifacts"].resolve(artifact.id)


def source(case):
    record = case.extension["sessions"].create(
        "Logical passages",
        workflow_kind="voiceover",
        source_language="en",
        target_language="de",
    )
    rows = [
        {
            "id": "a",
            "start_ms": 0,
            "end_ms": 6000,
            "text": "One meaningful clause,",
            "speaker": "SPEAKER_00",
        },
        {
            "id": "b",
            "start_ms": 6500,
            "end_ms": 13680,
            "text": "followed by another clause.",
            "speaker": "SPEAKER_00",
        },
        {
            "id": "c",
            "start_ms": 14000,
            "end_ms": 19000,
            "text": "A separate final thought.",
            "speaker": "SPEAKER_00",
        },
    ]
    artifact, path = register_rows(case, record.id, rows)
    return record.id, artifact, path


def test_anchored_split_survives_translation_and_speech_without_speaker(app_case):
    case = app_case
    record = case.extension["sessions"].create(
        "Unknown speakers", workflow_kind="voiceover", source_language="en", target_language="de"
    )
    artifact, _ = register_rows(
        case, record.id, [{"id": "a", "start_ms": 0, "end_ms": 4000, "text": "Luke yes thank you"}]
    )
    with case.extension["database"].session() as session:
        for ordinal, (text, start, end) in enumerate(
            [("Luke", 0, 800), ("yes", 1000, 1600), ("thank", 1800, 2500), ("you", 2700, 4000)]
        ):
            session.add(
                TimedWord(
                    revision_id=artifact.metadata_json["revision_id"],
                    ordinal=ordinal,
                    text=text,
                    start_ms=start,
                    end_ms=end,
                )
            )
    run = case._create(record.id, source_artifact_id=artifact.id)
    claim = case._claim(run["id"], "anchored-split-claim")
    assert len(claim["batch"]["cues"]) == 1
    inspect_url = f"/api/v1/dispatch-batches/{claim['batch_id']}/split-boundaries"
    request = {"lease_token": claim["lease_token"], "cue_id": 1, "limit": 1}
    anchors = case.client.post(
        inspect_url, json=request, headers=case._headers("inspect-split")
    ).get_json()
    assert anchors.get("status") == "available", anchors
    assert anchors["total"] == 3
    assert anchors["next_offset"] == 1
    assert anchors["boundaries"][0]["left_end_ms"] == 800
    assert anchors["boundaries"][0]["right_start_ms"] == 1000
    assert (
        case.client.post(
            inspect_url,
            json={**request, "lease_token": "wrong"},
            headers=case._headers("inspect-wrong"),
        ).status_code
        == 409
    )
    assert (
        case.client.post(
            inspect_url, json={**request, "cue_id": 999}, headers=case._headers("inspect-outside")
        ).status_code
        == 422
    )
    operation = {
        "action": "split",
        "cue_ids": [1],
        "texts": ["Luke?", "Yes, thank you."],
        "split_boundary_ids": [anchors["boundaries"][0]["id"]],
        "new_turn_boundary_ids": [anchors["boundaries"][0]["id"]],
    }
    submit_url = f"/api/v1/dispatch-batches/{claim['batch_id']}/submit"
    invalid = case.client.post(
        submit_url,
        json={
            "lease_token": claim["lease_token"],
            "result": {
                "kind": "correction",
                "operations": [
                    {
                        **operation,
                        "split_boundary_ids": ["stale"],
                        "new_turn_boundary_ids": ["stale"],
                    }
                ],
            },
        },
        headers=case._headers("bad-split-submit"),
    )
    assert invalid.status_code == 422
    corrected, _ = submit(case, claim, {"kind": "correction", "operations": [operation]})
    rows = stored_passages(corrected)
    assert [(r["start_ms"], r["end_ms"]) for r in rows] == [(0, 800), (1000, 4000)]
    assert all(not row["speaker"] for row in rows)
    assert rows[0]["turn_id"] != rows[1]["turn_id"]
    assert all(row["source_word_ids"] for row in rows)
    translation = case._create(record.id, kind="translation", source_artifact_id=corrected.id)
    packet = case._claim(translation["id"], "split-translation-claim")
    assert [cue["turn_id"] for cue in packet["batch"]["cues"]] == [r["turn_id"] for r in rows]
    invalid = case.client.post(
        f"/api/v1/dispatch-batches/{packet['batch_id']}/submit",
        json={
            "lease_token": packet["lease_token"],
            "result": {
                "kind": "translation",
                "translations": [{"cue_ids": [1, 2], "text": "Luke? Ja, danke."}],
            },
        },
        headers=case._headers("bad-turn-merge"),
    )
    assert invalid.status_code == 422
    translated, path = submit(
        case,
        packet,
        {
            "kind": "translation",
            "translations": [{"cue_id": 1, "text": "Luke?"}, {"cue_id": 2, "text": "Ja, danke."}],
        },
    )
    assert [row["turn_id"] for row in stored_passages(translated)] == [
        row["turn_id"] for row in rows
    ]
    records, _, _ = case.extension["workflow_handlers"]._subtitle_generation_records(
        translated, path, {"min_speech_block_chars": 300, "max_speech_block_chars": 500}, "de"
    )
    assert len(records) == 2
    assert [row["provenance"]["turn_id"] for row in records] == [row["turn_id"] for row in rows]


def test_existing_passage_can_start_unnamed_turn_without_word_evidence(app_case):
    case = app_case
    session_id, artifact, _ = source(case)
    run = case._create(session_id, source_artifact_id=artifact.id)
    claim = case._claim(run["id"], "mark-turn-claim")
    evidence = case.client.post(
        f"/api/v1/dispatch-batches/{claim['batch_id']}/split-boundaries",
        json={"lease_token": claim["lease_token"], "cue_id": 1},
        headers=case._headers("inspect-no-words"),
    ).get_json()
    assert evidence.get("status") == "unavailable", evidence
    corrected, _ = submit(
        case,
        claim,
        {
            "kind": "correction",
            "operations": [
                {
                    "action": "edit",
                    "cue_ids": [2],
                    "texts": [claim["batch"]["cues"][1]["text"]],
                    "starts_new_turn": True,
                }
            ],
        },
    )
    rows = stored_passages(corrected)
    assert rows[0]["turn_id"] != rows[1]["turn_id"] == rows[2]["turn_id"]
    assert all(row["speaker"] == "SPEAKER_00" for row in rows)


@pytest.mark.parametrize(
    "speakers", ((), ("SPEAKER_00", "SPEAKER_00"), ("SPEAKER_00", "SPEAKER_01"))
)
def test_a_split_starts_a_turn_only_where_the_speaker_changes(app_case, speakers):
    case = app_case
    record = case.extension["sessions"].create(
        "Long caption", workflow_kind="voiceover", source_language="en", target_language="de"
    )
    artifact, _ = register_rows(
        case,
        record.id,
        [
            {
                "id": "a",
                "start_ms": 0,
                "end_ms": 4000,
                "text": "the man who came to dinner stayed",
                "speaker": "SPEAKER_00",
            },
            {
                "id": "b",
                "start_ms": 4100,
                "end_ms": 6000,
                "text": "for a week",
                "speaker": "SPEAKER_01",
            },
        ],
    )
    with case.extension["database"].session() as session:
        for ordinal, word in enumerate("the man who came to dinner stayed".split()):
            start = ordinal * 550
            session.add(
                TimedWord(
                    revision_id=artifact.metadata_json["revision_id"],
                    ordinal=ordinal,
                    text=word,
                    start_ms=start,
                    end_ms=start + 500 if ordinal < 6 else 4000,
                )
            )
    run = case._create(record.id, source_artifact_id=artifact.id)
    claim = case._claim(run["id"], "long-caption-claim")
    anchors = case.client.post(
        f"/api/v1/dispatch-batches/{claim['batch_id']}/split-boundaries",
        json={"lease_token": claim["lease_token"], "cue_id": 1},
        headers=case._headers("inspect-long-caption"),
    ).get_json()
    operation = {
        "action": "split",
        "cue_ids": [1],
        "texts": ["The man who came", "to dinner stayed"],
        "split_boundary_ids": [anchors["boundaries"][3]["id"]],
        "speakers": list(speakers),
    }
    corrected, path = submit(case, claim, {"kind": "correction", "operations": [operation]})

    first, second, _other = stored_passages(corrected)
    changes = len(set(speakers)) > 1
    assert (first.get("turn_id") != second.get("turn_id")) is changes
    records, _, _ = case.extension["workflow_handlers"]._subtitle_generation_records(
        corrected, path, {"min_speech_block_chars": 10, "max_speech_block_chars": 500}, "en"
    )
    spoken_together = [row["subtitles"] for row in records]
    assert spoken_together == ([[1], [2, 3]] if changes else [[1, 2], [3]])


def test_a_merge_can_start_a_turn(app_case):
    case = app_case
    session_id, artifact, _ = source(case)
    run = case._create(session_id, source_artifact_id=artifact.id)
    claim = case._claim(run["id"], "merge-turn-claim")
    corrected, _ = submit(
        case,
        claim,
        {
            "kind": "correction",
            "operations": [
                {
                    "action": "merge",
                    "cue_ids": [2, 3],
                    "texts": ["Followed by another clause and a separate final thought."],
                    "starts_new_turn": True,
                }
            ],
        },
    )
    first, merged = stored_passages(corrected)
    assert first["turn_id"] != merged["turn_id"]


def submit(case, claim, result):
    response = case.client.post(
        f"/api/v1/dispatch-batches/{claim['batch_id']}/submit",
        json={"lease_token": claim["lease_token"], "result": result},
        headers=case._headers("submit-" + claim["batch_id"]),
    )
    assert response.status_code == 200, response.get_json()
    assert response.get_json()["run_status"] == "completed"
    with case.extension["database"].session() as session:
        run = session.get(DispatchRun, claim["run_id"])
        output_id = run.result_artifact_id
    return case.extension["artifacts"].resolve(output_id)


def test_model_merges_remain_atomic_through_translation_and_speech(app_case):
    case = app_case
    session_id, artifact, _ = source(case)
    run = case._create(session_id, source_artifact_id=artifact.id)
    claim = case._claim(run["id"])
    assert claim["batch"]["id_namespace"] == "logical_passage"
    assert claim["batch"]["cues"][0]["evidence_cue_ids"] == [1]
    corrected, _ = submit(
        case,
        claim,
        {
            "kind": "correction",
            "operations": [
                {
                    "action": "merge",
                    "cue_ids": [1, 2],
                    "texts": ["One meaningful clause, followed by another clause."],
                },
            ],
        },
    )
    passages = stored_passages(corrected)
    assert len(passages) == 2
    assert (passages[0]["start_ms"], passages[0]["end_ms"]) == (0, 13680)
    assert len(passages[0]["source_passage_ids"]) == 2

    translated_run = case._create(session_id, kind="translation", source_artifact_id=corrected.id)
    translated_claim = case._claim(translated_run["id"], key="claim-translation")
    assert [cue["text"] for cue in translated_claim["batch"]["cues"]] == [
        row["text"] for row in passages
    ]
    translated, path = submit(
        case,
        translated_claim,
        {
            "kind": "translation",
            "translations": [
                {
                    "cue_id": 1,
                    "text": "Ein sinnvoller Teilsatz, gefolgt von einem weiteren Teilsatz.",
                },
                {"cue_id": 2, "text": "Ein eigener abschließender Gedanke."},
            ],
        },
    )
    assert len(stored_passages(translated)) == 2
    records, source_id, _ = case.extension["workflow_handlers"]._subtitle_generation_records(
        translated,
        path,
        {"min_speech_block_chars": 300, "max_speech_block_chars": 500},
        "de",
    )
    cues = [cue for item in records for cue in item["provenance"]["source_cues"]]
    assert [(cue["start_ms"], cue["end_ms"]) for cue in cues] == [
        (0, 13680),
        (14000, 19000),
    ]
    assert all(cue["start_ms"] != 6500 for cue in cues)
    # An oversized merged passage uses natural chunks sharing the original
    # window; no internal estimates or obsolete pre-merge anchors are revived.
    limited, _, _ = case.extension["workflow_handlers"]._subtitle_generation_records(
        translated, path, {"speech_block_max_chars": 40}, "de"
    )
    pieces = [row for row in limited if row["source_segment_ids"] == [1]]
    assert len(pieces) > 1
    assert len({row["alignment_group"] for row in pieces}) == 1
    assert all("shared_passage_timing" in row["provenance"]["risk_flags"] for row in pieces)
    assert all("estimated_internal_timing" not in row["provenance"]["risk_flags"] for row in pieces)
    assert all(
        (cue["start_ms"], cue["end_ms"]) == (0, 13680)
        for row in pieces
        for cue in row["provenance"]["source_cues"]
    )
    assert all(
        item["provenance"]["source_reference_namespace"] == "logical_passage_ordinal"
        for item in records
    )
    with case.extension["database"].session() as session:
        document = session.get(Document, translated.metadata_json["document_id"])
        assert document.active_revision_id == translated.metadata_json["revision_id"]
        assert source_id != document.active_revision_id
        assert all(
            row.node_kind == "logical_passage"
            for row in session.scalars(select(Segment).where(Segment.revision_id == source_id))
        )
    history = case.client.get(f"/api/v1/sessions/{session_id}/documents").get_json()
    assert source_id not in [
        revision["id"] for item in history["items"] for revision in item["revisions"]
    ]


def test_translation_merge_uses_combined_window_without_a_duration_cap(app_case):
    case = app_case
    session_id, artifact, _ = source(case)
    run = case._create(session_id, kind="translation", source_artifact_id=artifact.id)
    claim = case._claim(run["id"])
    translated, _ = submit(
        case,
        claim,
        {
            "kind": "translation",
            "translations": [
                {
                    "cue_ids": [1, 2],
                    "text": "Ein zusammenhängender Gedanke aus beiden Teilsätzen.",
                },
                {"cue_id": 3, "text": "Ein abschließender Gedanke."},
            ],
        },
    )
    rows = stored_passages(translated)
    assert len(rows) == 2
    assert (rows[0]["start_ms"], rows[0]["end_ms"]) == (0, 13680)
    assert len(rows[0]["source_passage_ids"]) == 2


def test_display_width_changes_do_not_change_speech_or_repair_sources(app_case):
    case = app_case
    session_id, original, _ = source(case)
    logical = [
        {
            "id": "p1",
            "start_ms": 0,
            "end_ms": 13680,
            "text": "This is a naturally merged passage with enough wording to wrap into several different subtitle cards when the display width changes.",
            "speaker": "SPEAKER_00",
            "source_passage_ids": ["old-a", "old-b"],
        },
        {
            "id": "p2",
            "start_ms": 14000,
            "end_ms": 19000,
            "text": "This is the final thought.",
            "speaker": "SPEAKER_00",
        },
    ]
    handlers = case.extension["workflow_handlers"]
    plans = []
    display_counts = []
    for width in (20, 90):
        display = project_subtitle_display(logical, {"subtitle_max_chars_per_line": width})
        display_counts.append(len(display))
        output, path = register_rows(
            case,
            session_id,
            display,
            role="translation",
            parent=original,
            name=f"width-{width}.srt",
        )
        with case.extension["database"].session() as session:
            attach_passages(session.get(Artifact, output.id), logical, source=original)
        records, source_id, _ = handlers._subtitle_generation_records(output, path, {}, "en")
        plans.append(records)
        again = handlers._subtitle_generation_records(output, path, {}, "en")
        assert again[1] == source_id
        revision_id, segment_ids = handlers._store_generation_plan(
            session_id, records, settings={}, source_revision_id=source_id
        )
        with case.extension["database"].session() as session:
            run = GenerationRun(
                session_id=session_id,
                plan_revision_id=revision_id,
                sequence_number=width,
                status="completed",
            )
            session.add(run)
            session.flush()
            run_id = run.id
        for index, segment_id in enumerate(segment_ids):
            audio_path = path.parent / f"take-{width}-{index}.wav"
            audio_path.write_bytes(b"placeholder; duration is not read by _load_groups")
            audio = case.extension["artifacts"].register(
                audio_path, kind="audio", role="tts_segment", session_id=session_id
            )
            with case.extension["database"].session() as session:
                session.add(
                    AudioTake(
                        generation_segment_id=segment_id,
                        generation_run_id=run_id,
                        artifact_id=audio.id,
                        status="completed",
                    )
                )
        groups, takes = _load_groups(handlers, run_id)
        assert len(takes) == len(records)
        assert groups[0].start_ms == 0
        assert groups[-1].end_ms == 19000
    assert display_counts[0] > display_counts[1]
    assert plans[0] == plans[1]


def test_source_words_provide_passages_and_distinct_audio_evidence_ids(app_case):
    case = app_case
    session_id, source_id = case._source(texts=("First sentence. Second sentence.",))
    with case.extension["database"].session() as session:
        artifact = session.get(Artifact, source_id)
        cue = session.scalar(
            select(Segment).where(Segment.revision_id == artifact.metadata_json["revision_id"])
        )
        for index, text in enumerate(cue.text.split()):
            session.add(
                TimedWord(
                    revision_id=cue.revision_id,
                    segment_id=cue.id,
                    ordinal=index,
                    text=text,
                    start_ms=index * 250,
                    end_ms=(index + 1) * 250,
                )
            )
    claim = case._claim(case._create(session_id)["id"])
    cues = claim["batch"]["cues"]
    assert [cue["text"] for cue in cues] == ["First sentence.", "Second sentence."]
    assert [cue["cue_id"] for cue in cues] == [1, 2]
    assert [cue["evidence_cue_ids"] for cue in cues] == [[1], [1]]


def test_stale_ledger_is_ignored_after_display_revision_changes(app_case):
    case = app_case
    _, original, _ = source(case)
    database = case.extension["database"]
    with database.session() as session:
        managed = session.get(Artifact, original.id)
        rows = source_passages(session, managed)
        attach_passages(managed, rows, source=managed)
        assert stored_passages(managed) == rows
        managed.metadata_json = {
            **managed.metadata_json,
            "revision_id": "a-different-revision",
        }
        assert stored_passages(managed) is None
        assert materialize_speech_source(session, managed) is None


def test_source_passages_use_ordered_exact_ownership_without_interval_fallback(app_case):
    case = app_case
    _, original, _ = source(case)
    database = case.extension["database"]
    row = {
        "id": "p000001",
        "text": "An owned passage.",
        "start_ms": 0,
        "end_ms": 19000,
        "speaker": "SPEAKER_99",
        "source_cue_ids": ["second", "first", "second", "unknown"],
        "review_state": "uncertain",
        "review_note": "Keep the stored note.",
        "evidence_ids": ["stored-evidence"],
        "uncertain_source_cue_ids": [2],
    }
    with database.session() as session:
        managed = session.get(Artifact, original.id)
        segments = list(
            session.scalars(
                select(Segment)
                .where(Segment.revision_id == managed.metadata_json["revision_id"])
                .order_by(Segment.ordinal)
            )
        )
        row["source_cue_ids"] = [
            segments[1].id,
            segments[0].id,
            segments[1].id,
            "unknown",
        ]
        attach_passages(managed, [row], source=managed)

        with patch(
            "pandrator.web.subtitles.logical_passages.overlap_indexes",
            side_effect=AssertionError("Exact cue ownership must skip interval lookup."),
        ):
            prepared = source_passages(session, managed)

    assert prepared[0]["evidence_cue_ids"] == [1, 2]
    assert prepared[0]["review_state"] == "uncertain"
    assert prepared[0]["review_note"] == "Keep the stored note."
    assert prepared[0]["evidence_ids"] == ["stored-evidence"]
    assert prepared[0]["uncertain_source_cue_ids"] == [2]


def test_source_passages_fallback_finds_nested_interval_parents_in_order(app_case):
    case = app_case
    _, original, _ = source(case)
    database = case.extension["database"]
    row = {
        "id": "p000001",
        "text": "A passage without current cue IDs.",
        "start_ms": 250,
        "end_ms": 950,
        "speaker": "SPEAKER_00",
        "source_cue_ids": ["stale-cue-id"],
    }
    with database.session() as session:
        managed = session.get(Artifact, original.id)
        segments = list(
            session.scalars(
                select(Segment)
                .where(Segment.revision_id == managed.metadata_json["revision_id"])
                .order_by(Segment.ordinal)
            )
        )
        for segment, bounds in zip(segments, ((0, 1000), (200, 300), (900, 1200)), strict=True):
            segment.start_ms, segment.end_ms = bounds
        attach_passages(managed, [row], source=managed)

        prepared = source_passages(session, managed, segments=segments)

    assert prepared[0]["evidence_cue_ids"] == [1, 2, 3]


def test_fork_rebinds_passages_and_materializes_its_own_source(app_case):
    case = app_case
    session_id, original, _ = source(case)
    with case.extension["database"].session() as session:
        rows = source_passages(session, session.get(Artifact, original.id))
    original, _ = register_rows(case, session_id, rows, role="correction", parent=original)
    database = case.extension["database"]
    with database.immediate_session() as session:
        managed = session.get(Artifact, original.id)
        rows = source_passages(session, managed)
        attach_passages(managed, rows, source=managed)
        _, old_source_id = materialize_speech_source(session, managed)
    response = case.client.post(
        f"/api/v1/sessions/{session_id}/forks",
        json={"checkpoint_artifact_id": original.id},
        headers=case._headers(),
    )
    assert response.status_code == 201, response.get_json()
    fork = response.get_json()
    with database.immediate_session() as session:
        copied = session.get(Artifact, fork["checkpoint_artifact_id"])
        copied_rows = stored_passages(copied)
        assert copied_rows is not None
        assert len(copied_rows) == len(rows)
        source_cue_ids = {cue_id for row in rows for cue_id in row.get("source_cue_ids", [])}
        copied_cue_ids = {cue_id for row in copied_rows for cue_id in row.get("source_cue_ids", [])}
        assert [
            {key: value for key, value in row.items() if key != "source_cue_ids"}
            for row in copied_rows
        ] == [{key: value for key, value in row.items() if key != "source_cue_ids"} for row in rows]
        assert [row["id"] for row in copied_rows] == [row["id"] for row in rows]
        assert [row.get("source_passage_ids") for row in copied_rows] == [
            row.get("source_passage_ids") for row in rows
        ]
        assert [row.get("source_word_ids") for row in copied_rows] == [
            row.get("source_word_ids") for row in rows
        ]
        assert [row.get("turn_id") for row in copied_rows] == [row.get("turn_id") for row in rows]
        assert [row.get("evidence_ids") for row in copied_rows] == [
            row.get("evidence_ids") for row in rows
        ]
        copied_revision_id = copied.metadata_json["revision_id"]
        fork_segment_ids = {
            segment.id
            for segment in session.scalars(
                select(Segment).where(Segment.revision_id == copied_revision_id)
            )
        }
        assert copied_cue_ids <= fork_segment_ids
        assert copied_cue_ids.isdisjoint(source_cue_ids)
        assert "speech_source_revision_id" not in copied.metadata_json["logical_passages"]
        _, new_source_id = materialize_speech_source(session, copied)
        assert new_source_id != old_source_id
        revision = session.get(DocumentRevision, new_source_id)
        assert session.get(Document, revision.document_id).session_id == fork["id"]


def test_materialize_speech_source_matches_scan_with_bounded_statements(app_case):
    """Ragged passage windows produce the same lineage in one bounded write."""
    case = app_case
    session_id, _original, _ = source(case)
    rows = [
        {
            "id": f"p{index}",
            "start_ms": index * 100,
            "end_ms": index * 100 + (0 if index % 11 == 0 else 250 if index % 3 == 0 else 120),
            "text": f"Passage {index}.",
            "speaker": "SPEAKER_00",
        }
        for index in range(60)
    ]
    rows.extend(
        [
            {
                "id": "enclosed",
                "start_ms": 100,
                "end_ms": 200,
                "text": "Enclosed.",
                "speaker": "SPEAKER_00",
            },
            {
                "id": "touching",
                "start_ms": 200,
                "end_ms": 300,
                "text": "Touching.",
                "speaker": "SPEAKER_00",
            },
            {
                "id": "reversed",
                "start_ms": 900,
                "end_ms": 850,
                "text": "Reversed.",
                "speaker": "SPEAKER_00",
            },
        ]
    )
    managed, _ = register_rows(case, session_id, rows, name="ragged.srt")
    database = case.extension["database"]
    statements: list[str] = []

    def counted(_connection, _cursor, statement, *_rest):
        statements.append(statement)

    event.listen(database.engine, "before_cursor_execute", counted)
    try:
        with database.immediate_session() as session:
            artifact = session.get(Artifact, managed.id)
            built = source_passages(session, artifact)
            attach_passages(artifact, built, source=artifact)
            _rows, revision_id = materialize_speech_source(session, artifact)
            display = list(
                session.scalars(
                    select(Segment)
                    .where(Segment.revision_id == artifact.metadata_json["revision_id"])
                    .order_by(Segment.ordinal)
                )
            )
            expected = []
            for child in session.scalars(
                select(Segment).where(Segment.revision_id == revision_id).order_by(Segment.ordinal)
            ):
                matches = [
                    value.id
                    for value in display
                    if value.start_ms is not None
                    and value.end_ms is not None
                    and min(child.end_ms, value.end_ms) > max(child.start_ms, value.start_ms)
                ]
                expected.extend(
                    (parent_id, child.id, sequence) for sequence, parent_id in enumerate(matches)
                )
            actual = [
                (row.parent_segment_id, row.child_segment_id, row.sequence)
                for row in session.scalars(
                    select(SegmentLineage)
                    .join(Segment, SegmentLineage.child_segment_id == Segment.id)
                    .where(Segment.revision_id == revision_id)
                    .order_by(SegmentLineage.child_segment_id, SegmentLineage.sequence)
                )
            ]
    finally:
        event.remove(database.engine, "before_cursor_execute", counted)
    assert sorted(expected) == sorted(actual)
    assert len(actual) > 60
    assert len(statements) < 60, len(statements)


def test_unlabelled_import_translates_whole_sentences(app_case):
    import json
    from pathlib import Path

    from pandrator.logic import llm_handler
    from pandrator.logic.dubbing.llm_translation import translate_srt_content

    case = app_case
    record = case.extension["sessions"].create(
        "No speaker labels",
        workflow_kind="voiceover",
        source_language="en",
        target_language="de",
    )
    rows = [
        {"id": "a", "start_ms": 0, "end_ms": 2000, "text": "This is a sentence that"},
        {"id": "b", "start_ms": 2100, "end_ms": 4000, "text": "continues across three"},
        {"id": "c", "start_ms": 4100, "end_ms": 6000, "text": "separate display captions."},
    ]
    artifact, path = register_rows(case, record.id, rows)
    with case.extension["database"].session() as session:
        ordinal = 0
        for row in rows:
            for local, word in enumerate(row["text"].split()):
                session.add(
                    TimedWord(
                        revision_id=artifact.metadata_json["revision_id"],
                        ordinal=ordinal,
                        text=word,
                        start_ms=row["start_ms"] + local * 200,
                        end_ms=row["start_ms"] + local * 200 + 150,
                        speaker="",
                    )
                )
                ordinal += 1
    handlers = case.extension["workflow_handlers"]
    prompts = []

    def complete(**kwargs):
        prompts.append(kwargs["messages"][-1]["content"])
        cues = json.loads(prompts[-1].rsplit("\nThe subtitles:\n", 1)[1])
        return llm_handler.ChatCompletionResult(
            content=json.dumps(
                [{"cue_id": index + 1, "text": "Ein ganzer Satz."} for index in range(len(cues))]
            )
        )

    settings = {**translation_tests._settings(), "_logical_passages_version": 1}
    processing_path, passages, _ = handlers.passages.prepare_input(artifact, path, path.parent)
    assert len(passages) == 1
    translate_srt_content(
        Path(processing_path).read_text(encoding="utf-8"),
        settings,
        completion_func=complete,
    )
    assert len(json.loads(prompts[-1].rsplit("\nThe subtitles:\n", 1)[1])) == 1

    # A document with labels on only some rows keeps the speaker barrier.
    record_two = case.extension["sessions"].create(
        "Partly labelled",
        workflow_kind="voiceover",
        source_language="en",
        target_language="de",
    )
    partly_labelled = [{**row} for row in rows]
    partly_labelled[1]["speaker"] = "SPEAKER_00"
    artifact_two, path_two = register_rows(case, record_two.id, partly_labelled)
    processing_two, passages_two, _ = handlers.passages.prepare_input(
        artifact_two, path_two, path_two.parent
    )
    assert len(passages_two) == 3
    translate_srt_content(
        Path(processing_two).read_text(encoding="utf-8"),
        settings,
        completion_func=complete,
    )
    assert len(json.loads(prompts[-1].rsplit("\nThe subtitles:\n", 1)[1])) == 3


def test_automatic_stage_projection_retains_raw_passages(app_case):
    case = app_case
    _, original, path = source(case)
    handlers = case.extension["workflow_handlers"]
    processing_path, rows, _ = handlers.passages.prepare_input(original, path, path.parent)
    assert processing_path != path
    output = path.with_name("corrected-model-output.srt")
    result = SimpleNamespace(
        output_path=str(output),
        logical_passages=[
            {
                "text": "A naturally corrected complete thought with all its original meaning.",
                "start_ms": 0,
                "end_ms": 13680,
                "source_cue_ids": [1, 2],
                "speaker": "SPEAKER_00",
            },
            {
                "text": rows[2]["text"],
                "start_ms": 14000,
                "end_ms": 19000,
                "source_cue_ids": [3],
                "speaker": "SPEAKER_00",
            },
        ],
    )
    rendered, _ = handlers.passages.render_output(
        original,
        result,
        rows,
        {"_logical_passage_display": {"subtitle_max_chars_per_line": 20}},
        "en",
    )
    assert rendered == map_output_passages(result.logical_passages, rows)
    assert len(rendered) == 2
    assert output.is_file()
    assert len(output.read_text().split(" --> ")) - 1 > len(rendered)
    assert stored_passages(original) is None
    assert path.read_text() != output.read_text()


def test_native_workflow_passes_logical_rows_between_models_and_preserves_review(
    app_case,
):
    case = app_case
    session_id, original, _ = source(case)
    handlers = case.extension["workflow_handlers"]
    with case.extension["database"].session() as session:
        cue = session.scalar(
            select(Segment).where(
                Segment.revision_id == original.metadata_json["revision_id"],
                Segment.ordinal == 1,
            )
        )
        cue.metadata_json = {
            "review_state": "uncertain",
            "review_note": "Check the name.",
            "evidence_ids": ["source-evidence"],
            "uncertain_source_cue_ids": [2],
        }
    defaults = {
        **translation_tests._settings(),
        "correction_model": "anthropic/claude-sonnet-4-6",
        "target_language": "de",
    }
    with patch.object(
        handlers,
        "_with_database_llm_settings",
        side_effect=lambda settings, _stage, *, session_id=None: {**defaults, **settings},
    ):
        with patch(
            "pandrator.logic.llm_handler.chat_completion_with_metadata",
            return_value='{"operations":[{"action":"merge","cue_ids":[1,2],"texts":["A complete corrected thought combining both clauses."]}]}',
        ):
            correction = handlers.correct(
                {"session_id": session_id, "source_artifact_id": original.id},
                lambda *_args: None,
                Event(),
            )
        corrected, _ = case.extension["artifacts"].resolve(correction["artifact_id"])
        rows = stored_passages(corrected)
        assert len(rows) == 2
        assert rows[0]["review_state"] == "uncertain"
        assert rows[0]["evidence_ids"] == ["source-evidence"]
        with patch(
            "pandrator.logic.llm_handler.chat_completion_with_metadata",
            return_value='[{"cue_id":1,"text":"Ein vollständiger Gedanke aus beiden Teilsätzen."},{"cue_id":2,"text":"Ein abschließender Gedanke."}]',
        ) as completion:
            translation = handlers.translate(
                {"session_id": session_id, "source_artifact_id": corrected.id},
                lambda *_args: None,
                Event(),
            )
        assert completion.call_count == 1
        translated, path = case.extension["artifacts"].resolve(translation["artifact_id"])
        translated_rows = stored_passages(translated)
        assert [(row["start_ms"], row["end_ms"]) for row in translated_rows] == [
            (0, 13680),
            (14000, 19000),
        ]
        assert translated_rows[0]["evidence_ids"] == ["source-evidence"]
        with case.extension["database"].session() as session:
            display = list(
                session.scalars(
                    select(Segment)
                    .where(Segment.revision_id == translated.metadata_json["revision_id"])
                    .order_by(Segment.ordinal)
                )
            )
            assert display[0].metadata_json["review_state"] == "uncertain"
        records, _, _ = handlers._subtitle_generation_records(translated, path, {}, "de")
        assert records


def test_changed_source_file_does_not_silently_use_saved_passages(app_case):
    case = app_case
    _, original, path = source(case)
    with case.extension["database"].session() as session:
        managed = session.get(Artifact, original.id)
        attach_passages(managed, source_passages(session, managed), source=managed)
    path.write_text(path.read_text().replace("meaningful", "different"), encoding="utf-8")
    handlers = case.extension["workflow_handlers"]
    with pytest.raises(ValueError, match="subtitle file changed"):
        handlers.passages.prepare_input(original, path, path.parent)
    with pytest.raises(ValueError, match="subtitle file changed"):
        handlers._subtitle_generation_records(original, path, {}, "en")


def test_translation_schemas_reject_ambiguous_and_boolean_ids():
    from pydantic import ValidationError

    from pandrator.web.dispatch.dispatch_schemas import DispatchTranslationItem
    from pandrator_mcp.schemas.dispatch import DispatchTranslationItemInput

    for schema in (DispatchTranslationItem, DispatchTranslationItemInput):
        assert schema.model_validate({"cue_ids": [1, 2], "text": "Merged."}).cue_ids == [1, 2]
        for invalid in (
            {"cue_id": True},
            {"cue_ids": [True]},
            {"cue_id": 1, "cue_ids": [1]},
            {},
        ):
            with pytest.raises(ValidationError):
                schema.model_validate({**invalid, "text": "Invalid."})


def test_overlapping_passages_keep_uncertainty_and_audio_evidence_ownership(app_case):
    from pandrator.web.db.models import SubtitleEvidence

    case = app_case
    session_id, original, _ = source(case)
    rows = [
        {
            "id": "first",
            "start_ms": 0,
            "end_ms": 2000,
            "text": "First speaker.",
            "speaker": "SPEAKER_00",
        },
        {
            "id": "second",
            "start_ms": 1000,
            "end_ms": 3000,
            "text": "Second speaker.",
            "speaker": "SPEAKER_01",
        },
    ]
    overlapping, _ = register_rows(case, session_id, rows, role="correction", parent=original)
    with case.extension["database"].session() as session:
        second = session.scalar(
            select(Segment).where(
                Segment.revision_id == overlapping.metadata_json["revision_id"],
                Segment.ordinal == 1,
            )
        )
        second.metadata_json = {
            "review_state": "uncertain",
            "review_note": "Only this speaker is unclear.",
            "evidence_ids": [],
            "uncertain_source_cue_ids": [2],
        }
        evidence = SubtitleEvidence(
            session_id=session_id,
            source_artifact_id=overlapping.id,
            source_revision_id=overlapping.metadata_json["revision_id"],
            source_segment_id=second.id,
            cue_id=2,
            start_ms=1000,
            end_ms=3000,
            clip_start_ms=1000,
            clip_end_ms=3000,
            reason="Unclear word.",
            status="completed",
        )
        session.add(evidence)
        session.flush()
        evidence_id = evidence.id
        prepared = source_passages(session, session.get(Artifact, overlapping.id))
        assert prepared[0]["review_state"] == "clear"
        assert prepared[1]["review_state"] == "uncertain"
    claim = case._claim(case._create(session_id, source_artifact_id=overlapping.id)["id"])
    assert [cue["evidence_cue_ids"] for cue in claim["batch"]["cues"]] == [[1], [2]]
    corrected, _ = submit(
        case,
        claim,
        {
            "kind": "correction",
            "operations": [{"action": "edit", "cue_ids": [1], "texts": ["The first speaker."]}],
            "uncertainties": [
                {
                    "cue_id": 2,
                    "reason": "Only the second speaker remains unclear.",
                    "evidence_ids": [evidence_id],
                }
            ],
        },
    )
    result = stored_passages(corrected)
    assert result[0]["review_state"] == "clear"
    assert result[0]["evidence_ids"] == []
    assert result[1]["review_state"] == "uncertain"
    assert result[1]["evidence_ids"] == [evidence_id]


@pytest.mark.parametrize("merge_stage", ["correction", "translation"])
def test_unfinished_pause_merge_survives_real_dispatch_routes(app_case, merge_stage):
    case = app_case
    session_id, _, _ = source(case)
    input_rows = [
        {"text": "A local religious", "start_ms": 0, "end_ms": 2400, "speaker": "SPEAKER_00"},
        {
            "text": "controversy becomes a national issue.",
            "start_ms": 4560,
            "end_ms": 9160,
            "speaker": "SPEAKER_00",
        },
        {
            "text": "An independent final thought.",
            "start_ms": 9360,
            "end_ms": 12000,
            "speaker": "SPEAKER_00",
        },
    ]
    original, _ = register_rows(case, session_id, input_rows, name="unfinished-pause.srt")
    correction = case._create(session_id, source_artifact_id=original.id)
    claim = case._claim(correction["id"])
    operations = (
        [
            {
                "action": "merge",
                "cue_ids": [1, 2],
                "texts": ["A local religious controversy becomes a national issue."],
            }
        ]
        if merge_stage == "correction"
        else [{"action": "edit", "cue_ids": [1], "texts": ["A local religious"]}]
    )
    corrected, _ = submit(case, claim, {"kind": "correction", "operations": operations})
    translation = case._create(session_id, kind="translation", source_artifact_id=corrected.id)
    translated_claim = case._claim(translation["id"], key="claim-pause-translation")
    first = {"text": "Eine lokale religiöse Kontroverse wird zu einer nationalen Angelegenheit."}
    first.update({"cue_id": 1} if merge_stage == "correction" else {"cue_ids": [1, 2]})
    translated, path = submit(
        case,
        translated_claim,
        {
            "kind": "translation",
            "translations": [
                first,
                {
                    "cue_id": 2 if merge_stage == "correction" else 3,
                    "text": "Ein unabhängiger letzter Gedanke.",
                },
            ],
        },
    )
    passages = stored_passages(translated)
    assert len(passages) == 2
    assert (passages[0]["start_ms"], passages[0]["end_ms"]) == (0, 9160)
    assert passages[0]["text"] == first["text"]
    records, _, _ = case.extension["workflow_handlers"]._subtitle_generation_records(
        translated, path, {"speech_block_max_chars": 300}, "de"
    )
    cues = [cue for block in records for cue in block["provenance"]["source_cues"]]
    assert [(cue["start_ms"], cue["end_ms"]) for cue in cues] == [(0, 9160), (9360, 12000)]
    assert all(cue["start_ms"] != 4560 for cue in cues)


@pytest.mark.parametrize("confidence,expected_count", [(0.1, 1), (0.9, 2)])
def test_word_confidence_reaches_source_boundary_builder(app_case, confidence, expected_count):
    case = app_case
    _, source_id = case._source(texts=("First sentence. Second sentence.",))
    with case.extension["database"].session() as session:
        artifact = session.get(Artifact, source_id)
        cue = session.scalar(
            select(Segment).where(Segment.revision_id == artifact.metadata_json["revision_id"])
        )
        for index, text in enumerate(cue.text.split()):
            session.add(
                TimedWord(
                    revision_id=cue.revision_id,
                    segment_id=cue.id,
                    ordinal=index,
                    text=text,
                    start_ms=index * 250,
                    end_ms=(index + 1) * 250,
                    confidence=confidence if index == 1 else 1.0,
                )
            )
    with case.extension["database"].session() as session:
        result = source_passages(session, session.get(Artifact, source_id))
        assert len(result) == expected_count
        assert " ".join(p["text"] for p in result) == "First sentence. Second sentence."


def test_preserved_ledger_is_not_resegmented_by_new_policy(app_case):
    _, original, _ = source(app_case)
    with app_case.extension["database"].session() as session:
        managed = session.get(Artifact, original.id)
        rows = source_passages(session, managed)
        attach_passages(managed, rows, source=managed)
        with patch(
            "pandrator.web.subtitles.logical_passages.build_source_passages",
            side_effect=AssertionError("Saved passages must stay saved"),
        ):
            assert source_passages(session, managed) == rows
