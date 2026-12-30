"""Safe TTS take inheritance for rebuilt speech plans."""

from __future__ import annotations

import copy
import io
import tempfile
import unittest
import uuid
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

from sqlalchemy import func, select

from pandrator.web.accounts.auth import BootstrapTokenStore
from pandrator.web.api import create_app
from pandrator.web.cast import plan_blocks
from pandrator.web.db import models as m
from pandrator.web.plans.generation_audio_identity import IDENTITY_KEY, AudioIdentityContext
from pandrator.web.plans.speech_plan_audio_reuse import inherit_rebuilt_plan_audio
from pandrator.web.plans.speech_plan_preparation import run_speech_preparation
from pandrator.web.projects.artifact_identity import resolve_artifact_ownership
from pandrator.web.providers.tts_optimization import OptimizationUsage
from pandrator.web.voices.pronunciations import CONTEXT_KEY, PronunciationLibrary

SRT = (
    "1\n00:00:01,000 --> 00:00:03,000\nFirst cue.\n\n"
    "2\n00:00:04,000 --> 00:00:06,000\nSecond cue.\n"
)


class SpeechPlanAudioReuseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        bootstrap = BootstrapTokenStore()
        cls.app = create_app(
            data_root=cls.temporary.name,
            testing=True,
            bootstrap_tokens=bootstrap,
        )
        cls.services = cls.app.extensions["pandrator"]
        cls.database = cls.services["database"]
        cls.client = cls.app.test_client()
        token = bootstrap.issue()
        cls.headers = {
            "X-CSRF-Token": cls.client.post(
                "/api/v1/auth/bootstrap", json={"token": token}
            ).get_json()["csrf_token"]
        }

    @classmethod
    def tearDownClass(cls):
        cls.database.dispose()
        cls.temporary.cleanup()

    def setUp(self):
        self.root = Path(self.temporary.name)

    def _new_session(self, name="audio reuse"):
        response = self.client.post(
            "/api/v1/sessions",
            json={"name": f"{name} {uuid.uuid4().hex[:8]}", "workflow_kind": "voiceover"},
            headers=self.headers,
        )
        self.assertEqual(201, response.status_code, response.get_json())
        return response.get_json()["id"]

    def _stamp_take(
        self,
        session,
        session_id,
        segment,
        ordinal=0,
        *,
        case=None,
        audio_context=None,
        ownership=None,
    ):
        """Give ``segment`` a completed take with a real artifact and file.

        The artifact carries the block's identity and its synthesized text, so
        the inheritance judges it as it judges a take written by a run.
        """
        if audio_context is None:
            snapshot, _ = self.services["workspace_settings"].resolve_in_session(
                session, session_id
            )
            audio_context = AudioIdentityContext(session, snapshot)
        if ownership is None:
            ownership = resolve_artifact_ownership(session, session_id=session_id)
        identity = audio_context.for_segment(segment)
        relative_path = f"artifacts/audio-{uuid.uuid4().hex}.wav"
        path = self.root / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"fixture audio bytes")
        artifact = m.Artifact(
            workspace_id=ownership.workspace_id,
            project_id=ownership.project_id,
            session_id=session_id,
            kind="audio",
            role="tts",
            relative_path=relative_path,
            mime_type="audio/wav",
            state="current",
            metadata_json={
                IDENTITY_KEY: identity,
                "synthesized_text": segment.optimized_text or segment.text,
            },
        )
        session.add(artifact)
        session.flush()
        take = m.AudioTake(
            generation_segment_id=segment.id,
            generation_run_id=None,
            artifact_id=artifact.id,
            kind="tts",
            status="completed",
            settings_hash=identity["settings_hash"],
            duration_ms=1234 + ordinal,
            is_active=True,
            revision=7,
        )
        session.add(take)
        session.flush()
        segment.status = "completed"
        if case is not None:
            case["artifact_ids"].append(artifact.id)
            case["paths"].append(path)
        return take

    def _make_case(
        self,
        *,
        count=1,
        timing_change=False,
        different_document=False,
        narration=False,
        target_refs=None,
        changed_text_indexes=(),
        timing_only=False,
        equivalent_source=False,
        extra_ancestors=0,
        extra_takes=True,
        extra_settings=None,
    ):
        """One plan with a taking revision, optional older copies of it, a target.

        ``extra_ancestors`` inserts that many further revisions between the
        taking revision and the target, so the taking revision becomes the
        target's grandparent or older. The extras mirror its segments and, by
        default, carry their own copy of every take.
        """
        session_id = self._new_session()
        case = {"session_id": session_id, "artifact_ids": [], "paths": []}
        with self.database.session() as session:
            plan = m.GenerationPlan(session_id=session_id)
            session.add(plan)
            session.flush()

            source_document_revision_id = None
            target_document_revision_id = None
            source_cues = []
            target_cues = []
            if not narration:
                source_document = m.Document(session_id=session_id, stage="subtitles")
                target_document = (
                    m.Document(session_id=session_id, stage="subtitles")
                    if different_document
                    else source_document
                )
                session.add_all(
                    [source_document, target_document] if different_document else [source_document]
                )
                session.flush()
                source_document_revision = m.DocumentRevision(
                    document_id=source_document.id,
                    revision_number=1,
                    content_hash="source-cues",
                )
                target_document_revision = m.DocumentRevision(
                    document_id=target_document.id,
                    revision_number=1 if different_document else 2,
                    content_hash="target-cues",
                )
                session.add_all([source_document_revision, target_document_revision])
                session.flush()
                source_document_revision_id = source_document_revision.id
                target_document_revision_id = target_document_revision.id
                for index in range(count):
                    start = (index + 1) * 1000
                    source_cue = m.Segment(
                        revision_id=source_document_revision.id,
                        ordinal=index,
                        node_kind="subtitle_cue",
                        start_ms=start,
                        end_ms=start + 1500,
                        text=f"Source cue {index + 1}",
                    )
                    target_start = start + (100 if timing_change and index == 0 else 0)
                    target_cue = m.Segment(
                        revision_id=target_document_revision.id,
                        ordinal=index,
                        node_kind="subtitle_cue",
                        start_ms=target_start,
                        end_ms=target_start + 1500,
                        text=f"Target cue {index + 1}",
                    )
                    source_cues.append(source_cue)
                    target_cues.append(target_cue)
                session.add_all([*source_cues, *target_cues])
                session.flush()

            source_settings = {"_source_artifact_id": "narration-source"} if narration else {}
            target_settings = copy.deepcopy(source_settings)
            if equivalent_source:
                # Another subtitle artifact whose text and timing both match.
                signatures = {
                    "_source_text_signature": "same-spoken-text",
                    "_source_timing_signature": "same-timing",
                }
                source_settings.update(
                    _source_artifact_id="old-subtitle-source",
                    _source_content_hash="old-hash",
                    **signatures,
                )
                target_settings.update(
                    _source_artifact_id="new-subtitle-source",
                    _source_content_hash="new-hash",
                    **signatures,
                )
            if timing_only:
                source_settings.update(
                    _source_artifact_id="old-subtitle-source",
                    _source_content_hash="old-hash",
                    _source_text_signature="same-spoken-text",
                    _source_timing_signature="old-timing",
                )
                target_settings.update(
                    _source_artifact_id="new-subtitle-source",
                    _source_content_hash="new-hash",
                    _source_text_signature="same-spoken-text",
                    _source_timing_signature="retimed",
                )
            source_revision = m.GenerationPlanRevision(
                plan_id=plan.id,
                revision_number=1,
                settings_json=source_settings,
                content_hash="source-plan",
                source_revision_id=source_document_revision_id,
            )
            session.add(source_revision)
            session.flush()
            extra_revisions = []
            ancestor_parent = source_revision
            for index in range(extra_ancestors):
                extra_revision = m.GenerationPlanRevision(
                    plan_id=plan.id,
                    parent_revision_id=ancestor_parent.id,
                    revision_number=2 + index,
                    settings_json=(
                        copy.deepcopy(source_settings)
                        if extra_settings is None
                        else copy.deepcopy(extra_settings)
                    ),
                    content_hash=f"extra-plan-{index}",
                    source_revision_id=source_document_revision_id,
                )
                session.add(extra_revision)
                session.flush()
                extra_revisions.append(extra_revision)
                ancestor_parent = extra_revision
            target_revision = m.GenerationPlanRevision(
                plan_id=plan.id,
                parent_revision_id=ancestor_parent.id,
                revision_number=2 + extra_ancestors,
                settings_json=target_settings,
                content_hash="target-plan",
                source_revision_id=target_document_revision_id,
            )
            session.add(target_revision)
            session.flush()
            plan.active_revision_id = target_revision.id

            source_segments = []
            target_segments = []
            for index in range(count):
                if narration:
                    source_refs = ["source-unit-1"]
                    target_segment_refs = (
                        list(target_refs) if target_refs is not None else source_refs.copy()
                    )
                else:
                    source_refs = [source_cues[index].id]
                    target_segment_refs = (
                        list(target_refs)
                        if target_refs is not None and count == 1
                        else [target_cues[index].id]
                    )
                source_segment = m.GenerationSegment(
                    plan_revision_id=source_revision.id,
                    ordinal=index,
                    source_segment_ids_json=source_refs,
                    alignment_group="group-a",
                    node_kind="subtitle_cue",
                    text=f"Source wording {index + 1}",
                    optimized_text=f"Spoken wording {index + 1}",
                    voice="voice-a",
                    language="en",
                    status="completed",
                )
                target_spoken = (
                    f"Changed wording {index + 1}"
                    if index in changed_text_indexes
                    else f"Spoken wording {index + 1}"
                )
                target_segment = m.GenerationSegment(
                    plan_revision_id=target_revision.id,
                    ordinal=index,
                    source_segment_ids_json=target_segment_refs,
                    alignment_group="group-a",
                    node_kind="subtitle_cue",
                    text=f"Target wording {index + 1}",
                    optimized_text=target_spoken,
                    speech_plan_json={"speech_xml": f"<speak>Target {index + 1}</speak>"},
                    voice="voice-a",
                    language="en",
                    status="ready",
                )
                source_segments.append(source_segment)
                target_segments.append(target_segment)
            session.add_all([*source_segments, *target_segments])
            session.flush()

            extra_segments = []
            extra_segments_by_revision: dict[str, list[m.GenerationSegment]] = {}
            for extra_revision in extra_revisions:
                copies = []
                for source_segment in source_segments:
                    copy_of_source = m.GenerationSegment(
                        plan_revision_id=extra_revision.id,
                        ordinal=source_segment.ordinal,
                        source_segment_ids_json=list(source_segment.source_segment_ids_json),
                        alignment_group=source_segment.alignment_group,
                        node_kind=source_segment.node_kind,
                        text=source_segment.text,
                        optimized_text=source_segment.optimized_text,
                        voice=source_segment.voice,
                        language=source_segment.language,
                        status="completed",
                    )
                    copies.append(copy_of_source)
                    extra_segments.append((extra_revision, copy_of_source))
                extra_segments_by_revision[extra_revision.id] = copies
                session.add_all(copies)
            session.flush()

            snapshot, _ = self.services["workspace_settings"].resolve_in_session(
                session, session_id
            )
            ownership = resolve_artifact_ownership(session, session_id=session_id)
            audio_context = AudioIdentityContext(session, snapshot)

            def stamp_take(segment, ordinal):
                return self._stamp_take(
                    session,
                    session_id,
                    segment,
                    ordinal,
                    case=case,
                    audio_context=audio_context,
                    ownership=ownership,
                )

            source_takes = [
                stamp_take(segment, index) for index, segment in enumerate(source_segments)
            ]
            extra_take_ids: dict[str, list[str]] = {}
            if extra_takes:
                for extra_revision, extra_segment in extra_segments:
                    extra_take_ids.setdefault(extra_revision.id, []).append(
                        stamp_take(extra_segment, extra_segment.ordinal).id
                    )
            session.flush()
            case.update(
                plan_id=plan.id,
                source_revision_id=source_revision.id,
                parent_revision_id=ancestor_parent.id,
                target_revision_id=target_revision.id,
                ancestor_revision_ids=[revision.id for revision in extra_revisions],
                ancestor_segment_ids={
                    revision_id: [segment.id for segment in segments]
                    for revision_id, segments in extra_segments_by_revision.items()
                },
                ancestor_take_ids=extra_take_ids,
                source_segment_ids=[segment.id for segment in source_segments],
                target_segment_ids=[segment.id for segment in target_segments],
                source_take_ids=[take.id for take in source_takes],
                source_cue_ids=[cue.id for cue in source_cues],
                target_cue_ids=[cue.id for cue in target_cues],
            )
        return case

    def _snapshot(self, session, session_id):
        return self.services["workspace_settings"].resolve_in_session(session, session_id)[0]

    def _inherit(self, case, source_revision_id=None, snapshot=None):
        with self.database.session() as session:
            return inherit_rebuilt_plan_audio(
                session,
                source_revision_id or case["parent_revision_id"],
                case["target_revision_id"],
                snapshot or self._snapshot(session, case["session_id"]),
            )

    def test_same_document_reuses_only_unchanged_spoken_text_and_preserves_source(self):
        case = self._make_case(count=2, changed_text_indexes=(1,))
        with self.database.session() as session:
            source_take = session.get(m.AudioTake, case["source_take_ids"][0])
            source_artifact = session.get(m.Artifact, case["artifact_ids"][0])
            source_segment = plan_blocks.block_by_id(session, case["source_segment_ids"][0])
            target_segment = plan_blocks.block_by_id(session, case["target_segment_ids"][0])
            source_take_before = (
                source_take.id,
                source_take.generation_segment_id,
                source_take.artifact_id,
                source_take.parent_take_id,
                source_take.is_active,
                source_take.status,
                source_take.revision,
            )
            source_artifact_before = copy.deepcopy(source_artifact.metadata_json)
            target_before = (
                target_segment.text,
                target_segment.optimized_text,
                target_segment.speech_plan_json,
                target_segment.voice,
            )
            source_status = source_segment.status
            source_revision_id = case["source_revision_id"]
            target_revision_id = case["target_revision_id"]
            snapshot = self._snapshot(session, case["session_id"])
            receipt = inherit_rebuilt_plan_audio(
                session, source_revision_id, target_revision_id, snapshot
            )
            inherited = session.scalar(
                select(m.AudioTake).where(m.AudioTake.generation_segment_id == target_segment.id)
            )
            self.assertEqual(
                (1, 1, {"synthesized_text_changed": 1}),
                (
                    receipt["reused_audio_count"],
                    receipt["new_audio_needed_count"],
                    receipt["reason_counts"],
                ),
            )
            self.assertEqual(
                source_take_before,
                (
                    source_take.id,
                    source_take.generation_segment_id,
                    source_take.artifact_id,
                    source_take.parent_take_id,
                    source_take.is_active,
                    source_take.status,
                    source_take.revision,
                ),
            )
            self.assertEqual(source_artifact_before, source_artifact.metadata_json)
            self.assertEqual(source_status, source_segment.status)
            self.assertEqual(
                target_before,
                (
                    target_segment.text,
                    target_segment.optimized_text,
                    target_segment.speech_plan_json,
                    target_segment.voice,
                ),
            )
            self.assertEqual(target_segment.status, "completed")
            self.assertEqual(inherited.artifact_id, source_take.artifact_id)
            self.assertEqual(inherited.parent_take_id, source_take.id)
            self.assertEqual(inherited.kind, "tts")
            self.assertEqual(inherited.status, "completed")
            self.assertTrue(inherited.is_active)
            self.assertIsNone(inherited.generation_run_id)
            self.assertEqual(inherited.settings_hash, source_take.settings_hash)
            self.assertEqual(inherited.duration_ms, source_take.duration_ms)
            self.assertEqual(inherited.revision, source_take.revision)
            self.assertNotIn(str(case["paths"][0]), str(receipt))

    def test_changed_timing_skips_only_the_cue_whose_exact_boundary_changed(self):
        case = self._make_case(count=2, timing_change=True)
        with self.database.session() as session:
            source_times_before = list(
                session.scalars(
                    select(m.Segment.start_ms).where(m.Segment.id.in_(case["source_cue_ids"]))
                )
            )
            target_times_before = list(
                session.scalars(
                    select(m.Segment.start_ms).where(m.Segment.id.in_(case["target_cue_ids"]))
                )
            )
            receipt = inherit_rebuilt_plan_audio(
                session,
                case["source_revision_id"],
                case["target_revision_id"],
                self._snapshot(session, case["session_id"]),
            )
            self.assertEqual(1, receipt["reused_audio_count"])
            self.assertEqual(1, receipt["new_audio_needed_count"])
            self.assertEqual({"provenance_unavailable": 1}, receipt["reason_counts"])
            self.assertEqual(
                source_times_before,
                list(
                    session.scalars(
                        select(m.Segment.start_ms).where(m.Segment.id.in_(case["source_cue_ids"]))
                    )
                ),
            )
            self.assertEqual(
                target_times_before,
                list(
                    session.scalars(
                        select(m.Segment.start_ms).where(m.Segment.id.in_(case["target_cue_ids"]))
                    )
                ),
            )

    def test_timing_only_change_reuses_every_take_across_documents(self):
        case = self._make_case(
            count=3,
            timing_change=True,
            different_document=True,
            timing_only=True,
        )
        receipt = self._inherit(case)
        self.assertEqual("timing_tolerant", receipt["matching"])
        self.assertEqual(3, receipt["reused_audio_count"])
        self.assertEqual(0, receipt["new_audio_needed_count"])
        self.assertEqual({}, receipt["reason_counts"])
        with self.database.session() as session:
            for segment_id in case["target_segment_ids"]:
                self.assertIsNotNone(
                    session.scalar(
                        select(m.AudioTake.id).where(
                            m.AudioTake.generation_segment_id == segment_id
                        )
                    )
                )

    def test_timing_only_change_keeps_takes_except_an_edited_passage(self):
        case = self._make_case(
            count=2,
            timing_change=True,
            different_document=True,
            timing_only=True,
            changed_text_indexes=(1,),
        )
        receipt = self._inherit(case)
        self.assertEqual("timing_tolerant", receipt["matching"])
        self.assertEqual(1, receipt["reused_audio_count"])
        self.assertEqual({"synthesized_text_changed": 1}, receipt["reason_counts"])

    def test_timing_only_change_still_refuses_rvc(self):
        case = self._make_case(
            count=2,
            timing_change=True,
            different_document=True,
            timing_only=True,
        )
        with self.database.session() as session:
            snapshot = {**self._snapshot(session, case["session_id"]), "rvc": {"enabled": True}}
            receipt = inherit_rebuilt_plan_audio(
                session,
                case["source_revision_id"],
                case["target_revision_id"],
                snapshot,
            )
            self.assertEqual("timing_tolerant", receipt["matching"])
            self.assertEqual(0, receipt["reused_audio_count"])
            self.assertEqual({"rvc_enabled": 2}, receipt["reason_counts"])

    def test_unchanged_source_reports_exact_bounds(self):
        case = self._make_case()
        receipt = self._inherit(case)
        self.assertEqual("exact_bounds", receipt["matching"])
        self.assertEqual(1, receipt["reused_audio_count"])

    def test_identity_context_and_unknown_identity_mismatches_are_rejected(self):
        case = self._make_case()
        with self.database.session() as session:
            artifact = session.get(m.Artifact, case["artifact_ids"][0])
            original = copy.deepcopy(artifact.metadata_json)
            identity = copy.deepcopy(original[IDENTITY_KEY])
            for key, value, reason in (
                ("settings_hash", "different-model-or-delivery", "generation_settings_changed"),
                ("voice_reference_hash", "different-voice-reference", "voice_reference_changed"),
                ("performance_request_hash", "different-context", "performance_changed"),
            ):
                with self.subTest(identity_field=key):
                    artifact.metadata_json = copy.deepcopy(original)
                    artifact.metadata_json[IDENTITY_KEY][key] = value
                    receipt = inherit_rebuilt_plan_audio(
                        session,
                        case["source_revision_id"],
                        case["target_revision_id"],
                        self._snapshot(session, case["session_id"]),
                    )
                    self.assertEqual({reason: 1}, receipt["reason_counts"])
                    self.assertEqual(0, receipt["reused_audio_count"])
            artifact.metadata_json = copy.deepcopy(original)
            artifact.metadata_json.pop(IDENTITY_KEY)
            receipt = inherit_rebuilt_plan_audio(
                session,
                case["source_revision_id"],
                case["target_revision_id"],
                self._snapshot(session, case["session_id"]),
            )
            self.assertEqual({"audio_identity_unknown": 1}, receipt["reason_counts"])
            self.assertEqual(identity["schema_version"], original[IDENTITY_KEY]["schema_version"])

    def test_ambiguous_and_unresolved_provenance_never_guess(self):
        case = self._make_case()
        with self.database.session() as session:
            source = plan_blocks.block_by_id(session, case["source_segment_ids"][0])
            duplicate_source = m.GenerationSegment(
                plan_revision_id=case["source_revision_id"],
                ordinal=1,
                source_segment_ids_json=list(source.source_segment_ids_json),
                alignment_group=source.alignment_group,
                node_kind=source.node_kind,
                text="Duplicate source block",
                optimized_text=source.optimized_text,
                voice=source.voice,
                language=source.language,
                status="completed",
            )
            session.add(duplicate_source)
            target = plan_blocks.block_by_id(session, case["target_segment_ids"][0])
            source_refs_before = list(source.source_segment_ids_json)
            receipt = inherit_rebuilt_plan_audio(
                session,
                case["source_revision_id"],
                case["target_revision_id"],
                self._snapshot(session, case["session_id"]),
            )
            self.assertEqual({"provenance_ambiguous": 1}, receipt["reason_counts"])
            self.assertEqual(0, receipt["reused_audio_count"])
            session.delete(duplicate_source)
            target.source_segment_ids_json = ["unresolved-cue-id"]
            receipt = inherit_rebuilt_plan_audio(
                session,
                case["source_revision_id"],
                case["target_revision_id"],
                self._snapshot(session, case["session_id"]),
            )
            self.assertEqual({"provenance_unavailable": 1}, receipt["reason_counts"])
            self.assertEqual(source_refs_before, source.source_segment_ids_json)
            self.assertEqual(["unresolved-cue-id"], target.source_segment_ids_json)

        duplicate_target = self._make_case()
        with self.database.session() as session:
            target = plan_blocks.block_by_id(session, duplicate_target["target_segment_ids"][0])
            session.add(
                m.GenerationSegment(
                    plan_revision_id=duplicate_target["target_revision_id"],
                    ordinal=1,
                    source_segment_ids_json=list(target.source_segment_ids_json),
                    alignment_group=target.alignment_group,
                    node_kind=target.node_kind,
                    text="Duplicate target block",
                    optimized_text=target.optimized_text,
                    voice=target.voice,
                    language=target.language,
                    status="ready",
                )
            )
            session.flush()
            receipt = inherit_rebuilt_plan_audio(
                session,
                duplicate_target["source_revision_id"],
                duplicate_target["target_revision_id"],
                self._snapshot(session, duplicate_target["session_id"]),
            )
            self.assertEqual(2, receipt["new_audio_needed_count"])
            self.assertEqual({"provenance_ambiguous": 2}, receipt["reason_counts"])
            self.assertEqual(0, receipt["reused_audio_count"])

    def test_duplicate_target_take_is_not_cloned_or_overwritten(self):
        case = self._make_case()
        with self.database.session() as session:
            target_id = case["target_segment_ids"][0]
            session.add(
                m.AudioTake(
                    generation_segment_id=target_id,
                    kind="manual",
                    status="failed",
                    is_active=False,
                )
            )
            session.flush()
            receipt = inherit_rebuilt_plan_audio(
                session,
                case["source_revision_id"],
                case["target_revision_id"],
                self._snapshot(session, case["session_id"]),
            )
            self.assertEqual({"target_has_take": 1}, receipt["reason_counts"])
            self.assertEqual(0, receipt["reused_audio_count"])
            target_takes = list(
                session.scalars(
                    select(m.AudioTake).where(m.AudioTake.generation_segment_id == target_id)
                ).all()
            )
            self.assertEqual(
                1,
                len(target_takes),
            )
            self.assertEqual("manual", target_takes[0].kind)

    def test_missing_or_deleted_artifact_is_rejected(self):
        case = self._make_case()
        with self.database.session() as session:
            artifact = session.get(m.Artifact, case["artifact_ids"][0])
            case["paths"][0].unlink()
            receipt = inherit_rebuilt_plan_audio(
                session,
                case["source_revision_id"],
                case["target_revision_id"],
                self._snapshot(session, case["session_id"]),
            )
            self.assertEqual({"audio_unavailable": 1}, receipt["reason_counts"])
            case["paths"][0].write_bytes(b"restored test audio")
            artifact.state = "deleted"
            receipt = inherit_rebuilt_plan_audio(
                session,
                case["source_revision_id"],
                case["target_revision_id"],
                self._snapshot(session, case["session_id"]),
            )
            self.assertEqual({"audio_unavailable": 1}, receipt["reason_counts"])
            self.assertEqual(0, receipt["reused_audio_count"])

    def test_artifact_path_escape_and_cross_session_artifact_are_rejected(self):
        case = self._make_case()
        outside_path = self.root.parent / f"speech-plan-reuse-{uuid.uuid4().hex}.wav"
        outside_path.write_bytes(b"outside root fixture")
        self.addCleanup(lambda: outside_path.unlink(missing_ok=True))
        other_session_id = self._new_session("foreign audio owner")
        with self.database.session() as session:
            artifact = session.get(m.Artifact, case["artifact_ids"][0])
            artifact.relative_path = f"../{outside_path.name}"
            receipt = inherit_rebuilt_plan_audio(
                session,
                case["source_revision_id"],
                case["target_revision_id"],
                self._snapshot(session, case["session_id"]),
            )
            self.assertEqual({"audio_unavailable": 1}, receipt["reason_counts"])

            artifact.relative_path = case["paths"][0].relative_to(self.root).as_posix()
            # A cross-session take points at an artifact owned by another
            # session; stored artifact scope itself is immutable.
            foreign = resolve_artifact_ownership(session, session_id=other_session_id)
            foreign_relative = f"artifacts/foreign-{uuid.uuid4().hex}.wav"
            foreign_path = self.root / foreign_relative
            foreign_path.write_bytes(case["paths"][0].read_bytes())
            foreign_artifact = m.Artifact(
                workspace_id=foreign.workspace_id,
                project_id=foreign.project_id,
                session_id=other_session_id,
                kind="audio",
                role="tts",
                relative_path=foreign_relative,
                mime_type="audio/wav",
                state="current",
                metadata_json=copy.deepcopy(artifact.metadata_json),
            )
            session.add(foreign_artifact)
            session.flush()
            take = session.scalar(select(m.AudioTake).where(m.AudioTake.artifact_id == artifact.id))
            take.artifact_id = foreign_artifact.id
            receipt = inherit_rebuilt_plan_audio(
                session,
                case["source_revision_id"],
                case["target_revision_id"],
                self._snapshot(session, case["session_id"]),
            )
            self.assertEqual({"audio_unavailable": 1}, receipt["reason_counts"])

    def test_only_completed_active_tts_from_completed_segments_can_be_cloned(self):
        case = self._make_case()
        with self.database.session() as session:
            source_segment = plan_blocks.block_by_id(session, case["source_segment_ids"][0])
            source_take = session.get(m.AudioTake, case["source_take_ids"][0])
            snapshot = self._snapshot(session, case["session_id"])

            source_segment.status = "ready"
            receipt = inherit_rebuilt_plan_audio(
                session,
                case["source_revision_id"],
                case["target_revision_id"],
                snapshot,
            )
            self.assertEqual({"not_completed": 1}, receipt["reason_counts"])

            source_segment.status = "completed"
            source_take.status = "failed"
            receipt = inherit_rebuilt_plan_audio(
                session,
                case["source_revision_id"],
                case["target_revision_id"],
                snapshot,
            )
            self.assertEqual({"not_completed": 1}, receipt["reason_counts"])

            source_take.status = "completed"
            source_take.is_active = False
            receipt = inherit_rebuilt_plan_audio(
                session,
                case["source_revision_id"],
                case["target_revision_id"],
                snapshot,
            )
            self.assertEqual({"audio_unavailable": 1}, receipt["reason_counts"])
            self.assertEqual(0, receipt["reused_audio_count"])

    def test_rvc_global_and_selected_override_disable_inheritance(self):
        case = self._make_case()
        with self.database.session() as session:
            snapshot = self._snapshot(session, case["session_id"])
            for changed_snapshot in (
                {**snapshot, "rvc": {"enabled": True}},
                {
                    **snapshot,
                    "selected_segment_override": {"rvc": {"enabled": True}},
                },
            ):
                receipt = inherit_rebuilt_plan_audio(
                    session,
                    case["source_revision_id"],
                    case["target_revision_id"],
                    changed_snapshot,
                )
                self.assertEqual({"rvc_enabled": 1}, receipt["reason_counts"])
                self.assertEqual(0, receipt["reused_audio_count"])

    def test_identical_replacement_subtitles_reuse_takes_across_documents(self):
        case = self._make_case(count=2, different_document=True, equivalent_source=True)
        receipt = self._inherit(case)
        # Equal timing keeps the exact cue-bound match.
        self.assertEqual("exact_bounds", receipt["matching"])
        self.assertEqual(2, receipt["reused_audio_count"])
        self.assertEqual({}, receipt["reason_counts"])

    def test_identical_replacement_still_needs_matching_cue_bounds(self):
        case = self._make_case(
            count=2, timing_change=True, different_document=True, equivalent_source=True
        )
        receipt = self._inherit(case)
        self.assertEqual("exact_bounds", receipt["matching"])
        self.assertEqual(1, receipt["reused_audio_count"])
        self.assertEqual({"provenance_unavailable": 1}, receipt["reason_counts"])

    def test_an_older_ancestor_that_cannot_read_identity_keeps_the_parent_reason(self):
        case = self._make_case(
            count=2,
            timing_change=True,
            different_document=True,
            timing_only=True,
            extra_ancestors=1,
            extra_takes=False,
            extra_settings={},
        )
        with patch(
            "pandrator.web.plans.generation_audio_identity.AudioIdentityContext",
            side_effect=RuntimeError("identity unavailable"),
        ):
            receipt = self._inherit(case)
        self.assertEqual(0, receipt["reused_audio_count"])
        self.assertEqual({"source_document_changed": 2}, receipt["reason_counts"])
        self.assertEqual(2, receipt["revisions_checked"])

    def test_different_document_and_wrong_immediate_parent_are_rejected(self):
        different_document = self._make_case(different_document=True)
        receipt = self._inherit(different_document)
        self.assertEqual({"source_document_changed": 1}, receipt["reason_counts"])

        wrong_parent = self._make_case()
        receipt = self._inherit(wrong_parent, source_revision_id="not-the-parent")
        self.assertEqual({"source_revision_unavailable": 1}, receipt["reason_counts"])

    def test_narration_requires_same_source_artifact_and_exact_typed_refs(self):
        same_source = self._make_case(narration=True)
        receipt = self._inherit(same_source)
        self.assertEqual(1, receipt["reused_audio_count"])

        typed_mismatch = self._make_case(narration=True, target_refs=["1"])
        with self.database.session() as session:
            target = plan_blocks.block_by_id(session, typed_mismatch["target_segment_ids"][0])
            target.source_segment_ids_json = [1]
        receipt = self._inherit(typed_mismatch)
        self.assertEqual({"provenance_unavailable": 1}, receipt["reason_counts"])

        missing_refs = self._make_case(narration=True)
        with self.database.session() as session:
            target = plan_blocks.block_by_id(session, missing_refs["target_segment_ids"][0])
            target.source_segment_ids_json = []
        receipt = self._inherit(missing_refs)
        self.assertEqual({"provenance_unavailable": 1}, receipt["reason_counts"])

    def test_take_only_in_the_grandparent_is_reused(self):
        case = self._make_case(extra_ancestors=1, extra_takes=False)
        receipt = self._inherit(case)
        self.assertEqual(
            (1, 0, {}, "exact_bounds", 2, 1),
            (
                receipt["reused_audio_count"],
                receipt["new_audio_needed_count"],
                receipt["reason_counts"],
                receipt["matching"],
                receipt["revisions_checked"],
                receipt["reused_from_older_revisions"],
            ),
        )
        with self.database.session() as session:
            inherited = session.scalar(
                select(m.AudioTake).where(
                    m.AudioTake.generation_segment_id == case["target_segment_ids"][0]
                )
            )
            source_take = session.get(m.AudioTake, case["source_take_ids"][0])
            self.assertEqual(source_take.id, inherited.parent_take_id)
            self.assertEqual(source_take.artifact_id, inherited.artifact_id)

    def test_nearest_ancestor_take_wins(self):
        case = self._make_case(extra_ancestors=1, extra_takes=True)
        receipt = self._inherit(case)
        self.assertEqual(1, receipt["reused_audio_count"])
        self.assertEqual({}, receipt["reason_counts"])
        self.assertEqual(0, receipt["reused_from_older_revisions"])
        # The immediate parent settled the only block, so the walk stopped there.
        self.assertEqual(1, receipt["revisions_checked"])
        with self.database.session() as session:
            inherited = session.scalar(
                select(m.AudioTake).where(
                    m.AudioTake.generation_segment_id == case["target_segment_ids"][0]
                )
            )
            parent_take = session.get(
                m.AudioTake, case["ancestor_take_ids"][case["ancestor_revision_ids"][0]][0]
            )
            self.assertEqual(parent_take.id, inherited.parent_take_id)
            self.assertEqual(parent_take.artifact_id, inherited.artifact_id)

    def test_parent_take_with_another_identity_defers_to_the_grandparent(self):
        case = self._make_case(extra_ancestors=1, extra_takes=True)
        with self.database.session() as session:
            parent_take = session.get(
                m.AudioTake, case["ancestor_take_ids"][case["ancestor_revision_ids"][0]][0]
            )
            parent_artifact = session.get(m.Artifact, parent_take.artifact_id)
            parent_artifact.metadata_json = {
                **parent_artifact.metadata_json,
                IDENTITY_KEY: {
                    **parent_artifact.metadata_json[IDENTITY_KEY],
                    "settings_hash": "different-model-or-delivery",
                },
            }
            session.flush()
        receipt = self._inherit(case)
        self.assertEqual(1, receipt["reused_audio_count"])
        self.assertEqual({}, receipt["reason_counts"])
        self.assertEqual(1, receipt["reused_from_older_revisions"])
        with self.database.session() as session:
            inherited = session.scalar(
                select(m.AudioTake).where(
                    m.AudioTake.generation_segment_id == case["target_segment_ids"][0]
                )
            )
            source_take = session.get(m.AudioTake, case["source_take_ids"][0])
            self.assertEqual(source_take.id, inherited.parent_take_id)

    def test_ambiguous_parent_block_does_not_hide_the_grandparent(self):
        case = self._make_case(extra_ancestors=1, extra_takes=True)
        with self.database.session() as session:
            parent_segment = plan_blocks.block_by_id(
                session, case["ancestor_segment_ids"][case["ancestor_revision_ids"][0]][0]
            )
            session.add(
                m.GenerationSegment(
                    plan_revision_id=parent_segment.plan_revision_id,
                    ordinal=parent_segment.ordinal + 1,
                    source_segment_ids_json=list(parent_segment.source_segment_ids_json),
                    alignment_group=parent_segment.alignment_group,
                    node_kind=parent_segment.node_kind,
                    text="Duplicate parent block",
                    optimized_text=parent_segment.optimized_text,
                    voice=parent_segment.voice,
                    language=parent_segment.language,
                    status="completed",
                )
            )
            session.flush()
        receipt = self._inherit(case)
        self.assertEqual(1, receipt["reused_audio_count"])
        self.assertEqual({}, receipt["reason_counts"])
        self.assertEqual(1, receipt["reused_from_older_revisions"])
        with self.database.session() as session:
            inherited = session.scalar(
                select(m.AudioTake).where(
                    m.AudioTake.generation_segment_id == case["target_segment_ids"][0]
                )
            )
            source_take = session.get(m.AudioTake, case["source_take_ids"][0])
            self.assertEqual(source_take.id, inherited.parent_take_id)

    def test_walk_stops_at_an_ancestor_from_another_plan(self):
        case = self._make_case(extra_ancestors=2, extra_takes=False)
        other_session_id = self._new_session("another plan")
        with self.database.session() as session:
            other_plan = m.GenerationPlan(session_id=other_session_id)
            session.add(other_plan)
            session.flush()
            foreign_ancestor = session.get(
                m.GenerationPlanRevision, case["ancestor_revision_ids"][0]
            )
            foreign_ancestor.plan_id = other_plan.id
            session.flush()
        receipt = self._inherit(case)
        self.assertEqual(0, receipt["reused_audio_count"])
        # The foreign ancestor is rejected on its plan and never examined.
        self.assertEqual(1, receipt["revisions_checked"])
        self.assertEqual({"audio_unavailable": 1}, receipt["reason_counts"])
        with self.database.session() as session:
            self.assertIsNone(
                session.scalar(
                    select(m.AudioTake).where(
                        m.AudioTake.generation_segment_id == case["target_segment_ids"][0]
                    )
                )
            )

    def _reviewed_grandparent_take(self, case, *, language, backend, context_language):
        """A reviewed respelling of one service/language spoken in a grandparent."""
        PronunciationLibrary(self.database).create(
            {
                "source_form": "Mira",
                "phonetic": "my-rah",
                "language": language,
                "backend": backend,
                "status": "reviewed",
                "scope": "global",
            }
        )
        with self.database.session() as session:
            target = plan_blocks.block_by_id(session, case["target_segment_ids"][0])
            target.optimized_text = None
            target.text = "Spoken wording Mira"
            target.language = "en"
            take = session.get(m.AudioTake, case["source_take_ids"][0])
            artifact = session.get(m.Artifact, take.artifact_id)
            artifact.metadata_json = {
                **dict(artifact.metadata_json or {}),
                "synthesized_text": "Spoken wording myrah",
                CONTEXT_KEY: {
                    "backend": backend,
                    "language": context_language,
                },
            }
        receipt = self._inherit(case)
        self.assertEqual(1, receipt["reused_audio_count"])
        self.assertEqual(1, receipt["reused_from_older_revisions"])
        self.assertEqual({}, receipt["reason_counts"])

    def test_grandparent_take_with_a_backend_specific_reviewed_entry_is_reused(self):
        case = self._make_case(extra_ancestors=1, extra_takes=False)
        self._reviewed_grandparent_take(
            case, language="en", backend="audio_cpp", context_language="en"
        )

    def test_grandparent_take_with_another_context_language_is_reused(self):
        case = self._make_case(extra_ancestors=1, extra_takes=False)
        self._reviewed_grandparent_take(case, language="fr", backend="*", context_language="fr")

    def test_walk_stops_when_no_pending_wording_was_ever_spoken(self):
        case = self._make_case(extra_ancestors=20, extra_takes=False, changed_text_indexes=(0,))
        receipt = self._inherit(case)
        self.assertEqual(0, receipt["reused_audio_count"])
        self.assertEqual(1, receipt["revisions_checked"])
        self.assertEqual({"audio_unavailable": 1}, receipt["reason_counts"])

    def test_walk_stops_after_twenty_ancestors(self):
        case = self._make_case(extra_ancestors=20, extra_takes=False)
        receipt = self._inherit(case)
        self.assertEqual(0, receipt["reused_audio_count"])
        self.assertEqual(20, receipt["revisions_checked"])
        self.assertEqual(0, receipt["reused_from_older_revisions"])
        # The only take sits in the twenty-first ancestor, out of reach.
        with self.database.session() as session:
            self.assertIsNotNone(session.get(m.AudioTake, case["source_take_ids"][0]))

    def test_rvc_refuses_takes_from_any_ancestor(self):
        case = self._make_case(extra_ancestors=1, extra_takes=True)
        with self.database.session() as session:
            snapshot = {
                **self._snapshot(session, case["session_id"]),
                "rvc": {"enabled": True},
            }
        receipt = self._inherit(case, snapshot=snapshot)
        self.assertEqual(0, receipt["reused_audio_count"])
        self.assertEqual(0, receipt["reused_from_older_revisions"])
        self.assertEqual({"rvc_enabled": 1}, receipt["reason_counts"])

    def test_timing_only_grandparent_is_matched_in_timing_tolerant_mode(self):
        case = self._make_case(
            count=2,
            timing_change=True,
            different_document=True,
            timing_only=True,
            extra_ancestors=1,
            extra_takes=False,
            extra_settings={},
        )
        receipt = self._inherit(case)
        # The immediate parent's mode is unchanged, and it could not serve.
        self.assertEqual("exact_bounds", receipt["matching"])
        self.assertEqual(2, receipt["reused_audio_count"])
        self.assertEqual(2, receipt["reused_from_older_revisions"])
        self.assertEqual({}, receipt["reason_counts"])
        self.assertEqual(2, receipt["revisions_checked"])

    def test_prepare_response_reports_reuse_and_stale_only_start_preserves_baseline(self):
        session_id = self._new_session("prepare integration")
        with self.database.session() as session:
            outcome = session.get(m.OutcomePlan, session_id)
            if outcome is None:
                outcome = m.OutcomePlan(session_id=session_id, value_json={})
                session.add(outcome)
            outcome.value_json = {
                **dict(outcome.value_json or {}),
                "inputs": {"generation": "source"},
            }
        upload = self.client.post(
            "/api/v1/uploads",
            data={"file": (io.BytesIO(SRT.encode()), "source.srt"), "session_id": session_id},
            headers=self.headers,
        )
        self.assertEqual(201, upload.status_code, upload.get_json())

        def prepare_request():
            state = self.client.get(
                f"/api/v1/sessions/{session_id}/generation-plan/status"
            ).get_json()
            return self.client.post(
                f"/api/v1/sessions/{session_id}/generation-plan/prepare",
                json={
                    "expected_revision": state["session_revision"],
                    "expected_plan_revision_id": state["selected_revision_id"],
                    "source_artifact_id": state["current_input"]["artifact_id"],
                },
                headers={**self.headers, "Idempotency-Key": uuid.uuid4().hex},
            )

        initial = prepare_request()
        self.assertEqual(200, initial.status_code, initial.get_json())
        source_revision_id = initial.get_json()["selected_revision_id"]
        with self.database.session() as session:
            source_segments = list(
                session.scalars(
                    select(m.GenerationSegment)
                    .where(m.GenerationSegment.plan_revision_id == source_revision_id)
                    .order_by(m.GenerationSegment.ordinal)
                ).all()
            )
            snapshot = self._snapshot(session, session_id)
            ownership = resolve_artifact_ownership(session, session_id=session_id)
            context = AudioIdentityContext(session, snapshot)
            for index, source_segment in enumerate(source_segments):
                identity = context.for_segment(source_segment)
                relative_path = f"artifacts/integration-{uuid.uuid4().hex}.wav"
                path = self.root / relative_path
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"integration fixture audio")
                artifact = m.Artifact(
                    workspace_id=ownership.workspace_id,
                    project_id=ownership.project_id,
                    session_id=session_id,
                    kind="audio",
                    role="tts",
                    relative_path=relative_path,
                    mime_type="audio/wav",
                    state="current",
                    metadata_json={
                        IDENTITY_KEY: identity,
                        "synthesized_text": source_segment.optimized_text or source_segment.text,
                    },
                )
                session.add(artifact)
                session.flush()
                source_segment.status = "completed"
                session.add(
                    m.AudioTake(
                        generation_segment_id=source_segment.id,
                        artifact_id=artifact.id,
                        kind="tts",
                        status="completed",
                        settings_hash=identity["settings_hash"],
                        duration_ms=2000 + index,
                        is_active=True,
                    )
                )

        with self.database.session() as session:
            text_setting = session.get(m.SessionSetting, (session_id, "text"))
            if text_setting is None:
                text_setting = m.SessionSetting(
                    session_id=session_id, section="text", value_json={}
                )
                session.add(text_setting)
            text_setting.value_json = {
                **dict(text_setting.value_json or {}),
                "llm_tts_optimization": True,
            }
            outcome = session.get(m.OutcomePlan, session_id)
            outcome.value_json = {
                **dict(outcome.value_json or {}),
                "transformations": {"llm_tts_optimization": True},
            }

        def model_settings(*_args, **_kwargs):
            return SimpleNamespace(
                provider_configs=[], default_model="fake/model", request_timeout_seconds=1
            ), "fake/model"

        with patch(
            "pandrator.web.plans.speech_plan_preparation.build_llm_settings",
            side_effect=model_settings,
        ):
            queued = prepare_request()
        self.assertEqual(200, queued.status_code, queued.get_json())
        payload = queued.get_json()
        with self.database.session() as session:
            job = session.get(m.Job, payload["job_id"])
            job_payload = dict(job.payload_json)
            job.status = "running"

        def optimize(texts, *_args, **_kwargs):
            return [texts[0], f"Changed spoken text: {texts[1]}"], OptimizationUsage(
                cost=0.0,
                response_count=1,
                usage={},
                cost_sources=["test"],
            )

        with (
            patch(
                "pandrator.web.plans.speech_plan_preparation.build_llm_settings",
                side_effect=model_settings,
            ),
            patch("pandrator.web.providers.tts_optimization.optimize_texts", side_effect=optimize),
        ):
            prepared = run_speech_preparation(
                self.services["workflow_handlers"],
                job_payload,
                lambda *_args: None,
                Event(),
            )
        self.assertEqual(
            {
                "reused_audio_count": 1,
                "new_audio_needed_count": 1,
                "matching": "exact_bounds",
                "revisions_checked": 1,
                "reused_from_older_revisions": 0,
                "reason_counts": {"synthesized_text_changed": 1},
            },
            prepared["audio_reuse"],
        )
        target_revision_id = prepared["selected_revision_id"]
        with self.database.session() as session:
            target_segments = list(
                session.scalars(
                    select(m.GenerationSegment)
                    .where(m.GenerationSegment.plan_revision_id == target_revision_id)
                    .order_by(m.GenerationSegment.ordinal)
                ).all()
            )
            inherited = session.scalar(
                select(m.AudioTake).where(
                    m.AudioTake.generation_segment_id == target_segments[0].id
                )
            )
            unchanged_target = target_segments[0].id
            changed_target = target_segments[1].id
            self.assertEqual(inherited.kind, "tts")
            self.assertEqual(inherited.status, "completed")
            self.assertTrue(inherited.is_active)

        started = self.services["generation"].start(
            session_id,
            stale_only=True,
            speech_plan_revision_id=target_revision_id,
        )
        with self.database.session() as session:
            queued_run = session.get(m.GenerationRun, started["id"])
            generation_job = session.get(m.Job, queued_run.job_id)
            selected_ids = list((generation_job.payload_json or {}).get("segment_ids") or [])
            self.assertEqual([changed_target], selected_ids)
            self.assertEqual("queued", generation_job.status)
            # The run keeps that audio by listing the take, not by copying it.
            listed = session.scalar(
                select(m.generation_run_takes_table.c.take_id).where(
                    m.generation_run_takes_table.c.run_id == queued_run.id,
                    m.generation_run_takes_table.c.block_id == unchanged_target,
                )
            )
            self.assertEqual(inherited.id, listed)
            self.assertEqual(
                0,
                session.scalar(
                    select(func.count())
                    .select_from(m.AudioTake)
                    .where(
                        m.AudioTake.generation_run_id == queued_run.id,
                        m.AudioTake.generation_segment_id == unchanged_target,
                    )
                ),
            )
            self.assertTrue(session.get(m.AudioTake, inherited.id).is_active)

    def test_a_kept_block_counts_its_own_audio_as_reused(self):
        session_id = self._new_session("kept audio")
        handlers = self.services["workflow_handlers"]
        records = [
            {"text": "The first block keeps its recording."},
            {"text": "The second block has no recording yet."},
            {"text": "The third block changes."},
        ]
        first, first_ids = handlers._store_generation_plan(session_id, records, settings={})
        source_path = self.root / "kept-audio-source.txt"
        source_path.write_text("The first block keeps its recording.\n", encoding="utf-8")
        source = self.services["artifacts"].register(
            source_path, kind="text", role="clean_text", session_id=session_id
        )
        first, first_ids = handlers._store_generation_plan(
            session_id, records, settings={}, source_artifact_id=source.id
        )
        with self.database.session() as session:
            plan_blocks.block_by_id(session, first_ids[0]).status = "completed"
            session.add(
                m.AudioTake(
                    generation_segment_id=first_ids[0],
                    kind="tts",
                    status="completed",
                    is_active=True,
                )
            )
        second_records = [*records[:2], {"text": "The third block has changed."}]
        second, second_ids = handlers._store_generation_plan(
            session_id,
            second_records,
            settings={},
            source_artifact_id=source.id,
            force_new=True,
        )
        self.assertEqual(first_ids[:2], second_ids[:2])
        self.assertNotEqual(first_ids[2], second_ids[2])
        with self.database.session() as session:
            receipt = inherit_rebuilt_plan_audio(session, first, second, {})
            self.assertEqual(1, receipt["reused_audio_count"])
            self.assertNotIn("target_has_take", receipt["reason_counts"])
            # The second block is kept without a recording, and the changed
            # third block is paired with the first revision's third block,
            # which has none either.
            self.assertEqual(2, receipt["reason_counts"]["not_completed"])
            self.assertEqual(
                1,
                session.scalar(
                    select(func.count())
                    .select_from(m.AudioTake)
                    .where(m.AudioTake.generation_segment_id == first_ids[0])
                ),
            )
        with self.database.session() as session:
            receipt = inherit_rebuilt_plan_audio(session, first, second, {"rvc": {"enabled": True}})
            self.assertEqual(1, receipt["reused_audio_count"])
            self.assertEqual(1, receipt["reason_counts"]["rvc_enabled"])

    def _store_records(self, session_id, records, *, force_new=False):
        return self.services["workflow_handlers"]._store_generation_plan(
            session_id,
            records,
            settings={},
            force_new=force_new,
        )

    def _lineage_pair(self, text, *, extra_records=()):
        """Store ``text`` again with another paragraph flag, with its take.

        The first record comes back as a new block because its paragraph flag
        changed, while its words did not; the store records the one block it
        replaced. Every record is stamped before the second store.
        """
        session_id = self._new_session("lineage refusal")
        records = [{"text": text}, *[dict(record) for record in extra_records]]
        first, first_ids = self._store_records(session_id, records)
        with self.database.session() as session:
            snapshot, _ = self.services["workspace_settings"].resolve_in_session(
                session, session_id
            )
            audio_context = AudioIdentityContext(session, snapshot)
            ownership = resolve_artifact_ownership(session, session_id=session_id)
            takes = [
                self._stamp_take(
                    session,
                    session_id,
                    plan_blocks.block_by_id(session, block_id),
                    index,
                    audio_context=audio_context,
                    ownership=ownership,
                )
                for index, block_id in enumerate(first_ids)
            ]
            take_ids = [take.id for take in takes]
            artifact_ids = [take.artifact_id for take in takes]
            paths = [
                self.root / str(session.get(m.Artifact, artifact_id).relative_path)
                for artifact_id in artifact_ids
            ]
        again = [
            {**record, "paragraph_break_after": True} if index == 0 else record
            for index, record in enumerate(records)
        ]
        second, second_ids = self._store_records(session_id, again, force_new=True)
        self.assertNotEqual(first_ids[0], second_ids[0])
        return {
            "session_id": session_id,
            "first": first,
            "first_ids": first_ids,
            "second": second,
            "second_ids": second_ids,
            "take_ids": take_ids,
            "artifact_ids": artifact_ids,
            "paths": paths,
        }

    def _inherit_stored(self, case, snapshot=None):
        with self.database.session() as session:
            return inherit_rebuilt_plan_audio(
                session,
                case["first"],
                case["second"],
                snapshot or self._snapshot(session, case["session_id"]),
            )

    def _target_takes(self, case):
        with self.database.session() as session:
            return {
                block_id: list(
                    session.scalars(
                        select(m.AudioTake).where(m.AudioTake.generation_segment_id == block_id)
                    )
                )
                for block_id in case["second_ids"]
            }

    def test_the_same_words_with_another_pause_take_the_predecessors_audio(self):
        session_id = self._new_session("lineage audio")
        records = [
            {"text": "The first block keeps its words and gets another pause."},
            {"text": "The second block does not change at all."},
            {"text": "The third block changes a word."},
            {"text": "The fourth block is joined"},
            {"text": "with the fifth block."},
            {"text": "The sixth block was removed and stays removed."},
        ]
        first, first_ids = self._store_records(session_id, records)
        with self.database.session() as session:
            snapshot, _ = self.services["workspace_settings"].resolve_in_session(
                session, session_id
            )
            audio_context = AudioIdentityContext(session, snapshot)
            ownership = resolve_artifact_ownership(session, session_id=session_id)
            takes = [
                self._stamp_take(
                    session,
                    session_id,
                    plan_blocks.block_by_id(session, block_id),
                    index,
                    audio_context=audio_context,
                    ownership=ownership,
                )
                for index, block_id in enumerate(first_ids)
            ]
            take_ids = [take.id for take in takes]
            artifact_ids = [take.artifact_id for take in takes]
            # The source still has the sixth block's text, so it comes back in
            # the next revision, removed as the person left it.
            session.execute(
                m.generation_revision_blocks_table.update()
                .where(
                    m.generation_revision_blocks_table.c.revision_id == first,
                    m.generation_revision_blocks_table.c.block_id == first_ids[5],
                )
                .values(removed=True)
            )
        again = [
            {**records[0], "paragraph_break_after": True},
            records[1],
            {"text": "The third block changes one word."},
            {"text": records[3]["text"] + " " + records[4]["text"]},
            {**records[5], "paragraph_break_after": True},
        ]
        second, second_ids = self._store_records(session_id, again, force_new=True)
        recorded = []
        real_context = AudioIdentityContext

        class RecordingContext(real_context):
            def __init__(self, *args, **kwargs):
                recorded.append(kwargs.get("_cast_segment_ids"))
                super().__init__(*args, **kwargs)

        with self.database.session() as session:
            with patch(
                "pandrator.web.plans.generation_audio_identity.AudioIdentityContext",
                RecordingContext,
            ):
                receipt = inherit_rebuilt_plan_audio(
                    session,
                    first,
                    second,
                    self._snapshot(session, session_id),
                )
            rows = {
                row.id: row
                for row in session.scalars(
                    select(m.GenerationSegment).where(
                        m.GenerationSegment.plan_revision_id == second
                    )
                )
            }
            takes_by_block = {
                block_id: list(
                    session.scalars(
                        select(m.AudioTake).where(m.AudioTake.generation_segment_id == block_id)
                    )
                )
                for block_id in second_ids
            }
        self.assertEqual(5, len(second_ids))
        self.assertEqual(first_ids[1], second_ids[1])
        # The first block is new, and has the take of the block it was written
        # in place of.
        for new_block, old_index in ((second_ids[0], 0),):
            self.assertEqual("completed", rows[new_block].status)
            self.assertEqual(1, len(takes_by_block[new_block]))
            self.assertEqual(take_ids[old_index], takes_by_block[new_block][0].parent_take_id)
            self.assertEqual(artifact_ids[old_index], takes_by_block[new_block][0].artifact_id)
        # The kept block has its own take alone.
        self.assertEqual(1, len(takes_by_block[second_ids[1]]))
        self.assertIsNone(takes_by_block[second_ids[1]][0].parent_take_id)
        self.assertEqual(artifact_ids[1], takes_by_block[second_ids[1]][0].artifact_id)
        # The edited block and the joined one need new audio.
        for new_block in (second_ids[2], second_ids[3]):
            self.assertEqual("ready", rows[new_block].status)
            self.assertEqual([], takes_by_block[new_block])
        # A removed block is not spoken, so it is neither reused nor missing.
        self.assertEqual([], takes_by_block[second_ids[4]])
        self.assertEqual(2, receipt["reused_audio_count"])
        self.assertEqual(2, receipt["new_audio_needed_count"])
        self.assertEqual(1, receipt["revisions_checked"])
        self.assertEqual(2, sum(receipt["reason_counts"].values()))
        self.assertEqual(1, receipt["reason_counts"]["synthesized_text_changed"])
        self.assertNotIn("target_has_take", receipt["reason_counts"])
        # Four pending blocks of five are too many to narrow the freeze to.
        self.assertEqual([None], recorded)

    def test_a_block_not_completed_cannot_give_its_audio(self):
        case = self._lineage_pair("The same words with another pause.")
        with self.database.session() as session:
            plan_blocks.block_by_id(session, case["first_ids"][0]).status = "ready"
        receipt = self._inherit_stored(case)
        self.assertEqual({"not_completed": 1}, receipt["reason_counts"])
        self.assertEqual(0, receipt["reused_audio_count"])
        self.assertEqual([], self._target_takes(case)[case["second_ids"][0]])

    def test_a_deleted_file_cannot_give_its_audio(self):
        case = self._lineage_pair("The same words with another pause.")
        case["paths"][0].unlink()
        receipt = self._inherit_stored(case)
        self.assertEqual({"audio_unavailable": 1}, receipt["reason_counts"])
        self.assertEqual(0, receipt["reused_audio_count"])
        self.assertEqual([], self._target_takes(case)[case["second_ids"][0]])

    def test_an_ambiguous_take_cannot_give_its_audio(self):
        case = self._lineage_pair("The same words with another pause.")
        with self.database.session() as session:
            session.add(
                m.AudioTake(
                    generation_segment_id=case["first_ids"][0],
                    kind="tts",
                    status="completed",
                    is_active=True,
                )
            )
        receipt = self._inherit_stored(case)
        self.assertEqual({"source_take_ambiguous": 1}, receipt["reason_counts"])
        self.assertEqual(0, receipt["reused_audio_count"])
        self.assertEqual([], self._target_takes(case)[case["second_ids"][0]])

    def test_another_tts_setting_cannot_give_its_audio(self):
        case = self._lineage_pair("The same words with another pause.")
        with self.database.session() as session:
            artifact = session.get(m.Artifact, case["artifact_ids"][0])
            artifact.metadata_json = {
                **artifact.metadata_json,
                IDENTITY_KEY: {
                    **artifact.metadata_json[IDENTITY_KEY],
                    "settings_hash": "different-model-or-delivery",
                },
            }
        receipt = self._inherit_stored(case)
        self.assertEqual({"generation_settings_changed": 1}, receipt["reason_counts"])
        self.assertEqual(0, receipt["reused_audio_count"])
        self.assertEqual([], self._target_takes(case)[case["second_ids"][0]])

    def test_rvc_refuses_the_call_with_its_lineage_pairs(self):
        case = self._lineage_pair(
            "The first block gets another pause.",
            extra_records=({"text": "The second block does not change."},),
        )
        with self.database.session() as session:
            snapshot = {
                **self._snapshot(session, case["session_id"]),
                "rvc": {"enabled": True},
            }
        receipt = self._inherit_stored(case, snapshot)
        # Only the kept block's own audio counts; the pair is not judged.
        self.assertEqual(1, receipt["reused_audio_count"])
        self.assertEqual(1, receipt["new_audio_needed_count"])
        self.assertEqual([], self._target_takes(case)[case["second_ids"][0]])

    def test_an_older_ancestor_still_serves_a_block_this_pass_refused(self):
        case = self._make_case(extra_ancestors=1, extra_takes=False)
        with self.database.session() as session:
            revision = session.get(m.GenerationPlanRevision, case["target_revision_id"])
            parent_ids = case["ancestor_segment_ids"][case["parent_revision_id"]]
            revision.operation_json = {
                "action": "prepare",
                "lineage": {
                    parent_id: [target_id]
                    for parent_id, target_id in zip(
                        parent_ids, case["target_segment_ids"], strict=True
                    )
                },
            }
        receipt = self._inherit(case)
        # The parent has no audio, so the walk reaches the grandparent.
        self.assertEqual(1, receipt["reused_audio_count"])
        self.assertEqual(1, receipt["reused_from_older_revisions"])
        self.assertEqual(2, receipt["revisions_checked"])
        self.assertEqual({}, receipt["reason_counts"])
        with self.database.session() as session:
            inherited = session.scalar(
                select(m.AudioTake).where(
                    m.AudioTake.generation_segment_id == case["target_segment_ids"][0]
                )
            )
            source_take = session.get(m.AudioTake, case["source_take_ids"][0])
            self.assertEqual(source_take.id, inherited.parent_take_id)

    def test_one_block_written_again_among_many_uses_the_narrowed_context(self):
        session_id = self._new_session("narrowed identity")
        records = [
            {"text": f"Narration record number {index} stays as it was."} for index in range(12)
        ]
        first, first_ids = self._store_records(session_id, records)
        with self.database.session() as session:
            snapshot, _ = self.services["workspace_settings"].resolve_in_session(
                session, session_id
            )
            audio_context = AudioIdentityContext(session, snapshot)
            ownership = resolve_artifact_ownership(session, session_id=session_id)
            take_ids = [
                self._stamp_take(
                    session,
                    session_id,
                    plan_blocks.block_by_id(session, block_id),
                    index,
                    audio_context=audio_context,
                    ownership=ownership,
                ).id
                for index, block_id in enumerate(first_ids)
            ]
        again = [dict(record) for record in records]
        again[5] = {**again[5], "paragraph_break_after": True}
        second, second_ids = self._store_records(session_id, again, force_new=True)
        new_block = next(block_id for block_id in second_ids if block_id not in first_ids)
        recorded = []
        real_context = AudioIdentityContext

        class RecordingContext(real_context):
            def __init__(self, *args, **kwargs):
                recorded.append(kwargs.get("_cast_segment_ids"))
                super().__init__(*args, **kwargs)

        with self.database.session() as session:
            with patch(
                "pandrator.web.plans.generation_audio_identity.AudioIdentityContext",
                RecordingContext,
            ):
                receipt = inherit_rebuilt_plan_audio(
                    session,
                    first,
                    second,
                    self._snapshot(session, session_id),
                )
            inherited = session.scalar(
                select(m.AudioTake).where(m.AudioTake.generation_segment_id == new_block)
            )
            status = plan_blocks.block_by_id(session, new_block).status
        self.assertEqual([[new_block]], recorded)
        self.assertEqual(12, receipt["reused_audio_count"])
        self.assertEqual(0, receipt["new_audio_needed_count"])
        self.assertEqual(1, receipt["revisions_checked"])
        self.assertEqual({}, receipt["reason_counts"])
        self.assertEqual("completed", status)
        self.assertEqual(take_ids[5], inherited.parent_take_id)


if __name__ == "__main__":
    unittest.main()
