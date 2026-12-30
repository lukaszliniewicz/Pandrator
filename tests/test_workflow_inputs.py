"""Revision-safe exact input selection for each workflow consumer."""

from __future__ import annotations

import json
import tempfile
import unittest
import uuid
from copy import deepcopy

from sqlalchemy import select

from pandrator.web.accounts.auth import BootstrapTokenStore
from pandrator.web.api import create_app
from pandrator.web.artifacts.artifact_selection import choose_artifact
from pandrator.web.db.models import (
    Artifact,
    GenerationPlan,
    GenerationPlanRevision,
    GenerationRun,
    Job,
    MediaEditPlan,
    MediaEditPlanRevision,
    OutcomePlan,
    SessionRecord,
    SessionSetting,
    SessionStageSelection,
)
from pandrator.web.jobs.workflow_inputs import (
    configure_speech_optimization,
    get_workflow_inputs,
    select_workflow_input,
)
from pandrator.web.ownership.job_identity import job_creation_ownership
from pandrator.web.plans.speech_plan_workspace import planning_settings
from pandrator.web.settings.settings_policy import RevisionConflict
from pandrator.web.workflow.workflow_prerequisites import _settings_hash

_SUBTITLE = "1\n00:00:01,000 --> 00:00:02,000\nFixture subtitle.\n"


class WorkflowInputTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        bootstrap = BootstrapTokenStore()
        self.app = create_app(
            data_root=self.temporary.name, testing=True, bootstrap_tokens=bootstrap
        )
        self.client = self.app.test_client()
        self.csrf = self.client.post(
            "/api/v1/auth/bootstrap", json={"token": bootstrap.issue()}
        ).get_json()["csrf_token"]
        self.addCleanup(self.app.extensions["pandrator"]["database"].dispose)
        self.services = self.app.extensions["pandrator"]
        self.database = self.services["database"]

    def _session(self, kind: str = "voiceover") -> str:
        included = ["transcribe", "correct", "translate", "generate_audio"]
        return (
            self.services["sessions"]
            .create(
                f"Workflow input test {uuid.uuid4().hex[:8]}",
                workflow_kind=kind,
                included_stages=included,
            )
            .id
        )

    def _artifact(
        self,
        session_id: str,
        role: str,
        name: str,
        *,
        parent_ids: list[str] | None = None,
        content: str = _SUBTITLE,
        metadata: dict | None = None,
    ) -> Artifact:
        path = self.services["paths"].uploads / f"{uuid.uuid4().hex}-{name}.srt"
        path.write_text(content, encoding="utf-8")
        return self.services["artifacts"].register(
            path,
            kind="srt",
            role=role,
            session_id=session_id,
            parent_ids=parent_ids,
            metadata={"original_filename": path.name, **(metadata or {})},
        )

    def _upload(self, session_id: str) -> Artifact:
        artifact = self._artifact(session_id, "upload", "source")
        asset = self.services["source_library"].ensure_for_artifact(
            artifact.id,
            display_name="source.srt",
            kind="srt",
        )
        self.services["source_library"].attach(session_id, asset.id)
        return artifact

    def _save_outcome(self, session_id: str, **input_roles: str) -> dict:
        current = self.services["outcome_plans"].get(session_id)
        value = current["value"]
        value["unrelated_custom_field"] = {"keep": [1, 2, 3]}
        value["inputs"] = {**value.get("inputs", {}), **input_roles}
        return self.services["outcome_plans"].update(session_id, current["revision"], value)

    def _snapshot(self, session_id: str) -> tuple:
        with self.database.snapshot_session() as session:
            outcome = session.get(OutcomePlan, session_id)
            setting = session.get(SessionSetting, (session_id, "translation"))
            selections = list(
                session.scalars(
                    select(SessionStageSelection)
                    .where(SessionStageSelection.session_id == session_id)
                    .order_by(SessionStageSelection.stage_key)
                ).all()
            )
            return (
                (dict(outcome.value_json), outcome.revision) if outcome else None,
                (dict(setting.value_json), setting.revision) if setting else None,
                tuple((row.stage_key, row.artifact_id, row.revision) for row in selections),
            )

    def _expected_selection_revision(self, session_id: str, stage: str) -> int:
        with self.database.snapshot_session() as session:
            selection = session.get(SessionStageSelection, (session_id, stage))
            return int(selection.revision) if selection is not None else 0

    def test_exact_correction_updates_translation_and_speech_inputs_atomically(self) -> None:
        session_id = self._session()
        source = self._upload(session_id)
        transcription = self._artifact(
            session_id, "transcription", "transcription", parent_ids=[source.id]
        )
        correction_before = self._artifact(
            session_id, "correction", "correction-before", parent_ids=[transcription.id]
        )
        translation_before = self._artifact(
            session_id, "translation", "translation-before", parent_ids=[correction_before.id]
        )
        correction = self._artifact(
            session_id, "correction", "correction-selected", parent_ids=[transcription.id]
        )
        with self.database.immediate_session() as session:
            choose_artifact(session, session_id, "transcribe", transcription.id)
            choose_artifact(session, session_id, "correct", correction_before.id)
            choose_artifact(session, session_id, "translate", translation_before.id)

        outcome = self._save_outcome(session_id, translation="source", generation="source")
        translation_settings = self.services["workspace_settings"].patch(
            session_id,
            "translation",
            0,
            {
                "source_artifact_id": transcription.id,
                "target_language": "fr",
                "glossary_id": "preserve-this-glossary",
            },
        )
        initial_manifest = get_workflow_inputs(self.services, session_id)
        self.assertEqual(
            transcription.id,
            initial_manifest["consumers"]["translation"]["artifact"]["artifact_id"],
        )
        self.assertNotIn("Fixture subtitle", repr(initial_manifest))
        expected_outcome_revision = outcome["revision"]
        expected_selection_revision = self._expected_selection_revision(session_id, "correct")

        translated_input = select_workflow_input(
            self.services,
            session_id,
            "translation",
            "correction",
            correction.id,
            expected_outcome_revision=expected_outcome_revision,
            expected_selection_revision=expected_selection_revision,
            expected_translation_settings_revision=translation_settings["revision"],
        )

        self.assertEqual("correction", translated_input["inputs"]["translation"])
        self.assertEqual(correction.id, translated_input["selected"]["artifact_id"])
        self.assertEqual(
            translated_input["consumers"]["translation"]["producer_selection_revision"],
            translated_input["selected"]["producer_selection_revision"],
        )
        self.assertEqual([], translated_input["blocking_reasons"])
        self.assertEqual(
            correction.id,
            translated_input["consumers"]["translation"]["artifact"]["artifact_id"],
        )
        self.assertNotIn("Fixture subtitle", repr(translated_input))

        after_translation = self._snapshot(session_id)
        self.assertEqual(
            {
                "target_language": "fr",
                "glossary_id": "preserve-this-glossary",
            },
            after_translation[1][0],
        )
        self.assertEqual(
            {"keep": [1, 2, 3]},
            after_translation[0][0]["unrelated_custom_field"],
        )
        self.assertIsNone(
            next(
                (
                    artifact_id
                    for stage, artifact_id, _revision in after_translation[2]
                    if stage == "translate"
                ),
                None,
            ),
            "Changing the correction branch must clear the old translation selection.",
        )

        generation_input = select_workflow_input(
            self.services,
            session_id,
            "generation",
            "correction",
            correction.id,
            expected_outcome_revision=translated_input["outcome_revision"],
            expected_selection_revision=translated_input["selected"]["producer_selection_revision"],
        )
        self.assertEqual("correction", generation_input["inputs"]["generation"])
        self.assertEqual(
            correction.id,
            generation_input["consumers"]["generation"]["artifact"]["artifact_id"],
        )
        self.assertEqual(
            correction.id,
            generation_input["consumers"]["translation"]["artifact"]["artifact_id"],
        )

    def _stored_source(self, session_id: str, artifact_id: str) -> None:
        """What the settings dialog kept up to 0.22.0, beside the choice on the card."""
        with self.database.session() as session:
            session.add(
                SessionSetting(
                    session_id=session_id,
                    section="translation",
                    revision=1,
                    value_json={"target_language": "pl", "source_artifact_id": artifact_id},
                )
            )

    def _translated(self, session_id: str) -> str:
        resolved = self.services["workflows"].resolve_stage(session_id, "translate", {})
        return resolved.payload["source_artifact_id"]

    def test_a_translation_starts_from_the_input_on_its_card(self) -> None:
        session_id = self._session("subtitles")
        transcription = self._artifact(session_id, "transcription", "heard")
        corrected = [
            self._artifact(session_id, "correction", name, parent_ids=[transcription.id])
            for name in ("first", "second")
        ]
        with self.database.immediate_session() as session:
            choose_artifact(session, session_id, "transcribe", transcription.id)
            choose_artifact(session, session_id, "correct", corrected[1].id)
        self._stored_source(session_id, transcription.id)

        self._save_outcome(session_id, translation="correction")
        self.assertEqual(corrected[1].id, self._translated(session_id))
        with self.database.immediate_session() as session:
            choose_artifact(session, session_id, "correct", corrected[0].id)
        self.assertEqual(corrected[0].id, self._translated(session_id))
        self._save_outcome(session_id, translation="source")
        self.assertEqual(transcription.id, self._translated(session_id))
        # A run may still name its input itself.
        named = self.services["workflows"].resolve_stage(
            session_id, "translate", {"source_artifact_id": corrected[1].id}
        )
        self.assertEqual(corrected[1].id, named.payload["source_artifact_id"])

        settings = self.services["workspace_settings"]
        saved = settings.get(session_id, "translation")
        settings.update(session_id, "translation", saved["revision"], saved["override"])
        self.assertEqual({"target_language": "pl"}, self._snapshot(session_id)[1][0])

    def test_a_translation_made_with_a_stored_source_stays_current(self) -> None:
        session_id = self._session("subtitles")
        transcription = self._artifact(session_id, "transcription", "heard")
        owner = self.services["workflow_handlers"]
        settings = {"target_language": "pl", "model_name": "x"}
        translation = self._artifact(
            session_id,
            "translation",
            "translated",
            parent_ids=[transcription.id],
            metadata={
                "requested_settings_hash": _settings_hash(
                    {**settings, "source_artifact_id": transcription.id}
                )
            },
        )
        other = self._artifact(session_id, "transcription", "heard-again")
        for source, current in ((transcription, True), (other, False)):
            found = owner._continuation_freshness(
                session_id, "translate", settings, translation, source
            )
            self.assertEqual(current, found["settings_match"])

    def test_media_edit_source_role_uses_canonical_media_edit_subtitles(self) -> None:
        session_id = self._session("media_edit")
        source_media = self._artifact(
            session_id,
            "upload",
            "media",
            content="media payload",
        )
        source_captions = self._artifact(session_id, "upload", "captions", content=_SUBTITLE)
        edited = self._artifact(
            session_id,
            "media_edit_subtitles",
            "edited-captions",
            parent_ids=[source_captions.id],
        )
        with self.database.immediate_session() as session:
            plan = MediaEditPlan(session_id=session_id)
            session.add(plan)
            session.flush()
            revision = MediaEditPlanRevision(
                plan_id=plan.id,
                revision_number=1,
                source_media_artifact_id=source_media.id,
                editorial_transcript_artifact_id=source_captions.id,
                duration_ms=1000,
                content_hash="media-edit-revision-hash",
            )
            session.add(revision)
            session.flush()
            plan.active_revision_id = revision.id
            edited_record = session.get(Artifact, edited.id)
            edited_record.metadata_json = {
                **edited_record.metadata_json,
                "content_hash": revision.content_hash,
                "media_edit_revision_id": revision.id,
            }
        outcome = self._save_outcome(session_id, translation="source", generation="source")

        result = select_workflow_input(
            self.services,
            session_id,
            "translation",
            "source",
            edited.id,
            expected_outcome_revision=outcome["revision"],
            expected_selection_revision=self._expected_selection_revision(session_id, "edit_media"),
            expected_translation_settings_revision=0,
        )

        self.assertEqual("media_edit", result["inputs"]["translation"])
        self.assertEqual("media_edit", result["selected"]["stored_role"])
        consumer = result["consumers"]["translation"]
        self.assertEqual("media_edit", consumer["input_role"])
        self.assertEqual("source", consumer["requested_role"])
        self.assertEqual("media_edit_subtitles", consumer["artifact"]["role"])
        self.assertEqual(edited.id, consumer["artifact"]["artifact_id"])
        self.assertEqual(1, consumer["producer_selection_revision"])
        # The settings dialog used to store the transcript of the uncut recording.
        uncut = self._artifact(session_id, "transcription", "uncut")
        self._stored_source(session_id, uncut.id)
        self.assertEqual(edited.id, self._translated(session_id))

    def test_upload_source_requires_current_primary_and_selection_revision_zero(self) -> None:
        session_id = self._session("subtitles")
        primary = self._upload(session_id)
        other_upload = self._artifact(session_id, "upload", "unattached-upload")
        outcome = self._save_outcome(session_id, translation="source", generation="source")
        before = self._snapshot(session_id)

        with self.assertRaises(ValueError):
            select_workflow_input(
                self.services,
                session_id,
                "generation",
                "source",
                other_upload.id,
                expected_outcome_revision=outcome["revision"],
                expected_selection_revision=0,
            )

        self.assertEqual(before, self._snapshot(session_id))
        result = select_workflow_input(
            self.services,
            session_id,
            "generation",
            "source",
            primary.id,
            expected_outcome_revision=outcome["revision"],
            expected_selection_revision=0,
        )
        self.assertEqual(0, result["selected"]["producer_selection_revision"])
        self.assertEqual(primary.id, result["selected"]["artifact_id"])

    def test_first_input_selection_preserves_effective_legacy_speech_flags(self) -> None:
        session_id = self._session()
        primary = self._upload(session_id)
        self.services["workspace_settings"].patch(
            session_id,
            "text",
            0,
            {
                "llm_tts_optimization": True,
                "llm_tts_document_optimization": False,
            },
        )
        self.assertIsNone(self._snapshot(session_id)[0])

        manifest = get_workflow_inputs(self.services, session_id)
        self.assertEqual(
            {
                "llm_tts_optimization": True,
                "llm_tts_document_optimization": False,
            },
            manifest["transformations"],
        )
        self.assertIsNone(
            self._snapshot(session_id)[0],
            "Reading the manifest must not create an explicit outcome plan.",
        )

        selected = select_workflow_input(
            self.services,
            session_id,
            "generation",
            "source",
            primary.id,
            expected_outcome_revision=manifest["outcome_revision"],
            expected_selection_revision=0,
        )

        self.assertEqual(manifest["transformations"], selected["transformations"])
        saved_outcome = self._snapshot(session_id)[0][0]
        self.assertEqual(
            manifest["transformations"]["llm_tts_optimization"],
            saved_outcome["transformations"]["llm_tts_optimization"],
        )
        self.assertEqual(
            manifest["transformations"]["llm_tts_document_optimization"],
            saved_outcome["transformations"]["llm_tts_document_optimization"],
        )

    def test_explicit_saved_false_speech_flags_override_enabled_text_settings(self) -> None:
        session_id = self._session()
        primary = self._upload(session_id)
        outcome = self._save_outcome(session_id, generation="source")
        self.services["workspace_settings"].patch(
            session_id,
            "text",
            0,
            {"llm_tts_optimization": True},
        )

        manifest = get_workflow_inputs(self.services, session_id)
        self.assertFalse(manifest["transformations"]["llm_tts_optimization"])
        self.assertFalse(manifest["transformations"]["llm_tts_document_optimization"])
        selected = select_workflow_input(
            self.services,
            session_id,
            "generation",
            "source",
            primary.id,
            expected_outcome_revision=outcome["revision"],
            expected_selection_revision=0,
        )

        self.assertFalse(selected["transformations"]["llm_tts_optimization"])
        self.assertFalse(selected["transformations"]["llm_tts_document_optimization"])

    def test_stale_outcome_revision_rolls_back_everything(self) -> None:
        session_id = self._session()
        source = self._upload(session_id)
        transcription = self._artifact(
            session_id, "transcription", "transcription", parent_ids=[source.id]
        )
        correction = self._artifact(
            session_id, "correction", "correction", parent_ids=[transcription.id]
        )
        with self.database.immediate_session() as session:
            choose_artifact(session, session_id, "correct", correction.id)
        outcome = self._save_outcome(session_id, translation="source")
        self.services["workspace_settings"].patch(
            session_id, "translation", 0, {"source_artifact_id": source.id}
        )
        before = self._snapshot(session_id)

        with self.assertRaises(RevisionConflict):
            select_workflow_input(
                self.services,
                session_id,
                "translation",
                "correction",
                correction.id,
                expected_outcome_revision=outcome["revision"] - 1,
                expected_selection_revision=self._expected_selection_revision(
                    session_id, "correct"
                ),
                expected_translation_settings_revision=1,
            )

        self.assertEqual(before, self._snapshot(session_id))

    def test_selection_joins_caller_transaction_and_rolls_back_with_it(self) -> None:
        session_id = self._session()
        source = self._upload(session_id)
        transcription = self._artifact(
            session_id, "transcription", "transcription", parent_ids=[source.id]
        )
        correction = self._artifact(
            session_id, "correction", "correction", parent_ids=[transcription.id]
        )
        with self.database.immediate_session() as session:
            choose_artifact(session, session_id, "correct", correction.id)
        outcome = self._save_outcome(session_id, translation="source")
        setting = self.services["workspace_settings"].patch(
            session_id, "translation", 0, {"source_artifact_id": source.id}
        )
        before = self._snapshot(session_id)

        with self.assertRaisesRegex(RuntimeError, "idempotency completion failed"):
            with self.database.immediate_session() as db_session:
                select_workflow_input(
                    self.services,
                    session_id,
                    "translation",
                    "correction",
                    correction.id,
                    expected_outcome_revision=outcome["revision"],
                    expected_selection_revision=self._expected_selection_revision(
                        session_id, "correct"
                    ),
                    expected_translation_settings_revision=setting["revision"],
                    db_session=db_session,
                )
                raise RuntimeError("idempotency completion failed")

        self.assertEqual(before, self._snapshot(session_id))

    def test_stale_producer_and_translation_settings_revisions_roll_back(self) -> None:
        session_id = self._session()
        source = self._upload(session_id)
        transcription = self._artifact(
            session_id, "transcription", "transcription", parent_ids=[source.id]
        )
        correction = self._artifact(
            session_id, "correction", "correction", parent_ids=[transcription.id]
        )
        with self.database.immediate_session() as session:
            choose_artifact(session, session_id, "correct", correction.id)
        outcome = self._save_outcome(session_id, translation="source")
        self.services["workspace_settings"].patch(
            session_id, "translation", 0, {"source_artifact_id": source.id}
        )
        baseline = self._snapshot(session_id)

        for selection_revision, settings_revision in ((99, 1), (1, 99)):
            with self.subTest(
                selection_revision=selection_revision,
                settings_revision=settings_revision,
            ):
                with self.assertRaises(RevisionConflict):
                    select_workflow_input(
                        self.services,
                        session_id,
                        "translation",
                        "correction",
                        correction.id,
                        expected_outcome_revision=outcome["revision"],
                        expected_selection_revision=selection_revision,
                        expected_translation_settings_revision=settings_revision,
                    )
                self.assertEqual(baseline, self._snapshot(session_id))

    def test_foreign_session_and_wrong_role_artifacts_roll_back(self) -> None:
        session_id = self._session()
        other_session = self._session()
        source = self._upload(session_id)
        foreign = self._artifact(other_session, "correction", "foreign")
        transcription = self._artifact(
            session_id, "transcription", "transcription", parent_ids=[source.id]
        )
        correction = self._artifact(
            session_id, "correction", "correction", parent_ids=[transcription.id]
        )
        with self.database.immediate_session() as session:
            choose_artifact(session, session_id, "correct", correction.id)
        outcome = self._save_outcome(session_id, translation="source")
        self.services["workspace_settings"].patch(
            session_id, "translation", 0, {"source_artifact_id": source.id}
        )
        baseline = self._snapshot(session_id)

        for role, artifact_id in (("correction", foreign.id), ("source", correction.id)):
            with self.subTest(role=role, artifact_id=artifact_id):
                with self.assertRaises((KeyError, ValueError)):
                    select_workflow_input(
                        self.services,
                        session_id,
                        "translation",
                        role,
                        artifact_id,
                        expected_outcome_revision=outcome["revision"],
                        expected_selection_revision=self._expected_selection_revision(
                            session_id, "correct"
                        ),
                        expected_translation_settings_revision=1,
                    )
                self.assertEqual(baseline, self._snapshot(session_id))

    def test_hash_mismatch_and_active_job_fail_without_partial_state(self) -> None:
        session_id = self._session()
        source = self._upload(session_id)
        transcription = self._artifact(
            session_id, "transcription", "transcription", parent_ids=[source.id]
        )
        correction = self._artifact(
            session_id, "correction", "correction", parent_ids=[transcription.id]
        )
        with self.database.immediate_session() as session:
            choose_artifact(session, session_id, "correct", correction.id)
        outcome = self._save_outcome(session_id, translation="source")
        self.services["workspace_settings"].patch(
            session_id, "translation", 0, {"source_artifact_id": source.id}
        )
        hash_path = self.services["paths"].managed_path(correction.relative_path)
        hash_path.write_text("tampered subtitle", encoding="utf-8")
        baseline = self._snapshot(session_id)
        kwargs = {
            "expected_outcome_revision": outcome["revision"],
            "expected_selection_revision": self._expected_selection_revision(session_id, "correct"),
            "expected_translation_settings_revision": 1,
        }

        with self.assertRaises(ValueError):
            select_workflow_input(
                self.services,
                session_id,
                "translation",
                "correction",
                correction.id,
                **kwargs,
            )
        self.assertEqual(baseline, self._snapshot(session_id))

        hash_path.write_text(_SUBTITLE, encoding="utf-8")
        with self.database.session() as session:
            job = Job(kind="test-active-work", session_id=session_id, status="running")
            ownership = job_creation_ownership(session, session_id=session_id)
            job.workspace_id = ownership.workspace_id
            job.project_id = ownership.project_id
            session.add(job)
        baseline = self._snapshot(session_id)
        with self.assertRaises(RevisionConflict):
            select_workflow_input(
                self.services,
                session_id,
                "translation",
                "correction",
                correction.id,
                **kwargs,
            )
        self.assertEqual(baseline, self._snapshot(session_id))

    def _speech_snapshot(self, session_id):
        with self.database.snapshot_session() as session:
            text = session.get(SessionSetting, (session_id, "text"))
            return self._snapshot(session_id), (
                dict(text.value_json),
                text.revision,
            ) if text else None

    def _text_artifact(self, session_id, role):
        path = self.services["paths"].uploads / f"{uuid.uuid4().hex}.json"
        path.write_text(
            json.dumps([{"processed_sentence": "Hello, world.", "language": "en"}]),
            encoding="utf-8",
        )
        return self.services["artifacts"].register(
            path, kind="json", role=role, session_id=session_id
        )

    def _plain_text_artifact(self, session_id, role):
        path = self.services["paths"].uploads / f"{uuid.uuid4().hex}.txt"
        path.write_text("Audiobook source text.", encoding="utf-8")
        return self.services["artifacts"].register(
            path, kind="text", role=role, session_id=session_id
        )

    def _select_audiobook_text(self, session_id, artifact, role):
        manifest = get_workflow_inputs(self.services, session_id)
        stage = {"prepared_text": "prepare_text", "tts_optimized": "optimize_tts"}[role]
        return select_workflow_input(
            self.services,
            session_id,
            "generation",
            role,
            artifact.id,
            expected_outcome_revision=manifest["outcome_revision"],
            expected_text_settings_revision=manifest["text_settings_revision"],
            expected_selection_revision=self._expected_selection_revision(session_id, stage),
        )

    def _bind_audiobook_plan(self, session_id, source_artifact_id):
        with self.database.immediate_session() as session:
            plan = GenerationPlan(session_id=session_id)
            session.add(plan)
            session.flush()
            settings = (
                {"_source_artifact_id": source_artifact_id}
                if source_artifact_id is not None
                else {}
            )
            revision = GenerationPlanRevision(
                plan_id=plan.id,
                revision_number=1,
                settings_json=settings,
                content_hash=f"workflow-input-{uuid.uuid4().hex}",
            )
            session.add(revision)
            session.flush()
            plan.active_revision_id = revision.id
            session.flush()
            return plan.id, revision.id

    def _audiobook_plan_snapshot(self, session_id):
        with self.database.snapshot_session() as session:
            plan = session.scalar(
                select(GenerationPlan).where(GenerationPlan.session_id == session_id)
            )
            if plan is None:
                return None
            revisions = list(
                session.scalars(
                    select(GenerationPlanRevision)
                    .where(GenerationPlanRevision.plan_id == plan.id)
                    .order_by(GenerationPlanRevision.revision_number)
                ).all()
            )
            return (
                plan.id,
                plan.active_revision_id,
                tuple(
                    (
                        revision.id,
                        revision.revision_number,
                        dict(revision.settings_json or {}),
                        revision.content_hash,
                    )
                    for revision in revisions
                ),
            )

    def _generation_rows(self, session_id):
        with self.database.snapshot_session() as session:
            runs = tuple(
                session.scalars(
                    select(GenerationRun.id)
                    .where(GenerationRun.session_id == session_id)
                    .order_by(GenerationRun.id)
                ).all()
            )
            jobs = tuple(
                session.scalars(
                    select(Job.id).where(Job.session_id == session_id).order_by(Job.id)
                ).all()
            )
            return runs, jobs

    def test_audiobook_refresh_rejects_selected_source_mismatches_without_mutation(self):
        handlers = self.services["workflow_handlers"]
        message = (
            "The selected audiobook text differs from the speech plan. "
            "Prepare the speech plan again before generating."
        )
        cases = (
            ("tts_optimized", "prepared_text"),
            ("prepared_text", "tts_optimized"),
            ("prepared_text", None),
        )
        for selected_role, bound_role in cases:
            with self.subTest(selected_role=selected_role, bound_role=bound_role):
                session_id = self._session("audiobook")
                prepared = self._text_artifact(session_id, "prepared_text")
                optimized = self._text_artifact(session_id, "tts_optimized")
                selected = {"prepared_text": prepared, "tts_optimized": optimized}[selected_role]
                bound = (
                    {"prepared_text": prepared, "tts_optimized": optimized}[bound_role]
                    if bound_role is not None
                    else None
                )
                self._select_audiobook_text(session_id, selected, selected_role)
                self._bind_audiobook_plan(session_id, bound.id if bound else None)

                self.assertEqual(
                    selected.id,
                    handlers._generation_source_for_plan_refresh(session_id).id,
                )
                resolved_snapshot = {"source_artifact_id": "keep", "text": {"keep": True}}
                original_snapshot = deepcopy(resolved_snapshot)
                input_state = self._speech_snapshot(session_id)
                plan_state = self._audiobook_plan_snapshot(session_id)

                with self.assertRaises(RevisionConflict) as raised:
                    handlers.refresh_generation_plan(session_id, resolved_snapshot)

                self.assertEqual(message, str(raised.exception))
                self.assertEqual(original_snapshot, resolved_snapshot)
                self.assertEqual(input_state, self._speech_snapshot(session_id))
                self.assertEqual(plan_state, self._audiobook_plan_snapshot(session_id))

    def test_audiobook_source_mismatch_guard_covers_non_json_text_artifacts(self):
        session_id = self._session("audiobook")
        prepared_text = self._plain_text_artifact(session_id, "prepared_text")
        optimized = self._text_artifact(session_id, "tts_optimized")
        self._select_audiobook_text(session_id, prepared_text, "prepared_text")
        self._bind_audiobook_plan(session_id, optimized.id)
        resolved_snapshot = {"text": {"keep": True}}
        input_state = self._speech_snapshot(session_id)
        plan_state = self._audiobook_plan_snapshot(session_id)

        with self.assertRaisesRegex(
            RevisionConflict,
            "The selected audiobook text differs from the speech plan",
        ):
            self.services["workflow_handlers"].refresh_generation_plan(
                session_id, resolved_snapshot
            )

        self.assertEqual({"text": {"keep": True}}, resolved_snapshot)
        self.assertEqual(input_state, self._speech_snapshot(session_id))
        self.assertEqual(plan_state, self._audiobook_plan_snapshot(session_id))

    def test_audiobook_refresh_source_resolution_honors_older_same_role_selection(self):
        handlers = self.services["workflow_handlers"]
        for role in ("prepared_text", "tts_optimized"):
            with self.subTest(role=role):
                session_id = self._session("audiobook")
                selected = self._text_artifact(session_id, role)
                newer_unselected = self._text_artifact(session_id, role)
                self._select_audiobook_text(session_id, selected, role)

                if role == "tts_optimized":
                    manifest = get_workflow_inputs(self.services, session_id)
                    self.assertTrue(manifest["transformations"]["llm_tts_document_optimization"])
                    self.services["workspace_settings"].patch(
                        session_id,
                        "text",
                        manifest["text_settings_revision"],
                        {"llm_tts_document_optimization": False},
                    )

                resolved = handlers._generation_source_for_plan_refresh(session_id)
                self.assertNotEqual(selected.id, newer_unselected.id)
                self.assertEqual(selected.id, resolved.id)

    def test_audiobook_refresh_accepts_matching_source_and_sets_speech_plan_reuse_flag(self):
        handlers = self.services["workflow_handlers"]
        for role, expected_reuse in (("prepared_text", False), ("tts_optimized", True)):
            with self.subTest(role=role):
                session_id = self._session("audiobook")
                selected = self._text_artifact(session_id, role)
                self._select_audiobook_text(session_id, selected, role)
                self._bind_audiobook_plan(session_id, selected.id)
                resolved_snapshot = {"text": {"keep": True}}

                self.assertIsNone(handlers.refresh_generation_plan(session_id, resolved_snapshot))

                self.assertEqual(selected.id, resolved_snapshot["source_artifact_id"])
                self.assertEqual(
                    {
                        "keep": True,
                        "use_existing_speech_plans": expected_reuse,
                    },
                    resolved_snapshot["text"],
                )

    def test_audiobook_refresh_keeps_legacy_stored_source_fallback(self):
        handlers = self.services["workflow_handlers"]
        session_id = self._session("audiobook")
        legacy_source = self._text_artifact(session_id, "upload")
        self._bind_audiobook_plan(session_id, legacy_source.id)

        resolved = handlers._generation_source_for_plan_refresh(session_id)
        self.assertEqual(legacy_source.id, resolved.id)
        resolved_snapshot = {"text": {}}
        self.assertIsNone(handlers.refresh_generation_plan(session_id, resolved_snapshot))
        self.assertEqual(legacy_source.id, resolved_snapshot["source_artifact_id"])
        self.assertFalse(resolved_snapshot["text"]["use_existing_speech_plans"])

    def test_generation_prepare_start_rejects_audiobook_source_mismatch_before_admission(self):
        session_id = self._session("audiobook")
        prepared = self._text_artifact(session_id, "prepared_text")
        optimized = self._text_artifact(session_id, "tts_optimized")
        self._select_audiobook_text(session_id, optimized, "tts_optimized")
        self._bind_audiobook_plan(session_id, prepared.id)
        input_state = self._speech_snapshot(session_id)
        plan_state = self._audiobook_plan_snapshot(session_id)
        generation_rows = self._generation_rows(session_id)

        with self.assertRaisesRegex(
            RevisionConflict,
            "The selected audiobook text differs from the speech plan",
        ):
            self.services["generation"].prepare_start(session_id)

        self.assertEqual(input_state, self._speech_snapshot(session_id))
        self.assertEqual(plan_state, self._audiobook_plan_snapshot(session_id))
        self.assertEqual(generation_rows, self._generation_rows(session_id))

    def test_configure_synchronizes_flags_preserves_fields_and_is_noop(self):
        sid = self._session("audiobook")
        self.services["workspace_settings"].patch(sid, "text", 0, {"unrelated": "keep"})
        prepared = self._text_artifact(sid, "prepared_text")
        before = get_workflow_inputs(self.services, sid)
        result = configure_speech_optimization(
            self.services,
            sid,
            mode="document",
            annotation_mode="speakers",
            annotation_only=True,
            expected_outcome_revision=before["outcome_revision"],
            expected_text_settings_revision=before["text_settings_revision"],
        )
        self.assertTrue(result["transformations"]["llm_tts_document_optimization"])
        self.assertFalse(result["transformations"]["llm_tts_optimization"])
        self.assertEqual("tts_optimized", result["inputs"]["generation"])
        stable = self._speech_snapshot(sid)
        self.assertEqual("keep", stable[1][0]["unrelated"])
        self.assertEqual("speakers", stable[1][0]["llm_tts_annotation_mode"])
        self.assertIn(prepared.id, [row[1] for row in stable[0][2]])
        replay = configure_speech_optimization(
            self.services,
            sid,
            mode="document",
            annotation_mode="speakers",
            annotation_only=True,
            expected_outcome_revision=result["outcome_revision"],
            expected_text_settings_revision=result["text_settings_revision"],
        )
        self.assertEqual(result, replay)
        self.assertEqual(stable, self._speech_snapshot(sid))
        for mode in ("inline", "off"):
            result = configure_speech_optimization(
                self.services,
                sid,
                mode=mode,
                expected_outcome_revision=result["outcome_revision"],
                expected_text_settings_revision=result["text_settings_revision"],
            )
            self.assertEqual(mode == "inline", result["transformations"]["llm_tts_optimization"])
            self.assertFalse(result["transformations"]["llm_tts_document_optimization"])

    def test_configure_stale_fences_and_invalid_annotations_write_nothing(self):
        sid = self._session()
        before = self._speech_snapshot(sid)
        for outcome_revision, text_revision in ((99, 0), (0, 99)):
            with self.assertRaises(RevisionConflict):
                configure_speech_optimization(
                    self.services,
                    sid,
                    mode="inline",
                    expected_outcome_revision=outcome_revision,
                    expected_text_settings_revision=text_revision,
                )
            self.assertEqual(before, self._speech_snapshot(sid))
        for mode, annotation_mode, annotation_only in (
            ("inline", "speakers", False),
            ("document", "off", True),
            ("document", "invalid", False),
        ):
            with self.assertRaises(ValueError):
                configure_speech_optimization(
                    self.services,
                    sid,
                    mode=mode,
                    annotation_mode=annotation_mode,
                    annotation_only=annotation_only,
                    expected_outcome_revision=0,
                    expected_text_settings_revision=0,
                )
            self.assertEqual(before, self._speech_snapshot(sid))

    def test_first_configuration_preserves_existing_producer_selections(self):
        sid = self._session()
        with self.database.session() as session:
            session.get(SessionRecord, sid).included_stages_json = ["generate_audio"]
        self._artifact(sid, "translation", "existing-translation")
        before = self._snapshot(sid)[2]
        configure_speech_optimization(
            self.services,
            sid,
            mode="off",
            expected_outcome_revision=0,
            expected_text_settings_revision=0,
        )
        self.assertEqual(before, self._snapshot(sid)[2])

    def test_missing_outcome_read_freezes_effective_legacy_flags(self):
        sid = self._session("audiobook")
        self.services["workspace_settings"].patch(
            sid, "text", 0, {"llm_tts_document_optimization": True}
        )
        manifest = get_workflow_inputs(self.services, sid)
        self.assertEqual(0, manifest["outcome_revision"])
        self.assertTrue(manifest["transformations"]["llm_tts_document_optimization"])
        self.assertEqual("tts_optimized", manifest["inputs"]["generation"])
        outcome = self.services["outcome_plans"].get(sid)
        self.assertTrue(outcome["value"]["transformations"]["llm_tts_document_optimization"])

    def test_audiobook_txt_manifest_requires_prepared_text_not_subtitles(self):
        sid = self._session("audiobook")
        path = self.services["paths"].uploads / f"{uuid.uuid4().hex}.txt"
        path.write_text("Accepted audiobook text.", encoding="utf-8")
        source = self.services["artifacts"].register(
            path, kind="text", role="upload", session_id=sid
        )
        asset = self.services["source_library"].ensure_for_artifact(
            source.id, display_name=path.name, kind="text"
        )
        self.services["source_library"].attach(sid, asset.id)
        manifest = get_workflow_inputs(self.services, sid)
        self.assertFalse(manifest["consumers"]["translation"]["applicable"])
        self.assertTrue(manifest["consumers"]["generation"]["applicable"])
        self.assertEqual("prepared_text", manifest["inputs"]["generation"])
        self.assertEqual(
            ["generation: No artifact is selected for this workflow input."],
            manifest["blocking_reasons"],
        )
        prepared = self._text_artifact(sid, "prepared_text")
        manifest = get_workflow_inputs(self.services, sid)
        self.assertEqual(
            prepared.id, manifest["consumers"]["generation"]["artifact"]["artifact_id"]
        )
        self.assertEqual([], manifest["blocking_reasons"])

    def test_audiobook_exact_selection_synchronizes_and_rolls_back_stale_fences(self):
        sid = self._session("audiobook")
        prepared = self._text_artifact(sid, "prepared_text")
        optimized = self._text_artifact(sid, "tts_optimized")
        configured = configure_speech_optimization(
            self.services,
            sid,
            mode="inline",
            expected_outcome_revision=0,
            expected_text_settings_revision=0,
        )
        configured = select_workflow_input(
            self.services,
            sid,
            "generation",
            "prepared_text",
            prepared.id,
            expected_outcome_revision=configured["outcome_revision"],
            expected_text_settings_revision=configured["text_settings_revision"],
            expected_selection_revision=self._expected_selection_revision(sid, "prepare_text"),
        )
        self.assertTrue(configured["transformations"]["llm_tts_optimization"])
        stable = self._speech_snapshot(sid)
        values = {
            "expected_outcome_revision": configured["outcome_revision"],
            "expected_selection_revision": self._expected_selection_revision(sid, "optimize_tts"),
            "expected_text_settings_revision": configured["text_settings_revision"],
        }
        for field in values:
            with self.assertRaises(RevisionConflict):
                select_workflow_input(
                    self.services,
                    sid,
                    "generation",
                    "tts_optimized",
                    optimized.id,
                    **{**values, field: 99},
                )
            self.assertEqual(stable, self._speech_snapshot(sid))
        result = select_workflow_input(
            self.services, sid, "generation", "tts_optimized", optimized.id, **values
        )
        self.assertTrue(result["transformations"]["llm_tts_document_optimization"])
        self.assertFalse(result["transformations"]["llm_tts_optimization"])
        self.assertEqual(optimized.id, result["consumers"]["generation"]["artifact"]["artifact_id"])
        self.assertEqual(stable[0][0][0]["inputs"], self._snapshot(sid)[0][0]["inputs"])
        self.services["workspace_settings"].patch(
            sid, "text", result["text_settings_revision"], {"llm_tts_document_optimization": False}
        )
        result = get_workflow_inputs(self.services, sid)
        self.assertEqual(optimized.id, result["consumers"]["generation"]["artifact"]["artifact_id"])
        settings = planning_settings(self.services["services"], sid, final_optimization=True)
        self.assertTrue(settings["llm_tts_document_optimization"])
        self.assertFalse(settings["llm_tts_optimization"])
        result = select_workflow_input(
            self.services,
            sid,
            "generation",
            "prepared_text",
            prepared.id,
            expected_outcome_revision=result["outcome_revision"],
            expected_text_settings_revision=result["text_settings_revision"],
            expected_selection_revision=self._expected_selection_revision(sid, "prepare_text"),
        )
        self.assertFalse(result["transformations"]["llm_tts_document_optimization"])
        self.assertEqual(prepared.id, result["consumers"]["generation"]["artifact"]["artifact_id"])
        with self.assertRaisesRegex(ValueError, "Audiobook generation"):
            select_workflow_input(
                self.services,
                sid,
                "generation",
                "source",
                prepared.id,
                expected_outcome_revision=result["outcome_revision"],
                expected_selection_revision=0,
            )

    def test_configuration_http_is_idempotent_and_validates_annotations(self):
        sid = self._session()
        endpoint = f"/api/v1/sessions/{sid}/workflow-inputs/speech-optimization"
        values = {
            "mode": "document",
            "expected_outcome_revision": 0,
            "expected_text_settings_revision": 0,
            "annotation_mode": "speakers",
            "annotation_only": True,
        }
        headers = {"X-CSRF-Token": self.csrf, "Idempotency-Key": "speech-config-http-1"}
        invalid = self.client.post(endpoint, json={**values, "mode": "inline"}, headers=headers)
        self.assertEqual(422, invalid.status_code, invalid.get_json())
        response = self.client.post(endpoint, json=values, headers=headers)
        self.assertEqual(200, response.status_code, response.get_json())
        stable = self._speech_snapshot(sid)
        replay = self.client.post(endpoint, json=values, headers=headers)
        self.assertEqual(200, replay.status_code, replay.get_json())
        self.assertEqual("true", replay.headers["Idempotency-Replayed"])
        self.assertEqual(response.get_json(), replay.get_json())
        self.assertEqual(stable, self._speech_snapshot(sid))

    def test_audiobook_selection_rejects_changed_content_without_mutation(self):
        sid = self._session("audiobook")
        prepared = self._text_artifact(sid, "prepared_text")
        manifest = get_workflow_inputs(self.services, sid)
        before = self._speech_snapshot(sid)
        self.services["paths"].managed_path(prepared.relative_path).write_text(
            "Changed", encoding="utf-8"
        )
        with self.assertRaisesRegex(ValueError, "recorded content hash"):
            select_workflow_input(
                self.services,
                sid,
                "generation",
                "prepared_text",
                prepared.id,
                expected_outcome_revision=manifest["outcome_revision"],
                expected_text_settings_revision=manifest["text_settings_revision"],
                expected_selection_revision=self._expected_selection_revision(sid, "prepare_text"),
            )
        self.assertEqual(before, self._speech_snapshot(sid))

    def test_disabled_consumers_do_not_add_input_blockers(self):
        sid = self._session()
        self.services["outcome_plans"].update(
            sid,
            0,
            {
                "workflow_kind": "voiceover",
                "transformations": {"translate": False, "generate_audio": False},
                "deliverables": {},
                "inputs": {"translation": "source", "generation": "source"},
            },
        )
        manifest = get_workflow_inputs(self.services, sid)
        self.assertTrue(manifest["consumers"]["translation"]["blocking_reasons"])
        self.assertTrue(manifest["consumers"]["generation"]["blocking_reasons"])
        self.assertEqual([], manifest["blocking_reasons"])

    def test_audiobook_input_http_guards_text_revision_and_replays(self):
        sid = self._session("audiobook")
        prepared = self._text_artifact(sid, "prepared_text")
        body = {
            "consumer": "generation",
            "role": "prepared_text",
            "artifact_id": prepared.id,
            "expected_outcome_revision": 0,
            "expected_text_settings_revision": 0,
            "expected_selection_revision": self._expected_selection_revision(sid, "prepare_text"),
        }
        endpoint = f"/api/v1/sessions/{sid}/workflow-inputs"
        headers = {"X-CSRF-Token": self.csrf, "Idempotency-Key": "audiobook-input-http-1"}
        before = self._speech_snapshot(sid)
        stale = self.client.put(
            endpoint, json={**body, "expected_text_settings_revision": 99}, headers=headers
        )
        self.assertEqual(409, stale.status_code, stale.get_json())
        self.assertEqual(before, self._speech_snapshot(sid))
        response = self.client.put(endpoint, json=body, headers=headers)
        self.assertEqual(200, response.status_code, response.get_json())
        self.assertEqual(prepared.id, response.get_json()["selected"]["artifact_id"])
        stable = self._speech_snapshot(sid)
        replay = self.client.put(endpoint, json=body, headers=headers)
        self.assertEqual(200, replay.status_code, replay.get_json())
        self.assertEqual("true", replay.headers["Idempotency-Replayed"])
        self.assertEqual(response.get_json(), replay.get_json())
        self.assertEqual(stable, self._speech_snapshot(sid))

    def test_http_input_selection_replays_atomically_and_rejects_stale_fences(self):
        session_id = self._session()
        source = self._upload(session_id)
        endpoint = f"/api/v1/sessions/{session_id}/workflow-inputs"
        manifest = self.client.get(endpoint).get_json()
        before = self._snapshot(session_id)
        body = {
            "consumer": "generation",
            "role": "source",
            "artifact_id": source.id,
            "expected_outcome_revision": manifest["outcome_revision"],
            "expected_selection_revision": 0,
        }
        headers = {"X-CSRF-Token": self.csrf, "Idempotency-Key": "input-http-select-1"}
        stale = self.client.put(
            endpoint, json={**body, "expected_outcome_revision": 99}, headers=headers
        )
        self.assertEqual(409, stale.status_code, stale.get_json())
        self.assertEqual(before, self._snapshot(session_id))
        selected = self.client.put(endpoint, json=body, headers=headers)
        self.assertEqual(200, selected.status_code, selected.get_json())
        snapshot = self._snapshot(session_id)
        replay = self.client.put(endpoint, json=body, headers=headers)
        self.assertEqual(200, replay.status_code, replay.get_json())
        self.assertEqual("true", replay.headers["Idempotency-Replayed"])
        self.assertEqual(selected.get_json(), replay.get_json())
        self.assertEqual(snapshot, self._snapshot(session_id))
        fresh = self.client.put(
            endpoint, json=body, headers={**headers, "Idempotency-Key": "input-http-select-2"}
        )
        self.assertEqual(409, fresh.status_code, fresh.get_json())
        self.assertEqual(snapshot, self._snapshot(session_id))


if __name__ == "__main__":
    unittest.main()
