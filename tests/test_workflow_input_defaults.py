"""Legacy workflow input defaults are shared by read and execution paths."""

from __future__ import annotations

import tempfile
import unittest
import uuid
import wave

from sqlalchemy import select

from pandrator.web.api import create_app
from pandrator.web.artifact_selection import choose_artifact
from pandrator.web.auth import BootstrapTokenStore
from pandrator.web.models import (
    Artifact,
    GenerationSegment,
    OutcomePlan,
    SessionRecord,
    SessionSetting,
)
from pandrator.web.outcome_plans import resolve_workflow_inputs
from pandrator.web.speech_plan_workspace import selected_text, speech_plan_status
from pandrator.web.workflow_inputs import get_workflow_inputs
from pandrator.web.workflow_prerequisites import WorkflowPrerequisiteService


class WorkflowInputDefaultsTests(unittest.TestCase):
    @staticmethod
    def _record(
        included_stages: list[str], workflow_kind: str = "voiceover"
    ) -> SessionRecord:
        return SessionRecord(
            id=uuid.uuid4().hex,
            name="Workflow input defaults",
            workflow_kind=workflow_kind,
            workflow_preset="custom",
            included_stages_json=included_stages,
        )

    def test_legacy_input_defaults_follow_included_stages(self) -> None:
        cases = (
            ([], {"generation": "source", "translation": "source"}),
            (
                ["correct"],
                {"generation": "correction", "translation": "correction"},
            ),
            (
                ["translate"],
                {"generation": "translation", "translation": "source"},
            ),
            (
                ["correct", "translate"],
                {"generation": "translation", "translation": "correction"},
            ),
        )
        for included, expected in cases:
            with self.subTest(included=included):
                self.assertEqual(expected, resolve_workflow_inputs(self._record(included), None))

    def test_explicit_choices_normalize_and_invalid_roles_fall_back(self) -> None:
        record = self._record(["correct", "translate"])
        self.assertEqual(
            {"generation": "correction", "translation": "source"},
            resolve_workflow_inputs(
                record,
                {"inputs": {"generation": "  CORRECTION ", "translation": " SOURCE "}},
            ),
        )
        self.assertEqual(
            {"generation": "translation", "translation": "correction"},
            resolve_workflow_inputs(
                record,
                {"inputs": {"generation": "prepared_text", "translation": "bad-role"}},
            ),
        )

    def test_translation_consumer_cannot_select_translation(self) -> None:
        self.assertEqual(
            {"generation": "source", "translation": "source"},
            resolve_workflow_inputs(
                self._record([]), {"inputs": {"translation": "translation"}}
            ),
        )

    def test_media_edit_source_choice_is_canonicalized(self) -> None:
        self.assertEqual(
            {"generation": "media_edit", "translation": "media_edit"},
            resolve_workflow_inputs(
                self._record([], "media_edit"),
                {"inputs": {"generation": "source", "translation": "source"}},
            ),
        )

    def test_continuation_uses_source_without_unneeded_text_stages(self) -> None:
        inputs = resolve_workflow_inputs(self._record([]), None)
        self.assertEqual(
            ("transcription", "upload"),
            WorkflowPrerequisiteService._continuation_input_roles(
                "generate_audio", (), "voiceover", inputs, {}
            ),
        )
        self.assertEqual(
            {"generate_audio"},
            WorkflowPrerequisiteService._continuation_required_stages(
                "voiceover", "generate_audio", True, inputs, {}
            ),
        )

    def test_explicit_translation_generation_still_requires_translation(self) -> None:
        inputs = resolve_workflow_inputs(
            self._record([]), {"inputs": {"generation": "translation"}}
        )
        self.assertEqual(
            ("translation",),
            WorkflowPrerequisiteService._continuation_input_roles(
                "generate_audio", (), "voiceover", inputs, {}
            ),
        )
        self.assertEqual(
            {"generate_audio", "translate"},
            WorkflowPrerequisiteService._continuation_required_stages(
                "voiceover", "generate_audio", True, inputs, {}
            ),
        )


class WorkflowInputDefaultsIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        bootstrap = BootstrapTokenStore()
        self.app = create_app(
            data_root=self.temporary.name, testing=True, bootstrap_tokens=bootstrap
        )
        self.services = self.app.extensions["pandrator"]["services"]
        self.addCleanup(self.services.database.dispose)

    def test_selected_transcription_is_shared_without_persisted_generation_choice(self) -> None:
        session_id = self.services.sessions.create(
            f"Legacy voiceover input {uuid.uuid4().hex[:8]}",
            workflow_kind="voiceover",
            included_stages=["transcribe", "generate_audio"],
        ).id
        source = self._wav_upload(session_id)
        source_asset = self.services.source_library.ensure_for_artifact(
            source.id, display_name="source.wav", kind="wav"
        )
        self.services.source_library.attach(session_id, source_asset.id)

        transcription_path = self.services.paths.uploads / f"{uuid.uuid4().hex}-transcription.srt"
        transcription_path.write_text(
            "1\n00:00:00,000 --> 00:00:01,000\nSelected transcription.\n",
            encoding="utf-8",
        )
        transcription = self.services.artifacts.register(
            transcription_path,
            kind="srt",
            role="transcription",
            session_id=session_id,
            parent_ids=[source.id],
            metadata={"original_filename": transcription_path.name},
        )
        with self.services.database.immediate_session() as session:
            choose_artifact(session, session_id, "transcribe", transcription.id)
            plan = session.get(OutcomePlan, session_id)
            if plan is None:
                plan = OutcomePlan(session_id=session_id, value_json={})
                session.add(plan)
            plan.value_json = {**dict(plan.value_json or {}), "inputs": {}}

        manifest = get_workflow_inputs(self.services, session_id)
        workflow = self.services.workflows.snapshot(session_id)
        generation_stage = next(
            item for item in workflow["stages"] if item["key"] == "generate_audio"
        )
        status = speech_plan_status(self.services, session_id)

        self.assertEqual("source", manifest["inputs"]["generation"])
        self.assertEqual(
            transcription.id,
            manifest["consumers"]["generation"]["artifact"]["artifact_id"],
        )
        self.assertEqual(transcription.id, generation_stage["resolved_input"]["artifact_id"])
        self.assertEqual(
            generation_stage["resolved_input"],
            selected_text(self.services, session_id),
        )
        self.assertEqual(transcription.id, status["current_input"]["artifact_id"])
        self.assertEqual("transcription", status["current_input"]["role"])
        self.assertTrue(status["can_prepare"])
        with self.services.database.snapshot_session() as session:
            stored_plan = session.get(OutcomePlan, session_id)
            self.assertEqual({}, stored_plan.value_json["inputs"])
            stored_source = session.get(Artifact, source.id)
            self.assertEqual("upload", stored_source.role)

    def _wav_upload(self, session_id: str):
        wav_path = self.services.paths.uploads / f"{uuid.uuid4().hex}-source.wav"
        with wave.open(str(wav_path), "wb") as audio:
            audio.setnchannels(1)
            audio.setsampwidth(2)
            audio.setframerate(8000)
            audio.writeframes(b"\x00\x00" * 800)
        return self.services.artifacts.register(
            wav_path,
            kind="wav",
            role="upload",
            session_id=session_id,
            metadata={"original_filename": wav_path.name},
        )

    def test_generation_input_label_ignores_a_cross_project_translation_source(
        self,
    ) -> None:
        project_id = self.services.sessions.create(
            f"Generation input label {uuid.uuid4().hex[:8]}",
            workflow_kind="voiceover",
            included_stages=["transcribe", "translate", "generate_audio"],
        ).id
        origin_id = self.services.sessions.create(
            f"Translation source origin {uuid.uuid4().hex[:8]}",
            workflow_kind="voiceover",
        ).id

        def subtitles(session_id: str, text: str):
            path = self.services.paths.uploads / f"{uuid.uuid4().hex}.srt"
            path.write_text(
                f"1\n00:00:00,000 --> 00:00:01,000\n{text}\n", encoding="utf-8"
            )
            return self.services.artifacts.register(
                path,
                kind="srt",
                role="transcription",
                session_id=session_id,
                metadata={"original_filename": path.name},
            )

        transcription = subtitles(project_id, "Own transcription.")
        foreign = subtitles(origin_id, "Another project's transcription.")
        library = self.services.source_library
        # The project's own transcription was its source once, so it stays in
        # the project's attachments after a newer primary source replaces it.
        library.attach(
            project_id,
            library.ensure_for_artifact(
                transcription.id, display_name="transcription.srt", kind="srt"
            ).id,
        )
        upload = self._wav_upload(project_id)
        library.attach(
            project_id,
            library.ensure_for_artifact(
                upload.id, display_name="source.wav", kind="wav"
            ).id,
        )
        with self.services.database.immediate_session() as session:
            choose_artifact(session, project_id, "transcribe", transcription.id)
            plan = session.get(OutcomePlan, project_id)
            if plan is None:
                plan = OutcomePlan(session_id=project_id, value_json={})
                session.add(plan)
            plan.value_json = {
                **dict(plan.value_json or {}),
                "inputs": {"generation": "source", "translation": "source"},
            }
            # A translation source from another project makes the full
            # snapshot's translate stage load every attachment of the project.
            session.merge(
                SessionSetting(
                    session_id=project_id,
                    section="translation",
                    value_json={"source_artifact_id": foreign.id},
                )
            )

        # A job makes the snapshot walk its job list before the stages.
        self.services.jobs.enqueue("workflow.continue", {}, session_id=project_id)

        workflow = self.services.workflows.snapshot(project_id)
        stage_keys = [item["key"] for item in workflow["stages"]]
        self.assertIn("translate", stage_keys)
        self.assertLess(stage_keys.index("translate"), stage_keys.index("generate_audio"))
        resolved = next(
            item for item in workflow["stages"] if item["key"] == "generate_audio"
        )["resolved_input"]
        self.assertEqual(transcription.id, resolved["artifact_id"])
        self.assertEqual("stage", resolved["origin"])
        self.assertEqual("Transcription", resolved["label"])
        self.assertEqual(resolved, selected_text(self.services, project_id))

    def test_selected_text_matches_the_snapshot_without_a_generation_input(self) -> None:
        voiceover_id = self.services.sessions.create(
            f"Empty voiceover input {uuid.uuid4().hex[:8]}",
            workflow_kind="voiceover",
        ).id
        voiceover_snapshot = self.services.workflows.snapshot(voiceover_id)
        voiceover_stage = next(
            item
            for item in voiceover_snapshot["stages"]
            if item["key"] == "generate_audio"
        )
        self.assertIsNone(voiceover_stage["resolved_input"])
        self.assertIsNone(selected_text(self.services, voiceover_id))

        subtitles_id = self.services.sessions.create(
            f"Subtitles input {uuid.uuid4().hex[:8]}",
            workflow_kind="subtitles",
        ).id
        subtitles_snapshot = self.services.workflows.snapshot(subtitles_id)
        self.assertNotIn(
            "generate_audio",
            [item["key"] for item in subtitles_snapshot["stages"]],
        )
        self.assertIsNone(selected_text(self.services, subtitles_id))

    def test_speech_plan_longest_text_matches_python_over_mixed_blocks(self) -> None:
        session_id = self.services.sessions.create(
            f"Longest speech block {uuid.uuid4().hex[:8]}",
            workflow_kind="voiceover",
        ).id
        polish = "Żółć gęślą jaźń. " * 15
        japanese = "日本語の文章です。" * 40
        cases = (
            ("a" * 225, None, False),
            ("b" * 300, "", False),
            ("c" * 400, "short", False),
            (polish, None, False),
            (japanese, None, False),
            ("z" * 600, None, True),
        )
        plan = self.services.generation.create_plan(
            session_id,
            source_revision_id=None,
            settings={},
            segments=[
                {"text": f"Placeholder block {index}."}
                for index in range(len(cases))
            ],
        )
        with self.services.database.session() as session:
            rows = list(
                session.scalars(
                    select(GenerationSegment)
                    .where(
                        GenerationSegment.plan_revision_id
                        == plan["active_revision_id"]
                    )
                    .order_by(GenerationSegment.ordinal)
                )
            )
            for row, (text, optimized_text, removed) in zip(
                rows, cases, strict=True
            ):
                row.text = text
                row.optimized_text = optimized_text
                row.removed = removed
            session.flush()
        expected = max(
            len(optimized_text or text)
            for text, optimized_text, removed in cases
            if not removed
        )
        self.assertGreater(expected, 220)
        self.assertEqual(expected, len(japanese))

        status = speech_plan_status(self.services, session_id)
        self.assertEqual(
            status["warning"],
            f"Passage 5 has {expected} characters, more than the 220 set for this "
            "project. It can be spoken as it is, or split on the Audio page.",
        )

    def test_speech_plan_longest_text_counts_past_a_nul_character(self) -> None:
        session_id = self.services.sessions.create(
            f"NUL speech block {uuid.uuid4().hex[:8]}",
            workflow_kind="voiceover",
        ).id
        # SQLite's length() stops at the NUL: it would see one character.
        with_nul = "a\x00" + "b" * 230
        plan = self.services.generation.create_plan(
            session_id,
            source_revision_id=None,
            settings={},
            segments=[{"text": "Short block."}, {"text": "Placeholder."}],
        )
        with self.services.database.session() as session:
            row = session.scalars(
                select(GenerationSegment)
                .where(
                    GenerationSegment.plan_revision_id == plan["active_revision_id"]
                )
                .order_by(GenerationSegment.ordinal.desc())
            ).first()
            assert row is not None
            row.text = with_nul
            session.flush()

        status = speech_plan_status(self.services, session_id)
        self.assertEqual(
            status["warning"],
            f"A passage has {len(with_nul)} characters, more than the 220 set for this "
            "project. It can be spoken as it is, or split on the Audio page.",
        )
