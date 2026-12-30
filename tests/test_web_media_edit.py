import json
import sqlite3
import tempfile
import unittest
from contextlib import closing, contextmanager
from copy import deepcopy
from unittest.mock import patch

from pandrator.runtime import DataPaths
from pandrator.web.artifacts.artifacts import ArtifactService
from pandrator.web.db.database import SCHEMA_HEAD, Database, upgrade_database
from pandrator.web.db.models import (
    Artifact,
    MediaEditPlan,
    MediaEditPlanRevision,
    SessionRecord,
    SessionSource,
    SourceAsset,
    TranslationProject,
)
from pandrator.web.media_edit.media_edit import (
    MediaEditInputsChanged,
    MediaEditRevisionConflict,
    MediaEditService,
)
from pandrator.web.projects.identity import create_session_project
from pandrator.web.settings.workflow_stages import matches_active_media_edit_revision


def _long_span_native_transcript():
    """Four ASR outliers, separated by ordinary 200 ms synthetic words."""
    from pandrator.logic.dubbing.transcript_normalization import (
        NormalizedTranscript,
        TimedSegment,
        TimedWord,
    )

    segments = []
    for index, (token, span) in enumerate(
        (
            ("until1988.1987", 3680),
            ("Somehow.", 3680),
            ("Unchair.", 4960),
            ("the19.", 6320),
        )
    ):
        base = index * 10000
        surfaces = ("Alpha", "beta", "gamma", token)
        words = tuple(
            TimedWord(
                surface,
                base + slot * 300,
                base + slot * 300 + (span if slot == 3 else 200),
                confidence=0.95,
                metadata={"ordinal": index * 4 + slot},
            )
            for slot, surface in enumerate(surfaces)
        )
        segments.append(TimedSegment(" ".join(surfaces), base, words[-1].end_ms, words=words))
    return NormalizedTranscript(
        tuple(segments), source_format="synthetic_native_asr", language="en"
    )


class MediaEditServiceTests(unittest.TestCase):
    def test_native_asr_prepare_shares_composer_timing_and_preserves_all_four_outliers(self):
        from pandrator.logic.dubbing.srt_utils import compose_srt
        from pandrator.logic.dubbing.subtitle_finalization import (
            compose_transcript_segments_with_ownership,
        )

        transcript = _long_span_native_transcript()
        raw = json.dumps(transcript.to_dict())
        media = self._register("native.mp4", "upload", b"native", "video")
        self._attach(media, "primary", "video")
        with patch(
            "pandrator.logic.dubbing.subtitle_finalization.sentence_segmenter.predict_boundaries",
            return_value=None,
        ):
            srt = compose_srt(compose_transcript_segments_with_ownership(transcript).segments)
        captions = self._register("native.srt", "transcription", srt, "srt", parent_ids=[media.id])
        timing = self._register(
            "native.json", "word_timestamps", raw, "json", parent_ids=[media.id]
        )
        service = MediaEditService(
            self.database,
            self.artifacts,
            lambda _sid: self.paths.sessions,
            duration_probe=lambda _path: 40000,
        )
        plan = service.prepare(self.session_id)["plan"]
        self.assertEqual(4, plan["word_coverage"]["complete"])
        self.assertEqual(0, plan["word_coverage"]["issues_total"])
        self.assertEqual(
            [word.text for word in transcript.words],
            [word["text"] for cue in plan["cues"] for word in cue["words"]],
        )
        self.assertEqual(raw, self.artifacts.resolve(timing.id)[1].read_text())
        # Attached captions keep the raw evidence's strict temporal checks.
        _external_cues, external_evidence = service._parse_editorial(
            self.artifacts.resolve(captions.id)[1],
            self.artifacts.resolve(timing.id)[1],
            40000,
            external=True,
        )
        self.assertEqual(4, external_evidence["word_coverage"]["partial"])

    def test_partial_coverage_diagnostics_are_bounded_and_do_not_change_revision_hash(self):
        self._seed_external()
        service = self._service()
        plan = service.prepare(self.session_id)["plan"]
        partial = {
            "id": "partial",
            "start_ms": 1000,
            "end_ms": 2000,
            "text": "hello world missing",
            "words": [
                {"text": "hello", "start_ms": 1000, "end_ms": 1300},
                {"text": "world", "start_ms": 1400, "end_ms": 1600},
            ],
        }
        with self.database.session() as db:
            revision = db.get(MediaEditPlanRevision, plan["revision_id"])
            revision.cues_json = [partial]
            before = deepcopy(service._revision_snapshot(revision))
            content_hash = revision.content_hash
            result = service._payload(revision, {})
            self.assertEqual(1, result["word_coverage"]["partial"])
            self.assertIn("missing", result["word_coverage"]["partial_cues"][0]["missing_text"])
            self.assertIn("incomplete_word_coverage", result["cues"][0]["timing_flags"])
            result["word_coverage"]["partial_cues"][0]["missing_text"] = "caller change"
            result["cues"][0]["text"] = "caller change"
            self.assertEqual(before, service._revision_snapshot(revision))
            self.assertEqual(content_hash, revision.content_hash)
            self.assertEqual(
                service._content_hash(before),
                service._content_hash(service._revision_snapshot(revision)),
            )

    def test_readiness_refuses_an_audio_only_source_with_captions(self):
        media = self._register("sound.wav", "upload", b"audio", "wav")
        self._attach(media, "primary", "audio")
        captions = self._register(
            "sound.srt", "captions", "1\n00:00:00,000 --> 00:00:01,000\nhello world\n", "srt"
        )
        self._attach(captions, "transcript", "srt")
        self.assertFalse(self._service().state(self.session_id)["readiness"]["ready"])

    def test_prepare_stores_the_source_frame_rate_in_revision_evidence(self):
        import shutil
        import subprocess

        if not shutil.which("ffmpeg"):
            self.skipTest("FFmpeg required")
        from pandrator.logic.media.media_process import probe_media_timeline
        from pandrator.web.media_edit.media_edit import MediaEditService

        source = self.paths.root / "timed.mp4"
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "color=black:s=160x90:r=25:d=2",
                "-f",
                "lavfi",
                "-i",
                "sine=f=440:d=2",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-c:a",
                "aac",
                str(source),
            ],
            check=True,
            capture_output=True,
        )
        media = self.artifacts.register(
            source, kind="mp4", role="upload", session_id=self.session_id
        )
        self._attach(media, "primary", "video")
        captions = self._register(
            "timed.srt", "captions", "1\n00:00:00,000 --> 00:00:01,000\nhello world\n", "srt"
        )
        self._attach(captions, "transcript", "srt")
        service = MediaEditService(
            self.database,
            self.artifacts,
            lambda _sid: self.paths.sessions,
            duration_probe=probe_media_timeline,
        )
        plan = service.prepare(self.session_id)["plan"]
        self.assertEqual(2000, plan["duration_ms"])
        self.assertEqual(25.0, plan["evidence"]["source_frame_rate"])

    def test_partial_preparation_warns_and_exposes_missing_caption_edges(self):
        captions = self.paths.root / "partial.srt"
        captions.write_text("1\n00:00:01,000 --> 00:00:03,000\nmissing hello world\n")
        timing = self.paths.root / "partial.json"
        timing.write_text(
            json.dumps(
                {
                    "schema": "pandrator.transcript.v1",
                    "segments": [
                        {
                            "start_ms": 1000,
                            "end_ms": 3000,
                            "text": "hello world",
                            "words": [
                                {"text": "hello", "start_ms": 1500, "end_ms": 1800},
                                {"text": "world", "start_ms": 1900, "end_ms": 2200},
                            ],
                        }
                    ],
                }
            )
        )
        cues, evidence = self._service()._parse_editorial(captions, timing, 5000, external=True)
        self.assertEqual("missing hello world", cues[0]["text"])
        self.assertEqual(1, evidence["word_coverage"]["partial"])
        self.assertTrue(
            any("incomplete word coverage" in warning for warning in evidence["warnings"])
        )

    def test_historical_invalid_word_timing_remains_readable_without_snapshot_changes(self):
        self._seed_external()
        service = self._service()
        plan = service.prepare(self.session_id)["plan"]
        saved_cues = [
            {
                "id": "valid",
                "start_ms": 0,
                "end_ms": 2000,
                "text": "hello",
                "words": [{"text": "hello", "start_ms": 0, "end_ms": 500}],
            },
            {
                "id": "invalid",
                "start_ms": 500,
                "end_ms": 1500,
                "text": "broken",
                "words": [{"text": "broken", "start_ms": 1000, "end_ms": 900}],
            },
        ]
        with self.database.session() as db:
            revision = db.get(MediaEditPlanRevision, plan["revision_id"])
            revision.cues_json = deepcopy(saved_cues)
            baseline = deepcopy(service._revision_snapshot(revision))
            content_hash = revision.content_hash
        state = service.state(self.session_id)["plan"]
        coverage = state["word_coverage"]
        self.assertEqual(1, coverage["invalid"])
        self.assertEqual(1, coverage["complete"])
        self.assertEqual(1, coverage["issues_total"])
        self.assertFalse(coverage["truncated"])
        self.assertEqual(
            [{"cue_id": "invalid", "reason": "invalid_timing_data"}], coverage["invalid_cues"]
        )
        self.assertEqual(1, state["timing_diagnostics"]["invalid_word_timings"])
        self.assertEqual(1, state["timing_diagnostics"]["cue_overlap_events"])
        self.assertIn("cue_overlap", state["cues"][1]["timing_flags"])
        self.assertIn("incomplete_word_coverage", state["cues"][1]["timing_flags"])
        self.assertEqual(900, state["cues"][1]["words"][0]["end_ms"])
        with self.assertRaises(ValueError):
            service.validate_render_word_coverage(state)
        with self.database.session() as db:
            revision = db.get(MediaEditPlanRevision, plan["revision_id"])
            self.assertEqual(content_hash, revision.content_hash)
            self.assertEqual(baseline, service._revision_snapshot(revision))

    def test_render_http_rejects_incomplete_interior_cut_before_queueing(self):
        from sqlalchemy import select

        from pandrator.web.accounts.auth import BootstrapTokenStore
        from pandrator.web.api import create_app
        from pandrator.web.db.models import Job

        bootstrap = BootstrapTokenStore()
        token = bootstrap.issue()
        # This class already holds a database on self.directory. A second app on
        # the same root would migrate (and rename) that live file, which Windows
        # refuses while the handle is open.
        app_directory = tempfile.TemporaryDirectory()
        self.addCleanup(app_directory.cleanup)
        app = create_app(data_root=app_directory.name, testing=True, bootstrap_tokens=bootstrap)
        client = app.test_client()
        csrf = client.post("/api/v1/auth/bootstrap", json={"token": token}).get_json()["csrf_token"]
        extension = app.extensions["pandrator"]
        try:
            session_id = (
                extension["services"].sessions.create("Media edit", workflow_kind="media_edit").id
            )
            for words in ([], [{"text": "middle", "start_ms": 1500, "end_ms": 1800}]):
                with (
                    self.subTest(wordless=not words),
                    patch.object(
                        extension["media_edit"],
                        "state",
                        return_value={
                            "plan": {
                                "revision": 1,
                                "reviewed": True,
                                "keep_ranges": [{"id": "keep", "start_ms": 0, "end_ms": 2000}],
                                "cues": [
                                    {
                                        "id": "incomplete",
                                        "start_ms": 1000,
                                        "end_ms": 3000,
                                        "text": "leading middle trailing",
                                        "words": words,
                                    }
                                ],
                            }
                        },
                    ),
                ):
                    response = client.post(
                        f"/api/v1/sessions/{session_id}/media-edit/render",
                        json={"revision": 1, "subtitles_only": True},
                        headers={"X-CSRF-Token": csrf},
                    )
                    self.assertEqual(422, response.status_code, response.get_json())
                    error = response.get_json()["error"]
                    self.assertEqual("media_edit_word_timing_incomplete", error["code"])
                    self.assertEqual("incomplete", error["details"]["issues"][0]["cue_id"])
                    self.assertIn("leading", error["details"]["issues"][0]["missing_text"])
            with extension["database"].session() as db:
                self.assertEqual([], list(db.scalars(select(Job))))
        finally:
            extension["database"].dispose()

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.paths = DataPaths.from_value(self.directory.name).ensure()
        upgrade_database(self.paths.database)
        self.database = Database(self.paths.database)
        self.artifacts = ArtifactService(self.database, self.paths)
        self.session_id = "11111111-1111-4111-8111-111111111111"
        with self.database.session() as session:
            record = SessionRecord(
                id=self.session_id,
                name="Media edit",
                storage_key="22222222-2222-4222-8222-222222222222",
                workflow_kind="media_edit",
            )
            create_session_project(session, record)

    def tearDown(self):
        self.database.dispose()
        self.directory.cleanup()

    def _register(
        self,
        name: str,
        role: str,
        content: str | bytes,
        kind: str,
        *,
        parent_ids: list[str] | None = None,
        metadata: dict | None = None,
    ):
        path = self.paths.root / name
        path.write_bytes(content if isinstance(content, bytes) else content.encode())
        return self.artifacts.register(
            path,
            kind=kind,
            role=role,
            session_id=self.session_id,
            parent_ids=parent_ids,
            metadata=metadata,
        )

    def _attach(self, artifact, role: str, kind: str):
        with self.database.session() as session:
            asset = SourceAsset(
                workspace_id=artifact.workspace_id,
                artifact_id=artifact.id,
                display_name=artifact.relative_path,
                kind=kind,
                state="current",
            )
            session.add(asset)
            session.flush()
            session.add(
                SessionSource(
                    session_id=self.session_id,
                    source_asset_id=asset.id,
                    role=role,
                    is_current=True,
                )
            )

    def _service(self):
        return MediaEditService(
            self.database,
            self.artifacts,
            lambda _session_id: self.paths.sessions,
            duration_probe=lambda _path: 5000,
        )

    def _seed_external(self):
        media = self._register("media.mp4", "upload", b"media", "video")
        self._attach(media, "primary", "video")
        captions = self._register(
            "captions.vtt",
            "captions",
            "WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nAlice: hello world\n\n00:00:01.800 --> 00:00:02.800\nBob: overlap\n",
            "vtt",
        )
        self._attach(captions, "transcript", "vtt")
        timing = self._register(
            "timing.json",
            "word_timestamps",
            json.dumps(
                {
                    "schema": "pandrator.transcript.v1",
                    "segments": [
                        {
                            "id": "timed",
                            "start_ms": 2000,
                            "end_ms": 3800,
                            "text": "hello world overlap",
                            "words": [
                                {"text": "hello", "start_ms": 2000, "end_ms": 2400},
                                {"text": "world", "start_ms": 2500, "end_ms": 2900},
                                {"text": "overlap", "start_ms": 3000, "end_ms": 3800},
                            ],
                        }
                    ],
                }
            ),
            "json",
            parent_ids=[media.id],
        )
        return media, captions, timing

    def test_state_reports_ancestor_revision_ids_nearest_first_within_the_plan(self):
        media = self._register("ancestry.mp4", "upload", b"ancestry", "video")
        captions = self._register(
            "ancestry.srt",
            "transcription",
            "1\n00:00:00,000 --> 00:00:01,000\nEdited.\n",
            "srt",
            parent_ids=[media.id],
        )
        other_session_id = "33333333-3333-4333-8333-333333333333"
        with self.database.session() as session:
            other = SessionRecord(
                id=other_session_id,
                name="Other media edit",
                storage_key="44444444-4444-4444-8444-444444444444",
                workflow_kind="media_edit",
            )
            create_session_project(session, other)
            plan = MediaEditPlan(session_id=self.session_id)
            other_plan = MediaEditPlan(session_id=other_session_id)
            session.add_all([plan, other_plan])
            session.flush()

            def revision(plan_id, number, parent=None):
                item = MediaEditPlanRevision(
                    plan_id=plan_id,
                    parent_revision_id=parent,
                    revision_number=number,
                    source_media_artifact_id=media.id,
                    editorial_transcript_artifact_id=captions.id,
                    duration_ms=5000,
                    content_hash=f"hash-{number}",
                )
                session.add(item)
                session.flush()
                return item

            foreign = revision(other_plan.id, 1)
            first = revision(plan.id, 1, foreign.id)
            second = revision(plan.id, 2, first.id)
            third = revision(plan.id, 3, second.id)
            plan.active_revision_id = third.id
            session.flush()

            state = self._service()._state_in_session(session, self.session_id)
            self.assertEqual([second.id, first.id], state["plan"]["ancestor_revision_ids"])

            # A cycle stops the walk instead of repeating revisions.
            first.parent_revision_id = third.id
            session.flush()
            state = self._service()._state_in_session(session, self.session_id)
            self.assertEqual([second.id, first.id], state["plan"]["ancestor_revision_ids"])

    def test_forced_prepare_for_a_new_source_is_not_refine_ancestry(self):
        from sqlalchemy import select

        self._seed_external()
        service = self._service()
        first = service.prepare(self.session_id)["plan"]
        self.assertEqual([], first["ancestor_revision_ids"])

        # Replace the session's source, as a forced prepare for a new file does.
        with self.database.session() as session:
            for source in session.scalars(
                select(SessionSource).where(SessionSource.session_id == self.session_id)
            ).all():
                source.is_current = False
        replacement_media = self._register("replacement.mp4", "upload", b"replacement", "video")
        self._attach(replacement_media, "primary", "video")
        replacement_captions = self._register(
            "replacement.vtt",
            "captions",
            "WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nReplacement line.\n",
            "vtt",
        )
        self._attach(replacement_captions, "transcript", "vtt")

        state = service.prepare(self.session_id, force=True)
        plan = state["plan"]
        self.assertEqual(2, plan["revision"])
        self.assertEqual(replacement_media.id, state["readiness"]["source_media_artifact"]["id"])
        # The earlier revision was prepared for another source, so it is not
        # refine ancestry.
        self.assertEqual([], plan["ancestor_revision_ids"])

    def _plan_with_cuts(self, service):
        prepared = service.prepare(self.session_id)["plan"]
        return service.update(
            self.session_id,
            prepared["revision"],
            keep_ranges=[
                {"id": "keep-1", "start_ms": 500, "end_ms": 2000},
                {"id": "keep-2", "start_ms": 3000, "end_ms": 5000},
            ],
            instructions="Remove the private discussion.",
            reviewed=True,
        )["plan"]

    @staticmethod
    def _ranges(plan):
        return [(item["start_ms"], item["end_ms"]) for item in plan["keep_ranges"]]

    def test_rebuild_after_a_new_transcription_keeps_the_cuts(self):
        from sqlalchemy import select

        self._seed_external()
        service = self._service()
        saved = self._plan_with_cuts(service)
        with self.database.session() as session:
            for source in session.scalars(
                select(SessionSource).where(
                    SessionSource.session_id == self.session_id,
                    SessionSource.role == "transcript",
                )
            ).all():
                source.is_current = False
        captions = self._register(
            "again.vtt",
            "captions",
            "WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nA better transcription.\n",
            "vtt",
        )
        self._attach(captions, "transcript", "vtt")

        rebuilt = service.prepare(self.session_id, force=True)["plan"]

        self.assertEqual(saved["revision"] + 1, rebuilt["revision"])
        self.assertEqual("A better transcription.", rebuilt["cues"][0]["text"])
        self.assertEqual([(500, 2000), (3000, 5000)], self._ranges(rebuilt))
        self.assertEqual("Remove the private discussion.", rebuilt["instructions"])
        self.assertFalse(rebuilt["reviewed"])

    def test_rebuild_removes_the_cuts_only_when_asked_to(self):
        self._seed_external()
        service = self._service()
        self._plan_with_cuts(service)

        kept = service.prepare(self.session_id, force=True)["plan"]
        self.assertEqual([(500, 2000), (3000, 5000)], self._ranges(kept))
        cleared = service.prepare(self.session_id, force=True, keep_cuts=False)["plan"]
        self.assertEqual([(0, 5000)], self._ranges(cleared))
        self.assertEqual("Remove the private discussion.", cleared["instructions"])

    def test_rebuild_for_another_recording_starts_without_cuts(self):
        from sqlalchemy import select

        self._seed_external()
        self._plan_with_cuts(self._service())
        longer = MediaEditService(
            self.database,
            self.artifacts,
            lambda _session_id: self.paths.sessions,
            duration_probe=lambda _path: 9000,
        )
        self.assertEqual(
            [(0, 9000)],
            self._ranges(longer.prepare(self.session_id, force=True)["plan"]),
        )

        self._plan_with_cuts(self._service())
        with self.database.session() as session:
            for source in session.scalars(
                select(SessionSource).where(
                    SessionSource.session_id == self.session_id,
                    SessionSource.role == "primary",
                )
            ).all():
                source.is_current = False
        self._attach(
            self._register("other.mp4", "upload", b"another recording", "video"),
            "primary",
            "video",
        )
        self.assertEqual(
            [(0, 5000)],
            self._ranges(self._service().prepare(self.session_id, force=True)["plan"]),
        )

    def test_schema_head_and_media_edit_foreign_keys(self):
        with closing(sqlite3.connect(self.paths.database)) as connection:
            self.assertEqual(
                SCHEMA_HEAD,
                connection.execute("SELECT version_num FROM alembic_version").fetchone()[0],
            )
            tables = {
                row[0]
                for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
            }
            self.assertIn("media_edit_plans", tables)
            self.assertIn("media_edit_plan_revisions", tables)
            self.assertEqual([], connection.execute("PRAGMA foreign_key_check").fetchall())

    def test_external_prepare_aligns_constant_offset_and_preserves_speakers(self):
        self._seed_external()
        service = self._service()
        result = service.prepare(self.session_id)
        plan = result["plan"]
        self.assertEqual(1, plan["revision"])
        self.assertEqual(
            {"id": "keep-000001", "start_ms": 0, "end_ms": 5000, "label": None},
            plan["keep_ranges"][0],
        )
        self.assertEqual(2000, plan["cues"][0]["start_ms"])
        self.assertEqual("Alice", plan["cues"][0]["speaker"])
        self.assertEqual("Bob", plan["cues"][1]["speaker"])
        self.assertEqual("external_transcript", plan["evidence"]["source_kind"])
        self.assertEqual(
            {
                "ready",
                "source_media_artifact",
                "external_transcript_artifact",
                "transcription_artifact",
                "timing_artifact",
            },
            set(result["readiness"]),
        )
        self.assertEqual(set(result), set(service.state(self.session_id)))

    def test_state_adds_timing_diagnostics_without_mutating_revision_data(self):
        self._seed_external()
        service = self._service()
        plan = service.prepare(self.session_id)["plan"]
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
        with self.database.session() as session:
            revision = session.get(MediaEditPlanRevision, plan["revision_id"])
            self.assertIsNotNone(revision)
            revision.cues_json = deepcopy(cues)
            payload_copy = service._payload(revision, {})
            payload_copy["cues"][0]["words"][0]["start_ms"] = -1
            self.assertEqual(cues, revision.cues_json)
            baseline = {
                "cues": deepcopy(revision.cues_json),
                "content_hash": revision.content_hash,
                "evidence": deepcopy(revision.evidence_json),
            }

        state = service.state(self.session_id)
        self.assertEqual(1, state["plan"]["timing_diagnostics"]["cue_overlap_events"])
        self.assertEqual(1, state["plan"]["timing_diagnostics"]["word_order_conflicts"])
        self.assertEqual(
            [
                ["cue_overlap", "word_order_conflict"],
                ["cue_overlap", "word_order_conflict"],
            ],
            [cue["timing_flags"] for cue in state["plan"]["cues"]],
        )
        state["plan"]["cues"][0]["timing_flags"].append("caller-change")
        with self.database.session() as session:
            revision = session.get(MediaEditPlanRevision, plan["revision_id"])
            self.assertIsNotNone(revision)
            self.assertEqual(
                baseline,
                {
                    "cues": revision.cues_json,
                    "content_hash": revision.content_hash,
                    "evidence": revision.evidence_json,
                },
            )
        self.assertNotIn(
            "caller-change",
            service.state(self.session_id)["plan"]["cues"][0]["timing_flags"],
        )

    def test_asr_only_prepare_is_supported_and_repeated_prepare_is_idempotent(self):
        media = self._register("media.mp4", "upload", b"media", "video")
        self._attach(media, "primary", "video")
        transcript = self._register(
            "transcription.srt",
            "transcription",
            "1\n00:00:01,000 --> 00:00:02,000\nhello\n",
            "srt",
            parent_ids=[media.id],
        )
        service = self._service()
        first = service.prepare(self.session_id)
        second = service.prepare(self.session_id)
        self.assertEqual(1, first["plan"]["revision"])
        self.assertEqual(first["plan"]["revision_id"], second["plan"]["revision_id"])
        self.assertEqual(transcript.id, first["plan"]["editorial_transcript_artifact"]["id"])

    def test_prepare_ignores_timing_from_a_different_primary_source(self):
        old_media = self._register("old.mp4", "upload", b"old", "video")
        timing = self._register(
            "old-timing.json",
            "word_timestamps",
            json.dumps({"schema": "pandrator.transcript.v1", "segments": []}),
            "json",
            parent_ids=[old_media.id],
        )
        media = self._register("media.mp4", "upload", b"media", "video")
        self._attach(media, "primary", "video")
        captions = self._register(
            "captions.vtt",
            "captions",
            "WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nAlice: hello\n",
            "vtt",
        )
        self._attach(captions, "transcript", "vtt")

        state = self._service().prepare(self.session_id)

        self.assertIsNone(state["plan"]["timing_artifact"])
        self.assertIsNone(state["readiness"]["timing_artifact"])
        self.assertNotEqual(timing.id, state["plan"].get("timing_artifact_id"))

    def test_prepare_ignores_low_coverage_pre_aligned_artifact(self):
        media, captions, _timing = self._seed_external()
        prealigned = self._register(
            "prealigned-low.json",
            "word_timestamps",
            json.dumps(
                {
                    "schema": "pandrator.transcript.v1",
                    "metadata": {"alignment_coverage": 0.4},
                    "segments": [
                        {
                            "id": "cue-000001",
                            "start_ms": 2_000,
                            "end_ms": 2_400,
                            "text": "hello world",
                            "words": [{"text": "hello", "start_ms": 2_000, "end_ms": 2_400}],
                        }
                    ],
                }
            ),
            "json",
            parent_ids=[media.id],
            metadata={
                "alignment_method": "asr_lexical_projection",
                "authoritative_transcript_artifact_id": captions.id,
                "alignment_coverage": 0.4,
            },
        )

        state = self._service().prepare(self.session_id)

        self.assertEqual(state["plan"]["timing_artifact"]["id"], prealigned.id)
        self.assertEqual(
            [cue["timing_source"] for cue in state["plan"]["cues"]],
            ["caption", "caption"],
        )
        self.assertEqual([cue["start_ms"] for cue in state["plan"]["cues"]], [1000, 1800])

    def test_prepare_consumes_valid_same_source_alignment_without_reprojection(self):
        media, captions, _timing = self._seed_external()
        prealigned = self._register(
            "prealigned-valid.json",
            "word_timestamps",
            json.dumps(
                {
                    "schema": "pandrator.transcript.v1",
                    "metadata": {"alignment_coverage": 1.0},
                    "segments": [
                        {
                            "id": "cue-000001",
                            "start_ms": 1_900,
                            "end_ms": 3_000,
                            "text": "hello world",
                            "metadata": {"timing_confidence": 1.0},
                            "words": [
                                {"text": "hello", "start_ms": 2_000, "end_ms": 2_400},
                                {"text": "world", "start_ms": 2_500, "end_ms": 2_900},
                            ],
                        },
                        {
                            "id": "cue-000002",
                            "start_ms": 2_900,
                            "end_ms": 3_900,
                            "text": "overlap",
                            "metadata": {"timing_confidence": 1.0},
                            "words": [{"text": "overlap", "start_ms": 3_000, "end_ms": 3_800}],
                        },
                    ],
                }
            ),
            "json",
            parent_ids=[media.id],
            metadata={
                "alignment_method": "asr_lexical_projection",
                "authoritative_transcript_artifact_id": captions.id,
                "alignment_coverage": 1.0,
            },
        )

        with patch(
            "pandrator.web.media_edit.media_edit.align_cues_to_words",
            side_effect=AssertionError("pre-aligned artifacts must not be projected again"),
        ):
            state = self._service().prepare(self.session_id)

        self.assertEqual(state["plan"]["timing_artifact"]["id"], prealigned.id)
        self.assertEqual([cue["start_ms"] for cue in state["plan"]["cues"]], [1900, 2900])
        self.assertEqual([cue["end_ms"] for cue in state["plan"]["cues"]], [3000, 3900])
        self.assertEqual([cue["speaker"] for cue in state["plan"]["cues"]], ["Alice", "Bob"])
        self.assertFalse(
            any(
                "No ASR timing was available" in warning
                for warning in state["plan"]["evidence"]["warnings"]
            )
        )

    def test_prepare_preserves_ctc_coverage_separately_from_timing_quality(self):
        media, captions, _timing = self._seed_external()
        prealigned = self._register(
            "prealigned-ctc.json",
            "word_timestamps",
            json.dumps(
                {
                    "schema": "pandrator.transcript.v1",
                    "segments": [
                        {
                            "id": "cue-000001",
                            "start_ms": 1_900,
                            "end_ms": 3_000,
                            "text": "hello world",
                            "metadata": {
                                "timing_confidence": 0.5,
                                "timing_source": "ctc_alignment",
                            },
                            "words": [
                                {"text": "hello", "start_ms": 2_000, "end_ms": 2_400},
                                {"text": "world", "start_ms": 2_500, "end_ms": 2_900},
                            ],
                        },
                        {
                            "id": "cue-000002",
                            "start_ms": 2_900,
                            "end_ms": 3_900,
                            "text": "overlap",
                            "metadata": {
                                "timing_confidence": 0.5,
                                "timing_source": "ctc_alignment",
                            },
                            "words": [{"text": "overlap", "start_ms": 3_000, "end_ms": 3_800}],
                        },
                    ],
                }
            ),
            "json",
            parent_ids=[media.id],
            metadata={
                "alignment_method": "ctc_cue_alignment",
                "authoritative_transcript_artifact_id": captions.id,
                "alignment_coverage": 1.0,
                "eligible_alignment_coverage": 0.99,
                "alignment_confidence": 0.5,
                "word_count": 3,
                "cue_count": 2,
                "accepted_cue_count": 2,
                "accepted_token_count": 3,
                "first_pass_batch_count": 1,
                "fallback_triggered": False,
            },
        )

        state = self._service().prepare(self.session_id)

        evidence = state["plan"]["evidence"]
        self.assertEqual(state["plan"]["timing_artifact"]["id"], prealigned.id)
        self.assertEqual(
            [cue["timing_source"] for cue in state["plan"]["cues"]],
            ["ctc_alignment", "ctc_alignment"],
        )
        self.assertEqual(1.0, evidence["alignment_coverage"])
        self.assertEqual(0.99, evidence["alignment_eligible_coverage"])
        self.assertEqual(0.5, evidence["alignment_quality"])
        self.assertEqual(3, evidence["word_count"])
        self.assertEqual(2, evidence["cue_count"])
        self.assertTrue(evidence["alignment_artifact_reused"])
        self.assertFalse(evidence["fallback_triggered"])

    def test_prepare_ignores_pre_aligned_artifact_from_different_transcript(self):
        media, _captions, _timing = self._seed_external()
        mismatched = self._register(
            "prealigned-mismatch.json",
            "word_timestamps",
            json.dumps(
                {
                    "schema": "pandrator.transcript.v1",
                    "segments": [
                        {
                            "id": "cue-000001",
                            "start_ms": 2_000,
                            "end_ms": 2_900,
                            "text": "hello world",
                            "words": [
                                {"text": "hello", "start_ms": 2_000, "end_ms": 2_400},
                                {"text": "world", "start_ms": 2_500, "end_ms": 2_900},
                            ],
                        },
                        {
                            "id": "cue-000002",
                            "start_ms": 3_000,
                            "end_ms": 3_800,
                            "text": "overlap",
                            "words": [{"text": "overlap", "start_ms": 3_000, "end_ms": 3_800}],
                        },
                    ],
                }
            ),
            "json",
            parent_ids=[media.id],
            metadata={
                "alignment_method": "asr_lexical_projection",
                "authoritative_transcript_artifact_id": "different-caption-id",
                "alignment_coverage": 1.0,
            },
        )

        state = self._service().prepare(self.session_id)

        self.assertEqual(state["plan"]["timing_artifact"]["id"], mismatched.id)
        self.assertEqual(
            [cue["timing_source"] for cue in state["plan"]["cues"]],
            ["caption", "caption"],
        )
        self.assertEqual([cue["start_ms"] for cue in state["plan"]["cues"]], [1000, 1800])
        self.assertTrue(
            any("does not match" in warning for warning in state["plan"]["evidence"]["warnings"])
        )

    def test_prepare_rejects_pre_aligned_word_outside_stored_segment(self):
        media, captions, _timing = self._seed_external()
        invalid = self._register(
            "prealigned-outside-segment.json",
            "word_timestamps",
            json.dumps(
                {
                    "schema": "pandrator.transcript.v1",
                    "segments": [
                        {
                            "id": "cue-000001",
                            "start_ms": 1_900,
                            "end_ms": 3_000,
                            "text": "hello world",
                            "words": [
                                {"text": "hello", "start_ms": 1_800, "end_ms": 2_400},
                                {"text": "world", "start_ms": 2_500, "end_ms": 2_900},
                            ],
                        },
                        {
                            "id": "cue-000002",
                            "start_ms": 2_900,
                            "end_ms": 3_900,
                            "text": "overlap",
                            "words": [{"text": "overlap", "start_ms": 3_000, "end_ms": 3_800}],
                        },
                    ],
                }
            ),
            "json",
            parent_ids=[media.id],
            metadata={
                "alignment_method": "asr_lexical_projection",
                "authoritative_transcript_artifact_id": captions.id,
                "alignment_coverage": 1.0,
            },
        )

        state = self._service().prepare(self.session_id)

        self.assertEqual(state["plan"]["timing_artifact"]["id"], invalid.id)
        self.assertEqual(
            [cue["timing_source"] for cue in state["plan"]["cues"]],
            ["caption", "caption"],
        )
        self.assertEqual([cue["start_ms"] for cue in state["plan"]["cues"]], [1000, 1800])
        self.assertTrue(
            any(
                "failed its cue provenance or timing checks" in warning
                for warning in state["plan"]["evidence"]["warnings"]
            )
        )

    def test_update_is_immutable_and_normalizes_ranges(self):
        self._seed_external()
        service = self._service()
        first = service.prepare(self.session_id)
        second = service.update(
            self.session_id,
            1,
            keep_ranges=[
                {"start_ms": 100, "end_ms": 2000},
                {"start_ms": 1800, "end_ms": 5000},
            ],
            instructions="Keep the dialogue.",
            reviewed=True,
        )
        self.assertEqual(2, second["plan"]["revision"])
        self.assertEqual(first["plan"]["revision_id"], second["plan"]["parent_revision_id"])
        self.assertEqual(100, second["plan"]["keep_ranges"][0]["start_ms"])
        self.assertEqual(5000, second["plan"]["keep_ranges"][0]["end_ms"])
        self.assertEqual(set(first), set(second))
        with self.assertRaises(MediaEditRevisionConflict):
            service.update(self.session_id, 1, keep_ranges=[{"start_ms": 0, "end_ms": 1}])
        self.assertEqual(1, service.revision(self.session_id, 1)["revision"])

    def test_noop_update_reuses_the_active_revision(self):
        self._seed_external()
        service = self._service()
        first = service.prepare(self.session_id)

        second = service.update(
            self.session_id,
            first["plan"]["revision"],
            keep_ranges=first["plan"]["keep_ranges"],
            instructions=first["plan"]["instructions"],
            reviewed=first["plan"]["reviewed"],
        )

        self.assertEqual(first["plan"]["revision_id"], second["plan"]["revision_id"])

    def test_content_change_does_not_inherit_reviewed_state(self):
        self._seed_external()
        service = self._service()
        prepared = service.prepare(self.session_id)
        reviewed = service.update(
            self.session_id,
            prepared["plan"]["revision"],
            keep_ranges=prepared["plan"]["keep_ranges"],
            reviewed=True,
        )

        changed = service.update(
            self.session_id,
            reviewed["plan"]["revision"],
            keep_ranges=reviewed["plan"]["keep_ranges"],
            instructions="Remove the private discussion.",
        )

        self.assertFalse(changed["plan"]["reviewed"])

    def test_cut_listing_maps_internal_edges_to_their_actual_keep_ranges(self):
        self._seed_external()
        service = self._service()
        service.prepare(self.session_id)
        service.update(
            self.session_id,
            1,
            keep_ranges=[
                {"start_ms": 0, "end_ms": 2_000},
                {"start_ms": 3_000, "end_ms": 4_000},
                {"start_ms": 4_500, "end_ms": 5_000},
            ],
        )

        result = service.list_cuts(self.session_id)

        self.assertEqual(
            [(2_000, 3_000), (4_000, 4_500)],
            [(item["start_ms"], item["end_ms"]) for item in result["cuts"]],
        )
        self.assertEqual("keep-000001", result["cuts"][0]["start"]["adjacent_keep_range_id"])
        self.assertEqual("keep-000002", result["cuts"][0]["end"]["adjacent_keep_range_id"])
        self.assertTrue(result["cuts"][0]["start"]["editable"])
        self.assertTrue(result["cuts"][0]["end"]["editable"])

        inspection = service.list_cuts(
            self.session_id,
            cut_index=1,
            edge="start",
            context_ms=1_000,
            cue_limit=1,
        )
        self.assertEqual(2_000, inspection["boundary_ms"])
        self.assertEqual(1, len(inspection["cues"]))
        self.assertNotIn("plan", inspection)

    def test_boundary_inspection_caps_words_gaps_and_text(self):
        self._seed_external()
        service = self._service()
        service.prepare(self.session_id)
        service.update(
            self.session_id,
            1,
            keep_ranges=[
                {"start_ms": 0, "end_ms": 2_500},
                {"start_ms": 3_000, "end_ms": 5_000},
            ],
        )
        with self.database.session() as session:
            plan = session.query(MediaEditPlan).filter_by(session_id=self.session_id).one()
            revision = session.get(MediaEditPlanRevision, plan.active_revision_id)
            revision.cues_json = [
                {
                    "id": "dense-cue",
                    "start_ms": 1_000,
                    "end_ms": 4_000,
                    "text": "x" * 5_000,
                    "speaker": "s" * 600,
                    "timing_source": "ctc_alignment",
                    "timing_confidence": 0.9,
                    "words": [
                        {
                            "text": "w" * 300,
                            "start_ms": 1_500 + index * 2,
                            "end_ms": 1_501 + index * 2,
                            "confidence": 0.9,
                        }
                        for index in range(600)
                    ],
                }
            ]

        inspection = service.list_cuts(
            self.session_id,
            cut_index=1,
            edge="start",
            context_ms=2_000,
            cue_limit=1,
        )

        words = inspection["cues"][0]["words"]
        self.assertEqual(400, len(words))
        self.assertTrue(all(len(item["text"]) <= 256 for item in words))
        self.assertEqual(200, len(inspection["speech_gaps"]))
        self.assertEqual(4_000, len(inspection["cues"][0]["text"]))
        self.assertEqual(500, len(inspection["cues"][0]["speaker"]))
        self.assertEqual(
            {
                "cues": False,
                "cue_words": True,
                "cue_text": True,
                "speech_gaps": True,
            },
            inspection["truncated"],
        )

    def test_boundary_refinement_is_immutable_and_revision_guarded(self):
        self._seed_external()
        service = self._service()
        service.prepare(self.session_id)
        edited = service.update(
            self.session_id,
            1,
            keep_ranges=[
                {"start_ms": 0, "end_ms": 1_000, "label": "Opening"},
                {"start_ms": 2_000, "end_ms": 3_000, "label": "Middle"},
                {"start_ms": 4_000, "end_ms": 5_000, "label": "Closing"},
            ],
            reviewed=True,
        )

        result = service.refine_boundary(
            self.session_id,
            edited["plan"]["revision"],
            cut_index=1,
            edge="start",
            delta_ms=-100,
        )

        self.assertEqual(3, result["current_revision"]["revision"])
        self.assertFalse(result["current_revision"]["reviewed"])
        self.assertEqual((1_000, 900), (result["change"]["from_ms"], result["change"]["to_ms"]))
        self.assertEqual(
            (900, 2_000),
            (result["affected_cut"]["start_ms"], result["affected_cut"]["end_ms"]),
        )
        self.assertEqual(
            ["Opening", "Middle", "Closing"],
            [item["label"] for item in service.revision(self.session_id, 3)["keep_ranges"]],
        )
        self.assertEqual(2, service.revision(self.session_id, 2)["revision"])
        with self.assertRaises(MediaEditRevisionConflict):
            service.refine_boundary(
                self.session_id,
                2,
                cut_index=1,
                edge="end",
                delta_ms=100,
            )

    def test_boundary_refinement_can_collapse_a_keep_island(self):
        self._seed_external()
        service = self._service()
        service.prepare(self.session_id)
        service.update(
            self.session_id,
            1,
            keep_ranges=[
                {"start_ms": 1_000, "end_ms": 2_000},
                {"start_ms": 3_000, "end_ms": 5_000},
            ],
        )

        result = service.refine_boundary(
            self.session_id,
            2,
            cut_index=2,
            edge="start",
            position_ms=1_000,
        )

        self.assertEqual(3, result["current_revision"]["revision"])
        self.assertEqual(1, result["affected_cut"]["index"])
        self.assertEqual(
            (0, 3_000),
            (result["affected_cut"]["start_ms"], result["affected_cut"]["end_ms"]),
        )
        self.assertEqual(1, len(service.list_cuts(self.session_id)["cuts"]))

    def test_outer_boundary_is_fixed_and_noop_reuses_revision(self):
        self._seed_external()
        service = self._service()
        service.prepare(self.session_id)
        service.update(
            self.session_id,
            1,
            keep_ranges=[{"start_ms": 1_000, "end_ms": 5_000}],
        )

        current = service.list_cuts(self.session_id)
        self.assertFalse(current["cuts"][0]["start"]["editable"])
        with self.assertRaisesRegex(ValueError, "fixed"):
            service.refine_boundary(
                self.session_id,
                2,
                cut_index=1,
                edge="start",
                delta_ms=100,
            )
        noop = service.refine_boundary(
            self.session_id,
            2,
            cut_index=1,
            edge="end",
            position_ms=1_000,
        )
        self.assertTrue(noop["change"]["no_op"])
        self.assertEqual(2, noop["current_revision"]["revision"])

    def test_proposal_can_target_captionless_media_extents(self):
        media = self._register("media.mp4", "upload", b"media", "video")
        self._attach(media, "primary", "video")
        captions = self._register(
            "captions.vtt",
            "captions",
            (
                "WEBVTT\n\n"
                "00:00:01.000 --> 00:00:01.500\nAlice: opening\n\n"
                "00:00:03.500 --> 00:00:04.000\nBob: closing\n"
            ),
            "vtt",
        )
        self._attach(captions, "transcript", "vtt")
        service = self._service()
        service.prepare(self.session_id)

        result = service.apply_proposal(
            self.session_id,
            1,
            [
                {
                    "start_at_media_start": True,
                    "end_cue_id": "cue-000001",
                    "reason": "Remove captionless setup.",
                },
                {
                    "start_cue_id": "cue-000002",
                    "end_at_media_end": True,
                    "reason": "Remove captionless tail.",
                },
            ],
        )

        cuts = result["plan"]["operation"]["cuts"]
        self.assertEqual((0, 1_500), (cuts[0]["start_ms"], cuts[0]["end_ms"]))
        self.assertEqual((3_500, 5_000), (cuts[1]["start_ms"], cuts[1]["end_ms"]))
        self.assertEqual("media_start", cuts[0]["start"]["method"])
        self.assertEqual("media_end", cuts[1]["end"]["method"])
        with self.assertRaisesRegex(ValueError, "Exactly one of start_cue_id"):
            service.apply_proposal(
                self.session_id,
                2,
                [
                    {
                        "start_cue_id": "cue-000001",
                        "start_at_media_start": True,
                        "end_cue_id": "cue-000002",
                        "reason": "Ambiguous start.",
                    }
                ],
            )

    def test_new_revision_invalidates_rendered_outputs_and_descendants(self):
        self._seed_external()
        service = self._service()
        prepared = service.prepare(self.session_id)
        revision = prepared["plan"]
        metadata = {
            "revision_id": revision["revision_id"],
            "content_hash": revision["content_hash"],
        }
        media = self._register(
            "edited.mp4",
            "media_edit_media",
            b"edited",
            "video",
            metadata=metadata,
        )
        subtitles = self._register(
            "edited.srt",
            "media_edit_subtitles",
            "1\n00:00:00,000 --> 00:00:01,000\nHello\n",
            "srt",
            parent_ids=[media.id],
            metadata=metadata,
        )
        correction = self._register(
            "corrected.srt",
            "correction",
            "1\n00:00:00,000 --> 00:00:01,000\nHello.\n",
            "srt",
            parent_ids=[subtitles.id],
        )

        with self.database.session() as session:
            languages = TranslationProject(
                project_root_id=session.get(SessionRecord, self.session_id).project_id,
                source_session_id=self.session_id,
                name="Languages",
                source_language="en",
                checkpoint_artifact_id=subtitles.id,
                source_content_hash=subtitles.content_hash,
                source_media_edit_revision_id=revision["revision_id"],
                source_media_edit_content_hash=revision["content_hash"],
            )
            session.add(languages)
            session.flush()
            languages_id = languages.id

        def assert_current(plan, *ids):
            with self.database.session() as session:
                active = session.get(MediaEditPlanRevision, plan["revision_id"])
                for artifact_id in ids:
                    artifact = session.get(Artifact, artifact_id)
                    self.assertEqual("current", artifact.state)
                    self.assertTrue(matches_active_media_edit_revision(artifact, active))

        # New instructions alone write a revision, and the render belongs to it.
        instructed = service.update(
            self.session_id,
            revision["revision"],
            keep_ranges=revision["keep_ranges"],
            instructions="A changed edit decision.",
        )["plan"]
        self.assertNotEqual(revision["revision_id"], instructed["revision_id"])
        assert_current(instructed, media.id, subtitles.id, correction.id)
        with self.database.session() as session:
            languages = session.get(TranslationProject, languages_id)
            self.assertEqual(
                (instructed["revision_id"], instructed["content_hash"]),
                (
                    languages.source_media_edit_revision_id,
                    languages.source_media_edit_content_hash,
                ),
            )

        # One other cut invalidates the render and everything made from it.
        changed = service.update(
            self.session_id,
            instructed["revision"],
            keep_ranges=[
                dict(item, start_ms=item["start_ms"] + 100) for item in revision["keep_ranges"]
            ],
            instructions="A changed edit decision.",
        )["plan"]
        with self.database.session() as session:
            self.assertEqual("stale", session.get(Artifact, media.id).state)
            self.assertEqual("stale", session.get(Artifact, subtitles.id).state)
            self.assertEqual("stale", session.get(Artifact, correction.id).state)

        # Going back to the first cuts takes the render up again.
        back = service.update(
            self.session_id,
            changed["revision"],
            keep_ranges=revision["keep_ranges"],
            instructions="Back to the first cuts.",
        )["plan"]
        assert_current(back, media.id, subtitles.id)

    def test_successive_proposals_preserve_cuts_labels_reasons_and_history(self):
        media = self._register("media.mp4", "upload", b"media", "video")
        self._attach(media, "primary", "video")
        captions = self._register(
            "captions.vtt",
            "captions",
            "WEBVTT\n\n00:00:01.000 --> 00:00:01.500\nfirst\n\n"
            "00:00:03.000 --> 00:00:03.500\nsecond\n",
            "vtt",
        )
        self._attach(captions, "transcript", "vtt")
        service = self._service()
        service.prepare(self.session_id)
        service.update(
            self.session_id,
            1,
            keep_ranges=[{"start_ms": 0, "end_ms": 5000, "label": "Original"}],
            reviewed=True,
        )
        first = service.apply_proposal(
            self.session_id,
            2,
            [
                {
                    "start_cue_id": "cue-000001",
                    "end_cue_id": "cue-000001",
                    "reason": "First removal.",
                }
            ],
        )["plan"]
        old_revisions = [service.revision(self.session_id, i) for i in (1, 2, 3)]
        source_bytes = self.paths.managed_path(media.relative_path).read_bytes()
        rendered = self._register("edited.mp4", "media_edit_media", b"edited", "video")
        derived = self._register(
            "edited.srt",
            "media_edit_subtitles",
            "subtitles",
            "srt",
            parent_ids=[rendered.id],
        )
        second = service.apply_proposal(
            self.session_id,
            3,
            [
                {
                    "start_cue_id": "cue-000002",
                    "end_cue_id": "cue-000002",
                    "reason": "Second removal.",
                }
            ],
        )["plan"]
        self.assertEqual(
            [(0, 1000), (1500, 3000), (3500, 5000)],
            [(r["start_ms"], r["end_ms"]) for r in second["keep_ranges"]],
        )
        self.assertEqual(["Original"] * 3, [r["label"] for r in second["keep_ranges"]])
        self.assertFalse(second["reviewed"])
        self.assertEqual(first["revision_id"], second["parent_revision_id"])
        self.assertEqual(
            [["First removal."], ["Second removal."]],
            [cut["reasons"] for cut in service.list_cuts(self.session_id)["cuts"]],
        )
        with self.database.immediate_session() as session:
            empty = service.apply_proposal_in_session(
                session,
                session_id=self.session_id,
                expected_revision=4,
                cuts=[],
                allow_empty=True,
            )["plan"]
        self.assertEqual(second["keep_ranges"], empty["keep_ranges"])
        self.assertEqual(
            [["First removal."], ["Second removal."]],
            [cut["reasons"] for cut in service.list_cuts(self.session_id)["cuts"]],
        )
        self.assertEqual(old_revisions, [service.revision(self.session_id, i) for i in (1, 2, 3)])
        self.assertEqual(source_bytes, self.paths.managed_path(media.relative_path).read_bytes())
        with self.database.session() as session:
            for artifact_id in (rendered.id, derived.id):
                artifact = session.get(Artifact, artifact_id)
                assert artifact is not None
                self.assertEqual("stale", artifact.state)
        self.assertEqual(b"edited", self.paths.managed_path(rendered.relative_path).read_bytes())
        # An explicit manual timeline edit can still restore removed material.
        restored = service.update(
            self.session_id,
            5,
            keep_ranges=[{"start_ms": 0, "end_ms": 5000}],
        )["plan"]
        self.assertEqual(
            [(0, 5000)], [(r["start_ms"], r["end_ms"]) for r in restored["keep_ranges"]]
        )

        # A render started before these changes and finished after them is not this edit.
        def finished(name, revision):
            self._register(
                name,
                "media_edit_media",
                b"cut",
                "video",
                metadata={
                    "media_edit_revision_id": revision["revision_id"],
                    "content_hash": revision["content_hash"],
                    "duration_ms": 5040,
                },
            )
            return service.state(self.session_id)["rendered"]

        self.assertIsNone(finished("late.mp4", first))
        # The length is that of the file, which is cut at whole frames.
        self.assertEqual(5040, finished("own.mp4", restored)["duration_ms"])
        self.assertEqual([], service.list_cuts(self.session_id)["cuts"])

    def test_cumulative_proposal_cannot_remove_the_remaining_recording(self):
        media = self._register("media.mp4", "upload", b"media", "video")
        self._attach(media, "primary", "video")
        captions = self._register(
            "captions.vtt",
            "captions",
            "WEBVTT\n\n00:00:01.000 --> 00:00:01.500\nfirst\n\n"
            "00:00:01.500 --> 00:00:02.000\nsecond\n",
            "vtt",
        )
        self._attach(captions, "transcript", "vtt")
        service = self._service()
        service.prepare(self.session_id)
        service.apply_proposal(
            self.session_id,
            1,
            [
                {
                    "start_at_media_start": True,
                    "end_cue_id": "cue-000001",
                    "reason": "Remove leading material.",
                }
            ],
        )
        before = service.state(self.session_id)
        with self.assertRaisesRegex(ValueError, "remove the entire recording"):
            service.apply_proposal(
                self.session_id,
                2,
                [
                    {
                        "start_cue_id": "cue-000002",
                        "end_at_media_end": True,
                        "reason": "Remove remaining material.",
                    }
                ],
            )
        self.assertEqual(before, service.state(self.session_id))
        self.assertIsNone(service.revision(self.session_id, 3))

    def test_proposal_preserves_caption_boundary_without_reliable_asr_alignment(self):
        media = self._register("media.mp4", "upload", b"media", "video")
        self._attach(media, "primary", "video")
        captions = self._register(
            "captions.vtt",
            "captions",
            "WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nAlice: remove this\n",
            "vtt",
        )
        self._attach(captions, "transcript", "vtt")
        service = self._service()
        service.prepare(self.session_id)

        result = service.apply_proposal(
            self.session_id,
            1,
            [
                {
                    "start_cue_id": "cue-000001",
                    "end_cue_id": "cue-000001",
                    "reason": "Remove setup chatter.",
                }
            ],
        )

        cut = result["plan"]["operation"]["cuts"][0]
        self.assertEqual((1000, 2000), (cut["start_ms"], cut["end_ms"]))
        self.assertEqual("caption_boundary", cut["start"]["method"])
        self.assertEqual("caption_boundary", cut["end"]["method"])
        self.assertTrue(cut["start"]["warnings"])
        self.assertIn(
            "No ASR timing was available",
            result["plan"]["evidence"]["warnings"][0],
        )

    def test_prepare_does_not_hold_immediate_write_session_during_probe(self):
        self._seed_external()
        immediate_entries: list[str] = []
        original_immediate_session = self.database.immediate_session

        @contextmanager
        def instrumented_immediate_session():
            immediate_entries.append("entered")
            with original_immediate_session() as session:
                yield session

        def probe(_path):
            self.assertEqual([], immediate_entries)
            return 5000

        service = MediaEditService(
            self.database,
            self.artifacts,
            lambda _session_id: self.paths.sessions,
            duration_probe=probe,
        )
        with patch.object(self.database, "immediate_session", instrumented_immediate_session):
            service.prepare(self.session_id)
        self.assertEqual(["entered"], immediate_entries)

    def test_prepare_rejects_inputs_changed_after_read_snapshot(self):
        media, _captions, _timing = self._seed_external()

        def probe(_path):
            with self.database.session() as session:
                current = session.get(Artifact, media.id)
                current.content_hash = "changed-during-prepare"
            return 5000

        service = MediaEditService(
            self.database,
            self.artifacts,
            lambda _session_id: self.paths.sessions,
            duration_probe=probe,
        )
        with self.assertRaises(MediaEditInputsChanged):
            service.prepare(self.session_id)

    def test_captions_in_an_older_windows_encoding_are_read(self):
        polish = "1\n00:00:01,000 --> 00:00:02,000\nDzień dobry.\n".encode("cp1250")
        artifact = self._register("polish.srt", "upload", polish, "srt")
        path = self.artifacts.resolve(artifact.id)[1]
        parsed = self._service()._parse_editorial(path, None, 5000, external=True)
        self.assertIn("Dzień dobry.", str(parsed))


if __name__ == "__main__":
    unittest.main()
