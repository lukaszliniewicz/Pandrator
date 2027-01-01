import json
import tempfile
import unittest
from datetime import timedelta
from unittest.mock import Mock, patch

from sqlalchemy import select

from pandrator.web.accounts.auth import BootstrapTokenStore
from pandrator.web.api import create_app
from pandrator.web.artifacts.artifact_selection import choose_artifact
from pandrator.web.db.models import (
    Artifact,
    ArtifactEdge,
    DispatchBatch,
    DispatchRun,
    Document,
    DocumentRevision,
    MediaEditPlan,
    MediaEditPlanRevision,
    Segment,
    SegmentLineage,
    SessionStageSelection,
    SubtitleEvidence,
    TimedWord,
    utcnow,
)
from pandrator.web.dispatch import dispatch as dispatch_module
from pandrator.web.dispatch.dispatch import (
    DispatchError,
    DispatchRunService,
    _finalize_dispatch_values,
)
from pandrator.web.dispatch.dispatch_schemas import (
    DispatchBatchClaimResponse,
    DispatchBatchSubmitResponse,
)
from pandrator.web.settings.workspace_settings import WorkspaceSettingsService
from tests.web_test_support import prepare_web_test_data_root


class DispatchWebTests(unittest.TestCase):
    def test_publication_reads_cut_words_without_disclosing_them_to_model(self):
        session_id, source_id = self._source(texts=("Cut text.",))
        cut_id = self._stage_artifact(
            session_id,
            name="cut-words.srt",
            role="media_edit_subtitles",
            text="Cut text.",
            parent_id=source_id,
        )
        corrected_id = self._stage_artifact(
            session_id,
            name="corrected-words.srt",
            role="correction",
            text="Cut text.",
            parent_id=cut_id,
        )
        with self.extension["database"].session() as session:
            original = session.get(Artifact, source_id)
            cut = session.get(Artifact, cut_id)
            corrected = session.get(Artifact, corrected_id)
            session.add(
                TimedWord(
                    revision_id=original.metadata_json["revision_id"],
                    ordinal=0,
                    text="pre-cut",
                    start_ms=9000,
                    end_ms=9500,
                )
            )
            session.flush()
            self.assertEqual(([], None), DispatchRunService._timing_reference(session, corrected))
            cut_revision_id = cut.metadata_json["revision_id"]
            session.add(
                TimedWord(
                    revision_id=cut_revision_id,
                    ordinal=0,
                    text="TIMING_ONLY_SENTINEL",
                    start_ms=0,
                    end_ms=900,
                    speaker="A",
                )
            )
            session.flush()
            words, reference = DispatchRunService._timing_reference(session, corrected)
            self.assertEqual(0, words[0]["start_ms"])
            self.assertEqual(cut_revision_id, reference["revision_id"])
        run = self._create(session_id, source_artifact_id=corrected_id)
        claim = self._claim(run["id"], "internal-word-claim")
        self.assertNotIn("TIMING_ONLY_SENTINEL", json.dumps(claim))
        response = self.client.post(
            f"/api/v1/dispatch-batches/{claim['batch_id']}/submit",
            json={
                "lease_token": claim["lease_token"],
                "result": {"kind": "correction", "operations": []},
            },
            headers=self._headers("internal-word-submit"),
        )
        self.assertEqual(200, response.status_code, response.get_json())
        with self.extension["database"].session() as session:
            artifact = session.get(Artifact, response.get_json()["result_artifact_id"])
            reference = artifact.metadata_json["subtitle_boundary_timing_reference"]
        self.assertEqual(cut_revision_id, reference["revision_id"])
        self.assertTrue(reference["word_matching_enabled"])
        self.assertFalse(DispatchRunService._same_timing_language("de", "en"))
        self.assertTrue(DispatchRunService._same_timing_language("English", "en-US"))

    def test_timing_reference_refuses_foreign_or_mismatched_parent_revision(self):
        session_id, source_id = self._source(texts=("Local.",))
        other_session_id, other_id = self._source(texts=("Foreign.",))
        with self.extension["database"].session() as session:
            other = session.get(Artifact, other_id)
            source = session.get(Artifact, source_id)
            session.add(
                TimedWord(
                    revision_id=other.metadata_json["revision_id"],
                    ordinal=0,
                    text="foreign-secret",
                    start_ms=0,
                    end_ms=900,
                )
            )
            session.add(ArtifactEdge(parent_artifact_id=other_id, child_artifact_id=source_id))
            session.flush()
            self.assertNotEqual(session_id, other_session_id)
            self.assertEqual(([], None), DispatchRunService._timing_reference(session, source))
            source.metadata_json = {
                **source.metadata_json,
                "source_artifact_id": other_id,
                "source_revision_id": "mismatched-revision",
            }
            self.assertEqual(([], None), DispatchRunService._timing_reference(session, source))

    def test_display_reflow_repairs_inherited_tail_and_same_speaker_overlap(self):
        values = [
            {
                "start_ms": 0,
                "end_ms": 6000,
                "text": "Hopefully we have a future together, but we must work for",
                "speaker": "A",
            },
            {"start_ms": 6080, "end_ms": 6439, "text": "it.", "speaker": "A"},
            {"start_ms": 6200, "end_ms": 9400, "text": "That is our shared task.", "speaker": "A"},
        ]
        result, _ = _finalize_dispatch_values(
            values,
            {
                "subtitle_max_chars_per_line": 60,
                "subtitle_max_lines": 2,
                "subtitle_max_duration_ms": 12000,
            },
        )
        self.assertEqual(
            " ".join(v["text"] for v in values).split(), " ".join(v["text"] for v in result).split()
        )
        self.assertTrue(all(v["end_ms"] - v["start_ms"] >= 833 for v in result))
        self.assertTrue(
            all(a["end_ms"] <= b["start_ms"] for a, b in zip(result, result[1:], strict=False))
        )
        self.assertEqual(0, result[0]["start_ms"])
        self.assertEqual(9400, result[-1]["end_ms"])

    def test_display_reflow_respects_speakers_pauses_and_review_boundaries(self):
        values = [
            {"start_ms": 0, "end_ms": 240, "text": "Yes.", "speaker": "A"},
            {"start_ms": 320, "end_ms": 560, "text": "No.", "speaker": "B"},
            {
                "start_ms": 640,
                "end_ms": 900,
                "text": "Name?",
                "speaker": "B",
                "review_state": "uncertain",
                "review_note": "Check it",
                "evidence_ids": ["e1"],
                "uncertain_source_cue_ids": [3],
            },
            {"start_ms": 3000, "end_ms": 4000, "text": "Later.", "speaker": "B"},
        ]
        result, _ = _finalize_dispatch_values(values, {})
        self.assertEqual(["Yes.", "No.", "Name?", "Later."], [v["text"] for v in result])
        self.assertEqual([0, 320, 640, 3000], [v["start_ms"] for v in result])
        self.assertEqual(["e1"], result[2]["evidence_ids"])
        self.assertNotIn("evidence_ids", result[1])
        self.assertLessEqual(result[2]["end_ms"], 1800)

    def test_no_edit_correction_preserves_source_review_metadata(self):
        session_id, source_id = self._source(texts=("Unclear.", "Bewegung: Eduard Baltzer."))
        metadata = {
            "review_state": "uncertain",
            "review_note": "Source name unclear",
            "evidence_ids": ["original-evidence"],
            "uncertain_source_cue_ids": [143],
        }
        with self.extension["database"].session() as session:
            artifact = session.get(Artifact, source_id)
            segment = session.scalar(
                select(Segment).where(
                    Segment.revision_id == artifact.metadata_json["revision_id"],
                    Segment.ordinal == 0,
                )
            )
            segment.metadata_json = metadata
            # A translated/materialized cue has canonical text and a separate
            # speaker field; unlike raw SRT import it needs no label inference.
            canonical = session.scalar(
                select(Segment).where(
                    Segment.revision_id == artifact.metadata_json["revision_id"],
                    Segment.ordinal == 1,
                )
            )
            canonical.text = "Bewegung: Eduard Baltzer."
            canonical.speaker = "Pascal Schilling"
        run = self._create(session_id, source_artifact_id=source_id)
        claim = self._claim(run["id"], "review-retention-claim")
        response = self.client.post(
            f"/api/v1/dispatch-batches/{claim['batch_id']}/submit",
            json={
                "lease_token": claim["lease_token"],
                "result": {"kind": "correction", "operations": []},
            },
            headers=self._headers("review-retention-submit"),
        )
        self.assertEqual(200, response.status_code, response.get_json())
        with self.extension["database"].session() as session:
            persisted = session.get(DispatchRun, run["id"])
            segments = list(
                session.scalars(
                    select(Segment)
                    .where(
                        Segment.revision_id == persisted.result_revision_id,
                    )
                    .order_by(Segment.ordinal)
                )
            )
        self.assertEqual(metadata, segments[0].metadata_json)
        self.assertEqual("clear", segments[1].metadata_json["review_state"])
        self.assertEqual("Bewegung: Eduard Baltzer.", segments[1].text)

        followup = self._create(session_id, source_artifact_id=persisted.result_artifact_id)
        followup_claim = self._claim(followup["id"], "review-retention-followup-claim")
        response = self.client.post(
            f"/api/v1/dispatch-batches/{followup_claim['batch_id']}/submit",
            json={
                "lease_token": followup_claim["lease_token"],
                "result": {"kind": "correction", "operations": []},
            },
            headers=self._headers("review-retention-followup-submit"),
        )
        self.assertEqual(200, response.status_code, response.get_json())
        with self.extension["database"].session() as session:
            rerun = session.get(DispatchRun, followup["id"])
            refined = list(
                session.scalars(
                    select(Segment)
                    .where(
                        Segment.revision_id == rerun.result_revision_id,
                    )
                    .order_by(Segment.ordinal)
                )
            )
            self.assertEqual("correction", rerun.output_role)
            self.assertEqual(persisted.result_artifact_id, rerun.source_artifact_id)
        self.assertEqual([s.text for s in segments], [s.text for s in refined])
        self.assertEqual(metadata, refined[0].metadata_json)
        self.assertEqual("clear", refined[1].metadata_json["review_state"])

    def test_finalization_preserves_text_overlap_and_uncertainty(self):
        text = "This is a longer contribution that must become several readable cues. " * 3
        values = [
            {
                "start_ms": 0,
                "end_ms": 12000,
                "text": text,
                "speaker": "A",
                "review_state": "uncertain",
                "review_note": "Check the name",
                "evidence_ids": ["evidence-1"],
                "uncertain_source_cue_ids": [1],
            },
            {"start_ms": 1000, "end_ms": 2200, "text": "Yes.", "speaker": "B"},
        ]
        result, _ = _finalize_dispatch_values(
            values,
            {
                "subtitle_max_chars_per_line": 30,
                "subtitle_max_lines": 2,
            },
        )
        speaker_a = [item for item in result if item["speaker"] == "A"]
        self.assertGreater(len(speaker_a), 1)
        self.assertEqual(text.split(), " ".join(item["text"] for item in speaker_a).split())
        self.assertEqual([0, 1000], [item["start_ms"] for item in result[:2]])
        self.assertGreater(speaker_a[0]["end_ms"], 1000)
        for item in speaker_a:
            self.assertLessEqual(item["end_ms"], 12000)
            self.assertLessEqual(len(item["text"].splitlines()), 2)
            self.assertTrue(all(len(line) <= 30 for line in item["text"].splitlines()))
            self.assertEqual("uncertain", item["review_state"])
            self.assertEqual(["evidence-1"], item["evidence_ids"])
            self.assertEqual([1], item["uncertain_source_cue_ids"])

    def test_new_dispatch_publishes_using_frozen_subtitle_settings(self):
        text = "A carefully translated sentence needs enough room for its complete meaning. " * 2
        for kind in ("correction", "translation"):
            with self.subTest(kind=kind):
                session_id, source_id = self._source(target_language="de", texts=("Source.",))
                settings = WorkspaceSettingsService(self.extension["database"])
                settings.update(
                    session_id, "subtitles", 0, {"max_chars_per_line": 30, "max_lines": 2}
                )
                run = self._create(session_id, kind=kind, source_artifact_id=source_id)
                settings.update(
                    session_id, "subtitles", 1, {"max_chars_per_line": 100, "max_lines": 3}
                )
                claim = self._claim(run["id"], f"finalization-claim-{kind}")
                result = (
                    {
                        "kind": kind,
                        "operations": [{"action": "edit", "cue_ids": [1], "texts": [text]}],
                    }
                    if kind == "correction"
                    else {"kind": kind, "translations": [{"cue_id": 1, "text": text}]}
                )
                response = self.client.post(
                    f"/api/v1/dispatch-batches/{claim['batch_id']}/submit",
                    json={"lease_token": claim["lease_token"], "result": result},
                    headers=self._headers(f"finalization-submit-{kind}"),
                )
                self.assertEqual(200, response.status_code, response.get_json())
                with self.extension["database"].session() as db:
                    saved_run = db.get(DispatchRun, run["id"])
                    artifact = db.get(Artifact, saved_run.result_artifact_id)
                    cues = list(
                        db.scalars(
                            select(Segment)
                            .where(Segment.revision_id == saved_run.result_revision_id)
                            .order_by(Segment.ordinal)
                        )
                    )
                    self.assertGreater(len(cues), 1)
                    self.assertEqual(text.split(), " ".join(cue.text for cue in cues).split())
                    self.assertEqual(
                        30,
                        artifact.metadata_json["subtitle_finalization"][
                            "subtitle_max_chars_per_line"
                        ],
                    )
                    self.assertTrue(all(cue.end_ms <= 1000 for cue in cues))
                    self.assertTrue(
                        all(len(line) <= 30 for cue in cues for line in cue.text.splitlines())
                    )

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        prepare_web_test_data_root(self.temporary.name)
        bootstrap = BootstrapTokenStore()
        self.app = create_app(
            data_root=self.temporary.name,
            testing=True,
            bootstrap_tokens=bootstrap,
            background_maintenance=False,
        )
        self.client = self.app.test_client()
        token = bootstrap.issue()
        self.csrf = self.client.post("/api/v1/auth/bootstrap", json={"token": token}).get_json()[
            "csrf_token"
        ]
        self.extension = self.app.extensions["pandrator"]

    def tearDown(self):
        self.extension["database"].dispose()
        self.temporary.cleanup()

    def _source(
        self,
        *,
        target_language: str | None = None,
        texts: tuple[str, ...] = ("Hello world.", "Goodbye."),
    ):
        session = self.extension["sessions"].create(
            "Dispatch",
            workflow_kind="subtitles",
            source_language="en",
            target_language=target_language,
        )
        directory = self.extension["paths"].sessions / session.storage_key
        directory.mkdir(parents=True, exist_ok=True)
        source_path = directory / "source.srt"
        source_path.write_text(
            "\n".join(
                f"{index}\n00:00:{index - 1:02d},000 --> 00:00:{index:02d},000\n{text}\n"
                for index, text in enumerate(texts, start=1)
            ),
            encoding="utf-8",
        )
        artifact = self.extension["artifacts"].register(
            source_path,
            kind="srt",
            role="transcription",
            session_id=session.id,
        )
        self.extension["workflow_handlers"].subtitles.store_srt_document(
            session.id,
            artifact,
            "transcription",
            language="en",
        )
        return session.id, artifact.id

    def _stage_artifact(
        self,
        session_id: str,
        *,
        name: str,
        role: str,
        text: str,
        parent_id: str,
        language: str = "en",
    ) -> str:
        directory = (
            self.extension["paths"].sessions
            / self.extension["sessions"].get(session_id).storage_key
        )
        path = directory / name
        path.write_text(
            f"1\n00:00:00,000 --> 00:00:01,000\n{text}\n",
            encoding="utf-8",
        )
        artifact = self.extension["artifacts"].register(
            path,
            kind="srt",
            role=role,
            session_id=session_id,
            parent_ids=[parent_id],
        )
        self.extension["workflow_handlers"].subtitles.store_srt_document(
            session_id,
            artifact,
            role,
            language=language,
        )
        return artifact.id

    def _headers(self, key: str | None = None):
        headers = {"X-CSRF-Token": self.csrf}
        if key:
            headers["Idempotency-Key"] = key
        return headers

    def _create(self, session_id, **overrides):
        body = {"kind": "correction", **overrides}
        response = self.client.post(
            f"/api/v1/sessions/{session_id}/dispatch-runs",
            json=body,
            headers=self._headers(),
        )
        self.assertEqual(201, response.status_code, response.get_json())
        return response.get_json()

    def test_startup_cancels_unfinished_pre_0_10_dispatch_runs_with_a_message(self):
        from pandrator.web.startup import StartupMaintenance

        session_id, source_id = self._source()
        created = self._create(session_id, source_artifact_id=source_id)
        claimed = self._claim(created["id"])
        with self.extension["database"].immediate_session() as session:
            run = session.get(DispatchRun, created["id"])
            assert run is not None
            settings = dict(run.settings_json or {})
            settings.pop("_logical_passages_version")
            run.settings_json = settings
        uploads = Mock()
        uploads.cleanup_expired.return_value = 0
        result = StartupMaintenance(
            self.extension["database"], self.extension["paths"], uploads, Mock()
        ).run()
        self.assertEqual(1, result["unfinished_dispatch_runs"])
        with self.extension["database"].session() as session:
            run = session.get(DispatchRun, created["id"])
            assert run is not None
            self.assertEqual("cancelled", run.status)
            self.assertEqual("run_incompatible", run.error_code)
            self.assertIn("Start it again", run.error_message)
            batch = session.get(DispatchBatch, claimed["batch_id"])
            assert batch is not None
            self.assertEqual(("cancelled", None), (batch.status, batch.lease_token))

    def _reviewed_media_edit(self, session_id: str, *, reviewed: bool = True) -> None:
        with self.extension["database"].session() as session:
            transcription = session.scalar(
                select(Artifact)
                .where(
                    Artifact.session_id == session_id,
                    Artifact.role == "transcription",
                )
                .order_by(Artifact.created_at.desc(), Artifact.id.desc())
            )
            plan = MediaEditPlan(session_id=session_id)
            session.add(plan)
            session.flush()
            revision = MediaEditPlanRevision(
                plan_id=plan.id,
                revision_number=1,
                content_hash="reviewed-edit-hash",
                source_media_artifact_id=transcription.id,
                editorial_transcript_artifact_id=transcription.id,
                duration_ms=2000,
                reviewed=reviewed,
            )
            session.add(revision)
            session.flush()
            plan.active_revision_id = revision.id

    def test_correction_on_the_pre_edit_timeline_warns_and_names_the_edited_subtitles(self):
        session_id, transcription_id = self._source()
        media_edit_id = self._stage_artifact(
            session_id,
            name="reviewed-edit.srt",
            role="media_edit_subtitles",
            text="Edited source.",
            parent_id=transcription_id,
        )
        self._reviewed_media_edit(session_id)

        run = self._create(session_id, source_artifact_id=transcription_id)

        self.assertEqual(1, len(run["warnings"]))
        self.assertIn("pre-edit timeline", run["warnings"][0])
        self.assertIn(
            f"source_artifact_id={media_edit_id} (media_edit_subtitles)",
            run["warnings"][0],
        )

    def test_correction_on_the_pre_edit_timeline_warns_to_render_first(self):
        session_id, transcription_id = self._source()
        self._reviewed_media_edit(session_id)

        run = self._create(session_id, source_artifact_id=transcription_id)

        self.assertEqual(1, len(run["warnings"]))
        self.assertIn("Render the reviewed edit first", run["warnings"][0])
        self.assertIn("media_edit_subtitles", run["warnings"][0])

    def test_correction_on_the_edited_timeline_has_no_warning(self):
        session_id, transcription_id = self._source()
        media_edit_id = self._stage_artifact(
            session_id,
            name="edited.srt",
            role="media_edit_subtitles",
            text="Edited source.",
            parent_id=transcription_id,
        )
        self._reviewed_media_edit(session_id)

        on_edit = self._create(session_id, source_artifact_id=media_edit_id)
        self.assertEqual([], on_edit["warnings"])
        derived_id = self._stage_artifact(
            session_id,
            name="edited-correction.srt",
            role="correction",
            text="Corrected edit.",
            parent_id=media_edit_id,
        )
        derived = self._create(session_id, source_artifact_id=derived_id)
        self.assertEqual([], derived["warnings"])

    def test_unreviewed_or_missing_media_edit_has_no_warning(self):
        session_id, transcription_id = self._source()
        self._reviewed_media_edit(session_id, reviewed=False)
        unreviewed = self._create(session_id, source_artifact_id=transcription_id)
        self.assertEqual([], unreviewed["warnings"])

        plain_session_id, plain_transcription_id = self._source()
        plain = self._create(plain_session_id, source_artifact_id=plain_transcription_id)
        self.assertEqual([], plain["warnings"])

    def test_translation_on_the_pre_edit_timeline_warns_and_on_the_edit_does_not(self):
        session_id, transcription_id = self._source(target_language="pl")
        media_edit_id = self._stage_artifact(
            session_id,
            name="translation-edit.srt",
            role="media_edit_subtitles",
            text="Edited source.",
            parent_id=transcription_id,
        )
        self._reviewed_media_edit(session_id)

        pre_edit = self._create(
            session_id,
            kind="translation",
            target_language="pl",
            source_artifact_id=transcription_id,
        )
        self.assertEqual(1, len(pre_edit["warnings"]))
        self.assertIn(
            f"source_artifact_id={media_edit_id} (media_edit_subtitles)",
            pre_edit["warnings"][0],
        )
        on_edit = self._create(
            session_id,
            kind="translation",
            target_language="pl",
            source_artifact_id=media_edit_id,
        )
        self.assertEqual([], on_edit["warnings"])

    def test_default_correction_prefers_media_edit_subtitles_over_transcription(self):
        session_id, transcription_id = self._source()
        media_edit_id = self._stage_artifact(
            session_id,
            name="media-edit.srt",
            role="media_edit_subtitles",
            text="Edited source.",
            parent_id=transcription_id,
        )

        run = self._create(session_id)

        self.assertEqual(media_edit_id, run["source_artifact_id"])

    def test_default_translation_prefers_correction_then_media_edit_then_transcription(self):
        session_id, transcription_id = self._source(target_language="pl")
        media_edit_id = self._stage_artifact(
            session_id,
            name="media-edit-translation-priority.srt",
            role="media_edit_subtitles",
            text="Edited source.",
            parent_id=transcription_id,
        )
        correction_id = self._stage_artifact(
            session_id,
            name="correction.srt",
            role="correction",
            text="Corrected source.",
            parent_id=media_edit_id,
        )

        run = self._create(session_id, kind="translation")

        self.assertEqual(correction_id, run["source_artifact_id"])

    def test_media_edit_subtitles_is_valid_explicit_source_for_correction_and_translation(self):
        session_id, transcription_id = self._source(target_language="pl")
        media_edit_id = self._stage_artifact(
            session_id,
            name="media-edit-explicit.srt",
            role="media_edit_subtitles",
            text="Edited source.",
            parent_id=transcription_id,
        )

        correction = self._create(
            session_id,
            source_artifact_id=media_edit_id,
        )
        translation = self._create(
            session_id,
            kind="translation",
            source_artifact_id=media_edit_id,
        )

        self.assertEqual(media_edit_id, correction["source_artifact_id"])
        self.assertEqual(media_edit_id, translation["source_artifact_id"])

    def _claim(self, run_id, key="claim-key-123"):
        response = self.client.post(
            f"/api/v1/dispatch-runs/{run_id}/claim",
            json={},
            headers=self._headers(key),
        )
        self.assertEqual(200, response.status_code, response.get_json())
        return response.get_json()

    def _submit_correction(self, claim, key, *, suffix="!", context_delta=None):
        cue = claim["batch"]["cues"][0]
        body = {
            "lease_token": claim["lease_token"],
            "result": {
                "kind": "correction",
                "operations": [
                    {
                        "action": "edit",
                        "cue_ids": [cue["cue_id"]],
                        "texts": [cue["text"] + suffix],
                    }
                ],
            },
        }
        if context_delta is not None:
            body["context_delta"] = context_delta
        return self.client.post(
            f"/api/v1/dispatch-batches/{claim['batch_id']}/submit",
            json=body,
            headers=self._headers(key),
        )

    def test_pending_evidence_is_a_state_conflict_that_frees_the_idempotency_key(self):
        session_id, source_id = self._source()
        with self.extension["database"].session() as session:
            source = session.get(Artifact, source_id)
            revision_id = str(source.metadata_json["revision_id"])
            segment = session.scalar(
                select(Segment).where(
                    Segment.revision_id == revision_id,
                    Segment.ordinal == 0,
                )
            )
            session.add(
                SubtitleEvidence(
                    id="evidence-pending-1",
                    session_id=session_id,
                    source_artifact_id=source_id,
                    source_revision_id=revision_id,
                    source_segment_id=segment.id,
                    cue_id=1,
                    start_ms=int(segment.start_ms),
                    end_ms=int(segment.end_ms),
                    clip_start_ms=0,
                    clip_end_ms=int(segment.end_ms) + 2_000,
                    reason="Confirm the title.",
                    routes_json=["whisper"],
                    audio_model_ids_json=[],
                    status="running",
                    candidates_json=[],
                    resolution_json={},
                )
            )
        run = self._create(session_id, source_artifact_id=source_id)
        claim = self._claim(run["id"], "pending-evidence-claim")
        uncertain = {
            "lease_token": claim["lease_token"],
            "result": {
                "kind": "correction",
                "operations": [],
                "uncertainties": [
                    {
                        "cue_id": 1,
                        "reason": "The name is not back from the listen yet.",
                        "evidence_ids": ["evidence-pending-1"],
                    }
                ],
            },
        }
        rejected = self.client.post(
            f"/api/v1/dispatch-batches/{claim['batch_id']}/submit",
            json=uncertain,
            headers=self._headers("pending-evidence-submit"),
        )
        self.assertEqual(409, rejected.status_code, rejected.get_json())
        error = rejected.get_json()["error"]
        self.assertEqual("evidence_pending", error["code"])
        self.assertEqual(
            "Correction uncertainty 1 references evidence that is still running. "
            "Wait for it with pandrator_get_subtitle_evidence, or submit the uncertainty "
            "without evidence_ids.",
            error["message"],
        )
        accepted = self.client.post(
            f"/api/v1/dispatch-batches/{claim['batch_id']}/submit",
            json={
                **uncertain,
                "result": {
                    **uncertain["result"],
                    "uncertainties": [
                        {
                            "cue_id": 1,
                            "reason": "The name is not back from the listen yet.",
                        }
                    ],
                },
            },
            headers=self._headers("pending-evidence-submit"),
        )
        self.assertIn(accepted.status_code, {200, 202}, accepted.get_json())
        self.assertNotEqual("true", accepted.headers.get("Idempotency-Replayed"))

    def test_correction_end_to_end_and_redacted_metadata(self):
        session_id, source_id = self._source()
        run = self._create(session_id, source_artifact_id=source_id)
        self.assertEqual("correction", run["output_role"])
        claim = self._claim(run["id"])
        DispatchBatchClaimResponse.model_validate(claim)
        self.assertNotIn("source_text", claim)
        self.assertNotIn("prompt", claim)
        self.assertEqual(1, claim["batch_ordinal"])
        self.assertEqual("correction", claim["task"]["kind"])
        self.assertEqual("correction", claim["task"]["output_role"])
        self.assertEqual(
            ["Hello world.", "Goodbye."],
            [cue["text"] for cue in claim["batch"]["cues"]],
        )
        self.assertEqual(
            [1, 2],
            claim["batch"]["valid_cue_ids"],
        )
        submit = self.client.post(
            f"/api/v1/dispatch-batches/{claim['batch_id']}/submit",
            json={
                "lease_token": claim["lease_token"],
                "result": {
                    "kind": "correction",
                    "operations": [
                        {"action": "edit", "cue_ids": [1], "texts": ["Hello!"]},
                        {"action": "edit", "cue_ids": [2], "texts": ["Bye!"]},
                    ],
                },
            },
            headers=self._headers("submit-key-123"),
        )
        self.assertEqual(200, submit.status_code, submit.get_json())
        DispatchBatchSubmitResponse.model_validate(submit.get_json())
        self.assertEqual("completed", submit.get_json()["run_status"])
        fetched = self.client.get(f"/api/v1/dispatch-runs/{run['id']}")
        self.assertEqual(200, fetched.status_code)
        serialized = fetched.get_data(as_text=True)
        self.assertNotIn("input_json", serialized)
        self.assertNotIn("normalized_output_json", serialized)
        self.assertNotIn("lease_token", serialized)

    def test_completed_translation_registers_dispatch_settings_fingerprint(self):
        session_id, source_id = self._source(target_language="pl")
        run = self._create(
            session_id,
            kind="translation",
            source_artifact_id=source_id,
        )
        claim = self._claim(run["id"], "translation-fingerprint-claim")
        response = self.client.post(
            f"/api/v1/dispatch-batches/{claim['batch_id']}/submit",
            json={
                "lease_token": claim["lease_token"],
                "result": {
                    "kind": "translation",
                    "translations": [
                        {"cue_id": cue["cue_id"], "text": f"PL {cue['cue_id']}"}
                        for cue in claim["batch"]["cues"]
                    ],
                },
            },
            headers=self._headers("translation-fingerprint-submit"),
        )
        self.assertEqual(200, response.status_code, response.get_json())
        payload = response.get_json()
        self.assertTrue(payload["finalized"])
        with self.extension["database"].session() as session:
            artifact = session.get(Artifact, payload["result_artifact_id"])
            self.assertEqual(
                {
                    "executor": "dispatch",
                    "dispatch_kind": "translation",
                    "target_language": "pl",
                },
                artifact.metadata_json["settings_fingerprint"],
            )

    def test_correction_can_escalate_and_materialize_a_reviewable_uncertainty(self):
        session_id, source_id = self._source(
            texts=("Culture. Yes.", "We elected two co-chairs."),
        )
        provider = self.client.post(
            "/api/v1/providers",
            json={"provider_key": "gemini", "label": "Configured Gemini"},
            headers=self._headers(),
        ).get_json()
        audio_model = self.client.post(
            f"/api/v1/providers/{provider['id']}/models",
            json={
                "model_id": "gemini-audio-checker",
                "is_active": True,
                "input_modalities": ["text", "audio"],
            },
            headers=self._headers(),
        ).get_json()
        with self.extension["database"].session() as session:
            source = session.get(Artifact, source_id)
            revision_id = str(source.metadata_json["revision_id"])
            segment = session.scalar(
                select(Segment).where(
                    Segment.revision_id == revision_id,
                    Segment.ordinal == 0,
                )
            )
            session.add(
                SubtitleEvidence(
                    id="evidence-request-1",
                    session_id=session_id,
                    source_artifact_id=source_id,
                    source_revision_id=revision_id,
                    source_segment_id=segment.id,
                    cue_id=1,
                    start_ms=int(segment.start_ms),
                    end_ms=int(segment.end_ms),
                    clip_start_ms=0,
                    clip_end_ms=int(segment.end_ms) + 2_000,
                    reason="Confirm the title.",
                    routes_json=["whisper", "moss"],
                    audio_model_ids_json=[],
                    status="completed",
                    candidates_json=[],
                    resolution_json={},
                )
            )
        run = self._create(session_id, source_artifact_id=source_id)
        claim = self._claim(run["id"], "quality-claim-key")
        self.assertEqual(session_id, claim["task"]["session_id"])
        self.assertEqual(source_id, claim["task"]["source_artifact_id"])
        self.assertTrue(claim["task"]["quality_policy"]["deletion_allowed"])
        self.assertEqual(
            "pandrator_request_subtitle_evidence",
            claim["task"]["quality_policy"]["evidence_tool"],
        )
        self.assertIn("audio_llm", claim["task"]["quality_policy"]["available_routes"])
        self.assertEqual(
            [
                {
                    "id": audio_model["id"],
                    "model_id": "gemini-audio-checker",
                    "provider": "Configured Gemini",
                    "input_modality_status": "declared",
                    "timing_kind": "bounded_clip",
                }
            ],
            claim["task"]["quality_policy"]["audio_witness_models"],
        )
        self.assertIn(
            "do not use it as a timing authority",
            claim["task"]["quality_policy"]["audio_witness_policy"],
        )
        self.assertIn("Deletion is an ordinary editorial action", claim["task"]["instructions"])

        response = self.client.post(
            f"/api/v1/dispatch-batches/{claim['batch_id']}/submit",
            json={
                "lease_token": claim["lease_token"],
                "result": {
                    "kind": "correction",
                    "operations": [],
                    "uncertainties": [
                        {
                            "cue_id": 1,
                            "reason": "Whisper and MOSS disagree on the title.",
                            "evidence_ids": ["evidence-request-1"],
                        }
                    ],
                },
            },
            headers=self._headers("quality-submit-key"),
        )
        self.assertEqual(200, response.status_code, response.get_json())
        result_artifact_id = response.get_json()["result_artifact_id"]
        with self.extension["database"].session() as session:
            artifact = session.get(Artifact, result_artifact_id)
            revision = session.get(DocumentRevision, artifact.metadata_json["revision_id"])
            segments = list(
                session.scalars(
                    select(Segment)
                    .where(Segment.revision_id == revision.id)
                    .order_by(Segment.ordinal)
                ).all()
            )
        self.assertEqual(1, artifact.metadata_json["uncertain_segment_count"])
        self.assertEqual("uncertain", segments[0].metadata_json["review_state"])
        self.assertEqual(["evidence-request-1"], segments[0].metadata_json["evidence_ids"])
        self.assertEqual("clear", segments[1].metadata_json["review_state"])

        second_run = self._create(session_id, source_artifact_id=source_id)
        second_claim = self._claim(second_run["id"], "delete-uncertain-claim")
        invalid = self.client.post(
            f"/api/v1/dispatch-batches/{second_claim['batch_id']}/submit",
            json={
                "lease_token": second_claim["lease_token"],
                "result": {
                    "kind": "correction",
                    "operations": [{"action": "delete", "cue_ids": [1], "texts": []}],
                    "uncertainties": [{"cue_id": 1, "reason": "Cannot be both states."}],
                },
            },
            headers=self._headers("delete-uncertain-submit"),
        )
        self.assertEqual(422, invalid.status_code, invalid.get_json())

    def test_translation_preserves_correction_review_metadata_when_finalizer_splits(self):
        session_id, source_id = self._source(
            target_language="de",
            texts=("Culture. Yes.", "We elected two co-chairs."),
        )
        with self.extension["database"].session() as session:
            source = session.get(Artifact, source_id)
            revision_id = str(source.metadata_json["revision_id"])
            segment = session.scalar(
                select(Segment).where(
                    Segment.revision_id == revision_id,
                    Segment.ordinal == 0,
                )
            )
            session.add(
                SubtitleEvidence(
                    id="evidence-translation-propagation",
                    session_id=session_id,
                    source_artifact_id=source_id,
                    source_revision_id=revision_id,
                    source_segment_id=segment.id,
                    cue_id=1,
                    start_ms=int(segment.start_ms),
                    end_ms=int(segment.end_ms),
                    clip_start_ms=0,
                    clip_end_ms=int(segment.end_ms) + 2_000,
                    reason="Confirm the title.",
                    routes_json=["whisper", "moss"],
                    audio_model_ids_json=[],
                    status="completed",
                    candidates_json=[],
                    resolution_json={},
                )
            )

        correction_run = self._create(session_id, source_artifact_id=source_id)
        correction_claim = self._claim(
            correction_run["id"], "translation-propagation-correction-claim"
        )
        correction_submit = self.client.post(
            f"/api/v1/dispatch-batches/{correction_claim['batch_id']}/submit",
            json={
                "lease_token": correction_claim["lease_token"],
                "result": {
                    "kind": "correction",
                    "operations": [],
                    "uncertainties": [
                        {
                            "cue_id": 1,
                            "reason": "Whisper and MOSS disagree on the title.",
                            "evidence_ids": ["evidence-translation-propagation"],
                        }
                    ],
                },
            },
            headers=self._headers("translation-propagation-correction-submit"),
        )
        self.assertEqual(200, correction_submit.status_code, correction_submit.get_json())
        correction_artifact_id = correction_submit.get_json()["result_artifact_id"]

        WorkspaceSettingsService(self.extension["database"]).update(
            session_id,
            "subtitles",
            0,
            {"max_chars_per_line": 20, "max_lines": 1},
        )
        translation_run = self._create(
            session_id,
            kind="translation",
            source_artifact_id=correction_artifact_id,
        )
        translation_claim = self._claim(
            translation_run["id"], "translation-propagation-translation-claim"
        )
        translation_text = (
            "This deliberately long translation must be split into several final cues."
        )
        translation_submit = self.client.post(
            f"/api/v1/dispatch-batches/{translation_claim['batch_id']}/submit",
            json={
                "lease_token": translation_claim["lease_token"],
                "result": {
                    "kind": "translation",
                    "translations": [
                        {"cue_id": 1, "text": translation_text},
                        {"cue_id": 2, "text": "Fine."},
                    ],
                },
            },
            headers=self._headers("translation-propagation-translation-submit"),
        )
        self.assertEqual(200, translation_submit.status_code, translation_submit.get_json())

        with self.extension["database"].session() as session:
            run = session.get(DispatchRun, translation_run["id"])
            segments = list(
                session.scalars(
                    select(Segment)
                    .where(Segment.revision_id == run.result_revision_id)
                    .order_by(Segment.ordinal)
                ).all()
            )
        flagged = [segment for segment in segments if segment.start_ms < 1000]
        clean = [segment for segment in segments if segment.start_ms >= 1000]
        self.assertGreater(len(flagged), 1)
        self.assertEqual(
            translation_text.split(), " ".join(segment.text for segment in flagged).split()
        )
        self.assertEqual("uncertain", flagged[0].metadata_json["review_state"])
        for segment in flagged:
            self.assertEqual(
                "Whisper and MOSS disagree on the title.",
                segment.metadata_json["review_note"],
            )
            self.assertEqual(
                ["evidence-translation-propagation"],
                segment.metadata_json["evidence_ids"],
            )
            self.assertEqual([1], segment.metadata_json["uncertain_source_cue_ids"])
        self.assertEqual(["Fine."], [segment.text for segment in clean])
        self.assertEqual("clear", clean[0].metadata_json["review_state"])
        self.assertEqual("", clean[0].metadata_json["review_note"])
        self.assertEqual([], clean[0].metadata_json["evidence_ids"])
        self.assertEqual([], clean[0].metadata_json["uncertain_source_cue_ids"])

    def test_correction_of_translation_appends_a_translation_revision(self):
        session_id, transcription_id = self._source(target_language="de")
        translation_id = self._stage_artifact(
            session_id,
            name="translation-de.srt",
            role="translation",
            text="Das wichtig ist,",
            parent_id=transcription_id,
            language="de",
        )
        with self.extension["database"].session() as session:
            source_artifact = session.get(Artifact, translation_id)
            source_revision_id = source_artifact.metadata_json["revision_id"]
            source_revision = session.get(DocumentRevision, source_revision_id)
            source_document_id = source_revision.document_id
            source_revision_number = source_revision.revision_number

        run = self._create(
            session_id,
            source_artifact_id=translation_id,
            no_remove_subtitles=True,
        )
        self.assertEqual("correction", run["kind"])
        self.assertEqual("translation", run["output_role"])
        self.assertEqual("de", run["source_language"])
        self.assertIsNone(run["target_language"])

        claim = self._claim(run["id"], "translation-correction-claim")
        DispatchBatchClaimResponse.model_validate(claim)
        self.assertEqual("correction", claim["task"]["kind"])
        self.assertEqual("translation", claim["task"]["output_role"])
        self.assertEqual("de", claim["task"]["source_language"])
        self.assertIsNone(claim["task"]["target_language"])
        self.assertEqual("Das wichtig ist,", claim["batch"]["cues"][0]["text"])

        response = self.client.post(
            f"/api/v1/dispatch-batches/{claim['batch_id']}/submit",
            json={
                "lease_token": claim["lease_token"],
                "result": {
                    "kind": "correction",
                    "operations": [
                        {
                            "action": "edit",
                            "cue_ids": [1],
                            "texts": ["Das ist wichtig."],
                        }
                    ],
                },
            },
            headers=self._headers("translation-correction-submit"),
        )
        self.assertEqual(200, response.status_code, response.get_json())
        payload = response.get_json()
        self.assertTrue(payload["finalized"])

        with self.extension["database"].session() as session:
            result_artifact = session.get(Artifact, payload["result_artifact_id"])
            self.assertEqual("translation", result_artifact.role)
            self.assertEqual("current", result_artifact.state)
            self.assertEqual("stale", session.get(Artifact, translation_id).state)
            self.assertIsNotNone(session.get(ArtifactEdge, (translation_id, result_artifact.id)))
            self.assertEqual("translation", result_artifact.metadata_json["stage"])
            self.assertEqual("correction", result_artifact.metadata_json["dispatch_kind"])
            self.assertEqual("de", result_artifact.metadata_json["language"])
            # It stands for the translation stage, in its own language.
            self.assertEqual(
                {
                    "executor": "dispatch",
                    "dispatch_kind": "correction",
                    "output_role": "translation",
                    "target_language": "de",
                },
                result_artifact.metadata_json["settings_fingerprint"],
            )

            result_revision = session.get(DocumentRevision, payload["result_revision_id"])
            self.assertEqual(source_document_id, result_revision.document_id)
            self.assertEqual(source_revision_id, result_revision.parent_revision_id)
            self.assertEqual(source_revision_number + 1, result_revision.revision_number)
            document = session.get(Document, result_revision.document_id)
            self.assertEqual("translation", document.stage)
            self.assertEqual("de", document.language)
            self.assertEqual(result_revision.id, document.active_revision_id)

            result_segment = session.scalar(
                select(Segment).where(Segment.revision_id == result_revision.id)
            )
            self.assertEqual("Das ist wichtig.", result_segment.text)
            self.assertEqual((0, 1000), (result_segment.start_ms, result_segment.end_ms))
            self.assertIsNotNone(
                session.scalar(
                    select(SegmentLineage).where(
                        SegmentLineage.child_segment_id == result_segment.id
                    )
                )
            )
            translation_selection = session.get(SessionStageSelection, (session_id, "translate"))
            self.assertEqual(result_artifact.id, translation_selection.artifact_id)
            self.assertIsNone(session.get(SessionStageSelection, (session_id, "correct")))

    def test_translation_dispatch_refuses_a_target_equal_to_its_source(self):
        session_id, transcription_id = self._source(target_language="en")
        response = self.client.post(
            f"/api/v1/sessions/{session_id}/dispatch-runs",
            json={
                "kind": "translation",
                "source_artifact_id": transcription_id,
                "target_language": "en",
            },
            headers=self._headers(),
        )
        assert response.status_code == 422, response.get_json()
        error = response.get_json()["error"]
        assert error["code"] == "validation_error"
        assert "Choose a different target language" in error["message"]
        with self.extension["database"].session() as session:
            assert list(session.scalars(select(DispatchRun))) == []

    def test_correction_of_translation_rejects_language_relabeling(self):
        session_id, transcription_id = self._source(target_language="de")
        translation_id = self._stage_artifact(
            session_id,
            name="translation-language.srt",
            role="translation",
            text="Deutsch.",
            parent_id=transcription_id,
            language="de",
        )
        response = self.client.post(
            f"/api/v1/sessions/{session_id}/dispatch-runs",
            json={
                "kind": "correction",
                "source_artifact_id": translation_id,
                "source_language": "en",
            },
            headers=self._headers(),
        )
        self.assertEqual(422, response.status_code, response.get_json())
        self.assertEqual("source_language_mismatch", response.get_json()["error"]["code"])

    def test_correction_of_translation_is_fenced_by_translation_selection(self):
        session_id, transcription_id = self._source(target_language="de")
        first_translation_id = self._stage_artifact(
            session_id,
            name="translation-first.srt",
            role="translation",
            text="Erste Fassung.",
            parent_id=transcription_id,
            language="de",
        )
        second_translation_id = self._stage_artifact(
            session_id,
            name="translation-second.srt",
            role="translation",
            text="Zweite Fassung.",
            parent_id=transcription_id,
            language="de",
        )
        with self.extension["database"].session() as session:
            choose_artifact(session, session_id, "translate", first_translation_id)
        run = self._create(
            session_id,
            source_artifact_id=first_translation_id,
        )
        claim = self._claim(run["id"], "translated-selection-claim")
        with self.extension["database"].session() as session:
            choose_artifact(session, session_id, "translate", second_translation_id)
        response = self.client.post(
            f"/api/v1/dispatch-batches/{claim['batch_id']}/submit",
            json={
                "lease_token": claim["lease_token"],
                "result": {"kind": "correction", "operations": []},
            },
            headers=self._headers("translated-selection-submit"),
        )
        self.assertEqual(409, response.status_code, response.get_json())
        self.assertEqual("finalization_conflict", response.get_json()["error"]["code"])
        self.assertEqual(
            ["translate"],
            response.get_json()["error"]["details"]["changed_stage_keys"],
        )

    def _submit_translation(self, claim, text, key):
        return self.client.post(
            f"/api/v1/dispatch-batches/{claim['batch_id']}/submit",
            json={
                "lease_token": claim["lease_token"],
                "result": {
                    "kind": "translation",
                    "translations": [
                        {"cue_id": cue["cue_id"], "text": text} for cue in claim["batch"]["cues"]
                    ],
                },
            },
            headers=self._headers(key),
        )

    @staticmethod
    def _display_that_refuses(project, *, first_calls_pass=0):
        """Lay subtitles out as usual, but lose a space or find no room on demand."""
        calls = 0

        def display(rows, settings, **timing):
            nonlocal calls
            calls += 1
            if calls > first_calls_pass and any("no room" in row["text"] for row in rows):
                raise ValueError("Edited text cannot fit within its subtitle interval.")
            shown = project(rows, settings, **timing)
            if calls <= first_calls_pass:
                return shown
            return [{**row, "text": row["text"].replace(" 't", "'t")} for row in shown]

        return display

    def test_a_batch_whose_text_cannot_be_used_is_refused_while_it_is_open(self):
        for text, reason in (
            ("op 't moment", "subtitle_text_changed"),
            ("no room for this", "subtitle_timing_capacity"),
        ):
            with self.subTest(reason=reason):
                session_id, source_id = self._source(target_language="nl")
                run = self._create(
                    session_id, kind="translation", source_artifact_id=source_id, char_limit=1
                )
                claim = self._claim(run["id"], f"open-claim-{reason}")
                display = self._display_that_refuses(dispatch_module.project_subtitle_display)
                with patch.object(dispatch_module, "project_subtitle_display", display):
                    refused = self._submit_translation(claim, text, f"open-bad-{reason}")
                self.assertEqual(422, refused.status_code, refused.get_json())
                error = refused.get_json()["error"]
                self.assertIn(f"cue 1 {text!r}", error["message"])
                self.assertEqual(reason, error["details"]["reason"])
                self.assertEqual([1], error["details"]["cue_ids"])

                accepted = self._submit_translation(claim, "Dat is goed.", f"open-good-{reason}")
                self.assertEqual(200, accepted.status_code, accepted.get_json())
                self.assertTrue(accepted.get_json()["accepted"])

    def test_a_receipt_is_about_the_batch_that_was_submitted(self):
        session_id, source_id = self._source(target_language="nl")
        run = self._create(
            session_id, kind="translation", source_artifact_id=source_id, char_limit=1
        )
        project = dispatch_module.project_subtitle_display
        first = self._claim(run["id"], "receipt-claim-1")
        self._submit_translation(first, "op 't moment", "receipt-1")
        second = self._claim(run["id"], "receipt-claim-2")
        for claim, text, key, accepted in (
            (second, "Dag.", "receipt-2", True),
            (None, "op 't moment", "receipt-3", False),
        ):
            claim = claim or self._claim(run["id"], "receipt-claim-3")
            display = self._display_that_refuses(project, first_calls_pass=1)
            with patch.object(dispatch_module, "project_subtitle_display", display):
                receipt = self._submit_translation(claim, text, key).get_json()
            self.assertEqual(claim["batch_id"], receipt["batch_id"])
            self.assertEqual(accepted, receipt["accepted"])
            self.assertEqual("running", receipt["run_status"])
            self.assertIn("batch 1 is open again", receipt["error_message"])
        self.assertEqual(first["batch_id"], claim["batch_id"])

    def test_an_outdated_refusal_leaves_the_corrected_batch_alone(self):
        session_id, source_id = self._source(target_language="nl", texts=("Hello.",))
        run = self._create(session_id, kind="translation", source_artifact_id=source_id)
        claim = self._claim(run["id"], "outdated-claim-1")
        dispatch = self.extension["services"].dispatch
        prepare = dispatch._prepare_materialization
        refusing = self._display_that_refuses(dispatch_module.project_subtitle_display)
        attempts = 0

        def prepare_late(snapshot):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                # A replay finishes the same step first, and the batch is corrected.
                replay = self._submit_translation(claim, "op 't moment", "outdated-1")
                self.assertEqual("running", replay.get_json()["run_status"])
                again = self._claim(run["id"], "outdated-claim-2")
                corrected = self._submit_translation(again, "op dit moment", "outdated-2")
                self.assertEqual("finalizing", corrected.get_json()["run_status"])
            elif attempts == 3:
                raise RuntimeError("The disk is full.")
            with patch.object(dispatch_module, "project_subtitle_display", refusing):
                return prepare(snapshot)

        with patch.object(dispatch, "_prepare_materialization", prepare_late):
            late = self._submit_translation(claim, "op 't moment", "outdated-1").get_json()
        self.assertEqual(3, attempts)
        self.assertEqual("finalizing", late["run_status"])
        self.assertTrue(late["accepted"])
        with self.extension["database"].session() as session:
            batch = session.get(DispatchBatch, claim["batch_id"])
            self.assertEqual("op dit moment", batch.normalized_output_json[0]["text"])

    def test_an_oversized_answer_is_not_laid_out_first(self):
        session_id, source_id = self._source(target_language="nl", texts=("Hello.",))
        run = self._create(session_id, kind="translation", source_artifact_id=source_id)
        claim = self._claim(run["id"], "oversized-claim")
        with self.assertRaises(DispatchError) as refused:
            DispatchRunService._require_response_size({"text": "a" * 512 * 1024}, None)
        self.assertEqual("response_too_large", refused.exception.code)
        with (
            patch.object(DispatchRunService, "_normalize_response") as normalize,
            patch.object(
                DispatchRunService, "_require_response_size", side_effect=refused.exception
            ),
        ):
            response = self._submit_translation(claim, "Hallo.", "oversized-submit")
        self.assertEqual(413, response.status_code, response.get_json())
        normalize.assert_not_called()

    def test_an_interjection_during_a_long_passage_does_not_count_as_changed_text(self):
        text = " ".join(["This long contribution must become several readable cues."] * 4)
        for speakers in (("A", "B"), (None, None)):
            with self.subTest(speakers=speakers):
                values = [
                    {"start_ms": 0, "end_ms": 12000, "text": text, "speaker": speakers[0]},
                    {"start_ms": 1000, "end_ms": 2200, "text": "Yes.", "speaker": speakers[1]},
                    {
                        "start_ms": 12100,
                        "end_ms": 14000,
                        "text": "And so on.",
                        "speaker": speakers[0],
                    },
                ]
                shown, integrity = _finalize_dispatch_values(values, {"subtitle_language": "en"})
                self.assertGreater(len(shown), len(values))
                self.assertEqual("Yes.", shown[1]["text"])
                self.assertTrue(integrity["matches"])
                self.assertNotIn("_row", shown[0])

    def test_the_last_step_opens_only_the_batch_it_refuses(self):
        session_id, source_id = self._source(target_language="nl")
        run = self._create(
            session_id, kind="translation", source_artifact_id=source_id, char_limit=1
        )
        self.assertEqual(2, run["batch_count"])
        first = self._claim(run["id"], "reopen-claim-1")
        self.assertEqual(200, self._submit_translation(first, "Hallo.", "reopen-1").status_code)
        second = self._claim(run["id"], "reopen-claim-2")
        # The batch passes its own check, and the finished text does not.
        display = self._display_that_refuses(
            dispatch_module.project_subtitle_display, first_calls_pass=1
        )
        with patch.object(dispatch_module, "project_subtitle_display", display):
            response = self._submit_translation(second, "op 't moment", "reopen-2")
        payload = response.get_json()
        self.assertEqual(202, response.status_code, payload)
        self.assertEqual("running", payload["run_status"])
        self.assertEqual(1, payload["remaining_batches"])
        self.assertIn("batch 2 is open again", payload["error_message"])

        again = self._claim(run["id"], "reopen-claim-3")
        self.assertEqual(second["batch_id"], again["batch_id"])
        finished = self._submit_translation(again, "op dit moment", "reopen-3")
        self.assertEqual(200, finished.status_code, finished.get_json())
        self.assertEqual("completed", finished.get_json()["run_status"])
        self.assertIsNone(finished.get_json()["error_code"])

    def test_translation_and_strict_sequential_claiming(self):
        session_id, source_id = self._source(target_language="pl")
        run = self._create(
            session_id,
            kind="translation",
            source_artifact_id=source_id,
            char_limit=1,
            glossary={"Nautilus": "Nautylus"},
        )
        self.assertGreater(run["batch_count"], 1)
        first = self._claim(run["id"], "first-claim-key")
        self.assertEqual(
            {"Nautilus": "Nautylus"},
            first["task"]["glossary"],
        )
        self.assertNotIn("Nautylus", first["task"]["instructions"])
        self.assertIn("glossary_updates", first["task"]["instructions"])
        busy = self.client.post(
            f"/api/v1/dispatch-runs/{run['id']}/claim",
            json={},
            headers=self._headers("second-claim-key"),
        )
        self.assertEqual(409, busy.status_code)
        self.assertTrue(busy.get_json()["error"]["details"]["retryable"])
        result = self.client.post(
            f"/api/v1/dispatch-batches/{first['batch_id']}/submit",
            json={
                "lease_token": first["lease_token"],
                "result": {
                    "kind": "translation",
                    "translations": [
                        {
                            "cue_id": first["batch"]["cues"][0]["cue_id"],
                            "text": "Cześć.",
                        }
                    ],
                    "glossary_updates": {
                        "nautilus": "MODEL_OVERRIDE",
                        "Captain Nemo": "Kapitan Nemo",
                    },
                },
            },
            headers=self._headers("first-submit-key"),
        )
        self.assertEqual(200, result.status_code, result.get_json())
        accepted_claim_replay = self.client.post(
            f"/api/v1/dispatch-runs/{run['id']}/claim",
            json={},
            headers=self._headers("first-claim-key"),
        )
        self.assertEqual(200, accepted_claim_replay.status_code)
        self.assertEqual("completed", accepted_claim_replay.get_json()["batch_status"])
        self.assertEqual("running", accepted_claim_replay.get_json()["run_status"])
        second = self._claim(run["id"], "second-claim-key")
        self.assertNotEqual(first["batch_id"], second["batch_id"])
        self.assertEqual(
            {
                "Nautilus": "Nautylus",
                "Captain Nemo": "Kapitan Nemo",
            },
            second["task"]["glossary"],
        )

    def test_translation_claim_separates_actionable_cues_from_boundary_context(self):
        session_id, source_id = self._source(
            target_language="pl",
            texts=("ALPHA_UNIQUE", "BETA_UNIQUE", "GAMMA_UNIQUE"),
        )
        run = self._create(
            session_id,
            kind="translation",
            source_artifact_id=source_id,
            char_limit=1,
        )
        first = self._claim(run["id"], "local-first-claim")
        self.assertEqual(
            ["ALPHA_UNIQUE"],
            [cue["text"] for cue in first["batch"]["cues"]],
        )
        self.assertEqual([], first["batch"]["context"]["previous_output"])
        self.assertEqual(
            ["BETA_UNIQUE"],
            [cue["text"] for cue in first["batch"]["context"]["following_source"]],
        )
        submitted = self.client.post(
            f"/api/v1/dispatch-batches/{first['batch_id']}/submit",
            json={
                "lease_token": first["lease_token"],
                "result": {
                    "kind": "translation",
                    "translations": [
                        {"cue_id": 1, "text": "PIERWSZY_UNIQUE"},
                    ],
                },
            },
            headers=self._headers("local-first-submit"),
        )
        self.assertEqual(200, submitted.status_code, submitted.get_json())
        second = self._claim(run["id"], "local-second-claim")
        self.assertEqual(
            ["BETA_UNIQUE"],
            [cue["text"] for cue in second["batch"]["cues"]],
        )
        self.assertEqual(
            ["PIERWSZY_UNIQUE"],
            [cue["text"] for cue in second["batch"]["context"]["previous_output"]],
        )
        self.assertEqual(
            ["GAMMA_UNIQUE"],
            [cue["text"] for cue in second["batch"]["context"]["following_source"]],
        )
        self.assertNotIn("timing", json.dumps(second["batch"]["context"]))

    def test_parallel_waves_share_capsule_and_gate_next_wave(self):
        session_id, source_id = self._source(
            texts=("A", "B", "C", "D", "E"),
        )
        run = self._create(
            session_id,
            source_artifact_id=source_id,
            char_limit=1,
            execution_mode="parallel",
            max_parallel_batches=3,
            context_capsule={"overview": "shared"},
        )
        claims = [self._claim(run["id"], f"parallel-claim-{ordinal:02d}") for ordinal in range(3)]
        self.assertEqual([1, 2, 3], [claim["batch_ordinal"] for claim in claims])
        self.assertEqual(
            [
                {
                    "execution_mode": "parallel",
                    "max_parallel_batches": 3,
                    "wave_number": 1,
                    "wave_batch_count": 3,
                    "context_capsule": {
                        "overview": "shared",
                        "terminology": {},
                        "entities": {},
                        "style_rules": [],
                        "decisions": [],
                        "notes": [],
                    },
                }
            ]
            * 3,
            [claim["delegation"] for claim in claims],
        )
        self.assertEqual([], claims[0]["batch"]["context"]["previous_source"])
        self.assertEqual(
            ["A"],
            [cue["text"] for cue in claims[1]["batch"]["context"]["previous_source"]],
        )
        busy = self.client.post(
            f"/api/v1/dispatch-runs/{run['id']}/claim",
            json={},
            headers=self._headers("parallel-claim-03"),
        )
        self.assertEqual(409, busy.status_code)
        self.assertEqual("dispatch_busy", busy.get_json()["error"]["code"])
        self.assertTrue(busy.get_json()["error"]["details"]["retryable"])

        self.assertEqual(
            200,
            self._submit_correction(claims[2], "parallel-submit-02").status_code,
        )
        self.assertEqual(
            200,
            self._submit_correction(claims[0], "parallel-submit-00").status_code,
        )
        still_busy = self.client.post(
            f"/api/v1/dispatch-runs/{run['id']}/claim",
            json={},
            headers=self._headers("parallel-claim-04"),
        )
        self.assertEqual(409, still_busy.status_code)
        self.assertEqual("dispatch_busy", still_busy.get_json()["error"]["code"])
        self.assertEqual(
            200,
            self._submit_correction(claims[1], "parallel-submit-01").status_code,
        )
        next_claim = self._claim(run["id"], "parallel-claim-05")
        self.assertEqual(4, next_claim["batch_ordinal"])
        self.assertEqual(2, next_claim["delegation"]["wave_number"])
        self.assertEqual(
            ["C!"],
            [cue["text"] for cue in next_claim["batch"]["context"]["previous_output"]],
        )

    def test_parallel_reclaim_does_not_disturb_active_sibling(self):
        session_id, source_id = self._source(
            texts=("A", "B", "C"),
        )
        run = self._create(
            session_id,
            source_artifact_id=source_id,
            char_limit=1,
            execution_mode="parallel",
            max_parallel_batches=3,
        )
        first = self._claim(run["id"], "reclaim-claim-00")
        sibling = self._claim(run["id"], "reclaim-claim-01")
        with self.extension["database"].session() as session:
            expired = session.get(DispatchBatch, first["batch_id"])
            active = session.get(DispatchBatch, sibling["batch_id"])
            expired.lease_expires_at = utcnow() - timedelta(seconds=1)
            active_token = active.lease_token
            active_expiry = active.lease_expires_at
        reclaimed = self._claim(run["id"], "reclaim-claim-02")
        self.assertEqual(first["batch_id"], reclaimed["batch_id"])
        self.assertNotEqual(first["lease_token"], reclaimed["lease_token"])
        with self.extension["database"].session() as session:
            active = session.get(DispatchBatch, sibling["batch_id"])
            self.assertEqual("leased", active.status)
            self.assertEqual(active_token, active.lease_token)
            self.assertEqual(active_expiry, active.lease_expires_at)

    def test_parallel_context_and_glossary_merge_by_ordinal(self):
        session_id, source_id = self._source(
            target_language="pl",
            texts=("A", "B", "C", "D"),
        )
        run = self._create(
            session_id,
            kind="translation",
            source_artifact_id=source_id,
            char_limit=1,
            execution_mode="parallel",
            max_parallel_batches=2,
            context_capsule={"overview": "base"},
        )
        first, second = (
            self._claim(run["id"], "ordinal-claim-00"),
            self._claim(run["id"], "ordinal-claim-01"),
        )

        def submit(claim, key, text, note, glossary):
            cue = claim["batch"]["cues"][0]
            return self.client.post(
                f"/api/v1/dispatch-batches/{claim['batch_id']}/submit",
                json={
                    "lease_token": claim["lease_token"],
                    "result": {
                        "kind": "translation",
                        "translations": [{"cue_id": cue["cue_id"], "text": text}],
                        "glossary_updates": glossary,
                    },
                    "context_delta": {"notes": [note]},
                },
                headers=self._headers(key),
            )

        self.assertEqual(
            200,
            submit(second, "ordinal-submit-01", "C!", "late", {"Term": "later"}).status_code,
        )
        self.assertEqual(
            200,
            submit(first, "ordinal-submit-00", "A!", "early", {"Term": "earlier"}).status_code,
        )
        next_claim = self._claim(run["id"], "ordinal-claim-02")
        self.assertEqual(["early", "late"], next_claim["delegation"]["context_capsule"]["notes"])
        self.assertEqual({"Term": "later"}, next_claim["task"]["glossary"])

    def test_context_delta_retry_hash_requires_same_delta(self):
        session_id, source_id = self._source(
            texts=("A", "B"),
        )
        run = self._create(session_id, source_artifact_id=source_id, char_limit=1)
        claim = self._claim(run["id"], "delta-hash-claim")
        first = self._submit_correction(
            claim,
            "delta-hash-submit",
            context_delta={"notes": ["learned"]},
        )
        replay = self._submit_correction(
            claim,
            "delta-hash-submit",
            context_delta={"notes": ["learned"]},
        )
        self.assertIn(first.status_code, {200, 202})
        self.assertIn(replay.status_code, {200, 202})
        self.assertEqual("true", replay.headers["Idempotency-Replayed"])
        conflict = self._submit_correction(
            claim,
            "delta-hash-submit",
            context_delta={"notes": ["changed"]},
        )
        self.assertEqual(409, conflict.status_code)
        self.assertEqual("idempotency_conflict", conflict.get_json()["error"]["code"])

    def test_claim_timing_is_included_once_or_fully_excluded(self):
        session_id, source_id = self._source()
        full_run = self._create(session_id, source_artifact_id=source_id)
        full_claim = self._claim(full_run["id"], "full-timing-claim")
        self.assertEqual("full", full_claim["task"]["timing_context_mode"])
        self.assertIn(
            "`task.substantial_gap_ms`",
            full_claim["task"]["instructions"],
        )
        self.assertNotIn("2000 ms", full_claim["task"]["instructions"])
        self.assertEqual(2000, full_claim["task"]["substantial_gap_ms"])
        self.assertEqual(
            full_claim["batch"]["cue_count"],
            json.dumps(full_claim).count('"start_ms"'),
        )
        for cue in full_claim["batch"]["cues"]:
            self.assertNotIn("batch_ordinal", cue)
            self.assertEqual({"start_ms", "end_ms"}, set(cue["timing"]) & {"start_ms", "end_ms"})

        none_run = self._create(
            session_id,
            source_artifact_id=source_id,
            timing_context_mode="none",
        )
        none_claim = self._claim(none_run["id"], "no-timing-claim")
        self.assertEqual("none", none_claim["task"]["timing_context_mode"])
        self.assertIsNone(none_claim["task"]["substantial_gap_ms"])
        self.assertNotIn('"timing"', json.dumps(none_claim))
        self.assertNotIn('"start_ms"', json.dumps(none_claim))

    def test_legacy_false_timing_flag_maps_to_none(self):
        session_id, source_id = self._source()
        run = self._create(
            session_id,
            source_artifact_id=source_id,
            include_timing_context=False,
        )
        claim = self._claim(run["id"], "legacy-no-timing-claim")
        self.assertEqual("none", claim["task"]["timing_context_mode"])
        self.assertNotIn('"timing"', json.dumps(claim))

    def test_invalid_response_retains_lease_and_reclaim_fences_old_token(self):
        session_id, source_id = self._source()
        run = self._create(session_id, source_artifact_id=source_id)
        claim = self._claim(run["id"])
        invalid = self.client.post(
            f"/api/v1/dispatch-batches/{claim['batch_id']}/submit",
            json={"lease_token": claim["lease_token"], "response_text": "nope"},
            headers=self._headers("invalid-submit-key"),
        )
        self.assertEqual(422, invalid.status_code)
        self.assertEqual(
            "leased",
            self.client.get(f"/api/v1/dispatch-runs/{run['id']}").get_json()["batches"][0][
                "status"
            ],
        )
        with self.extension["database"].session() as session:
            batch = session.get(DispatchBatch, claim["batch_id"])
            batch.lease_expires_at = utcnow() - timedelta(seconds=1)
        reclaimed = self._claim(run["id"], "reclaim-key")
        self.assertNotEqual(claim["lease_token"], reclaimed["lease_token"])
        stale = self.client.post(
            f"/api/v1/dispatch-batches/{claim['batch_id']}/submit",
            json={
                "lease_token": claim["lease_token"],
                "response_text": '{"operations": []}',
            },
            headers=self._headers("stale-submit-key"),
        )
        self.assertEqual(409, stale.status_code)

    def test_expired_claim_replay_gets_a_fresh_lease(self):
        session_id, source_id = self._source()
        run = self._create(session_id, source_artifact_id=source_id)
        claim = self._claim(run["id"], "expiring-claim-key")
        with self.extension["database"].session() as session:
            batch = session.get(DispatchBatch, claim["batch_id"])
            batch.lease_expires_at = utcnow() - timedelta(seconds=1)
        replay = self._claim(run["id"], "expiring-claim-key")
        self.assertEqual(claim["batch_id"], replay["batch_id"])
        self.assertNotEqual(claim["lease_token"], replay["lease_token"])

    def test_rejects_a_run_that_removes_every_subtitle(self):
        session_id, source_id = self._source()
        run = self._create(session_id, source_artifact_id=source_id)
        claim = self._claim(run["id"])
        response = self.client.post(
            f"/api/v1/dispatch-batches/{claim['batch_id']}/submit",
            json={
                "lease_token": claim["lease_token"],
                "response_text": json.dumps(
                    {"operations": [{"action": "delete", "cue_ids": [1, 2], "texts": []}]}
                ),
            },
            headers=self._headers("remove-all-submit-key"),
        )
        self.assertEqual(422, response.status_code, response.get_json())
        self.assertEqual("invalid_model_response", response.get_json()["error"]["code"])
        status = self.client.get(f"/api/v1/dispatch-runs/{run['id']}").get_json()
        self.assertEqual("leased", status["batches"][0]["status"])

    def test_claim_and_submit_replays_are_idempotent(self):
        session_id, source_id = self._source()
        run = self._create(session_id, source_artifact_id=source_id)
        first = self._claim(run["id"], "same-claim-key")
        replay = self.client.post(
            f"/api/v1/dispatch-runs/{run['id']}/claim",
            json={},
            headers=self._headers("same-claim-key"),
        )
        self.assertEqual(200, replay.status_code)
        self.assertEqual(first["batch_id"], replay.get_json()["batch_id"])
        self.assertEqual(first["lease_token"], replay.get_json()["lease_token"])
        response_text = '{"operations": []}'
        submitted = self.client.post(
            f"/api/v1/dispatch-batches/{first['batch_id']}/submit",
            json={"lease_token": first["lease_token"], "response_text": response_text},
            headers=self._headers("same-submit-key"),
        )
        replay_submit = self.client.post(
            f"/api/v1/dispatch-batches/{first['batch_id']}/submit",
            json={"lease_token": first["lease_token"], "response_text": response_text},
            headers=self._headers("same-submit-key"),
        )
        self.assertEqual(200, submitted.status_code)
        self.assertEqual(200, replay_submit.status_code)
        self.assertEqual("true", replay_submit.headers["Idempotency-Replayed"])
        self.assertEqual(submitted.get_json(), replay_submit.get_json())

    def test_renew_and_release_replays_are_idempotent(self):
        session_id, source_id = self._source()
        run = self._create(session_id, source_artifact_id=source_id)
        claim = self._claim(run["id"])
        renew_url = f"/api/v1/dispatch-batches/{claim['batch_id']}/renew"
        renew_body = {
            "lease_token": claim["lease_token"],
            "lease_seconds": 600,
        }
        renewed = self.client.post(
            renew_url,
            json=renew_body,
            headers=self._headers("renew-replay-key"),
        )
        replayed_renewal = self.client.post(
            renew_url,
            json=renew_body,
            headers=self._headers("renew-replay-key"),
        )
        self.assertEqual(200, renewed.status_code, renewed.get_json())
        self.assertEqual(renewed.get_json(), replayed_renewal.get_json())
        self.assertEqual("true", replayed_renewal.headers["Idempotency-Replayed"])

        release_url = f"/api/v1/dispatch-batches/{claim['batch_id']}/release"
        release_body = {"lease_token": claim["lease_token"]}
        released = self.client.post(
            release_url,
            json=release_body,
            headers=self._headers("release-replay-key"),
        )
        replayed_release = self.client.post(
            release_url,
            json=release_body,
            headers=self._headers("release-replay-key"),
        )
        self.assertEqual(200, released.status_code, released.get_json())
        self.assertEqual(released.get_json(), replayed_release.get_json())
        self.assertEqual("true", replayed_release.headers["Idempotency-Replayed"])

    def test_finalization_conflict_is_reported(self):
        session_id, source_id = self._source()
        run = self._create(session_id, source_artifact_id=source_id)
        claim = self._claim(run["id"])
        directory = (
            self.extension["paths"].sessions
            / self.extension["sessions"].get(session_id).storage_key
        )
        competitor_path = directory / "competitor.srt"
        competitor_path.write_text(
            "1\n00:00:00,000 --> 00:00:01,000\nCompetitor.\n", encoding="utf-8"
        )
        competitor = self.extension["artifacts"].register(
            competitor_path,
            kind="srt",
            role="correction",
            session_id=session_id,
            parent_ids=[source_id],
        )
        self.extension["workflow_handlers"].subtitles.store_srt_document(
            session_id, competitor, "correction", language="en"
        )
        response = self.client.post(
            f"/api/v1/dispatch-batches/{claim['batch_id']}/submit",
            json={
                "lease_token": claim["lease_token"],
                "response_text": '{"operations": []}',
            },
            headers=self._headers("conflict-submit-key"),
        )
        self.assertEqual(409, response.status_code)
        self.assertEqual("finalization_conflict", response.get_json()["error"]["code"])
        with self.extension["database"].session() as session:
            self.assertEqual("failed", session.get(DispatchRun, run["id"]).status)

    def test_source_selection_change_fences_finalization(self):
        session_id, source_id = self._source()
        newer_source_id = self._stage_artifact(
            session_id,
            name="newer-source.srt",
            role="transcription",
            text="A different transcript.",
            parent_id=source_id,
        )
        with self.extension["database"].session() as session:
            choose_artifact(session, session_id, "transcribe", source_id)
        run = self._create(session_id, source_artifact_id=source_id)
        claim = self._claim(run["id"], "source-selection-claim")
        with self.extension["database"].session() as session:
            choose_artifact(session, session_id, "transcribe", newer_source_id)
        response = self.client.post(
            f"/api/v1/dispatch-batches/{claim['batch_id']}/submit",
            json={
                "lease_token": claim["lease_token"],
                "response_text": '{"operations": []}',
            },
            headers=self._headers("source-selection-submit"),
        )
        self.assertEqual(409, response.status_code, response.get_json())
        self.assertEqual("finalization_conflict", response.get_json()["error"]["code"])
        self.assertEqual(
            ["transcribe"],
            response.get_json()["error"]["details"]["changed_stage_keys"],
        )

    def test_a_changed_text_ends_the_run_at_the_next_step(self):
        for step in ("claim", "submit"):
            with self.subTest(step):
                session_id, source_id = self._source(texts=("One.", "Two.", "Three."))
                newer = self._stage_artifact(
                    session_id,
                    name="edited.srt",
                    role="transcription",
                    text="Somebody corrected this.",
                    parent_id=source_id,
                )
                with self.extension["database"].session() as session:
                    choose_artifact(session, session_id, "transcribe", source_id)
                run = self._create(
                    session_id, source_artifact_id=source_id, max_segments_per_batch=1
                )
                claim = self._claim(run["id"], f"changed-{step}-1")
                if step == "claim":
                    answer = self._submit_correction(claim, f"changed-{step}-submit-1")
                    self.assertEqual(200, answer.status_code, answer.get_json())
                with self.extension["database"].session() as session:
                    choose_artifact(session, session_id, "transcribe", newer)

                url = f"/api/v1/dispatch-runs/{run['id']}/claim"
                if step == "claim":
                    refused = self.client.post(
                        url, json={}, headers=self._headers(f"changed-{step}-2")
                    )
                else:
                    refused = self._submit_correction(claim, "changed-submit-late")
                self.assertEqual(409, refused.status_code, refused.get_json())
                error = refused.get_json()["error"]
                self.assertEqual("finalization_conflict", error["code"])
                self.assertIn("create a new one for the present text", error["message"])

                # It stays ended, and says why to whoever comes later.
                with self.extension["database"].session() as session:
                    record = session.get(DispatchRun, run["id"])
                    self.assertEqual("failed", record.status)
                    self.assertEqual("finalization_conflict", record.error_code)
                late = self.client.post(url, json={}, headers=self._headers(f"changed-{step}-3"))
                self.assertEqual("run_not_claimable", late.get_json()["error"]["code"])
                self.assertEqual(error["message"], late.get_json()["error"]["message"])

    def test_a_claim_writes_the_result_that_a_full_disk_prevented(self):
        session_id, source_id = self._source()
        run = self._create(session_id, source_artifact_id=source_id)
        claim = self._claim(run["id"], "full-disk-claim-1")
        with patch.object(
            self.extension["dispatch"],
            "_prepare_materialization",
            side_effect=OSError("No space left on device"),
        ):
            accepted = self._submit_correction(claim, "full-disk-submit")
        self.assertEqual(202, accepted.status_code, accepted.get_json())
        self.assertEqual("finalizing", accepted.get_json()["run_status"])

        receipt = self._claim(run["id"], "full-disk-claim-2")
        self.assertNotIn("batch", receipt)
        self.assertTrue(receipt["finalized"])
        self.assertTrue(receipt["result_artifact_id"])
        DispatchBatchSubmitResponse.model_validate(receipt)
        again = self.client.post(
            f"/api/v1/dispatch-runs/{run['id']}/claim",
            json={},
            headers=self._headers("full-disk-claim-3"),
        )
        self.assertIn("is complete", again.get_json()["error"]["message"])

    def test_output_selection_change_fences_finalization(self):
        session_id, source_id = self._source()
        correction_one_id = self._stage_artifact(
            session_id,
            name="correction-one.srt",
            role="correction",
            text="First correction.",
            parent_id=source_id,
        )
        correction_two_id = self._stage_artifact(
            session_id,
            name="correction-two.srt",
            role="correction",
            text="Second correction.",
            parent_id=source_id,
        )
        with self.extension["database"].session() as session:
            choose_artifact(session, session_id, "correct", correction_one_id)
        run = self._create(session_id, source_artifact_id=source_id)
        claim = self._claim(run["id"], "output-selection-claim")
        with self.extension["database"].session() as session:
            choose_artifact(session, session_id, "correct", correction_two_id)
        response = self.client.post(
            f"/api/v1/dispatch-batches/{claim['batch_id']}/submit",
            json={
                "lease_token": claim["lease_token"],
                "response_text": '{"operations": []}',
            },
            headers=self._headers("output-selection-submit"),
        )
        self.assertEqual(409, response.status_code, response.get_json())
        self.assertEqual("finalization_conflict", response.get_json()["error"]["code"])
        self.assertEqual(
            ["correct"],
            response.get_json()["error"]["details"]["changed_stage_keys"],
        )

    def test_anonymous_dispatch_mutations_do_not_reserve_or_enter_domain(self):
        anonymous = self.app.test_client()
        endpoints = (
            "/api/v1/sessions/missing/dispatch-runs",
            "/api/v1/dispatch-batches/missing/renew",
            "/api/v1/dispatch-batches/missing/release",
            "/api/v1/dispatch-batches/missing/submit",
        )
        with (
            patch.object(self.extension["services"].idempotency, "begin") as begin,
            patch.object(self.extension["dispatch"], "create_in_session") as create,
        ):
            for endpoint in endpoints:
                with self.subTest(endpoint=endpoint):
                    response = anonymous.post(
                        endpoint, json={}, headers={"Idempotency-Key": "anonymous-dispatch"}
                    )
                    self.assertEqual(401, response.status_code, response.get_json())
                    self.assertEqual(
                        "authentication_required", response.get_json()["error"]["code"]
                    )
            begin.assert_not_called()
            create.assert_not_called()


class UncertaintyCueContractTests(unittest.TestCase):
    def test_missing_and_boolean_cue_ids_retain_validation_errors(self):
        for item, error_type in (
            ({}, ValueError),
            ({"cue_id": None}, ValueError),
            ({"cue_id": True}, TypeError),
        ):
            with self.subTest(item=item), self.assertRaisesRegex(error_type, "invalid cue ID"):
                DispatchRunService._normalize_uncertainties(None, None, [{"index": 1}], [], [item])

    def test_numeric_cue_id_coercion_is_retained(self):
        for cue_id in (1, "1", 1.0):
            with self.subTest(cue_id=cue_id):
                result = DispatchRunService._normalize_uncertainties(
                    None,
                    None,
                    [{"index": 1, "start_ms": 100, "end_ms": 300}],
                    [],
                    [{"cue_id": cue_id, "reason": "Ambiguous wording"}],
                )
                self.assertEqual(
                    {
                        1: {
                            "reason": "Ambiguous wording",
                            "evidence_ids": [],
                            "start_ms": 100,
                            "end_ms": 300,
                        }
                    },
                    result,
                )


if __name__ == "__main__":
    unittest.main()
