"""Display text from the selected speech revision drives subtitle exports."""

from __future__ import annotations

import tempfile
import threading
import unittest

from sqlalchemy import select

from pandrator.logic.dubbing.srt_utils import parse_srt
from pandrator.web.artifacts.artifacts import ArtifactService
from pandrator.web.db.database import Database
from pandrator.web.db.models import (
    Artifact,
    ArtifactEdge,
    GenerationPlan,
    GenerationPlanRevision,
    GenerationRun,
    GenerationSegment,
)
from pandrator.web.exports.generation_subtitles import (
    capture_display_subtitle_snapshot,
    project_display_srt,
)
from pandrator.web.jobs.jobs import JobQueue
from pandrator.web.sessions.sessions import SessionService
from pandrator.web.settings.settings_policy import validate_output_settings
from pandrator.web.settings.workspace_settings import WorkspaceSettingsService
from pandrator.web.workflow.workflow_handlers import WorkflowHandlers
from pandrator.web.workflow.workflows import WorkflowService
from tests.web_test_support import prepare_web_test_data_root

SOURCE_SRT = (
    "1\n00:00:01,000 --> 00:00:02,000\nFirst cue\n\n"
    "2\n00:00:03,000 --> 00:00:04,000\nSecond cue\n\n"
    "3\n00:00:05,000 --> 00:00:06,000\nUntouched cue\n"
)


def row(ordinal, text, refs, *, removed=False, provenance=None):
    return {
        "ordinal": ordinal,
        "text": text,
        "source_refs": refs,
        "removed": removed,
        "provenance": provenance or {},
    }


class ProjectionTests(unittest.TestCase):
    def project(self, *rows):
        return parse_srt(project_display_srt(SOURCE_SRT, {"segments": list(rows)}))

    def test_approved_captions_compare_words_not_layout(self):
        def project(source, text):
            snapshot = {"captions_exact": True, "segments": [row(0, text, [1])]}
            return project_display_srt(
                f"1\n00:00:01,000 --> 00:00:02,000\n{source}\n", snapshot
            ).split("\n", 2)[2]

        self.assertEqual(project("We are a part.", "We are apart."), "We are apart.\n")
        for source, joined in (
            ("今日は\nいい天気", "今日はいい天気"),
            ("我们今天\n出发", "我们今天 出发"),
            ("สวัสดี\nครับ", "สวัสดีครับ"),
            ("Two  spaces \nand a break", "Two spaces and a break"),
        ):
            self.assertEqual(project(source, joined), source + "\n", source)

    def test_japanese_split_and_joined_cues_get_no_manufactured_spaces(self):
        split_source = "1\n00:00:01,000 --> 00:00:02,000\nこんにちは。元気ですか。\n"
        split = parse_srt(
            project_display_srt(
                split_source,
                {"segments": [row(0, "こんにちは。", [1]), row(1, "元気ですか。", [1])]},
            )
        )
        self.assertEqual([cue.text for cue in split], ["こんにちは。元気ですか。"])

        two_cues = (
            "1\n00:00:01,000 --> 00:00:02,000\nこんにちは。\n\n"
            "2\n00:00:03,000 --> 00:00:04,000\n元気ですか。\n"
        )
        joined = parse_srt(
            project_display_srt(
                two_cues,
                {"segments": [row(0, "こんにちは。元気ですか。", [1, 2])]},
            )
        )
        self.assertEqual([cue.text for cue in joined], ["こんにちは。", "元気ですか。"])

    def test_single_edited_cue_preserves_other_cues(self):
        cues = self.project(row(0, "Edited display", [1]))
        self.assertEqual(
            [cue.text for cue in cues],
            [
                "Edited display",
                "Second cue",
                "Untouched cue",
            ],
        )
        self.assertEqual((cues[0].start_ms, cues[0].end_ms), (1000, 2000))

    def test_merged_edit_uses_union_window(self):
        cues = self.project(row(0, "Combined edit", [1, 2]))
        self.assertEqual([cue.text for cue in cues], ["Combined edit", "Untouched cue"])
        self.assertEqual((cues[0].start_ms, cues[0].end_ms), (1000, 4000))

    def test_line_breaks_inside_a_reviewed_row_are_kept(self):
        cues = self.project(row(0, "Edited\nover two lines", [1]))
        self.assertEqual(cues[0].text, "Edited\nover two lines")
        # Sent by a program that ends its lines as Windows does.
        written = project_display_srt(
            SOURCE_SRT, {"segments": [row(0, "Edited\r\nover two lines", [1])]}
        )
        self.assertNotIn("\r", written)
        self.assertEqual(parse_srt(written)[0].text, "Edited\nover two lines")

    def test_unchanged_merged_block_keeps_individual_cues(self):
        cues = self.project(row(0, "First cue Second cue", [1, 2]))
        self.assertEqual(
            [cue.text for cue in cues],
            [
                "First cue",
                "Second cue",
                "Untouched cue",
            ],
        )

    def test_valid_display_spans_use_actual_edited_slices(self):
        provenance = {
            "source_cues": [
                {"reference": 1, "display_text": "Newer cue", "display_spans": [[0, 9]]},
                {"reference": 2, "display_text": "Second cue", "display_spans": [[10, 20]]},
            ]
        }
        cues = self.project(row(0, "Newer cue Second cue", [1, 2], provenance=provenance))
        self.assertEqual(
            [cue.text for cue in cues],
            [
                "Newer cue",
                "Second cue",
                "Untouched cue",
            ],
        )

    def test_stale_equal_length_display_evidence_uses_union_window(self):
        provenance = {
            "source_cues": [
                {"reference": 1, "display_text": "First cue", "display_spans": [[0, 9]]},
                {"reference": 2, "display_text": "Second cue", "display_spans": [[10, 20]]},
            ]
        }
        cues = self.project(row(0, "Newer cue Second cue", [1, 2], provenance=provenance))
        self.assertEqual(
            [cue.text for cue in cues],
            [
                "Newer cue Second cue",
                "Untouched cue",
            ],
        )
        self.assertEqual((cues[0].start_ms, cues[0].end_ms), (1000, 4000))

    def test_extra_text_outside_spans_uses_union_window(self):
        provenance = {
            "source_cues": [
                {"reference": 1, "display_spans": [[0, 9]]},
                {"reference": 2, "display_spans": [[10, 20]]},
            ]
        }
        cues = self.project(row(0, "First cue Second cue EXTRA", [1, 2], provenance=provenance))
        self.assertEqual(
            [cue.text for cue in cues],
            [
                "First cue Second cue EXTRA",
                "Untouched cue",
            ],
        )
        self.assertEqual((cues[0].start_ms, cues[0].end_ms), (1000, 4000))

    def test_split_shared_reference_is_emitted_once(self):
        cues = self.project(row(0, "Split", [1]), row(1, "display", [1]))
        self.assertEqual(
            [cue.text for cue in cues],
            [
                "Split display",
                "Second cue",
                "Untouched cue",
            ],
        )

    def test_removed_row_omits_covered_cue(self):
        cues = self.project(row(0, "First cue", [1], removed=True))
        self.assertEqual([cue.text for cue in cues], ["Second cue", "Untouched cue"])

    def test_bad_reference_fails_explicitly(self):
        with self.assertRaisesRegex(ValueError, "no usable source cue references"):
            self.project(row(0, "Edited display", []))

    def test_mixed_valid_and_malformed_references_fail(self):
        with self.assertRaisesRegex(ValueError, "malformed source cue reference"):
            self.project(row(0, "Edited display", [1, "bad"]))
        with self.assertRaisesRegex(ValueError, "malformed source cue reference"):
            self.project(row(0, "Edited display", [1.5]))
        with self.assertRaisesRegex(ValueError, "malformed source cue reference"):
            self.project(
                row(
                    0,
                    "Edited display",
                    [1],
                    provenance={"source_cues": [{"reference": 1.5}]},
                )
            )


class SnapshotAndExportTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.paths = prepare_web_test_data_root(temporary.name)
        self.database = Database(self.paths.database)
        self.addCleanup(self.database.dispose)
        self.artifacts = ArtifactService(self.database, self.paths)
        self.handlers = WorkflowHandlers(self.database, self.paths)
        self.record = SessionService(self.database).create(
            "Display subtitle export", workflow_kind="subtitles"
        )
        self.session_dir = self.paths.sessions / self.record.storage_key
        self.session_dir.mkdir()
        self.display = self._artifact("display.srt", SOURCE_SRT, "transcription")

    def _artifact(self, filename, content, role, metadata=None):
        path = self.session_dir / filename
        path.write_text(content, encoding="utf-8")
        return self.artifacts.register(
            path,
            kind="srt",
            role=role,
            session_id=self.record.id,
            metadata=metadata or {},
        )

    def _revision(
        self, text, *, source=None, optimized="Speech only", active=True, provenance=None
    ):
        with self.database.session() as session:
            plan = session.scalar(
                select(GenerationPlan).where(GenerationPlan.session_id == self.record.id)
            )
            if plan is None:
                plan = GenerationPlan(session_id=self.record.id)
                session.add(plan)
                session.flush()
            count = len(
                list(
                    session.scalars(
                        select(GenerationPlanRevision).where(
                            GenerationPlanRevision.plan_id == plan.id
                        )
                    )
                )
            )
            revision = GenerationPlanRevision(
                plan_id=plan.id,
                revision_number=count + 1,
                settings_json={"_source_artifact_id": (source or self.display).id},
                content_hash=f"revision-{count + 1}",
            )
            session.add(revision)
            session.flush()
            session.add(
                GenerationSegment(
                    plan_revision_id=revision.id,
                    ordinal=0,
                    source_segment_ids_json=[1],
                    node_kind="subtitle_cue",
                    text=text,
                    optimized_text=optimized,
                    speech_block_provenance_json=provenance or {},
                )
            )
            if active:
                plan.active_revision_id = revision.id
            return revision.id

    def _snapshot(self, settings=None):
        with self.database.session() as session:
            return capture_display_subtitle_snapshot(session, self.record.id, settings or {})

    def _run(self, revision_id):
        with self.database.session() as session:
            run = GenerationRun(
                session_id=self.record.id,
                plan_revision_id=revision_id,
                sequence_number=1,
                status="completed",
                settings_snapshot_json={},
            )
            session.add(run)
            session.flush()
            return run.id

    def test_optimized_source_uses_display_parent_and_excludes_speech_text(self):
        optimized = self._artifact(
            "optimized.srt",
            SOURCE_SRT.replace("First cue", "Wrong speech wording"),
            "tts_optimized",
            {"source_artifact_id": self.display.id},
        )
        revision_id = self._revision("Reviewed display", source=optimized)
        snapshot = self._snapshot()
        self.assertEqual(snapshot["revision_id"], revision_id)
        self.assertEqual(snapshot["display_artifact_id"], self.display.id)
        self.assertEqual(snapshot["segments"][0]["text"], "Reviewed display")
        self.assertNotIn("optimized_text", snapshot["segments"][0])

    def test_cross_session_source_and_run_are_rejected(self):
        foreign = SessionService(self.database).create(
            "Different session", workflow_kind="subtitles"
        )
        foreign_dir = self.paths.sessions / foreign.storage_key
        foreign_dir.mkdir()
        foreign_path = foreign_dir / "foreign.srt"
        foreign_path.write_text(SOURCE_SRT, encoding="utf-8")
        foreign_artifact = self.artifacts.register(
            foreign_path, kind="srt", role="transcription", session_id=foreign.id
        )
        self._revision("Foreign source", source=foreign_artifact)
        with self.assertRaisesRegex(ValueError, "unavailable in this session"):
            self._snapshot()

        with self.database.session() as session:
            foreign_plan = GenerationPlan(session_id=foreign.id)
            session.add(foreign_plan)
            session.flush()
            foreign_revision = GenerationPlanRevision(
                plan_id=foreign_plan.id,
                revision_number=1,
                settings_json={},
                content_hash="foreign",
            )
            session.add(foreign_revision)
            session.flush()
            foreign_run = GenerationRun(
                session_id=foreign.id,
                plan_revision_id=foreign_revision.id,
                sequence_number=1,
                status="completed",
                settings_snapshot_json={},
            )
            session.add(foreign_run)
            session.flush()
            foreign_run_id = foreign_run.id
        with self.assertRaisesRegex(ValueError, "unavailable in this session"):
            self._snapshot({"generation_run_id": foreign_run_id})

    def test_selected_old_run_and_queued_snapshot_ignore_later_edits(self):
        old_id = self._revision("Old reviewed")
        run_id = self._run(old_id)
        snapshot = self._snapshot(
            {
                "generation_run_id": run_id,
                "subtitle_text_source": "generation_run",
            }
        )
        self._revision("New reviewed")
        self.assertEqual(snapshot["revision_id"], old_id)
        self.assertEqual(snapshot["segments"][0]["text"], "Old reviewed")
        self.assertEqual(snapshot["subtitle_text_source"], "generation_run")
        self.assertEqual(snapshot["generation_run_id"], run_id)
        self.assertEqual(
            self._snapshot(
                {
                    "generation_run_id": run_id,
                    "subtitle_text_source": "generation_run",
                }
            )["revision_id"],
            old_id,
        )
        self.assertEqual(self._snapshot()["segments"][0]["text"], "New reviewed")

    def test_current_text_is_default_for_run_audio_and_history_is_explicit(self):
        old_revision_id = self._revision("thirteen oh five")
        run_id = self._run(old_revision_id)
        current_revision_id = self._revision("Odra 1305")
        workflow = WorkflowService(self.database, JobQueue(self.database))

        for mode, expected_revision, expected_text, expected_run_id in (
            ("current", current_revision_id, "Odra 1305", None),
            ("generation_run", old_revision_id, "thirteen oh five", run_id),
        ):
            with self.subTest(mode=mode):
                settings = {
                    "export_mode": "subtitles",
                    "generation_run_id": run_id,
                }
                if mode == "generation_run":
                    settings["subtitle_text_source"] = mode
                resolved = workflow.resolve_stage(self.record.id, "export", settings)
                snapshot = resolved.payload["display_subtitle_snapshot"]
                self.assertEqual(snapshot["revision_id"], expected_revision)
                self.assertEqual(snapshot["subtitle_text_source"], mode)
                self.assertEqual(snapshot["generation_run_id"], expected_run_id)

                result = self.handlers.export(resolved.payload, lambda *_: None, threading.Event())
                _artifact, path = self.artifacts.resolve(result["artifact_ids"][0])
                exported = path.read_text(encoding="utf-8")
                self.assertIn(expected_text, exported)
                other_text = "thirteen oh five" if expected_text == "Odra 1305" else "Odra 1305"
                self.assertNotIn(other_text, exported)

    def test_current_mode_validates_run_but_returns_none_without_active_revision(self):
        other = SessionService(self.database).create(
            "Run with no active speech plan", workflow_kind="subtitles"
        )
        with self.database.session() as session:
            plan = GenerationPlan(session_id=other.id)
            session.add(plan)
            session.flush()
            revision = GenerationPlanRevision(
                plan_id=plan.id,
                revision_number=1,
                settings_json={},
                content_hash="historical-only",
            )
            session.add(revision)
            session.flush()
            run = GenerationRun(
                session_id=other.id,
                plan_revision_id=revision.id,
                sequence_number=1,
                status="completed",
                settings_snapshot_json={},
            )
            session.add(run)
            session.flush()
            run_id = run.id
            self.assertIsNone(
                capture_display_subtitle_snapshot(session, other.id, {"generation_run_id": run_id})
            )

    def test_subtitle_text_source_validation_and_persistence(self):
        for invalid in (None, "legacy", "run", 1):
            with self.subTest(invalid=invalid):
                with self.assertRaisesRegex(
                    ValueError,
                    r"subtitle_text_source must be current, generation_run, or selected_artifact\.",
                ):
                    validate_output_settings({"subtitle_text_source": invalid})
                with self.assertRaisesRegex(
                    ValueError,
                    r"subtitle_text_source must be current, generation_run, or selected_artifact\.",
                ):
                    self._snapshot({"subtitle_text_source": invalid})
        with self.assertRaisesRegex(
            ValueError,
            r"Select a generation run to use its historical subtitle text\.",
        ):
            self._snapshot({"subtitle_text_source": "generation_run"})

        settings = WorkspaceSettingsService(self.database)
        before = settings.get(self.record.id, "output")
        self.assertEqual("current", before["builtin"]["subtitle_text_source"])
        self.assertEqual("current", before["effective"]["subtitle_text_source"])
        updated = settings.update(
            self.record.id,
            "output",
            0,
            {"subtitle_text_source": "generation_run"},
        )
        self.assertEqual({"subtitle_text_source": "generation_run"}, updated["override"])
        self.assertEqual("generation_run", updated["effective"]["subtitle_text_source"])

    def test_legacy_queued_snapshot_without_text_source_stays_frozen(self):
        self._revision("Queued legacy display")
        snapshot = self._snapshot()
        del snapshot["subtitle_text_source"]
        self._revision("Edited after legacy queue")
        result = self.handlers.export(
            {
                "session_id": self.record.id,
                "settings": {"export_mode": "subtitles"},
                "display_subtitle_snapshot": snapshot,
            },
            lambda *_: None,
            threading.Event(),
        )
        _artifact, path = self.artifacts.resolve(result["artifact_ids"][0])
        self.assertIn("Queued legacy display", path.read_text(encoding="utf-8"))
        self.assertNotIn("Edited after legacy queue", path.read_text(encoding="utf-8"))

    def test_queue_payload_freezes_display_revision(self):
        revision_id = self._revision("Queued display")
        resolved = WorkflowService(self.database, JobQueue(self.database)).resolve_stage(
            self.record.id, "export", {"export_mode": "subtitles"}
        )
        self.assertEqual(resolved.payload["display_subtitle_snapshot"]["revision_id"], revision_id)
        self._revision("Edited after queue")
        self.assertEqual(
            resolved.payload["display_subtitle_snapshot"]["segments"][0]["text"],
            "Queued display",
        )
        WorkspaceSettingsService(self.database).update(
            self.record.id, "subtitles", 0, {"max_chars_per_line": 33}
        )
        self.assertEqual(
            "builtin",
            resolved.payload["subtitle_settings_provenance"]["fields"]["max_chars_per_line"][
                "origin"
            ],
        )
        result = self.handlers.export(resolved.payload, lambda *_: None, threading.Event())
        exported, _path = self.artifacts.resolve(result["artifact_ids"][0])
        diagnostics = exported.metadata_json["subtitle_diagnostics"]
        self.assertEqual(
            "builtin", diagnostics["profile"]["limits"]["max_chars_per_line"]["origin"]
        )
        self.assertEqual(60, diagnostics["profile"]["limits"]["max_chars_per_line"]["effective"])
        self.assertEqual(diagnostics, result["subtitle_diagnostics"][0]["subtitle_diagnostics"])

    def test_export_snapshot_tracks_structured_then_flat_run_origins(self):
        resolved = WorkflowService(self.database, JobQueue(self.database)).resolve_stage(
            self.record.id,
            "export",
            {
                "export_mode": "subtitles",
                "subtitles": {"max_chars_per_line": 45},
                "subtitle_max_cps": 12,
            },
        )
        fields = resolved.payload["subtitle_settings_provenance"]["fields"]
        self.assertEqual("structured_run_override", fields["max_chars_per_line"]["origin"])
        self.assertEqual("flat_run_override", fields["max_cps"]["origin"])
        self.assertEqual("derived_from_custom_limits", fields["language_defaults"]["origin"])
        self.assertFalse(resolved.payload["settings"]["subtitle_language_defaults"])
        result = self.handlers.export(resolved.payload, lambda *_: None, threading.Event())
        artifact, _path = self.artifacts.resolve(result["artifact_ids"][0])
        limits = artifact.metadata_json["subtitle_diagnostics"]["profile"]["limits"]
        self.assertEqual(45, limits["max_chars_per_line"]["effective"])
        self.assertEqual(12, limits["max_chars_per_second"]["effective"])

    def test_heading_kind_with_timed_references_still_exports_display_edit(self):
        revision_id = self._revision("Edited heading")
        with self.database.session() as session:
            segment = session.scalar(
                select(GenerationSegment).where(GenerationSegment.plan_revision_id == revision_id)
            )
            segment.node_kind = "heading"
        snapshot = self._snapshot()
        self.assertEqual(snapshot["segments"][0]["text"], "Edited heading")
        result = self.handlers.export(
            {
                "session_id": self.record.id,
                "settings": {"export_mode": "subtitles"},
                "display_subtitle_snapshot": snapshot,
            },
            lambda *_: None,
            threading.Event(),
        )
        _artifact, output = self.artifacts.resolve(result["artifact_ids"][0])
        self.assertEqual(parse_srt(output.read_text())[0].text, "Edited heading")

    def test_untimed_paragraph_in_subtitle_plan_fails_explicitly(self):
        revision_id = self._revision("Untimed paragraph")
        with self.database.session() as session:
            segment = session.scalar(
                select(GenerationSegment).where(GenerationSegment.plan_revision_id == revision_id)
            )
            segment.node_kind = "paragraph"
            segment.source_segment_ids_json = []
        snapshot = self._snapshot()
        self.assertEqual(len(snapshot["segments"]), 1)
        with self.assertRaisesRegex(ValueError, "no usable source cue references"):
            self.handlers.export(
                {
                    "session_id": self.record.id,
                    "settings": {"export_mode": "subtitles"},
                    "display_subtitle_snapshot": snapshot,
                },
                lambda *_: None,
                threading.Event(),
            )

    def test_logical_passage_number_collision_uses_verified_frozen_timing(self):
        with self.database.session() as session:
            artifact = session.get(Artifact, self.display.id)
            artifact.metadata_json = {
                "revision_id": "display-revision",
                "logical_passages": {
                    "schema_version": 1,
                    "display_revision_id": "display-revision",
                    "display_content_hash": artifact.content_hash,
                    "items": [
                        {
                            "id": "logical-1",
                            "start_ms": 12_000,
                            "end_ms": 14_000,
                            "text": "Logical original",
                            "speaker": "",
                        }
                    ],
                },
            }
        self._revision(
            "Logical edit",
            provenance={"source_reference_namespace": "logical_passage_ordinal"},
        )
        snapshot = self._snapshot()
        self.assertEqual(snapshot["source_reference_namespace"], "logical_passage_ordinal")
        result = self.handlers.export(
            {
                "session_id": self.record.id,
                "settings": {"export_mode": "subtitles"},
                "display_subtitle_snapshot": snapshot,
            },
            lambda *_: None,
            threading.Event(),
        )
        _artifact, output = self.artifacts.resolve(result["artifact_ids"][0])
        cues = parse_srt(output.read_text())
        self.assertEqual([cue.text for cue in cues], ["Logical edit"])
        self.assertEqual((cues[0].start_ms, cues[0].end_ms), (12_000, 14_000))
        with self.database.session() as session:
            derived = session.scalar(
                select(Artifact).where(Artifact.role == "generation_display_subtitles")
            )
            self.assertNotIn("logical_passages", derived.metadata_json)

    def test_real_export_uses_pinned_snapshot_and_isolates_dual_track(self):
        self._revision("Pinned display")
        snapshot = self._snapshot()
        self._revision("Later edit")
        translation = self._artifact(
            "translation.srt",
            SOURCE_SRT.replace("First cue", "Translated cue"),
            "translation",
            {"language": "de", "source_role": "translation"},
        )
        result = self.handlers.export(
            {
                "session_id": self.record.id,
                "settings": {"export_mode": "subtitles", "subtitle_selection": "dual"},
                "display_subtitle_snapshot": snapshot,
            },
            lambda *_: None,
            threading.Event(),
        )
        self.assertEqual(len(result["artifact_ids"]), 2)
        outputs = {}
        for artifact_id in result["artifact_ids"]:
            artifact, path = self.artifacts.resolve(artifact_id)
            outputs[artifact.role] = path.read_text(encoding="utf-8")
        self.assertIn("Pinned display", outputs["export_subtitle_source"])
        self.assertNotIn("Later edit", outputs["export_subtitle_source"])
        self.assertIn("Translated cue", outputs["export_subtitle_translation"])
        with self.database.session() as session:
            derived = session.scalar(
                select(Artifact).where(Artifact.role == "generation_display_subtitles")
            )
            self.assertIsNotNone(derived)
            self.assertEqual(derived.metadata_json["original_parent_id"], self.display.id)
            parents = set(
                session.scalars(
                    select(ArtifactEdge.parent_artifact_id).where(
                        ArtifactEdge.child_artifact_id == derived.id
                    )
                )
            )
            self.assertEqual(parents, {self.display.id})
        self.assertEqual(self.artifacts.resolve(self.display.id)[1].read_text(), SOURCE_SRT)
        self.assertEqual(
            self.artifacts.resolve(translation.id)[1].read_text(),
            SOURCE_SRT.replace("First cue", "Translated cue"),
        )

    def test_explicit_null_does_not_resolve_current_plan(self):
        self._revision("Reviewed display")
        result = self.handlers.export(
            {
                "session_id": self.record.id,
                "settings": {"export_mode": "subtitles"},
                "display_subtitle_snapshot": None,
            },
            lambda *_: None,
            threading.Event(),
        )
        _artifact, path = self.artifacts.resolve(result["artifact_ids"][0])
        self.assertIn("First cue", path.read_text())
        self.assertNotIn("Reviewed display", path.read_text())

    def test_vtt_and_text_exports_use_display_snapshot(self):
        self._revision("Reviewed display")
        snapshot = self._snapshot()
        for export_mode, subtitle_format in (("subtitles", "vtt"), ("text", "srt")):
            with self.subTest(export_mode=export_mode):
                result = self.handlers.export(
                    {
                        "session_id": self.record.id,
                        "settings": {
                            "export_mode": export_mode,
                            "subtitle_format": subtitle_format,
                        },
                        "display_subtitle_snapshot": snapshot,
                    },
                    lambda *_: None,
                    threading.Event(),
                )
                _artifact, path = self.artifacts.resolve(result["artifact_ids"][0])
                self.assertIn("Reviewed display", path.read_text())
                self.assertNotIn("Speech only", path.read_text())
                self.assertEqual(
                    len(parse_srt(SOURCE_SRT)),
                    _artifact.metadata_json["subtitle_diagnostics"]["input"]["cue_count"],
                )


if __name__ == "__main__":
    unittest.main()
