import json
import tempfile
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from sqlalchemy import delete, event, select

from pandrator.web import subtitle_media
from pandrator.web.artifacts import ArtifactService
from pandrator.web.database import Database
from pandrator.web.models import (
    Artifact,
    ArtifactEdge,
    Document,
    DocumentRevision,
    Segment,
    SegmentLineage,
    SubtitleEvidence,
)
from pandrator.web.schemas import SubtitleReviewRequest
from pandrator.web.sessions import SessionService
from pandrator.web.workflow_handlers import WorkflowHandlers
from pandrator.web.workspace_settings import WorkspaceSettingsService
from tests.web_test_support import SubtitleReviewService, prepare_web_test_data_root


class SubtitleReviewTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.paths = prepare_web_test_data_root(self.temporary.name)
        self.database = Database(self.paths.database)
        self.sessions = SessionService(self.database)
        self.artifacts = ArtifactService(self.database, self.paths)
        self.handlers = WorkflowHandlers(self.database, self.paths)
        self.session = self.sessions.create("Review", workflow_kind="subtitles")
        self.session_dir = self.paths.sessions / self.session.storage_key
        self.session_dir.mkdir()
        self.service = SubtitleReviewService(
            self.database, self.artifacts, lambda _session_id: self.session_dir
        )

    def tearDown(self):
        self.database.dispose()
        self.temporary.cleanup()

    def test_initial_review_request_allows_revision_zero(self):
        payload = SubtitleReviewRequest.model_validate(
            {
                "expected_revision": 0,
                "segments": [
                    {
                        "start_ms": 0,
                        "end_ms": 2000,
                        "text": "Initial imported cue.",
                        "speaker": None,
                        "uncertain_source_cue_ids": [1],
                    }
                ],
            }
        )
        self.assertEqual(0, payload.expected_revision)
        self.assertEqual([1], payload.segments[0].uncertain_source_cue_ids)

    def test_review_metadata_roundtrips_and_contributes_to_revision_hash(self):
        source = self._artifact(
            "metadata-source.srt",
            "transcription",
            "1\n00:00:00,000 --> 00:00:01,500\nUnclear.\n\n"
            "2\n00:00:02,000 --> 00:00:03,500\nClean.\n",
        )
        with self.database.session() as session:
            artifact = session.get(Artifact, source.id)
            revision_id = artifact.metadata_json["revision_id"]
            first_segment = session.scalar(
                select(Segment).where(
                    Segment.revision_id == revision_id,
                    Segment.ordinal == 0,
                )
            )
            session.add(
                SubtitleEvidence(
                    id="metadata-evidence",
                    session_id=self.session.id,
                    source_artifact_id=source.id,
                    source_revision_id=revision_id,
                    source_segment_id=first_segment.id,
                    cue_id=1,
                    start_ms=0,
                    end_ms=1500,
                    clip_start_ms=0,
                    clip_end_ms=3500,
                    reason="Confirm the source cue.",
                    routes_json=["whisper"],
                    audio_model_ids_json=[],
                    status="completed",
                    candidates_json=[],
                    resolution_json={},
                )
            )

        current = self.service.documents(self.session.id)["stages"]["transcription"]
        first = self.service.save_review(
            self.session.id,
            "transcription",
            current["revision"],
            [
                {
                    "start_ms": 0,
                    "end_ms": 1500,
                    "text": "Unclear.",
                    "speaker": None,
                    "review_state": "uncertain",
                    "review_note": "Source name unclear",
                    "evidence_ids": ["metadata-evidence"],
                    "uncertain_source_cue_ids": [143],
                },
                {
                    "start_ms": 2000,
                    "end_ms": 3500,
                    "text": "Clean.",
                    "speaker": None,
                    "review_state": "clear",
                    "review_note": "",
                    "evidence_ids": [],
                    "uncertain_source_cue_ids": [],
                },
            ],
        )

        reviewed = self.service.documents(self.session.id)["stages"]["transcription"]
        self.assertEqual(
            [
                {
                    "review_state": "uncertain",
                    "review_note": "Source name unclear",
                    "evidence_ids": ["metadata-evidence"],
                    "uncertain_source_cue_ids": [143],
                },
                {
                    "review_state": "clear",
                    "review_note": "",
                    "evidence_ids": [],
                    "uncertain_source_cue_ids": [],
                },
            ],
            [
                {
                    key: segment[key]
                    for key in (
                        "review_state",
                        "review_note",
                        "evidence_ids",
                        "uncertain_source_cue_ids",
                    )
                }
                for segment in reviewed["segments"]
            ],
        )
        with self.database.session() as session:
            first_revision = session.get(DocumentRevision, first["revision_id"])
            self.assertEqual(first["revision_id"], first_revision.id)
            first_hash = first_revision.content_hash

        second = self.service.save_review(
            self.session.id,
            "transcription",
            first["revision"],
            [
                {
                    "start_ms": 0,
                    "end_ms": 1500,
                    "text": "Unclear.",
                    "speaker": None,
                    "review_state": "uncertain",
                    "review_note": "Source name unclear",
                    "evidence_ids": ["metadata-evidence"],
                    "uncertain_source_cue_ids": [144],
                },
                {
                    "start_ms": 2000,
                    "end_ms": 3500,
                    "text": "Clean.",
                    "speaker": None,
                    "review_state": "clear",
                    "review_note": "",
                    "evidence_ids": [],
                    "uncertain_source_cue_ids": [],
                },
            ],
        )
        with self.database.session() as session:
            second_revision = session.get(DocumentRevision, second["revision_id"])
            self.assertNotEqual(first_hash, second_revision.content_hash)

    def test_an_empty_line_inside_a_reviewed_caption_keeps_the_rest(self):
        from pandrator.logic.dubbing.srt_utils import parse_srt

        self._artifact(
            "empty-line-source.srt",
            "transcription",
            "1\n00:00:00,000 --> 00:00:02,000\nFirst line.\n\n"
            "2\n00:00:02,000 --> 00:00:03,000\nNext.\n",
        )
        current = self.service.documents(self.session.id)["stages"]["transcription"]
        saved = self.service.save_review(
            self.session.id,
            "transcription",
            current["revision"],
            [
                {
                    "start_ms": 0,
                    "end_ms": 2000,
                    "text": "First line.\n\nSecond line.",
                    "speaker": None,
                },
                {"start_ms": 2000, "end_ms": 3000, "text": "Next.", "speaker": None},
            ],
        )
        _record, path = self.artifacts.resolve(saved["artifact_id"])
        self.assertEqual(
            ["First line.\nSecond line.", "Next."],
            [cue.text for cue in parse_srt(path.read_text(encoding="utf-8"))],
        )

    def test_a_trimmed_cue_end_moves_the_speech_plan_timing_signature(self):
        # A speech plan is fitted to passage windows, so a saved cue retime must
        # move those windows, and with them the plan's timing signature.
        from pandrator.web.speech_plan_source import (
            plan_source_compatibility,
            source_plan_settings,
            source_signatures,
        )

        source = self._artifact(
            "retime-source.srt",
            "transcription",
            "1\n00:00:00,000 --> 00:00:02,000\nFirst thought.\n\n"
            "2\n00:00:03,000 --> 00:00:05,000\nSecond thought.\n",
        )
        current = self.service.documents(self.session.id)["stages"]["transcription"]
        saved = self.service.save_review(
            self.session.id,
            "transcription",
            current["revision"],
            [
                {"start_ms": 0, "end_ms": 1800, "text": "First thought.", "speaker": None},
                {"start_ms": 3000, "end_ms": 5000, "text": "Second thought.", "speaker": None},
            ],
        )
        with self.database.session() as session:
            retimed = session.get(Artifact, saved["artifact_id"])
            self.assertIsNotNone(
                (retimed.metadata_json or {}).get("logical_passages"),
                "the reviewed artifact should carry its own passage packet",
            )
            plan_settings = {
                "_source_artifact_id": source.id,
                **source_plan_settings(session, session.get(Artifact, source.id)),
            }
            before = source_signatures(session, session.get(Artifact, source.id))
            after = source_signatures(session, retimed)
            self.assertEqual(before["text"], after["text"])
            self.assertNotEqual(before["timing"], after["timing"])
            self.assertEqual(
                "timing_only",
                plan_source_compatibility(plan_settings, retimed, after),
            )

    def _artifact(self, name, role, content, parent=None):
        path = self.session_dir / name
        path.write_text(content, encoding="utf-8")
        artifact = self.artifacts.register(
            path,
            kind="srt",
            role=role,
            session_id=self.session.id,
            parent_ids=[parent.id] if parent else [],
        )
        self.handlers._store_srt_document(
            self.session.id, artifact, role, parent_artifact=parent
        )
        return artifact

    def _media(self, name, *, role="upload", metadata=None, parent=None):
        path = self.session_dir / name
        path.write_bytes(name.encode("utf-8"))
        return self.artifacts.register(
            path,
            kind="wav" if path.suffix == ".wav" else "mp4",
            role=role,
            session_id=self.session.id,
            parent_ids=[parent.id] if parent else [],
            metadata=metadata,
        )

    def _cut_subtitle(self, *, edit_revision, content_hash, name="cut.srt"):
        path = self.session_dir / name
        path.write_text(
            "1\n00:00:00,000 --> 00:00:02,000\nCut source.\n",
            encoding="utf-8",
        )
        return self.artifacts.register(
            path,
            kind="srt",
            role="media_edit_subtitles",
            session_id=self.session.id,
            metadata={
                "media_edit_revision_id": edit_revision,
                "content_hash": content_hash,
            },
        )

    def test_review_resolves_the_legacy_primary_audio(self):
        media = self._media("primary.wav")
        source = self._artifact(
            "primary-source.srt",
            "transcription",
            "1\n00:00:00,000 --> 00:00:02,000\nSource.\n",
        )

        column = self.service.review(self.session.id, [source.id])["columns"][0]

        self.assertEqual(media.id, column["source_media_artifact_id"])
        self.assertIsNone(column["source_media_error"])

    def test_a_review_names_the_limits_an_export_would_use(self):
        source = self._artifact(
            "limits.srt",
            "transcription",
            "1\n00:00:00,000 --> 00:00:02,000\nSource.\n",
        )
        WorkspaceSettingsService(self.database).update(
            self.session.id,
            "subtitles",
            0,
            {"language_defaults": False, "max_cps": 14, "max_lines": 1},
        )

        limits = self.service.review(self.session.id, [source.id])["columns"][0]["limits"]

        self.assertEqual(14, limits["max_chars_per_second"])
        self.assertEqual(1, limits["max_lines"])
        self.assertFalse(limits["wide_characters"])

    def test_review_uses_the_exact_cut_media_for_a_descendant(self):
        cut = self._cut_subtitle(edit_revision="edit-1", content_hash="cut-hash")
        matching = self._media(
            "cut-edit.mp4",
            role="media_edit_media",
            metadata={
                "media_edit_revision_id": "edit-1",
                "content_hash": "cut-hash",
            },
        )
        self._media(
            "newer-edit.mp4",
            role="media_edit_media",
            metadata={
                "media_edit_revision_id": "edit-2",
                "content_hash": "newer-hash",
            },
        )
        descendant = self._artifact(
            "cut-correction.srt",
            "correction",
            "1\n00:00:00,000 --> 00:00:02,000\nCorrected cut.\n",
            parent=cut,
        )

        column = self.service.review(self.session.id, [descendant.id])["columns"][0]

        self.assertEqual(matching.id, column["source_media_artifact_id"])
        self.assertIsNone(column["source_media_error"])

    def test_review_resolves_each_column_from_its_exact_audio_ancestry(self):
        first_media = self._media("first.wav")
        second_media = self._media("second.wav")
        first = self._artifact(
            "first-audio-source.srt",
            "transcription",
            "1\n00:00:00,000 --> 00:00:02,000\nFirst.\n",
            parent=first_media,
        )
        second = self._artifact(
            "second-audio-source.srt",
            "transcription",
            "1\n00:00:00,000 --> 00:00:02,000\nSecond.\n",
            parent=second_media,
        )

        columns = self.service.review(self.session.id, [first.id, second.id])["columns"]

        self.assertEqual(
            [first_media.id, second_media.id],
            [column["source_media_artifact_id"] for column in columns],
        )
        self.assertEqual([None, None], [column["source_media_error"] for column in columns])

    def test_review_reuses_only_snapshot_fallback_and_refreshes_on_next_review(self):
        explicit_media = self._media("explicit.wav")
        cut = self._cut_subtitle(edit_revision="cached-edit", content_hash="cached-hash")
        cut_media = self._media(
            "cached-cut.mp4",
            role="media_edit_media",
            metadata={
                "media_edit_revision_id": "cached-edit",
                "content_hash": "cached-hash",
            },
        )
        fallback_media = self._media("fallback.wav")
        first_fallback = self._artifact(
            "first-fallback.srt", "correction",
            "1\n00:00:00,000 --> 00:00:02,000\nFirst fallback.\n",
        )
        second_fallback = self._artifact(
            "second-fallback.srt", "correction",
            "1\n00:00:00,000 --> 00:00:02,000\nSecond fallback.\n",
        )
        explicit_source = self._artifact(
            "explicit-source.srt", "correction",
            "1\n00:00:00,000 --> 00:00:02,000\nExplicit source.\n",
            parent=explicit_media,
        )
        cut_source = self._artifact(
            "cached-cut-source.srt", "correction",
            "1\n00:00:00,000 --> 00:00:02,000\nCut source.\n",
            parent=cut,
        )
        invalid_cut = self._cut_subtitle(
            edit_revision="unavailable-edit",
            content_hash="unavailable-hash",
            name="unavailable-cut.srt",
        )
        invalid_cut_source = self._artifact(
            "unavailable-cut-source.srt", "correction",
            "1\n00:00:00,000 --> 00:00:02,000\nUnavailable cut.\n",
            parent=invalid_cut,
        )
        with patch.object(
            subtitle_media, "resolve_media_source", wraps=subtitle_media.resolve_media_source
        ) as resolve_fallback:
            columns = self.service.review(
                self.session.id,
                [
                    first_fallback.id,
                    second_fallback.id,
                    explicit_source.id,
                    cut_source.id,
                ],
            )["columns"]

        self.assertEqual(1, resolve_fallback.call_count)
        self.assertEqual(
            [fallback_media.id, fallback_media.id, explicit_media.id, cut_media.id],
            [column["source_media_artifact_id"] for column in columns],
        )

        with patch.object(
            subtitle_media, "resolve_media_source", wraps=subtitle_media.resolve_media_source
        ) as resolve_fallback:
            provenance_columns = self.service.review(
                self.session.id,
                [first_fallback.id, second_fallback.id, invalid_cut_source.id],
            )["columns"]

        self.assertEqual(1, resolve_fallback.call_count)
        self.assertEqual(
            [fallback_media.id, fallback_media.id, None],
            [column["source_media_artifact_id"] for column in provenance_columns],
        )
        self.assertIn(
            "no available media matches",
            provenance_columns[2]["source_media_error"],
        )

        replacement_media = self._media("replacement-fallback.wav")
        with self.database.session() as session:
            replacement = session.get(Artifact, replacement_media.id)
            replacement.created_at = datetime(2099, 1, 1, tzinfo=timezone.utc)

        with patch.object(
            subtitle_media, "resolve_media_source", wraps=subtitle_media.resolve_media_source
        ) as resolve_fallback:
            refreshed = self.service.review(
                self.session.id, [first_fallback.id, second_fallback.id]
            )["columns"]

        self.assertEqual(1, resolve_fallback.call_count)
        self.assertEqual(
            [replacement_media.id, replacement_media.id],
            [column["source_media_artifact_id"] for column in refreshed],
        )

    def test_saving_a_cut_descendant_preserves_its_media_resolution(self):
        cut = self._cut_subtitle(edit_revision="edit-1", content_hash="cut-hash")
        matching = self._media(
            "saved-cut-edit.mp4",
            role="media_edit_media",
            metadata={
                "media_edit_revision_id": "edit-1",
                "content_hash": "cut-hash",
            },
        )
        correction = self._artifact(
            "saved-cut-correction.srt",
            "correction",
            "1\n00:00:00,000 --> 00:00:02,000\nCorrection.\n",
            parent=cut,
        )
        selected = self.service.review(self.session.id, [correction.id])["columns"][0]

        saved = self.service.save_review(
            self.session.id,
            "correction",
            selected["revision"],
            [
                {
                    "start_ms": 0,
                    "end_ms": 2000,
                    "text": "Saved correction.",
                    "speaker": None,
                }
            ],
            source_artifact_id=correction.id,
        )
        saved_column = self.service.review(self.session.id, [saved["artifact_id"]])["columns"][0]

        self.assertEqual(matching.id, saved_column["source_media_artifact_id"])
        self.assertIsNone(saved_column["source_media_error"])

    def test_review_keeps_subtitles_usable_when_cut_media_is_missing(self):
        cut = self._cut_subtitle(edit_revision="missing-edit", content_hash="missing-hash")
        descendant = self._artifact(
            "missing-cut-correction.srt",
            "correction",
            "1\n00:00:00,000 --> 00:00:02,000\nStill reviewable.\n",
            parent=cut,
        )

        column = self.service.review(self.session.id, [descendant.id])["columns"][0]

        self.assertIsNone(column["source_media_artifact_id"])
        self.assertEqual(
            "A cut-derived subtitle requires a matching rendered edit; "
            "no available media matches its immutable identity.",
            column["source_media_error"],
        )
        self.assertEqual("Still reviewable.", column["segments"][0]["text"])

    def test_first_import_can_create_a_subtitle_document_at_revision_zero(self):
        result = self.service.save_review(
            self.session.id,
            "transcription",
            0,
            [
                {
                    "start_ms": 0,
                    "end_ms": 1500,
                    "text": "Imported directly into a fresh subtitle session.",
                    "speaker": None,
                }
            ],
        )

        self.assertEqual(1, result["revision"])
        payload = self.service.documents(self.session.id)
        self.assertEqual(1, payload["stages"]["transcription"]["revision"])
        self.assertEqual(
            "Imported directly into a fresh subtitle session.",
            payload["stages"]["transcription"]["segments"][0]["text"],
        )

    def test_first_import_dry_run_does_not_create_a_document(self):
        result = self.service.save_review(
            self.session.id,
            "transcription",
            0,
            [
                {
                    "start_ms": 0,
                    "end_ms": 1500,
                    "text": "Validate an import without saving it.",
                }
            ],
            dry_run=True,
        )

        self.assertEqual(True, result["dry_run"])
        self.assertEqual(True, result["validated"])
        self.assertEqual(self.session.id, result["session_id"])
        self.assertEqual("transcription", result["stage"])
        self.assertIsNone(result["document_id"])
        self.assertEqual(0, result["revision"])
        self.assertEqual(1, result["cue_count"])
        self.assertEqual(1, result["logical_passage_count"])
        with self.database.session() as session:
            document = session.scalar(
                select(Document).where(
                    Document.session_id == self.session.id,
                    Document.stage == "transcription",
                )
            )
            artifact = session.scalar(
                select(Artifact).where(
                    Artifact.session_id == self.session.id,
                    Artifact.role == "transcription",
                )
            )
        self.assertIsNone(document)
        self.assertIsNone(artifact)
        self.assertFalse(
            (self.session_dir / "reviewed_transcription_r1.srt").exists()
        )

    def test_comparison_groups_splits_and_saving_creates_reviewed_revision(self):
        source = self._artifact(
            "source.srt",
            "transcription",
            "1\n00:00:00,000 --> 00:00:02,000\nHello world.\n",
        )
        self._artifact(
            "corrected.srt",
            "correction",
            "1\n00:00:00,000 --> 00:00:01,000\nHello,\n\n2\n00:00:01,000 --> 00:00:02,000\nworld.\n",
            parent=source,
        )
        payload = self.service.documents(self.session.id)
        self.assertEqual(len(payload["rows"]), 1)
        self.assertEqual(len(payload["rows"][0]["correction"]), 2)
        self.assertTrue(payload["rows"][0]["changed"])

        revision = payload["stages"]["correction"]["revision"]
        result = self.service.save_review(
            self.session.id,
            "correction",
            revision,
            [{"start_ms": 0, "end_ms": 2000, "text": "Hello, world.", "speaker": None}],
        )
        self.assertEqual(result["revision"], revision + 1)
        reviewed = self.service.documents(self.session.id)
        self.assertTrue(reviewed["stages"]["correction"]["reviewed"])
        self.assertEqual(len(reviewed["stages"]["correction"]["segments"]), 1)
        with self.assertRaises(RuntimeError):
            self.service.save_review(
                self.session.id,
                "correction",
                revision,
                [
                    {
                        "start_ms": 0,
                        "end_ms": 2000,
                        "text": "Stale write",
                        "speaker": None,
                    }
                ],
            )

    def test_legacy_temporal_alignment_groups_many_to_one_without_lineage(self):
        source = self._artifact(
            "legacy-source.srt",
            "transcription",
            "1\n00:00:00,000 --> 00:00:01,000\nGood\n\n2\n00:00:01,000 --> 00:00:02,000\nmorning.\n",
        )
        self._artifact(
            "legacy-correction.srt",
            "correction",
            "1\n00:00:00,000 --> 00:00:02,000\nGood morning.\n",
            parent=source,
        )
        with self.database.session() as session:
            session.execute(delete(SegmentLineage))

        payload = self.service.documents(self.session.id)

        self.assertEqual(1, len(payload["rows"]))
        self.assertEqual(2, len(payload["rows"][0]["transcription"]))
        self.assertEqual(1, len(payload["rows"][0]["correction"]))

    def test_legacy_labels_become_structured_metadata_and_propagate(self):
        source = self._artifact(
            "diarized-source.srt",
            "transcription",
            "1\n00:00:00,000 --> 00:00:01,000\n[SPEAKER_0]: Hello.\n\n"
            "2\n00:00:01,100 --> 00:00:02,000\n[Speaker 1] Welcome.\n",
        )
        self._artifact(
            "diarized-correction.srt",
            "correction",
            "1\n00:00:00,000 --> 00:00:01,000\nHello.\n\n"
            "2\n00:00:01,100 --> 00:00:02,000\nWelcome.\n",
            parent=source,
        )

        payload = self.service.documents(self.session.id)

        self.assertEqual(
            [item["text"] for item in payload["stages"]["transcription"]["segments"]],
            ["Hello.", "Welcome."],
        )
        self.assertEqual(
            [
                item["speaker"]
                for item in payload["stages"]["transcription"]["segments"]
            ],
            ["SPEAKER_0", "Speaker 1"],
        )
        self.assertEqual(
            [item["speaker"] for item in payload["stages"]["correction"]["segments"]],
            ["SPEAKER_0", "Speaker 1"],
        )

    def test_timed_transcript_populates_plain_cue_speakers(self):
        artifact = self._artifact(
            "plain-transcription.srt",
            "transcription",
            "1\n00:00:00,000 --> 00:00:01,000\nHello.\n\n"
            "2\n00:00:01,100 --> 00:00:02,000\nWelcome.\n",
        )
        with self.database.session() as session:
            revision_id = session.get(Artifact, artifact.id).metadata_json[
                "revision_id"
            ]
        metadata_path = self.session_dir / "plain-transcription-words.json"
        metadata_path.write_text(
            json.dumps(
                {
                    "transcription": [
                        {
                            "speaker": "Speaker 0",
                            "offsets": {"from": 0, "to": 1000},
                            "text": "Hello.",
                            "words": [
                                {
                                    "speaker": "Speaker 0",
                                    "text": "Hello.",
                                    "offsets": {"from": 0, "to": 700},
                                }
                            ],
                        },
                        {
                            "speaker": "Speaker 1",
                            "offsets": {"from": 1100, "to": 2000},
                            "text": "Welcome.",
                            "words": [
                                {
                                    "speaker": "Speaker 1",
                                    "text": "Welcome.",
                                    "offsets": {"from": 1100, "to": 1800},
                                }
                            ],
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )

        self.handlers._store_timed_words(revision_id, metadata_path)
        payload = self.service.documents(self.session.id)

        self.assertEqual(
            [
                item["speaker"]
                for item in payload["stages"]["transcription"]["segments"]
            ],
            ["Speaker 0", "Speaker 1"],
        )

    def test_review_rejects_a_cue_that_crosses_speakers(self):
        self._artifact(
            "speaker-boundaries.srt",
            "transcription",
            "1\n00:00:00,000 --> 00:00:01,000\n[SPEAKER_0]: Hello.\n\n"
            "2\n00:00:01,000 --> 00:00:02,000\n[SPEAKER_1]: Welcome.\n",
        )
        payload = self.service.documents(self.session.id)

        with self.assertRaisesRegex(ValueError, "crosses a speaker boundary"):
            self.service.save_review(
                self.session.id,
                "transcription",
                payload["stages"]["transcription"]["revision"],
                [
                    {
                        "start_ms": 0,
                        "end_ms": 2000,
                        "text": "Hello. Welcome.",
                        "speaker": "SPEAKER_0",
                    }
                ],
            )

    def test_review_allows_existing_crosstalk_when_timing_and_speaker_are_preserved(self):
        self._artifact(
            "speaker-crosstalk.srt",
            "transcription",
            "1\n00:00:00,000 --> 00:00:02,000\n[SPEAKER_0]: Hello.\n\n"
            "2\n00:00:01,000 --> 00:00:03,000\n[SPEAKER_1]: Welcome.\n",
        )
        payload = self.service.documents(self.session.id)

        result = self.service.save_review(
            self.session.id,
            "transcription",
            payload["stages"]["transcription"]["revision"],
            [
                {
                    "start_ms": 0,
                    "end_ms": 2000,
                    "text": "Hello there.",
                    "speaker": "SPEAKER_0",
                },
                {
                    "start_ms": 1000,
                    "end_ms": 3000,
                    "text": "Welcome.",
                    "speaker": "SPEAKER_1",
                },
            ],
        )

        self.assertEqual(2, result["revision"])
        reviewed = self.service.documents(self.session.id)["stages"]["transcription"]
        self.assertEqual(
            ["Hello there.", "Welcome."],
            [item["text"] for item in reviewed["segments"]],
        )

    def test_review_allows_speaker_label_correction_on_existing_crosstalk_cue(self):
        self._artifact(
            "speaker-crosstalk-label.srt",
            "transcription",
            "1\n00:00:00,000 --> 00:00:02,000\n[wytsk]: Hello.\n\n"
            "2\n00:00:01,000 --> 00:00:03,000\n[SPEAKER_1]: Welcome.\n",
        )
        payload = self.service.documents(self.session.id)

        result = self.service.save_review(
            self.session.id,
            "transcription",
            payload["stages"]["transcription"]["revision"],
            [
                {
                    "start_ms": 0,
                    "end_ms": 2000,
                    "text": "Hello.",
                    "speaker": "Wytske Dijkstra",
                },
                {
                    "start_ms": 1000,
                    "end_ms": 3000,
                    "text": "Welcome.",
                    "speaker": "SPEAKER_1",
                },
            ],
        )

        self.assertEqual(2, result["revision"])
        reviewed = self.service.documents(self.session.id)["stages"]["transcription"]
        self.assertEqual(
            ["Wytske Dijkstra", "SPEAKER_1"],
            [item["speaker"] for item in reviewed["segments"]],
        )

    def test_reviewed_upstream_revision_stales_only_derived_artifacts(self):
        source = self._artifact(
            "source-for-descendants.srt",
            "transcription",
            "1\n00:00:00,000 --> 00:00:02,000\nHello world.\n",
        )
        correction = self._artifact(
            "correction-for-descendants.srt",
            "correction",
            "1\n00:00:00,000 --> 00:00:02,000\nHello, world.\n",
            parent=source,
        )
        translation = self._artifact(
            "translation-child.srt",
            "translation",
            "1\n00:00:00,000 --> 00:00:02,000\nWitaj, świecie.\n",
            parent=correction,
        )
        payload = self.service.documents(self.session.id)

        self.service.save_review(
            self.session.id,
            "correction",
            payload["stages"]["correction"]["revision"],
            [
                {
                    "start_ms": 0,
                    "end_ms": 2000,
                    "text": "Hello, beautiful world.",
                    "speaker": None,
                }
            ],
        )

        with self.database.session() as session:
            self.assertEqual("current", session.get(Artifact, source.id).state)
            self.assertEqual("stale", session.get(Artifact, correction.id).state)
            self.assertEqual("stale", session.get(Artifact, translation.id).state)
            reviewed = session.scalar(
                select(Artifact)
                .where(
                    Artifact.session_id == self.session.id,
                    Artifact.role == "correction",
                    Artifact.state == "current",
                )
                .order_by(Artifact.created_at.desc())
            )
            self.assertTrue(reviewed.metadata_json["reviewed"])

    def test_exact_review_loads_only_requested_historical_artifacts(self):
        source = self._artifact(
            "exact-source.srt",
            "transcription",
            "1\n00:00:00,000 --> 00:00:02,000\nOriginal.\n",
        )
        first = self._artifact(
            "first-correction.srt",
            "correction",
            "1\n00:00:00,000 --> 00:00:02,000\nFirst correction.\n",
            parent=source,
        )
        second = self._artifact(
            "second-correction.srt",
            "correction",
            "1\n00:00:00,000 --> 00:00:02,000\nSecond correction.\n",
            parent=source,
        )

        catalog = self.service.catalog(self.session.id)
        self.assertEqual(
            {source.id, first.id, second.id},
            {item["artifact_id"] for item in catalog["items"]},
        )
        payload = self.service.review(self.session.id, [first.id])

        self.assertEqual(first.id, payload["primary_artifact_id"])
        self.assertEqual(
            [first.id], [item["artifact_id"] for item in payload["columns"]]
        )
        self.assertEqual(
            "First correction.", payload["columns"][0]["segments"][0]["text"]
        )
        self.assertNotIn("Second correction.", json.dumps(payload))

    def test_a_translation_names_the_version_it_was_made_from(self):
        srt = "1\n00:00:00,000 --> 00:00:02,000\n%s\n"
        source = self._artifact("heard.srt", "transcription", srt % "Good morning.")
        corrected = self._artifact(
            "corrected.srt", "correction", srt % "Good morning!", parent=source
        )
        first = self._artifact(
            "german.srt", "translation", srt % "Guten Morgen!", parent=corrected
        )
        imported = self._artifact("french.srt", "translation", srt % "Bonjour !")
        saved = self.service.save_review(
            self.session.id,
            "translation",
            1,
            [{"start_ms": 0, "end_ms": 2000, "text": "Guten Morgen.", "speaker": None}],
            source_artifact_id=first.id,
        )

        sources = {
            item["artifact_id"]: item["source_artifact_id"]
            for item in self.service.catalog(self.session.id)["items"]
        }
        self.assertEqual(sources[first.id], corrected.id)
        # Its parent is the version before it; the source is further up.
        self.assertEqual(sources[saved["artifact_id"]], corrected.id)
        self.assertIsNone(sources[imported.id])
        self.assertIsNone(sources[corrected.id])

    def test_exact_review_supports_same_stage_revisions_and_bounds_comparison(self):
        source = self._artifact(
            "same-stage-source.srt",
            "transcription",
            "1\n00:00:00,000 --> 00:00:02,000\nOriginal.\n",
        )
        first = self._artifact(
            "same-stage-one.srt",
            "correction",
            "1\n00:00:00,000 --> 00:00:02,000\nOne.\n",
            parent=source,
        )
        second = self._artifact(
            "same-stage-two.srt",
            "correction",
            "1\n00:00:00,000 --> 00:00:02,000\nTwo.\n",
            parent=source,
        )
        payload = self.service.review(self.session.id, [first.id, second.id])

        self.assertEqual(1, len(payload["rows"]))
        self.assertEqual("One.", payload["rows"][0]["cells"][first.id][0]["text"])
        self.assertEqual("Two.", payload["rows"][0]["cells"][second.id][0]["text"])
        with self.assertRaisesRegex(ValueError, "At most 4"):
            self.service.review(
                self.session.id, [source.id, first.id, second.id, "four", "five"]
            )

    def test_exact_review_compares_independent_transcription_revisions(self):
        first = self._artifact(
            "transcription-one.srt",
            "transcription",
            "1\n00:00:00,000 --> 00:00:02,000\nFirst engine result.\n",
        )
        second = self._artifact(
            "transcription-two.srt",
            "transcription",
            "1\n00:00:00,000 --> 00:00:02,000\nSecond engine result.\n",
        )

        catalog = self.service.catalog(self.session.id)
        transcription_ids = [
            item["artifact_id"]
            for item in catalog["items"]
            if item["stage"] == "transcription"
        ]
        payload = self.service.review(self.session.id, [first.id, second.id])

        self.assertEqual({first.id, second.id}, set(transcription_ids))
        self.assertEqual(
            ["transcription", "transcription"],
            [column["stage"] for column in payload["columns"]],
        )
        self.assertEqual(
            "First engine result.", payload["rows"][0]["cells"][first.id][0]["text"]
        )
        self.assertEqual(
            "Second engine result.",
            payload["rows"][0]["cells"][second.id][0]["text"],
        )

    def test_reviewing_historical_artifact_branches_from_that_exact_revision(self):
        source = self._artifact(
            "branch-source.srt",
            "transcription",
            "1\n00:00:00,000 --> 00:00:02,000\nOriginal.\n",
        )
        correction = self._artifact(
            "branch-correction.srt",
            "correction",
            "1\n00:00:00,000 --> 00:00:02,000\nCorrected.\n",
            parent=source,
        )
        exact = self.service.review(self.session.id, [correction.id])["columns"][0]

        result = self.service.save_review(
            self.session.id,
            "correction",
            exact["revision"],
            [
                {
                    "start_ms": 0,
                    "end_ms": 2000,
                    "text": "Reviewed branch.",
                    "speaker": None,
                }
            ],
            source_artifact_id=correction.id,
        )

        with self.database.session() as session:
            edge = session.get(ArtifactEdge, (correction.id, result["artifact_id"]))
            self.assertIsNotNone(edge)
            artifact = session.get(Artifact, result["artifact_id"])
            self.assertEqual(
                result["revision_id"], artifact.metadata_json["revision_id"]
            )

    def test_exact_review_uses_a_fixed_query_budget_independent_of_history(self):
        artifacts = [
            self._artifact(
                f"bounded-{index}.srt",
                "correction",
                f"1\n00:00:00,000 --> 00:00:02,000\nVersion {index}.\n",
            )
            for index in range(12)
        ]
        select_count = 0

        def count_selects(
            _connection, _cursor, statement, _parameters, _context, _executemany
        ):
            nonlocal select_count
            if statement.lstrip().upper().startswith("SELECT"):
                select_count += 1

        event.listen(self.database.engine, "before_cursor_execute", count_selects)
        try:
            payload = self.service.review(self.session.id, [artifacts[0].id])
        finally:
            event.remove(self.database.engine, "before_cursor_execute", count_selects)

        self.assertEqual("Version 0.", payload["columns"][0]["segments"][0]["text"])
        baseline_count = select_count
        for index in range(48):
            self._artifact(
                f"larger-history-{index}.srt", "correction",
                f"1\n00:00:00,000 --> 00:00:02,000\nLater {index}.\n",
            )
        select_count = 0
        event.listen(self.database.engine, "before_cursor_execute", count_selects)
        try:
            repeated = self.service.review(self.session.id, [artifacts[0].id])
        finally:
            event.remove(self.database.engine, "before_cursor_execute", count_selects)
        self.assertEqual(payload, repeated)
        self.assertEqual(baseline_count, select_count)
        # One coherent subtitle-composition settings snapshot adds a fixed 14
        # reads; lineage, recording resolution, and primary-source fallback
        # remain bounded independently of subtitle history length.
        self.assertLessEqual(select_count, 21)


if __name__ == "__main__":
    unittest.main()
