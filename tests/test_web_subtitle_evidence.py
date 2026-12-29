import json
import math
import shutil
import subprocess
import tempfile
import threading
import unittest
import wave
from array import array
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sqlalchemy import select

from pandrator.logic.dubbing import cloud_stt
from pandrator.logic.dubbing.transcription import (
    ExternalToolError,
    extract_audio_excerpt,
)
from pandrator.logic.timeline_audio import timeline_audio_filter
from pandrator.web.api import create_app
from pandrator.web.auth import BootstrapTokenStore
from pandrator.web.models import (
    Artifact,
    Document,
    DocumentRevision,
    Segment,
    SessionSource,
    SourceAsset,
    SubtitleEvidence,
)
from pandrator.web.schemas import (
    SubtitleEvidenceCreateRequest,
    SubtitleEvidenceResolveRequest,
)
from pandrator.web.source_resolution import resolve_primary_source
from pandrator.web.workflow_handlers import WorkflowHandlers
from tests.web_test_support import prepare_web_test_data_root


class SubtitleEvidenceBackendTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        prepare_web_test_data_root(self.temporary.name)
        bootstrap = BootstrapTokenStore()
        token = bootstrap.issue()
        self.app = create_app(
            data_root=self.temporary.name,
            testing=True,
            bootstrap_tokens=bootstrap,
            background_maintenance=False,
        )
        self.client = self.app.test_client()
        csrf = self.client.post(
            "/api/v1/auth/bootstrap", json={"token": token}
        ).get_json()["csrf_token"]
        self.headers = {"X-CSRF-Token": csrf}
        self.services = self.app.extensions["pandrator"]["services"]
        self.session = self.services.sessions.create(
            "Evidence", workflow_kind="subtitles"
        )
        self.subtitle_path = (
            self.services.paths.sessions / self.session.storage_key / "source.srt"
        )
        self.subtitle_path.parent.mkdir(parents=True, exist_ok=True)
        self.subtitle_path.write_text("1\n00:00:10,000 --> 00:00:12,000\nhello\n")
        self.subtitle = self.services.artifacts.register(
            self.subtitle_path,
            kind="srt",
            role="transcription",
            session_id=self.session.id,
            metadata={},
        )
        self.media_path = (
            self.services.paths.sessions / self.session.storage_key / "media.mp4"
        )
        self.media_path.write_bytes(b"not-decoded-by-unit-test")
        self.media = self.services.artifacts.register(
            self.media_path,
            kind="mp4",
            role="upload",
            session_id=self.session.id,
        )
        with self.services.database.session() as session:
            document = Document(
                session_id=self.session.id,
                stage="transcription",
                language="en",
            )
            session.add(document)
            session.flush()
            revision = DocumentRevision(
                document_id=document.id,
                revision_number=1,
                content_hash="revision-hash",
            )
            session.add(revision)
            session.flush()
            segment = Segment(
                revision_id=revision.id,
                ordinal=0,
                start_ms=10_000,
                end_ms=12_000,
                text="hello",
            )
            session.add(segment)
            session.flush()
            document.active_revision_id = revision.id
            stored = session.get(type(self.subtitle), self.subtitle.id)
            stored.metadata_json = {"revision_id": revision.id}

        self.revision_id = revision.id

    def _cut_subtitle(
        self,
        *,
        edit_revision="edit-1",
        content_hash="edit-hash",
        filename=None,
        parent_ids=None,
    ):
        path = (
            self.services.paths.sessions
            / self.session.storage_key
            / (filename or f"cut-{edit_revision}.srt")
        )
        path.write_text("1\n00:00:10,000 --> 00:00:12,000\nhello\n")
        return self.services.artifacts.register(
            path,
            kind="srt",
            role="media_edit_subtitles",
            session_id=self.session.id,
            parent_ids=parent_ids or [self.media.id],
            metadata={
                "revision_id": self.revision_id,
                "media_edit_revision_id": edit_revision,
                "content_hash": content_hash,
            },
        )

    def _rendered_media(self, *, edit_revision, content_hash, name):
        path = self.services.paths.sessions / self.session.storage_key / name
        path.write_bytes(f"rendered-{edit_revision}".encode())
        return self.services.artifacts.register(
            path,
            kind="mp4",
            role="media_edit_media",
            session_id=self.session.id,
            metadata={
                "media_edit_revision_id": edit_revision,
                "content_hash": content_hash,
            },
        )

    def tearDown(self):
        self.services.database.dispose()
        self.temporary.cleanup()

    def test_create_validates_revision_cue_and_enqueue_shape(self):
        response = self.client.post(
            f"/api/v1/sessions/{self.session.id}/subtitle-evidence",
            json={
                "source_artifact_id": self.subtitle.id,
                "cue_id": 1,
                "reason": "The cue is inaccurate.",
                "routes": ["whisper", "moss"],
            },
            headers=self.headers,
        )
        self.assertEqual(202, response.status_code, response.get_json())
        payload = response.get_json()
        record = payload["record"]
        self.assertEqual(8_000, record["clip_start_ms"])
        self.assertEqual(14_000, record["clip_end_ms"])
        self.assertEqual(self.media.id, record["source_media_artifact_id"])
        self.assertEqual(
            {"evidence_id", "session_id"},
            set(
                payload["job"]["id"]
                and self.services.jobs.get(record["job_id"]).payload_json
            ),
        )
        self.assertEqual("subtitle.evidence", payload["job"]["kind"])
        self.assertIn(
            f"subtitle-evidence:{record['id']}",
            self.services.jobs.get(record["job_id"]).resource_keys_json,
        )

        bad = self.client.post(
            f"/api/v1/sessions/{self.session.id}/subtitle-evidence",
            json={
                "source_artifact_id": self.subtitle.id,
                "cue_id": 2,
                "reason": "missing cue",
                "routes": ["whisper"],
            },
            headers=self.headers,
        )
        self.assertEqual(422, bad.status_code)

    def test_worker_uses_media_snapshot_even_if_primary_source_changes(self):
        created = self.services.subtitle_evidence.request(
            self.session.id,
            {
                "source_artifact_id": self.subtitle.id,
                "cue_id": 1,
                "reason": "Pin the exact media used by this request.",
                "routes": ["whisper"],
            },
        )
        replacement_path = (
            self.services.paths.sessions / self.session.storage_key / "replacement.mp4"
        )
        replacement_path.write_bytes(b"new-primary")
        replacement = self.services.artifacts.register(
            replacement_path,
            kind="mp4",
            role="upload",
            session_id=self.session.id,
        )

        with self.services.database.session() as session:
            self.assertEqual(
                replacement.id,
                resolve_primary_source(session, self.session.id).artifact.id,
            )
            evidence = session.get(SubtitleEvidence, created["record"]["id"])
            pinned = self.services.subtitle_evidence._pinned_media(session, evidence)

        self.assertEqual(self.media.id, pinned.id)

    def test_cut_lineage_pins_matching_rendered_media_for_descendants(self):
        cut = self._cut_subtitle(edit_revision="edit-1", content_hash="cut-hash")
        matching = self._rendered_media(
            edit_revision="edit-1", content_hash="cut-hash", name="edit-1.mp4"
        )
        self._rendered_media(
            edit_revision="edit-2", content_hash="new-hash", name="edit-2.mp4"
        )
        replacement_path = (
            self.services.paths.sessions / self.session.storage_key / "new-primary.mp4"
        )
        replacement_path.write_bytes(b"new-primary")
        self.services.artifacts.register(
            replacement_path,
            kind="mp4",
            role="upload",
            session_id=self.session.id,
        )

        correction_path = (
            self.services.paths.sessions / self.session.storage_key / "correction.srt"
        )
        correction_path.write_text("1\n00:00:10,000 --> 00:00:12,000\nhello\n")
        correction = self.services.artifacts.register(
            correction_path,
            kind="srt",
            role="correction",
            session_id=self.session.id,
            parent_ids=[cut.id],
            metadata={
                "revision_id": self.revision_id,
                "source_artifact_id": cut.id,
            },
        )
        translation_path = (
            self.services.paths.sessions / self.session.storage_key / "translation.srt"
        )
        translation_path.write_text(
            "1\n00:00:10,000 --> 00:00:12,000\nhello translated\n"
        )
        translation = self.services.artifacts.register(
            translation_path,
            kind="srt",
            role="translation",
            session_id=self.session.id,
            parent_ids=[correction.id],
            metadata={
                "revision_id": self.revision_id,
                "source_artifact_id": correction.id,
            },
        )

        for source in (cut, translation):
            created = self.services.subtitle_evidence.request(
                self.session.id,
                {
                    "source_artifact_id": source.id,
                    "cue_id": 1,
                    "reason": "Use the exact rendered cut.",
                    "routes": ["whisper"],
                },
            )
            self.assertEqual(matching.id, created["record"]["source_media_artifact_id"])

    def test_cut_lineage_allows_multiple_ancestors_with_same_identity(self):
        first_cut = self._cut_subtitle(
            edit_revision="edit-1", content_hash="cut-hash", filename="cut-first.srt"
        )
        second_cut = self._cut_subtitle(
            edit_revision="edit-1", content_hash="cut-hash", filename="cut-second.srt"
        )
        matching = self._rendered_media(
            edit_revision="edit-1", content_hash="cut-hash", name="edit-1.mp4"
        )
        correction_path = (
            self.services.paths.sessions / self.session.storage_key / "same-cut.srt"
        )
        correction_path.write_text("1\n00:00:10,000 --> 00:00:12,000\nhello\n")
        correction = self.services.artifacts.register(
            correction_path,
            kind="srt",
            role="correction",
            session_id=self.session.id,
            parent_ids=[first_cut.id, second_cut.id],
            metadata={
                "revision_id": self.revision_id,
                "source_artifact_id": first_cut.id,
            },
        )

        created = self.services.subtitle_evidence.request(
            self.session.id,
            {
                "source_artifact_id": correction.id,
                "cue_id": 1,
                "reason": "Both parents describe the same cut.",
                "routes": ["whisper"],
            },
        )
        self.assertEqual(matching.id, created["record"]["source_media_artifact_id"])

    def test_cut_lineage_rejects_conflicting_ancestor_identities(self):
        first_cut = self._cut_subtitle(
            edit_revision="edit-1", content_hash="cut-hash", filename="cut-first.srt"
        )
        second_cut = self._cut_subtitle(
            edit_revision="edit-2", content_hash="new-hash", filename="cut-second.srt"
        )
        correction_path = (
            self.services.paths.sessions / self.session.storage_key / "conflict.srt"
        )
        correction_path.write_text("1\n00:00:10,000 --> 00:00:12,000\nhello\n")
        correction = self.services.artifacts.register(
            correction_path,
            kind="srt",
            role="correction",
            session_id=self.session.id,
            parent_ids=[first_cut.id, second_cut.id],
            metadata={
                "revision_id": self.revision_id,
                "source_artifact_id": first_cut.id,
            },
        )

        with self.assertRaisesRegex(ValueError, "identity is ambiguous"):
            self.services.subtitle_evidence.request(
                self.session.id,
                {
                    "source_artifact_id": correction.id,
                    "cue_id": 1,
                    "reason": "Reject conflicting cut identities.",
                    "routes": ["whisper"],
                },
            )

    def test_cut_lineage_rejects_missing_deleted_or_foreign_rendered_media(self):
        cut = self._cut_subtitle(edit_revision="edit-1", content_hash="cut-hash")
        values = {
            "source_artifact_id": cut.id,
            "cue_id": 1,
            "reason": "Require the matching rendered cut.",
            "routes": ["whisper"],
        }
        with self.assertRaisesRegex(ValueError, "matching rendered edit"):
            self.services.subtitle_evidence.request(self.session.id, values)

        foreign_session = self.services.sessions.create(
            "Foreign", workflow_kind="media_edit"
        )
        foreign_path = (
            self.services.paths.sessions / foreign_session.storage_key / "foreign.mp4"
        )
        foreign_path.parent.mkdir(parents=True, exist_ok=True)
        foreign_path.write_bytes(b"foreign")
        self.services.artifacts.register(
            foreign_path,
            kind="mp4",
            role="media_edit_media",
            session_id=foreign_session.id,
            metadata={
                "media_edit_revision_id": "edit-1",
                "content_hash": "cut-hash",
            },
        )
        with self.assertRaisesRegex(ValueError, "matching rendered edit"):
            self.services.subtitle_evidence.request(self.session.id, values)

        matching = self._rendered_media(
            edit_revision="edit-1", content_hash="cut-hash", name="edit-1.mp4"
        )
        with self.services.database.session() as session:
            session.get(Artifact, matching.id).state = "deleted"
        with self.assertRaisesRegex(ValueError, "matching rendered edit"):
            self.services.subtitle_evidence.request(self.session.id, values)

    def test_cut_descendant_rejects_deleted_cut_parent_provenance(self):
        cut = self._cut_subtitle(edit_revision="edit-1", content_hash="cut-hash")
        correction_path = (
            self.services.paths.sessions / self.session.storage_key / "deleted-cut.srt"
        )
        correction_path.write_text("1\n00:00:10,000 --> 00:00:12,000\nhello\n")
        correction = self.services.artifacts.register(
            correction_path,
            kind="srt",
            role="correction",
            session_id=self.session.id,
            parent_ids=[cut.id],
            metadata={
                "revision_id": self.revision_id,
                "source_artifact_id": cut.id,
            },
        )
        with self.services.database.session() as session:
            session.get(Artifact, cut.id).state = "deleted"

        with self.assertRaisesRegex(
            ValueError,
            f"artifact {correction.id} declares parent {cut.id}, which is deleted",
        ):
            self.services.subtitle_evidence.request(
                self.session.id,
                {
                    "source_artifact_id": correction.id,
                    "cue_id": 1,
                    "reason": "Deleted cut ancestry must fail closed.",
                    "routes": ["whisper"],
                },
            )

    def test_provenance_error_names_a_missing_parent(self):
        correction_path = (
            self.services.paths.sessions / self.session.storage_key / "missing-parent.srt"
        )
        correction_path.write_text("1\n00:00:10,000 --> 00:00:12,000\nhello\n")
        correction = self.services.artifacts.register(
            correction_path,
            kind="srt",
            role="correction",
            session_id=self.session.id,
            metadata={
                "revision_id": self.revision_id,
                "source_artifact_id": "no-such-artifact",
            },
        )

        with self.assertRaisesRegex(
            ValueError,
            f"artifact {correction.id} declares parent no-such-artifact, which does not exist",
        ):
            self.services.subtitle_evidence.request(
                self.session.id,
                {
                    "source_artifact_id": correction.id,
                    "cue_id": 1,
                    "reason": "A missing parent must fail closed.",
                    "routes": ["whisper"],
                },
            )

    def test_cut_descendant_rejects_foreign_metadata_parent(self):
        foreign_session = self.services.sessions.create(
            "Foreign", workflow_kind="media_edit"
        )
        foreign_path = (
            self.services.paths.sessions / foreign_session.storage_key / "foreign-cut.srt"
        )
        foreign_path.parent.mkdir(parents=True, exist_ok=True)
        foreign_path.write_text("1\n00:00:10,000 --> 00:00:12,000\nhello\n")
        foreign_cut = self.services.artifacts.register(
            foreign_path,
            kind="srt",
            role="media_edit_subtitles",
            session_id=foreign_session.id,
            metadata={"media_edit_revision_id": "edit-foreign", "content_hash": "hash"},
        )
        correction_path = (
            self.services.paths.sessions / self.session.storage_key / "foreign-parent.srt"
        )
        correction_path.write_text("1\n00:00:10,000 --> 00:00:12,000\nhello\n")
        correction = self.services.artifacts.register(
            correction_path,
            kind="srt",
            role="correction",
            session_id=self.session.id,
            parent_ids=[foreign_cut.id],
            metadata={
                "revision_id": self.revision_id,
                "source_artifact_id": foreign_cut.id,
            },
        )

        with self.assertRaisesRegex(
            ValueError,
            f"declares parent {foreign_cut.id}, which is neither owned by nor attached",
        ):
            self.services.subtitle_evidence.request(
                self.session.id,
                {
                    "source_artifact_id": correction.id,
                    "cue_id": 1,
                    "reason": "Foreign cut ancestry must fail closed.",
                    "routes": ["whisper"],
                },
            )

    def test_cut_lineage_allows_current_attached_foreign_sources_then_fails_detached(self):
        foreign_session = self.services.sessions.create(
            "Foreign", workflow_kind="media_edit"
        )
        foreign_media_path = (
            self.services.paths.sessions / foreign_session.storage_key / "foreign.mp4"
        )
        foreign_media_path.parent.mkdir(parents=True, exist_ok=True)
        foreign_media_path.write_bytes(b"foreign-media")
        foreign_media = self.services.artifacts.register(
            foreign_media_path,
            kind="mp4",
            role="upload",
            session_id=foreign_session.id,
        )
        foreign_transcript_path = (
            self.services.paths.sessions / foreign_session.storage_key / "foreign.srt"
        )
        foreign_transcript_path.write_text(
            "1\n00:00:10,000 --> 00:00:12,000\nhello\n"
        )
        foreign_transcript = self.services.artifacts.register(
            foreign_transcript_path,
            kind="srt",
            role="transcription",
            session_id=foreign_session.id,
        )
        with self.services.database.session() as session:
            media_asset = SourceAsset(
                workspace_id=session.get_one(Artifact, foreign_media.id).workspace_id,
                artifact_id=foreign_media.id,
                display_name="Attached foreign media",
                kind="mp4",
                mime_type="video/mp4",
            )
            transcript_asset = SourceAsset(
                workspace_id=session.get_one(Artifact, foreign_transcript.id).workspace_id,
                artifact_id=foreign_transcript.id,
                display_name="Attached foreign transcript",
                kind="srt",
                mime_type="application/x-subrip",
            )
            session.add_all([media_asset, transcript_asset])
            session.flush()
            session.add_all(
                [
                    SessionSource(
                        session_id=self.session.id,
                        source_asset_id=media_asset.id,
                        role="primary",
                        is_current=True,
                    ),
                    SessionSource(
                        session_id=self.session.id,
                        source_asset_id=transcript_asset.id,
                        role="transcript",
                        is_current=True,
                    ),
                ]
            )

        cut = self._cut_subtitle(
            edit_revision="edit-attached",
            content_hash="attached-hash",
            parent_ids=[foreign_media.id, foreign_transcript.id],
        )
        matching = self._rendered_media(
            edit_revision="edit-attached",
            content_hash="attached-hash",
            name="edit-attached.mp4",
        )
        values = {
            "source_artifact_id": cut.id,
            "cue_id": 1,
            "reason": "Use current attached foreign ancestry.",
            "routes": ["whisper"],
        }
        created = self.services.subtitle_evidence.request(self.session.id, values)
        self.assertEqual(matching.id, created["record"]["source_media_artifact_id"])

        with self.services.database.session() as session:
            links = session.scalars(
                select(SessionSource).where(
                    SessionSource.session_id == self.session.id,
                    SessionSource.source_asset_id.in_(
                        [media_asset.id, transcript_asset.id]
                    ),
                )
            ).all()
            for link in links:
                link.is_current = False
        with self.assertRaisesRegex(ValueError, "Subtitle provenance is unavailable"):
            self.services.subtitle_evidence.request(self.session.id, values)

    def test_pinned_attached_foreign_media_fails_after_detach_without_repinning(self):
        foreign_session = self.services.sessions.create(
            "Foreign", workflow_kind="subtitles"
        )
        foreign_media_path = (
            self.services.paths.sessions / foreign_session.storage_key / "foreign.mp4"
        )
        foreign_media_path.parent.mkdir(parents=True, exist_ok=True)
        foreign_media_path.write_bytes(b"foreign-media")
        foreign_media = self.services.artifacts.register(
            foreign_media_path,
            kind="mp4",
            role="upload",
            session_id=foreign_session.id,
        )
        with self.services.database.session() as session:
            media_asset = SourceAsset(
                workspace_id=session.get_one(Artifact, foreign_media.id).workspace_id,
                artifact_id=foreign_media.id,
                display_name="Attached foreign media",
                kind="mp4",
                mime_type="video/mp4",
            )
            session.add(media_asset)
            session.flush()
            link = SessionSource(
                session_id=self.session.id,
                source_asset_id=media_asset.id,
                role="primary",
                is_current=True,
            )
            session.add(link)
            session.flush()
            link_id = link.id

        created = self.services.subtitle_evidence.request(
            self.session.id,
            {
                "source_artifact_id": self.subtitle.id,
                "cue_id": 1,
                "reason": "Pin attached foreign media.",
                "routes": ["whisper"],
            },
        )
        self.assertEqual(foreign_media.id, created["record"]["source_media_artifact_id"])
        with self.services.database.session() as session:
            evidence = session.get(SubtitleEvidence, created["record"]["id"])
            self.assertEqual(foreign_media.id, self.services.subtitle_evidence._pinned_media(
                session, evidence
            ).id)
            session.get(SessionSource, link_id).is_current = False

        with self.services.database.session() as session:
            evidence = session.get(SubtitleEvidence, created["record"]["id"])
            with self.assertRaisesRegex(ValueError, "source media pinned"):
                self.services.subtitle_evidence._pinned_media(session, evidence)

    def test_default_workflow_handler_executes_queued_evidence_request(self):
        created = self.services.subtitle_evidence.request(
            self.session.id,
            {
                "source_artifact_id": self.subtitle.id,
                "cue_id": 1,
                "reason": "Run through the default worker adapter.",
                "routes": ["whisper"],
            },
        )
        handler = WorkflowHandlers(
            self.services.database,
            self.services.paths,
            jobs=self.services.jobs,
        )

        def fake_extract(_source_path, output_dir, basename, *_args, **_kwargs):
            output = Path(output_dir) / f"{basename}.wav"
            output.write_bytes(b"RIFF-audio")
            return str(output)

        def fake_transcribe(output_dir, *_args, **_kwargs):
            output = Path(output_dir) / "transcript.json"
            output.write_text(
                json.dumps(
                    {
                        "schema": "pandrator.transcript.v1",
                        "segments": [
                            {
                                "id": "witness",
                                "start_ms": 2_000,
                                "end_ms": 4_000,
                                "text": "hello",
                                "words": [
                                    {"text": "hello", "start_ms": 2_000, "end_ms": 4_000}
                                ],
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            return SimpleNamespace(
                word_timestamps_path=str(output),
                engine="test-asr",
                compute_backend="cpu",
            )

        with (
            patch(
                "pandrator.web.subtitle_evidence.extract_audio_excerpt",
                side_effect=fake_extract,
            ),
            patch(
                "pandrator.web.subtitle_evidence.transcribe_source_file_with_metadata",
                side_effect=fake_transcribe,
            ),
            patch.object(
                handler.subtitle_evidence.workspace_settings,
                "resolve",
                return_value=({"stt": {"stt_engine": "whisper"}}, "settings-hash"),
            ),
            patch(
                "pandrator.web.subtitle_evidence.hydrate_stt_settings",
                return_value={"stt_engine": "whisper"},
            ),
        ):
            result = handler.run_subtitle_evidence(
                {"evidence_id": created["record"]["id"]},
                lambda *_args: None,
                threading.Event(),
            )

        self.assertEqual("completed", result["status"])

    def test_new_stt_routes_execute_and_persist_timing_provenance(self):
        expected_methods = {
            "whisper": "dtw",
            "moss": "ctc",
            "parakeet": "native",
            "qwen3": "qwen3_forced_aligner",
            "azure_mai_transcribe_1_5": "native",
            "azure_mai_transcribe_2": "native",
            "azure_mai_transcribe_2_5": "native",
        }

        def fake_extract(_source_path, output_dir, basename, *_args, **_kwargs):
            output = Path(output_dir) / f"{basename}.wav"
            output.write_bytes(b"RIFF-audio")
            return str(output)

        for route, expected_method in expected_methods.items():
            with self.subTest(route=route):
                created = self.services.subtitle_evidence.request(
                    self.session.id,
                    {
                        "source_artifact_id": self.subtitle.id,
                        "cue_id": 1,
                        "reason": f"Check {route} evidence route.",
                        "routes": [route],
                    },
                )
                calls: list[str] = []

                def fake_transcribe(
                    output_dir,
                    _source,
                    settings,
                    route_id=route,
                    route_calls=calls,
                    **_kwargs,
                ):
                    route_calls.append(str(settings["stt_engine"]))
                    if route_id == "azure_mai_transcribe_2_5":
                        self.assertEqual("verbatim", settings["stt_transcribe_style"])
                    output = Path(output_dir) / "transcript.json"
                    metadata = {"engine": route_id}
                    if route_id == "azure_mai_transcribe_1_5":
                        metadata["usage"] = {"kind": "not_applicable"}
                    elif route_id == "azure_mai_transcribe_2":
                        metadata["usage"] = {
                            "estimated_cost_usd": 0.000055,
                            "currency": "USD",
                            "billable_audio_seconds": 2,
                            "billing_increment_seconds": 1,
                            "cost_source": "published_list_price_estimate",
                            "price_effective_until": "2026-12-31",
                            "usage_reported_by_provider": False,
                        }
                    output.write_text(
                        json.dumps(
                            {
                                "schema": "pandrator.transcript.v1",
                                "source_format": route_id,
                                "language": "en",
                                "metadata": metadata,
                                "segments": [
                                    {
                                        "text": "hello",
                                        "start_ms": 2_000,
                                        "end_ms": 4_000,
                                        "words": [
                                            {
                                                "text": "hello",
                                                "start_ms": 2_000,
                                                "end_ms": 4_000,
                                            }
                                        ],
                                    }
                                ],
                            }
                        ),
                        encoding="utf-8",
                    )
                    return SimpleNamespace(
                        word_timestamps_path=str(output),
                        engine=route_id,
                        compute_backend=(
                            "remote"
                            if route_id in {
                                "azure_mai_transcribe_1_5",
                                "azure_mai_transcribe_2",
                                "azure_mai_transcribe_2_5",
                            }
                            else "cpu"
                        ),
                    )

                with (
                    patch(
                        "pandrator.web.subtitle_evidence.extract_audio_excerpt",
                        side_effect=fake_extract,
                    ),
                    patch(
                        "pandrator.web.subtitle_evidence.transcribe_source_file_with_metadata",
                        side_effect=fake_transcribe,
                    ),
                    patch.object(
                        self.services.subtitle_evidence.workspace_settings,
                        "resolve",
                        return_value=(
                            {"stt": {"stt_engine": route, "stt_language": "en"}},
                            "settings-hash",
                        ),
                    ),
                    patch(
                        "pandrator.web.subtitle_evidence.hydrate_stt_settings",
                        side_effect=lambda _database, _paths, values, *, session_id: (
                            self.assertEqual(self.session.id, session_id) or dict(values)
                        ),
                    ),
                ):
                    result = self.services.subtitle_evidence.run_request(
                        created["record"]["id"],
                        lambda *_args: None,
                        threading.Event(),
                    )

                self.assertEqual([route], calls)
                self.assertEqual("completed", result["status"])
                candidate = result["candidates"][0]
                self.assertEqual(route, candidate["route"])
                self.assertEqual("native_word", candidate["timing_kind"])
                self.assertEqual(expected_method, candidate["timing_method"])
                if route == "azure_mai_transcribe_1_5":
                    self.assertEqual({"kind": "unknown"}, candidate["cost"])
                if route == "azure_mai_transcribe_2":
                    self.assertEqual("estimate", candidate["cost"]["kind"])
                    self.assertEqual(0.000055, candidate["cost"]["amount"])
                with self.services.database.session() as session:
                    artifact = session.get(
                        Artifact, candidate["transcript_artifact_id"]
                    )
                    self.assertEqual(
                        candidate["timing_kind"],
                        artifact.metadata_json["timing_kind"],
                    )
                    self.assertEqual(
                        expected_method,
                        artifact.metadata_json["timing_method"],
                    )

    def test_failure_persists_candidates_completed_before_cancellation(self):
        created = self.services.subtitle_evidence.request(
            self.session.id,
            {
                "source_artifact_id": self.subtitle.id,
                "cue_id": 1,
                "reason": "Retain completed witnesses.",
                "routes": ["whisper", "moss"],
            },
        )
        evidence_id = created["record"]["id"]
        candidate = {
            "id": "whisper-1",
            "route": "whisper",
            "status": "success",
            "text": "Co-chair.",
        }
        self.services.subtitle_evidence._set_failure(
            evidence_id,
            "Evidence transcription was canceled.",
            candidates=[candidate],
        )

        stored = self.services.subtitle_evidence.get(evidence_id)["record"]
        self.assertEqual("failed", stored["status"])
        self.assertEqual([candidate], stored["candidates"])

    def test_audio_witness_is_untimed_and_uses_the_pinned_media(self):
        provider = self.client.post(
            "/api/v1/providers",
            json={"provider_key": "gemini", "label": "Evidence Gemini"},
            headers=self.headers,
        ).get_json()
        audio_model = self.client.post(
            f"/api/v1/providers/{provider['id']}/models",
            json={
                "model_id": "audio-witness",
                "is_active": True,
                "input_modalities": ["text", "audio"],
            },
            headers=self.headers,
        ).get_json()
        created = self.services.subtitle_evidence.request(
            self.session.id,
            {
                "source_artifact_id": self.subtitle.id,
                "cue_id": 1,
                "reason": "Listen to the bounded source clip.",
                "routes": ["audio_llm"],
                "audio_model_ids": [audio_model["id"]],
            },
        )

        replacement_path = (
            self.services.paths.sessions / self.session.storage_key / "new-primary.mp4"
        )
        replacement_path.write_bytes(b"new-primary")
        self.services.artifacts.register(
            replacement_path,
            kind="mp4",
            role="upload",
            session_id=self.session.id,
        )
        extracted_from: list[Path] = []

        def fake_extract(source_path, output_dir, basename, *_args, **_kwargs):
            extracted_from.append(Path(source_path))
            output = Path(output_dir) / f"{basename}.wav"
            output.write_bytes(b"RIFF-audio")
            return str(output)

        completion = SimpleNamespace(
            usage={"prompt_tokens_details": {"audio_tokens": 1}},
            cost=None,
            cost_source="",
        )
        audio_result = SimpleNamespace(
            transcript="Co-chair. Co-chair, yes.",
            transport_metadata={"audio_consumption": "confirmed"},
            completion=completion,
        )
        runtime = {
            "model_id": "audio-witness",
            "resolved_model": "gemini/audio-witness",
            "llm_settings": {},
            "provider_key": "gemini",
            "provider_label": "Evidence Gemini",
            "openai_compatible_custom": False,
        }
        with (
            patch(
                "pandrator.web.subtitle_evidence.extract_audio_excerpt",
                side_effect=fake_extract,
            ),
            patch.object(
                self.services.subtitle_evidence,
                "_audio_model_runtime",
                return_value=runtime,
            ),
            patch(
                "pandrator.web.subtitle_evidence.transcribe_audio_evidence",
                return_value=audio_result,
            ),
        ):
            result = self.services.subtitle_evidence.run_request(
                created["record"]["id"], lambda *_args: None, threading.Event()
            )

        self.assertEqual([self.media_path], extracted_from)
        candidate = result["candidates"][0]
        self.assertEqual("bounded_clip", candidate["timing_kind"])
        self.assertEqual("bounded_clip", candidate["timing_method"])
        self.assertEqual([], candidate["segments"])
        self.assertEqual([], candidate["words"])
        with self.services.database.session() as session:
            transcript_artifact = session.get(
                Artifact, candidate["transcript_artifact_id"]
            )
            self.assertEqual(
                "bounded_clip", transcript_artifact.metadata_json["timing_method"]
            )

    def test_create_and_resolve_replay_idempotently(self):
        create_payload = {
            "source_artifact_id": self.subtitle.id,
            "cue_id": 1,
            "reason": "Retry exactly once.",
            "routes": ["whisper"],
        }
        create_headers = {
            **self.headers,
            "Idempotency-Key": "subtitle-evidence:create:one",
        }
        first = self.client.post(
            f"/api/v1/sessions/{self.session.id}/subtitle-evidence",
            json=create_payload,
            headers=create_headers,
        )
        replay = self.client.post(
            f"/api/v1/sessions/{self.session.id}/subtitle-evidence",
            json=create_payload,
            headers=create_headers,
        )
        self.assertEqual(202, first.status_code, first.get_json())
        self.assertEqual(202, replay.status_code, replay.get_json())
        self.assertEqual("true", replay.headers.get("Idempotency-Replayed"))
        evidence_id = first.get_json()["record"]["id"]
        self.assertEqual(evidence_id, replay.get_json()["record"]["id"])
        with self.services.database.session() as session:
            records = session.scalars(
                select(SubtitleEvidence).where(
                    SubtitleEvidence.session_id == self.session.id
                )
            ).all()
            self.assertEqual([evidence_id], [record.id for record in records])
            evidence = session.get(SubtitleEvidence, evidence_id)
            evidence.status = "completed"

        resolve_headers = {
            **self.headers,
            "Idempotency-Key": "subtitle-evidence:resolve:one",
        }
        resolve_url = (
            f"/api/v1/sessions/{self.session.id}/subtitle-evidence/"
            f"{evidence_id}/resolve"
        )
        resolved = self.client.post(
            resolve_url,
            json={"action": "dismissed"},
            headers=resolve_headers,
        )
        resolve_replay = self.client.post(
            resolve_url,
            json={"action": "dismissed"},
            headers=resolve_headers,
        )
        self.assertEqual(200, resolved.status_code, resolved.get_json())
        self.assertEqual(200, resolve_replay.status_code, resolve_replay.get_json())
        self.assertEqual("true", resolve_replay.headers.get("Idempotency-Replayed"))
        self.assertEqual(resolved.get_json(), resolve_replay.get_json())

    def test_audio_witness_requires_an_active_model_declared_for_audio(self):
        provider = self.client.post(
            "/api/v1/providers",
            json={"provider_key": "gemini", "label": "Evidence Gemini"},
            headers=self.headers,
        ).get_json()
        text_only = self.client.post(
            f"/api/v1/providers/{provider['id']}/models",
            json={"model_id": "text-only", "is_active": True},
            headers=self.headers,
        ).get_json()
        audio_model = self.client.post(
            f"/api/v1/providers/{provider['id']}/models",
            json={
                "model_id": "audio-witness",
                "is_active": True,
                "input_modalities": ["text", "audio"],
            },
            headers=self.headers,
        ).get_json()
        base = {
            "source_artifact_id": self.subtitle.id,
            "cue_id": 1,
            "reason": "Check the words from the source audio.",
            "routes": ["audio_llm"],
        }
        with self.assertRaises(ValueError):
            self.services.subtitle_evidence.request(self.session.id, base)
        with self.assertRaises(ValueError):
            self.services.subtitle_evidence.request(
                self.session.id,
                {**base, "audio_model_ids": [text_only["id"]]},
            )

        created = self.services.subtitle_evidence.request(
            self.session.id,
            {**base, "audio_model_ids": [audio_model["id"]]},
        )
        self.assertEqual(["audio_llm"], created["record"]["routes"])
        self.assertEqual([audio_model["id"]], created["record"]["audio_model_ids"])

    def test_create_rejects_non_subtitle_ownership_and_overlong_cues(self):
        other = self.services.sessions.create("Other", workflow_kind="subtitles")
        foreign_path = self.services.paths.sessions / other.storage_key / "x.srt"
        foreign_path.parent.mkdir(parents=True, exist_ok=True)
        foreign_path.write_text("not a real subtitle")
        foreign = self.services.artifacts.register(
            foreign_path,
            kind="srt",
            role="transcription",
            session_id=other.id,
            metadata={"revision_id": self.revision_id},
        )
        with self.assertRaises(KeyError):
            self.services.subtitle_evidence.request(
                self.session.id,
                {
                    "source_artifact_id": foreign.id,
                    "cue_id": 1,
                    "reason": "wrong owner",
                    "routes": ["whisper"],
                },
            )

    def test_resolve_guards_state_and_accepts_successful_candidate(self):
        created = self.services.subtitle_evidence.request(
            self.session.id,
            {
                "source_artifact_id": self.subtitle.id,
                "cue_id": 1,
                "reason": "check",
                "routes": ["whisper"],
            },
        )
        evidence_id = created["record"]["id"]
        with self.services.database.session() as session:
            evidence = session.get(SubtitleEvidence, evidence_id)
            evidence.status = "completed"
            evidence.candidates_json = [
                {"id": "whisper-1", "route": "whisper", "status": "success"}
            ]
        resolved = self.services.subtitle_evidence.resolve(
            self.session.id,
            evidence_id,
            {"action": "accepted", "candidate_id": "whisper-1"},
        )
        self.assertEqual("resolved", resolved["record"]["status"])
        self.assertEqual("whisper-1", resolved["record"]["resolution"]["candidate_id"])

        reconsidered = self.services.subtitle_evidence.resolve(
            self.session.id,
            evidence_id,
            {"action": "uncertain", "note": "The wording still does not fit."},
        )
        self.assertEqual("uncertain", reconsidered["record"]["status"])
        dismissed = self.services.subtitle_evidence.resolve(
            self.session.id, evidence_id, {"action": "dismissed"}
        )
        self.assertEqual("dismissed", dismissed["record"]["status"])

        with self.services.database.session() as session:
            evidence = session.get(SubtitleEvidence, evidence_id)
            evidence.status = "running"
        with self.assertRaises(ValueError):
            self.services.subtitle_evidence.resolve(
                self.session.id, evidence_id, {"action": "dismissed"}
            )


    def test_mai_evidence_clone_forces_literal_verbatim_style(self):
        saved = self.client.put(
            "/api/v1/settings/services.stt",
            json={
                "value": {
                    "provider_configs": [
                        {
                            "id": "azure_mai_transcribe_1_5",
                            "api_base": "https://eastus.api.cognitive.microsoft.com",
                            "api_key": "synthetic-mai-1-5-key",
                        }
                    ]
                }
            },
            headers={**self.headers, "If-Match": '"0"'},
        )
        self.assertEqual(200, saved.status_code, saved.get_json())
        settings, _settings_hash = (
            self.services.subtitle_evidence._evidence_route_settings(
                self.session.id, "azure_mai_transcribe_2"
            )
        )
        stt = settings["stt"]
        self.assertEqual("verbatim", stt["stt_transcribe_style"])
        clone = next(
            item
            for item in stt["provider_configs"]
            if item["id"] == "azure_mai_transcribe_2"
        )
        legacy = next(
            item
            for item in stt["provider_configs"]
            if item["id"] == "azure_mai_transcribe_1_5"
        )
        self.assertEqual("MAI-Transcribe-2", clone["model"])
        self.assertEqual(legacy["api_base"], clone["api_base"])
        self.assertEqual(legacy.get("secret_ref"), clone.get("secret_ref"))
        self.assertNotIn("pricing", clone)
        profile = cloud_stt._profile_for(
            {**stt, "stt_engine": "azure_mai_transcribe_2"}
        )
        self.assertEqual(0.10, profile["pricing"]["amount_usd"])
        self.assertEqual("2026-12-31", profile["pricing"]["price_effective_until"])


class SubtitleEvidenceSchemaAndExcerptTests(unittest.TestCase):
    def test_candidate_text_is_cropped_to_the_cue_not_the_context_padding(self):
        service = self._service_class()
        text, method = service._cue_text(
            [
                {
                    "text": "Before Co-chair. Co-chair, yes. After",
                    "start_ms": 8_000,
                    "end_ms": 16_000,
                }
            ],
            [
                {"text": "Before", "start_ms": 8_500, "end_ms": 9_000},
                {"text": "Co-chair.", "start_ms": 10_050, "end_ms": 10_600},
                {"text": "Co-chair,", "start_ms": 10_700, "end_ms": 11_200},
                {"text": "yes.", "start_ms": 11_250, "end_ms": 11_700},
                {"text": "After", "start_ms": 12_100, "end_ms": 12_500},
            ],
            10_000,
            12_000,
        )
        self.assertEqual("Co-chair. Co-chair, yes.", text)
        self.assertEqual("word_overlap", method)

    def test_candidate_text_never_falls_back_to_neighboring_context(self):
        service = self._service_class()
        text, method = service._cue_text(
            [{"text": "Neighboring speech", "start_ms": 8_000, "end_ms": 9_000}],
            [],
            10_000,
            12_000,
        )

        self.assertEqual("", text)
        self.assertEqual("no_overlap", method)

    def test_evidence_costs_distinguish_local_from_commercial_estimates(self):
        service = self._service_class()
        self.assertEqual(
            {"kind": "not_applicable"},
            service._safe_cost({}, commercial=False),
        )
        self.assertEqual(
            {
                "kind": "estimate",
                "amount": 0.000055,
                "currency": "USD",
                "unit": "request",
                "usage_reported_by_provider": False,
                "billable_audio_seconds": 2,
                "billing_increment_seconds": 1,
                "cost_source": "published_list_price_estimate",
                "price_effective_until": "2026-12-31",
            },
            service._safe_cost(
                {
                    "usage": {
                        "estimated_cost_usd": 0.000055,
                        "currency": "USD",
                        "billable_audio_seconds": 2,
                        "billing_increment_seconds": 1,
                        "cost_source": "published_list_price_estimate",
                        "price_effective_until": "2026-12-31",
                        "usage_reported_by_provider": False,
                    }
                },
                commercial=True,
            ),
        )
        self.assertEqual(
            {"kind": "unknown"},
            service._safe_cost(
                {"usage": {"kind": "not_applicable"}}, commercial=True
            ),
        )
        for source, kind in (
            ("litellm_hidden_params", "actual"),
            ("custom_model_pricing", "estimate"),
            ("custom_model_pricing,litellm_hidden_params", "estimate"),
        ):
            self.assertEqual(kind, service._safe_llm_cost(0.25, source)["kind"])
        self.assertEqual(
            {"kind": "actual", "amount": 0.25, "currency": "USD"},
            service._safe_cost(
                {
                    "usage": {
                        "kind": "actual",
                        "amount": 0.25,
                        "estimated_cost_usd": 0.5,
                        "currency": "USD",
                    }
                },
                commercial=True,
            ),
        )
        self.assertEqual(
            {"kind": "billed", "amount": 0.25, "currency": "USD"},
            service._safe_cost(
                {
                    "usage": {
                        "kind": "billed",
                        "amount": 0.25,
                        "estimated_cost_usd": 0.5,
                        "currency": "USD",
                    }
                },
                commercial=True,
            ),
        )

    def test_evidence_costs_omit_overflowing_amounts_and_preserve_finite_types(self):
        service = self._service_class()
        for kind in ("actual", "billed"):
            for amount in (10**1000, None):
                with self.subTest(kind=kind, amount_type=type(amount).__name__):
                    usage = {"kind": kind, "currency": "USD"}
                    if amount is not None:
                        usage["amount"] = amount
                    self.assertEqual(
                        {"kind": kind, "currency": "USD"},
                        service._safe_cost({"usage": usage}, commercial=True),
                    )
            for amount in (2, 0.25):
                with self.subTest(kind=kind, amount=amount):
                    cost = service._safe_cost(
                        {"usage": {"kind": kind, "amount": amount, "currency": "USD"}},
                        commercial=True,
                    )
                    self.assertEqual(
                        {"kind": kind, "amount": amount, "currency": "USD"}, cost
                    )
                    self.assertIs(type(cost["amount"]), type(amount))

    def test_evidence_route_catalog_reports_language_and_safe_readiness(self):
        from pandrator.web import subtitle_evidence

        catalog = subtitle_evidence.evidence_route_catalog(language="xx")
        self.assertEqual(8, len(catalog))
        self.assertTrue(all(item["ready"] is None for item in catalog))
        self.assertEqual(
            False,
            next(item for item in catalog if item["route"] == "whisper")[
                "language_supported"
            ],
        )
        self.assertEqual(
            False,
            next(item for item in catalog if item["route"] == "qwen3")[
                "language_supported"
            ],
        )
        self.assertNotIn("api_key", json.dumps(catalog).lower())

        capability_payload = {
            "stt": {
                "models": {
                    route: {
                        "available": route == "whisper",
                        "reason": "CrispASR unavailable",
                    }
                    for route in subtitle_evidence.evidence_stt_routes()
                    if route not in subtitle_evidence.CLOUD_STT_ENGINE_IDS
                }
            }
        }
        provider_payload = {
            "profiles": [
                {
                    "id": "azure_mai_transcribe_1_5",
                    "credential_configured": False,
                    "api_key": "sensitive-test-value",
                },
                {
                    "id": "azure_mai_transcribe_2",
                    "credential_configured": True,
                    "api_key": "sensitive-test-value",
                },
                {"id": "azure_mai_transcribe_2_5", "credential_configured": True},
            ]
        }
        with (
            patch.object(
                subtitle_evidence,
                "_cached_stt_backend_statuses",
                return_value={
                    route: SimpleNamespace(
                        installed=values["available"],
                        reason=values["reason"],
                    )
                    for route, values in capability_payload["stt"]["models"].items()
                },
            ),
            patch.object(
                subtitle_evidence,
                "stt_catalogue_snapshot",
                return_value=(provider_payload, 1),
            ),
        ):
            discovered = subtitle_evidence.evidence_route_catalog(
                database=object(),
                paths=object(),
            )
            provider_payload["services"] = [
                {"id": "azure_mai_transcribe_2_5", "credential_configured": True}
            ]
            configured = subtitle_evidence.evidence_route_catalog(
                language="jv",
                database=object(),
                paths=object(),
            )
        by_route = {item["route"]: item for item in discovered}
        self.assertTrue(by_route["whisper"]["ready"])
        self.assertFalse(by_route["parakeet"]["ready"])
        self.assertFalse(by_route["azure_mai_transcribe_1_5"]["ready"])
        self.assertTrue(by_route["azure_mai_transcribe_2"]["ready"])
        self.assertFalse(by_route["azure_mai_transcribe_2_5"]["ready"])
        configured_by_route = {item["route"]: item for item in configured}
        self.assertTrue(configured_by_route["azure_mai_transcribe_2_5"]["ready"])
        self.assertTrue(configured_by_route["azure_mai_transcribe_2_5"]["language_supported"])
        self.assertFalse(configured_by_route["azure_mai_transcribe_2"]["language_supported"])
        self.assertNotIn("sensitive-test-value", json.dumps(discovered))

    @staticmethod
    def _service_class():
        from pandrator.web.subtitle_evidence import SubtitleEvidenceService

        return SubtitleEvidenceService

    def test_schema_resolution_rules(self):
        with self.assertRaises(ValueError):
            SubtitleEvidenceResolveRequest(action="accepted")
        with self.assertRaises(ValueError):
            SubtitleEvidenceResolveRequest(action="deleted", text="ambiguous")
        with self.assertRaises(ValueError):
            SubtitleEvidenceResolveRequest(action="deleted", text="")
        with self.assertRaises(ValueError):
            SubtitleEvidenceResolveRequest(action="uncertain")
        request = SubtitleEvidenceCreateRequest(
            source_artifact_id="artifact",
            cue_id=1,
            reason="check",
            routes=["whisper"],
        )
        self.assertEqual(2_000, request.padding_before_ms)

    def test_all_seven_routes_are_accepted_and_come_from_canonical_registry(self):
        from typing import get_args

        from pandrator.web.subtitle_evidence import EVIDENCE_ROUTES, evidence_stt_routes

        expected = set(evidence_stt_routes()) | {"audio_llm"}
        web_routes = get_args(
            get_args(SubtitleEvidenceCreateRequest.model_fields["routes"].annotation)[0]
        )
        self.assertEqual(expected, set(web_routes))
        self.assertEqual(expected, set(EVIDENCE_ROUTES))
        request = SubtitleEvidenceCreateRequest(
            source_artifact_id="artifact",
            cue_id=1,
            reason="check every route",
            routes=list(expected),
            audio_model_ids=["audio-model"],
        )
        self.assertEqual(expected, set(request.routes))

    def test_excerpt_command_is_bounded_and_normalized(self):
        calls = []

        def run(command, **kwargs):
            calls.append((command, kwargs))
            return subprocess.CompletedProcess(command, 0, stderr=b"")

        with tempfile.TemporaryDirectory() as directory:
            output = extract_audio_excerpt(
                "/managed/source.mp4",
                directory,
                "excerpt",
                61_500,
                66_500,
                ffmpeg_executable="ffmpeg-test",
                run_func=run,
            )
        command = calls[0][0]
        self.assertEqual(output, str(Path(directory) / "excerpt.wav"))
        self.assertEqual(
            command[:5], ["ffmpeg-test", "-ss", "51.5", "-protocol_whitelist", "file,pipe"]
        )
        self.assertEqual(command[5], "-format_whitelist")
        formats = set(command[6].split(","))
        self.assertIn("mov", formats)
        self.assertFalse(formats.intersection({"hls", "concat", "dash", "sdp", "rtsp"}))
        input_index = command.index("-i")
        self.assertEqual(
            command[input_index:input_index + 6],
            ["-i", "/managed/source.mp4", "-ss", "10", "-t", "5"],
        )
        self.assertIn("-acodec", command)
        self.assertIn("pcm_s16le", command)
        self.assertIn(timeline_audio_filter("loudnorm"), command)
        self.assertNotIn("shell", calls[0][1])

    @unittest.skipUnless(shutil.which("ffmpeg"), "needs FFmpeg")
    def test_excerpt_starts_at_the_requested_moment(self):
        # Twenty seconds of one tone, then another: the excerpt spans the change.
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.wav"
            with wave.open(str(source), "wb") as audio:
                audio.setnchannels(1)
                audio.setsampwidth(2)
                audio.setframerate(16_000)
                for hertz in (200, 2_000):
                    audio.writeframes(
                        array(
                            "h",
                            (
                                int(8_000 * math.sin(2 * math.pi * hertz * n / 16_000))
                                for n in range(20 * 16_000)
                            ),
                        ).tobytes()
                    )
            excerpt = extract_audio_excerpt(source, directory, "excerpt", 18_000, 22_000)
            with wave.open(excerpt, "rb") as audio:
                samples = array("h", audio.readframes(audio.getnframes()))
        self.assertEqual(4 * 16_000, len(samples))
        # Zero crossings in each tenth of a second tell the two tones apart.
        crossings = [
            sum(a < 0 <= b for a, b in pairwise(samples[at : at + 1_600]))
            for at in range(0, len(samples), 1_600)
        ]
        self.assertTrue(all(count < 40 for count in crossings[:20]), crossings)
        self.assertTrue(all(count > 150 for count in crossings[20:]), crossings)

    def test_excerpt_reports_ffmpeg_failure_and_rejects_long_span(self):
        def run(command, **kwargs):
            raise subprocess.CalledProcessError(1, command, stderr=b"bad input")

        with (
            tempfile.TemporaryDirectory() as directory,
            self.assertRaises(ExternalToolError),
        ):
            extract_audio_excerpt("source", directory, "excerpt", 0, 1000, run_func=run)
        with self.assertRaises(ValueError):
            extract_audio_excerpt("source", tempfile.mkdtemp(), "excerpt", 0, 60_001)


if __name__ == "__main__":
    unittest.main()
