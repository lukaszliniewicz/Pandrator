import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
import uuid
import warnings
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from pydub import AudioSegment
from pydub.generators import Sine
from sqlalchemy import event, func, select
from sqlalchemy.exc import SAWarning

from pandrator.logic.ffprobe_answer import read_ffprobe_json
from pandrator.web.accounts.execution_actor import HostActor, execution_actor_scope
from pandrator.web.accounts.identity import initial_personal_workspace
from pandrator.web.artifacts.artifacts import ArtifactService
from pandrator.web.artifacts.output_assembly_lifecycle import mark_output_assemblies_stale
from pandrator.web.cast import plan_blocks
from pandrator.web.credentials.credentials import (
    auxiliary_credential_key,
    contains_inline_secret,
    database_reference,
    tts_service_credential_key,
    upsert_credential,
)
from pandrator.web.db.database import Database
from pandrator.web.db.models import (
    AgentRun,
    Artifact,
    ArtifactEdge,
    AudioTake,
    GenerationPlan,
    GenerationPlanRevision,
    GenerationRun,
    GenerationSegment,
    OutputAssembly,
    PronunciationEntry,
    SessionRecord,
    SessionSetting,
    SessionStageSelection,
    StoredCredential,
    UsageEvent,
    WorkspaceSetting,
)
from pandrator.web.generation.generation_service import GenerationService
from pandrator.web.jobs.jobs import JobQueue
from pandrator.web.jobs.stage_progress import fraction_message_callback, scaled_progress_callback
from pandrator.web.jobs.usage_records import tts_usage_event
from pandrator.web.plans.generation_audio_identity import IDENTITY_KEY, AudioIdentityContext
from pandrator.web.plans.speech_planning import SPEECH_PROMPT_REVISION
from pandrator.web.projects.artifact_identity import resolve_artifact_ownership
from pandrator.web.providers.speech_service_urls import speech_service_urls
from pandrator.web.providers.tts_optimization import OptimizationUsage
from pandrator.web.providers.tts_providers import TtsBatchResult, TtsCapabilities
from pandrator.web.sessions.sessions import SessionService
from pandrator.web.settings.outcome_plans import OutcomePlanService
from pandrator.web.settings.settings_policy import adapt_runtime_settings
from pandrator.web.settings.workspace_settings import WorkspaceSettingsService
from pandrator.web.voices.pronunciations import PronunciationLibrary
from pandrator.web.workflow.workflow_handlers import (
    WorkflowHandlers,
    _apply_selected_segment_tts_override,
    _secret_free_tts_settings,
    _source_cleaning_progress_callback,
)
from tests.support.run_wording import optimize_in_run
from tests.web_test_support import prepare_web_test_data_root


class WebWorkflowHandlerTests(unittest.TestCase):
    def setUp(self):
        # Handler unit tests exercise the trusted internal path without HTTP
        # provenance. Bind that state explicitly so a request-context test that
        # resolved a principal earlier in the process cannot leak its execution
        # actor into these access checks; the HTTP lifecycle owns the real bind.
        self.execution_actor = execution_actor_scope(None)
        self.execution_actor.__enter__()
        self.addCleanup(self.execution_actor.__exit__, None, None, None)
        self.temporary = tempfile.TemporaryDirectory()
        self.paths = prepare_web_test_data_root(self.temporary.name)
        self.database = Database(self.paths.database)
        self.sessions = SessionService(self.database)
        self.artifacts = ArtifactService(self.database, self.paths)
        self.handlers = WorkflowHandlers(self.database, self.paths)
        self.session = self.sessions.create("Workflow fixture")
        self.session_dir = self.paths.sessions / self.session.storage_key
        self.session_dir.mkdir()

    def tearDown(self):
        self.database.dispose()
        self.temporary.cleanup()

    @staticmethod
    def progress(_value, _detail=None):
        return None

    def test_retried_checkpoint_receipt_sums_both_paid_attempts(self):
        with self.database.immediate_session() as session:
            session.add(AgentRun(id="run-retry-receipt", session_id=self.session.id))
        settings = {"tts_optimization_model": "provider/model"}
        first = SimpleNamespace(
            cost=0.02,
            cost_sources=(),
            cost_source="provider",
            usage={"prompt_tokens": 4, "completion_tokens": 2},
            response_count=1,
        )
        second = SimpleNamespace(
            cost=0.03,
            cost_sources=(),
            cost_source="provider",
            usage={"prompt_tokens": 5, "completion_tokens": 3},
            response_count=1,
        )
        for result in (first, second):
            self.handlers.usage.record(
                self.session.id,
                "tts_optimization",
                settings,
                result,
                agent_run_id="run-retry-receipt",
                request_key="unit-retry-receipt",
            )
        with self.database.session() as session:
            events = list(
                session.scalars(
                    select(UsageEvent).where(UsageEvent.agent_run_id == "run-retry-receipt")
                )
            )
        self.assertEqual(1, len(events))
        self.assertAlmostEqual(0.05, events[0].cost_usd)
        self.assertEqual(9, events[0].input_tokens)
        self.assertEqual(5, events[0].output_tokens)
        self.assertEqual("provider", events[0].cost_source)
        self.assertEqual(2, events[0].raw_usage_json["response_count"])
        self.assertEqual(9, events[0].raw_usage_json["prompt_tokens"])

    def test_media_edit_cue_times_keep_zero_and_reject_missing_fields(self):
        cue = {
            "id": "cue-1",
            "start_ms": 0,
            "end_ms": "1000",
            "text": "Hello.",
            "words": [{"text": "Hello.", "start_ms": 0, "end_ms": 1000}],
        }
        result = self.handlers._media_edit_cues({"cues": [cue]})
        self.assertEqual((0, 1000), (result[0].start_ms, result[0].end_ms))
        self.assertEqual((0, 1000), (result[0].words[0].start_ms, result[0].words[0].end_ms))
        for scope in ("cue", "word"):
            for field in ("start_ms", "end_ms"):
                for missing in (False, True):
                    invalid = deepcopy(cue)
                    target = invalid if scope == "cue" else invalid["words"][0]
                    if missing:
                        target.pop(field)
                    else:
                        target[field] = None
                    with self.subTest(scope=scope, field=field, missing=missing):
                        with self.assertRaisesRegex(TypeError, field):
                            self.handlers._media_edit_cues({"cues": [invalid]})

    def test_media_edit_proposal_passes_hydrated_provider_configs_to_llm(self):
        model = "custom:provider-id/gemini-3.7-flash"
        provider_configs = [
            {
                "id": "provider-id",
                "provider": "vertex_ai",
                "is_custom": True,
                "models": [{"id": "gemini-3.7-flash"}],
            }
        ]
        revision = {
            "plan_id": "plan-id",
            "revision_id": "revision-id",
            "revision": 4,
            "keep_ranges": [{"id": "keep-1", "start_ms": 0, "end_ms": 500}],
            "cues": [
                {
                    "id": "cue-000001",
                    "start_ms": 1000,
                    "end_ms": 2000,
                    "speaker": "Speaker",
                    "text": "Keep this.",
                }
            ],
        }
        hydrated = {
            "correction_model": model,
            "llm_default_model": model,
            "llm_provider_configs": provider_configs,
            "request_timeout_seconds": 600,
        }

        with (
            mock.patch.object(
                self.handlers.media_edit,
                "revision",
                return_value=revision,
            ),
            mock.patch.object(
                self.handlers,
                "_with_database_llm_settings",
                return_value=hydrated,
            ),
            mock.patch.object(self.handlers.usage, "record"),
            mock.patch(
                "pandrator.logic.llm_handler.chat_completion_with_metadata",
                return_value=SimpleNamespace(content='{"cuts":[]}'),
            ) as completion,
        ):
            result = self.handlers.media_edit_propose(
                {
                    "session_id": self.session.id,
                    "revision": 4,
                    "instructions": "Remove only setup chatter.",
                    "settings": {},
                },
                self.progress,
                threading.Event(),
            )

        self.assertEqual(0, result["cut_count"])
        assert completion.call_args is not None
        messages = completion.call_args.kwargs["messages"]
        self.assertEqual(revision["keep_ranges"], json.loads(messages[1]["content"])["keep_ranges"])
        self.assertIn("Existing cuts are retained", messages[0]["content"])
        llm_settings = completion.call_args.kwargs["llm_settings"]
        self.assertEqual(provider_configs, llm_settings.provider_configs)
        self.assertEqual(model, llm_settings.default_model)
        self.assertEqual(600, llm_settings.request_timeout_seconds)

    def test_media_edit_proposal_records_spent_usage_before_raising_a_refusal(self):
        from pandrator.logic.llm_handler import ChatCompletionResult, LLMRequestError

        model = "custom:provider-id/gemini-3.7-flash"
        revision = {
            "plan_id": "plan-id",
            "revision_id": "revision-id",
            "revision": 4,
            "keep_ranges": [{"id": "keep-1", "start_ms": 0, "end_ms": 500}],
            "cues": [
                {
                    "id": "cue-000001",
                    "start_ms": 1000,
                    "end_ms": 2000,
                    "speaker": "Speaker",
                    "text": "Keep this.",
                }
            ],
        }
        hydrated = {
            "correction_model": model,
            "llm_default_model": model,
            "llm_provider_configs": [],
            "request_timeout_seconds": 600,
        }
        partial = ChatCompletionResult(
            content="",
            model=model,
            usage={
                "prompt_tokens": 5,
                "completion_tokens": 2,
                "provider_response_count": 1,
            },
            cost=0.04,
            cost_source="fixture",
        )
        refusal = LLMRequestError("provider unavailable", status_code=503, result=partial)
        with (
            mock.patch.object(self.handlers.media_edit, "revision", return_value=revision),
            mock.patch.object(self.handlers, "_with_database_llm_settings", return_value=hydrated),
            mock.patch.object(self.handlers.usage, "record") as record_usage,
            mock.patch(
                "pandrator.logic.llm_handler.chat_completion_with_metadata",
                side_effect=refusal,
            ),
        ):
            with self.assertRaises(LLMRequestError):
                self.handlers.media_edit_propose(
                    {
                        "session_id": self.session.id,
                        "revision": 4,
                        "instructions": "Remove only setup chatter.",
                        "settings": {},
                    },
                    self.progress,
                    threading.Event(),
                )
        record_usage.assert_called_once()
        self.assertEqual("media_edit", record_usage.call_args.args[1])
        self.assertIs(partial, record_usage.call_args.args[3])

    def test_media_edit_proposal_cancelled_after_answer_raises_interruption(self):
        from pandrator.logic.llm_handler import ChatCompletionResult

        model = "custom:provider-id/gemini-3.7-flash"
        revision = {
            "plan_id": "plan-id",
            "revision_id": "revision-id",
            "revision": 4,
            "keep_ranges": [{"id": "keep-1", "start_ms": 0, "end_ms": 500}],
            "cues": [
                {
                    "id": "cue-000001",
                    "start_ms": 1000,
                    "end_ms": 2000,
                    "speaker": "Speaker",
                    "text": "Keep this.",
                }
            ],
        }
        hydrated = {
            "correction_model": model,
            "llm_default_model": model,
            "llm_provider_configs": [],
            "request_timeout_seconds": 600,
        }
        cancel = threading.Event()

        def answer(**_kwargs):
            cancel.set()
            return ChatCompletionResult(
                content='{"cuts":[]}',
                model=model,
                usage={"prompt_tokens": 3, "provider_response_count": 1},
                cost=0.01,
                cost_source="fixture",
            )

        with (
            mock.patch.object(self.handlers.media_edit, "revision", return_value=revision),
            mock.patch.object(self.handlers, "_with_database_llm_settings", return_value=hydrated),
            mock.patch.object(self.handlers.usage, "record") as record_usage,
            mock.patch(
                "pandrator.logic.llm_handler.chat_completion_with_metadata",
                side_effect=answer,
            ),
        ):
            with self.assertRaises(InterruptedError):
                self.handlers.media_edit_propose(
                    {
                        "session_id": self.session.id,
                        "revision": 4,
                        "instructions": "Remove only setup chatter.",
                        "settings": {},
                    },
                    self.progress,
                    cancel,
                )
        record_usage.assert_called_once()

    def test_clean_source_txt_cancellation_preserves_source_without_publication(self):
        source_path = self.session_dir / "cancel-source.txt"
        source_bytes = b"Original source.\n"
        source_path.write_bytes(source_bytes)
        source = self.artifacts.register(
            source_path, kind="source", role="upload", session_id=self.session.id
        )
        cancel = threading.Event()
        cancel.set()
        result = self.handlers.clean_source(
            {"session_id": self.session.id, "source_artifact_id": source.id}, self.progress, cancel
        )
        self.assertEqual({}, result)
        self.assertEqual(source_bytes, source_path.read_bytes())
        with self.database.session() as db:
            self.assertEqual([source.id], list(db.scalars(select(Artifact.id))))
            self.assertEqual(0, db.scalar(select(func.count()).select_from(GenerationPlan)))
        self.assertFalse((self.session_dir / "source_cleaning").exists())

    def test_prepare_text_cancellation_after_preprocessing_preserves_active_plan(self):
        source_path = self.session_dir / "cancel-preparation.txt"
        source_path.write_text("Original narration.", encoding="utf-8")
        source = self.artifacts.register(
            source_path, kind="text", role="clean_text", session_id=self.session.id
        )
        revision_id, segment_ids = self.handlers._store_generation_plan(
            self.session.id, [{"text": "Existing narration."}], settings={}
        )
        cancel = threading.Event()

        def preprocess(*_args, **_kwargs):
            cancel.set()
            return [{"text": "Replacement narration."}]

        with mock.patch(
            "pandrator.logic.text_preprocessor.preprocess_text", side_effect=preprocess
        ):
            result = self.handlers.prepare_text(
                {"session_id": self.session.id, "source_artifact_id": source.id},
                self.progress,
                cancel,
            )
        self.assertEqual({}, result)
        with self.database.session() as db:
            plan = db.scalar(
                select(GenerationPlan).where(GenerationPlan.session_id == self.session.id)
            )
            self.assertEqual(revision_id, plan.active_revision_id)
            self.assertEqual(segment_ids, list(db.scalars(select(GenerationSegment.id))))
            self.assertEqual([source.id], list(db.scalars(select(Artifact.id))))
        self.assertFalse(list(self.session_dir.rglob("prepared_narration.json")))

    def test_standalone_source_context_cleans_txt_with_parent_edges(self):
        from pandrator.web.workflow import workflow_handlers
        from pandrator.web.workflow.workflow_source import SourceWorkflowContext, clean_source

        source_path = self.session_dir / "standalone-source.txt"
        source_bytes = b"Narration preserved.\n\nNext paragraph.\n"
        source_path.write_bytes(source_bytes)
        source = self.artifacts.register(
            source_path, kind="source", role="upload", session_id=self.session.id
        )
        context = SourceWorkflowContext(
            database=self.database,
            paths=self.paths,
            artifacts=self.artifacts,
            _resolve_input=self.handlers.files.resolve_input,
            _session_dir=self.handlers.files.session_dir,
            _operation_dir=self.handlers.files.operation_dir,
            _session_record=self.handlers._session_record,
            _store_generation_plan=self.handlers._store_generation_plan,
            _validate_download_url=self.handlers._validate_download_url,
            _scaled_progress_callback=scaled_progress_callback,
            _fraction_message_callback=fraction_message_callback,
            _source_cleaning_progress_callback=workflow_handlers._source_cleaning_progress_callback,
        )
        result = clean_source(
            context,
            {"session_id": self.session.id, "source_artifact_id": source.id},
            self.progress,
            threading.Event(),
        )
        clean, clean_path = self.artifacts.resolve(result["artifact_id"])
        self.assertEqual("clean_text", clean.role)
        self.assertEqual(source_bytes, clean_path.read_bytes())
        self.assertEqual(source_bytes, source_path.read_bytes())
        with self.database.session() as db:
            baseline = db.scalar(select(Artifact).where(Artifact.role == "extracted_text"))
            edges = set(
                db.execute(
                    select(ArtifactEdge.parent_artifact_id, ArtifactEdge.child_artifact_id)
                ).all()
            )
            left_out = db.scalar(select(Artifact).where(Artifact.role == "left_out_list"))
            self.assertEqual(
                {
                    (source.id, baseline.id),
                    (source.id, clean.id),
                    (baseline.id, clean.id),
                    (clean.id, left_out.id),
                },
                edges,
            )
        self.assertEqual(source_bytes, self.artifacts.resolve(baseline.id)[1].read_bytes())

    def test_prepare_text_uses_overridden_store_and_captured_progress_callback(self):
        source_path = self.session_dir / "callback-source.txt"
        source_path.write_text("Narration.", encoding="utf-8")
        source = self.artifacts.register(
            source_path, kind="text", role="clean_text", session_id=self.session.id
        )
        callback = mock.Mock()
        records = [{"text": "Narration."}]
        with (
            mock.patch(
                "pandrator.web.workflow.workflow_handlers.scaled_progress_callback",
                return_value=callback,
            ) as scale,
            mock.patch(
                "pandrator.logic.text_preprocessor.preprocess_text", return_value=records
            ) as preprocess,
            mock.patch.object(
                self.handlers, "_store_generation_plan", return_value=("overridden-revision", [])
            ) as store,
        ):
            result = self.handlers.prepare_text(
                {"session_id": self.session.id, "source_artifact_id": source.id},
                self.progress,
                threading.Event(),
            )
        scale.assert_called_once_with(self.progress, 0.1, 0.85)
        self.assertIs(callback, preprocess.call_args.kwargs["progress_callback"])
        self.assertIs(records, store.call_args.args[1])
        self.assertEqual(self.session.id, store.call_args.args[0])
        self.assertEqual(result["artifact_id"], store.call_args.kwargs["source_artifact_id"])
        self.assertEqual("overridden-revision", result["generation_plan_revision_id"])

    def test_prepare_text_builds_plan_rows_with_the_writer_free(self):
        from pandrator.web.plans import generation_plan_store
        from pandrator.web.workflow import workflow_handlers

        source_path = self.session_dir / "writer-free-source.txt"
        source_path.write_text("Narration.", encoding="utf-8")
        source = self.artifacts.register(
            source_path, kind="text", role="clean_text", session_id=self.session.id
        )
        records = [{"text": f"Narration block {index}.", "paragraph": "yes"} for index in range(6)]
        real_prepare = workflow_handlers._prepare_generation_plan_rows_impl
        observed = {}

        def prepare_with_probe(*args, **kwargs):
            # Another connection that will not wait for the lock writes and commits.
            with self.database.immediate_session(busy_timeout_ms=0) as other:
                other.add(
                    SessionSetting(
                        session_id=self.session.id,
                        section="probe-plan-rows",
                        value_json={"ok": True},
                    )
                )
            observed["prepared"] = real_prepare(*args, **kwargs)
            return observed["prepared"]

        rebuilt = mock.Mock(wraps=generation_plan_store.prepare_generation_plan_rows)
        with (
            mock.patch("pandrator.logic.text_preprocessor.preprocess_text", return_value=records),
            mock.patch.object(
                workflow_handlers,
                "_prepare_generation_plan_rows_impl",
                side_effect=prepare_with_probe,
            ),
            mock.patch.object(generation_plan_store, "prepare_generation_plan_rows", rebuilt),
        ):
            result = self.handlers.prepare_text(
                {"session_id": self.session.id, "source_artifact_id": source.id},
                self.progress,
                threading.Event(),
            )
        # The rows built before the writer were the ones stored; none were rebuilt in it.
        rebuilt.assert_not_called()
        with self.database.session() as db:
            self.assertIsNotNone(
                db.scalar(select(SessionSetting).where(SessionSetting.section == "probe-plan-rows"))
            )
            stored = list(
                db.scalars(
                    select(GenerationSegment.id)
                    .where(
                        GenerationSegment.plan_revision_id == result["generation_plan_revision_id"]
                    )
                    .order_by(GenerationSegment.ordinal)
                )
            )
        self.assertEqual([row["id"] for row in observed["prepared"].rows], stored)

    def test_clean_source_uses_captured_extraction_and_agentic_progress_factories(self):
        from pandrator.logic.source_cleaning.models import PipelineResult
        from pandrator.logic.source_cleaning.pdf_text_adapter import build_source_document_from_text

        source_path = self.session_dir / "callback-source.pdf"
        source_path.write_bytes(b"mocked extraction input")
        source = self.artifacts.register(
            source_path, kind="source", role="upload", session_id=self.session.id
        )
        document = build_source_document_from_text(
            "Narration.", source_path=str(source_path), filename=source_path.name
        )
        fraction_callback, phase_callback = mock.Mock(), mock.Mock()
        with (
            mock.patch(
                "pandrator.web.workflow.workflow_handlers.fraction_message_callback",
                return_value=fraction_callback,
            ) as fraction,
            mock.patch(
                "pandrator.web.workflow.workflow_handlers._source_cleaning_progress_callback",
                return_value=phase_callback,
            ) as phases,
            mock.patch(
                "pandrator.logic.source_cleaning.build_source_document", return_value=document
            ) as build,
            mock.patch(
                "pandrator.web.providers.provider_settings.build_llm_settings",
                return_value=(object(), "openai/test"),
            ),
            mock.patch(
                "pandrator.logic.source_cleaning.run_cleaning_pipeline",
                return_value=PipelineResult(),
            ) as pipeline,
        ):
            self.handlers.clean_source(
                {
                    "session_id": self.session.id,
                    "source_artifact_id": source.id,
                    "settings": {"agentic": True, "phase_names": ["metadata"]},
                },
                self.progress,
                threading.Event(),
            )
        self.assertEqual(
            [mock.call(self.progress, 0.05, 0.35), mock.call(self.progress, 0.4, 0.45)],
            fraction.call_args_list,
        )
        self.assertIs(fraction_callback, build.call_args_list[0].kwargs["progress_callback"])
        phases.assert_called_once()
        self.assertEqual((self.progress, 0.45, 0.9), phases.call_args.args)
        self.assertEqual(["metadata"], phases.call_args.kwargs["phase_names"])
        self.assertIs(phase_callback, pipeline.call_args.kwargs["progress_callback"])

    def test_prepared_narration_with_old_text_settings_stays_current(self):
        from pandrator.web.jobs.jobs import JobQueue
        from pandrator.web.plans.speech_plan_state import PREPARATION_SETTINGS_KEY
        from pandrator.web.workflow.workflows import WorkflowService

        source_path = self.session_dir / "legacy-text-settings.txt"
        source_path.write_text("A sentence. Another sentence.", encoding="utf-8")
        source = self.artifacts.register(
            source_path,
            kind="text",
            role="clean_text",
            session_id=self.session.id,
        )
        settings = WorkspaceSettingsService(self.database)
        settings.update(
            self.session.id,
            "text",
            0,
            {
                "enable_sentence_splitting": False,
                "disable_paragraph_detection": True,
            },
        )
        records = [{"text": "A sentence. Another sentence."}]
        payload = dict(
            WorkflowService(self.database, JobQueue(self.database))
            .resolve_stage(self.session.id, "prepare_text")
            .payload
        )
        payload["source_artifact_id"] = source.id
        with mock.patch(
            "pandrator.logic.text_preprocessor.preprocess_text", return_value=records
        ) as preprocess:
            prepared = self.handlers.prepare_text(payload, self.progress, threading.Event())
        options = preprocess.call_args.args[1]
        self.assertNotIn("enable_sentence_splitting", options)
        self.assertNotIn("disable_paragraph_detection", options)
        artifact, _path = self.artifacts.resolve(prepared["artifact_id"])
        stored = dict(artifact.metadata_json[PREPARATION_SETTINGS_KEY])
        self.assertNotIn("enable_sentence_splitting", stored)
        self.assertNotIn("disable_paragraph_detection", stored)

        # A narration prepared by 0.21.3 recorded the two old settings.
        with self.database.session() as db:
            row = db.get(Artifact, artifact.id)
            metadata = dict(row.metadata_json)
            metadata[PREPARATION_SETTINGS_KEY] = {
                **stored,
                "enable_sentence_splitting": False,
                "disable_paragraph_detection": True,
            }
            row.metadata_json = metadata

        def state():
            return {
                entry["stage"]: entry
                for entry in self.handlers.prerequisite_freshness(self.session.id, "generate_audio")
            }["prepare_text"]

        current = state()
        self.assertTrue(current["settings_match"])
        self.assertEqual([], current["changed_fields"])
        self.assertEqual("preparation_settings", current["settings_evidence"])

        with mock.patch("pandrator.logic.text_preprocessor.preprocess_text", return_value=records):
            self.handlers.prepare_text(payload, self.progress, threading.Event())
        current = state()
        self.assertTrue(current["settings_match"])
        self.assertEqual([], current["changed_fields"])

    def test_prepare_text_fallbacks_match_canonical_text_defaults(self):
        source_path = self.session_dir / "cleaned.txt"
        source_path.write_text("LOUD HEADING\n\nNarration.", encoding="utf-8")
        source = self.artifacts.register(
            source_path,
            kind="text",
            role="clean_text",
            session_id=self.session.id,
        )

        with mock.patch(
            "pandrator.logic.text_preprocessor.preprocess_text",
            return_value=[{"text": "Narration."}],
        ) as preprocess:
            self.handlers.prepare_text(
                {
                    "session_id": self.session.id,
                    "source_artifact_id": source.id,
                    "settings": {},
                },
                self.progress,
                threading.Event(),
            )

        effective = preprocess.call_args.args[1]
        self.assertEqual(effective["language"], "auto")
        self.assertEqual(effective["max_sentence_length"], 200)
        self.assertTrue(effective["normalize_all_caps"])

    def test_audio_cpp_runtime_reference_fields_are_not_persisted(self):
        self.assertEqual(
            {"service": "audio_cpp", "speaker": "pandrator-narrator"},
            _secret_free_tts_settings(
                {
                    "service": "audio_cpp",
                    "speaker": "pandrator-narrator",
                    "audio_cpp_voice_ref": {"type": "base64", "data": "secret"},
                    "audio_cpp_voice_ref_hash": "reference-hash",
                    "audio_cpp_reference_text": "Reviewed transcript.",
                }
            ),
        )

    @execution_actor_scope(HostActor("pandrator-cli"))
    def test_breeze_preview_identity_includes_design_prompt_and_seed(self):
        settings = {
            "service": "audio_cpp",
            "model": "breeze_tts_2_q8_0",
            "xtts_model": "breeze_tts_2_q8_0",
            "voice": "",
            "speaker": "",
            "language": "en",
            "generation_prompt": "Warm delivery.",
            "seed": 17,
            "audio_cpp_seed": 17,
            "preview_adapter": "audio_cpp",
        }
        with (
            mock.patch.object(
                self.handlers.tts_providers,
                "synthesize",
                return_value=AudioSegment.silent(duration=25),
            ),
            mock.patch(
                "pandrator.web.generation.voice_previews.tts_usage_event", return_value=None
            ),
        ):
            first = self.handlers.preview_tts_voice(
                {
                    "text": "Designed words.",
                    "settings": settings,
                    "_job_id": "preview-one",
                },
                self.progress,
                threading.Event(),
            )
            second = self.handlers.preview_tts_voice(
                {
                    "text": "Designed words.",
                    "settings": {
                        **settings,
                        "generation_prompt": "Bright delivery.",
                    },
                    "_job_id": "preview-two",
                },
                self.progress,
                threading.Event(),
            )
            third = self.handlers.preview_tts_voice(
                {
                    "text": "Designed words.",
                    "settings": {**settings, "seed": 18, "audio_cpp_seed": 18},
                    "_job_id": "preview-three",
                },
                self.progress,
                threading.Event(),
            )
            fourth = self.handlers.preview_tts_voice(
                {
                    "text": "Other designed words.",
                    "settings": settings,
                    "_job_id": "preview-four",
                },
                self.progress,
                threading.Event(),
            )
            repeated = self.handlers.preview_tts_voice(
                {
                    "text": "Designed words.",
                    "settings": settings,
                    "_job_id": "preview-five",
                },
                self.progress,
                threading.Event(),
            )
        artifact_ids = {
            first["artifact_id"],
            second["artifact_id"],
            third["artifact_id"],
            fourth["artifact_id"],
        }
        self.assertEqual(4, len(artifact_ids))
        self.assertNotEqual(first["artifact_id"], repeated["artifact_id"])
        with self.database.session() as session:
            first_artifact = session.get(Artifact, first["artifact_id"])
            second_artifact = session.get(Artifact, second["artifact_id"])
            third_artifact = session.get(Artifact, third["artifact_id"])
            fourth_artifact = session.get(Artifact, fourth["artifact_id"])
            self.assertEqual("Warm delivery.", first_artifact.metadata_json["generation_prompt"])
            self.assertEqual("audio_cpp", first_artifact.metadata_json["service_adapter"])
            self.assertEqual("Bright delivery.", second_artifact.metadata_json["generation_prompt"])
            self.assertEqual(17, first_artifact.metadata_json["seed"])
            self.assertEqual(17, second_artifact.metadata_json["generation_settings"]["seed"])
            self.assertEqual(18, third_artifact.metadata_json["seed"])
            self.assertEqual("Other designed words.", fourth_artifact.metadata_json["preview_text"])
            self.assertEqual("preview-one", first_artifact.metadata_json["preview_job_id"])

    def test_fraction_message_progress_uses_the_primary_work_counter(self):
        updates = []
        callback = fraction_message_callback(
            lambda value, detail=None: updates.append((value, detail)),
            0.1,
            0.5,
        )

        callback("Web research turn 3/8 (1/3 searches, 0/2 pages)")

        self.assertAlmostEqual(0.2, updates[-1][0])

    def test_selected_tts_override_wins_after_persistent_segment_choices(self):
        persisted_segment_settings = {
            "service": "XTTS",
            "model": "base",
            "voice": "stored-voice",
            "speaker": "stored-voice",
            "language": "de",
            "target_language": "de",
        }
        effective = _apply_selected_segment_tts_override(
            persisted_segment_settings,
            {
                "service": "Chatterbox",
                "model": "alternate",
                "voice": "alternate-reference",
                "language": "fr",
                "generation_prompt": "Gentle and close.",
            },
        )

        self.assertEqual("Chatterbox", effective["service"])
        self.assertEqual("alternate", effective["model"])
        self.assertEqual("alternate-reference", effective["voice"])
        self.assertEqual("alternate-reference", effective["speaker"])
        self.assertEqual("fr", effective["language"])
        self.assertEqual("fr", effective["target_language"])
        self.assertEqual("Gentle and close.", effective["generation_prompt"])

    def test_selected_override_reaches_synthesis_and_rvc_without_touching_other_takes(
        self,
    ):
        revision_id, segment_ids = self.handlers._store_generation_plan(
            self.session.id,
            [
                {"text": "First alternate.", "voice": "stored-one", "language": "de"},
                {"text": "Second alternate.", "voice": "stored-two", "language": "it"},
                {"text": "Keep this take.", "voice": "stored-three", "language": "es"},
            ],
            settings={},
        )
        selected_override = {
            "tts": {
                "service": "Chatterbox",
                "model": "chatterbox-alternate",
                "voice": "alternate-reference",
                "language": "fr",
                "generation_prompt": "Warm, quiet delivery.",
            },
            "rvc": {"enabled": True, "model": "alternate-rvc", "pitch": 2},
        }
        with self.database.session() as session:
            run = GenerationRun(
                session_id=self.session.id,
                plan_revision_id=revision_id,
                status="queued",
                settings_snapshot_json={
                    "text": {"llm_tts_optimization": False},
                    "tts": {
                        "service": "XTTS",
                        "model": "base",
                        "voice": "base-voice",
                        "language": "en",
                    },
                    "rvc": {"enabled": True, "model": "global-rvc"},
                    "selected_segment_override": selected_override,
                },
            )
            session.add(run)
            session.flush()
            run_id = run.id
            session.add(
                AudioTake(
                    generation_segment_id=segment_ids[2],
                    kind="tts",
                    status="completed",
                    is_active=True,
                )
            )

        synthesis_settings = []
        rvc_settings = []

        def synthesize(_text, settings, **_kwargs):
            synthesis_settings.append(dict(settings))
            return AudioSegment.silent(duration=35)

        def apply_rvc(audio, settings):
            rvc_settings.append(dict(settings))
            return audio + AudioSegment.silent(duration=5)

        with (
            mock.patch.object(
                self.handlers.tts_providers,
                "synthesize",
                side_effect=synthesize,
            ),
            mock.patch("pandrator.logic.rvc_handler.require_rvc"),
            mock.patch(
                "pandrator.logic.rvc_handler.process_with_rvc",
                side_effect=apply_rvc,
            ),
        ):
            result = self.handlers.run_generation(
                {
                    "generation_run_id": run_id,
                    "segment_ids": segment_ids[:2],
                    "operation": "regenerate",
                },
                self.progress,
                threading.Event(),
            )

        self.assertEqual("partial", result["status"])
        self.assertEqual(2, len(synthesis_settings))
        for settings in synthesis_settings:
            self.assertEqual("Chatterbox", settings["service"])
            self.assertEqual("chatterbox-alternate", settings["model"])
            self.assertEqual("alternate-reference", settings["voice"])
            self.assertEqual("alternate-reference", settings["speaker"])
            self.assertEqual("fr", settings["language"])
            self.assertEqual("fr", settings["target_language"])
            self.assertEqual("Warm, quiet delivery.", settings["generation_prompt"])
        self.assertEqual(2, len(rvc_settings))
        self.assertEqual(
            ["alternate-rvc", "alternate-rvc"], [item["model"] for item in rvc_settings]
        )
        with self.database.session() as session:
            takes = list(
                session.scalars(
                    select(AudioTake)
                    .where(AudioTake.generation_run_id == run_id)
                    .order_by(AudioTake.created_at)
                ).all()
            )
            self.assertEqual(segment_ids[:2], [item.generation_segment_id for item in takes])
            self.assertTrue(all(item.kind == "tts_rvc" for item in takes))
            untouched_take = session.scalar(
                select(AudioTake).where(AudioTake.generation_segment_id == segment_ids[2])
            )
            self.assertTrue(untouched_take.is_active)
            untouched_segment = plan_blocks.block_by_id(session, segment_ids[2])
            self.assertEqual("stored-three", untouched_segment.voice)
            self.assertEqual("es", untouched_segment.language)

    def test_selected_catalogue_provider_is_hydrated_before_synthesis(self):
        revision_id, segment_ids = self.handlers._store_generation_plan(
            self.session.id,
            [
                {"text": "Catalogue alternate.", "voice": "stored-one", "language": "de"},
                {"text": "Keep this take.", "voice": "stored-two", "language": "it"},
            ],
            settings={},
        )
        provider_configs = [
            {
                "id": "catalogue-provider",
                "name": "Catalogue Provider",
                "provider": "openai",
                "api_base": "https://catalogue.example/v1",
                "api_key": "catalogue-secret",
                "models": ["catalogue-model"],
                "voices": ["catalogue-voice"],
            },
            {
                "id": "explicit-catalogue-provider",
                "name": "Explicit Catalogue Provider",
                "provider": "openai",
                "api_base": "https://explicit.example/v1",
                "api_key": "explicit-secret",
                "models": ["catalogue-model"],
                "voices": ["catalogue-voice"],
            },
        ]
        selected_override = {
            "tts": {
                "service": "catalogue-provider",
                "model": "catalogue-model",
                "voice": "catalogue-voice",
                "language": "fr",
                "openai_audio_endpoint": "explicit-catalogue-provider",
            }
        }
        with self.database.session() as session:
            run = GenerationRun(
                session_id=self.session.id,
                plan_revision_id=revision_id,
                status="queued",
                settings_snapshot_json={
                    "text": {"llm_tts_optimization": False},
                    "tts": {
                        "service": "XTTS",
                        "model": "base",
                        "voice": "base-voice",
                        "language": "en",
                        "provider_configs": provider_configs,
                    },
                    "selected_segment_override": selected_override,
                },
            )
            session.add(run)
            session.flush()
            run_id = run.id
            session.add(
                AudioTake(
                    generation_segment_id=segment_ids[1],
                    kind="tts",
                    status="completed",
                    is_active=True,
                )
            )

        synthesis_settings = []

        def synthesize(_text, settings, **_kwargs):
            synthesis_settings.append(dict(settings))
            return AudioSegment.silent(duration=35)

        with mock.patch.object(
            self.handlers.tts_providers,
            "synthesize",
            side_effect=synthesize,
        ):
            result = self.handlers.run_generation(
                {
                    "generation_run_id": run_id,
                    "segment_ids": [segment_ids[0]],
                    "operation": "regenerate",
                },
                self.progress,
                threading.Event(),
            )

        self.assertEqual("partial", result["status"])
        self.assertEqual(1, len(synthesis_settings))
        settings = synthesis_settings[0]
        self.assertEqual("Custom", settings["service"])
        self.assertEqual("catalogue-model", settings["model"])
        self.assertEqual("catalogue-voice", settings["voice"])
        self.assertEqual("catalogue-voice", settings["speaker"])
        self.assertEqual("fr", settings["language"])
        self.assertEqual("fr", settings["target_language"])
        self.assertEqual("explicit-catalogue-provider", settings["openai_audio_endpoint"])
        configured = next(
            item
            for item in settings["provider_configs"]
            if item["id"] == "explicit-catalogue-provider"
        )
        self.assertEqual("https://explicit.example/v1", configured["api_base"])
        self.assertEqual("explicit-secret", configured["api_key"])
        with self.database.session() as session:
            stored_run = session.get(GenerationRun, run_id)
            self.assertEqual("XTTS", stored_run.settings_snapshot_json["tts"]["service"])
            self.assertNotIn(
                "openai_audio_endpoint",
                stored_run.settings_snapshot_json["tts"],
            )
            untouched_segment = plan_blocks.block_by_id(session, segment_ids[1])
            self.assertEqual("stored-two", untouched_segment.voice)
            self.assertEqual("it", untouched_segment.language)
            untouched_take = session.scalar(
                select(AudioTake).where(AudioTake.generation_segment_id == segment_ids[1])
            )
            self.assertTrue(untouched_take.is_active)

    def test_start_binds_late_custom_provider_for_worker_hydration(self):
        revision_id, segment_ids = self.handlers._store_generation_plan(
            self.session.id,
            [{"text": "Late provider alternate.", "voice": "stored", "language": "de"}],
            settings={},
        )
        source_snapshot = {
            "text": {"llm_tts_optimization": False},
            "tts": {
                "service": "XTTS",
                "model": "base",
                "voice": "base-voice",
                "language": "en",
            },
        }
        late_provider = {
            "id": "late-catalogue",
            "name": "Late Catalogue",
            "provider": "openai",
            "api_base": "https://late.example/v1",
            "secret_ref": database_reference(tts_service_credential_key("late-catalogue")),
            "models": ["late-model"],
            "voices": ["late-voice"],
        }
        unrelated_provider = {
            "id": "unrelated-catalogue",
            "name": "Unrelated Catalogue",
            "provider": "openai",
            "api_base": "https://unrelated.example/v1",
            "secret_ref": database_reference(tts_service_credential_key("unrelated-catalogue")),
            "models": ["unrelated-model"],
            "voices": ["unrelated-voice"],
        }
        with self.database.session() as session:
            source = GenerationRun(
                session_id=self.session.id,
                plan_revision_id=revision_id,
                sequence_number=1,
                status="completed",
                settings_snapshot_json=source_snapshot,
            )
            session.add(source)
            upsert_credential(
                session,
                tts_service_credential_key("late-catalogue"),
                "Late Catalogue API key",
                "late-secret",
            )
            session.add(
                WorkspaceSetting(
                    workspace_id=initial_personal_workspace(session).id,
                    key="services.tts",
                    value_json={"provider_configs": [late_provider, unrelated_provider]},
                    revision=1,
                )
            )
            session.flush()
            source_run_id = source.id

        generation = GenerationService(
            self.database,
            JobQueue(self.database),
            WorkspaceSettingsService(self.database),
            self.artifacts,
        )
        selected_override = {
            "tts": {
                "service": "late-catalogue",
                "model": "late-model",
                "voice": "late-voice",
                "language": "fr",
            }
        }
        started = generation.start(
            self.session.id,
            segment_ids=[segment_ids[0]],
            generation_run_id=source_run_id,
            operation="regenerate",
            selected_segment_override=selected_override,
        )

        with self.database.session() as session:
            source = session.get(GenerationRun, source_run_id)
            run = session.get(GenerationRun, started["id"])
            snapshot = dict(run.settings_snapshot_json)
            bound_configs = snapshot["selected_segment_override"]["tts"]["provider_configs"]
            self.assertEqual(["late-catalogue"], [item["id"] for item in bound_configs])
            self.assertNotIn("api_key", bound_configs[0])
            self.assertNotIn("late-secret", json.dumps(snapshot))
            self.assertEqual([], source.settings_snapshot_json["tts"].get("provider_configs", []))
            top_level_configs = snapshot["tts"]["provider_configs"]
            self.assertEqual(["late-catalogue"], [item["id"] for item in top_level_configs])

        synthesis_settings = []

        def synthesize(_text, settings, **_kwargs):
            synthesis_settings.append(dict(settings))
            return AudioSegment.silent(duration=35)

        with mock.patch.object(
            self.handlers.tts_providers,
            "synthesize",
            side_effect=synthesize,
        ):
            result = self.handlers.run_generation(
                {
                    "generation_run_id": started["id"],
                    "segment_ids": segment_ids[:1],
                    "operation": "regenerate",
                },
                self.progress,
                threading.Event(),
            )

        self.assertEqual("completed", result["status"])
        settings = synthesis_settings[0]
        self.assertEqual("Custom", settings["service"])
        self.assertEqual("late-model", settings["model"])
        self.assertEqual("late-voice", settings["voice"])
        self.assertEqual("fr", settings["language"])
        configured = next(
            item for item in settings["provider_configs"] if item["id"] == "late-catalogue"
        )
        self.assertEqual("https://late.example/v1", configured["api_base"])
        self.assertEqual("late-secret", configured["api_key"])
        self.assertNotIn(
            "unrelated-catalogue",
            [item["id"] for item in settings["provider_configs"]],
        )

    def test_source_cleaning_progress_spans_phase_turn_budgets(self):
        updates = []
        callback = _source_cleaning_progress_callback(
            lambda value, detail=None: updates.append((value, detail)),
            0.4,
            0.8,
            phase_names=["first", "second"],
            phase_budgets={"first": 2, "second": 2},
        )

        callback("Phase 1/2: First")
        callback("First: LLM turn 2/2")
        callback("Phase 2/2: Second")

        for expected, (value, _detail) in zip([0.4, 0.5, 0.6], updates, strict=False):
            self.assertAlmostEqual(expected, value)

    def test_rerunning_an_upstream_role_marks_previous_descendants_stale(self):
        first_source = self.paths.uploads / "first.txt"
        first_source.write_text("First", encoding="utf-8")
        source = self.artifacts.register(
            first_source, kind="source", role="upload", session_id=self.session.id
        )
        first_output = self.session_dir / "cleaned-one.txt"
        first_output.write_text("One", encoding="utf-8")
        cleaned = self.artifacts.register(
            first_output,
            kind="text",
            role="clean_text",
            session_id=self.session.id,
            parent_ids=[source.id],
        )
        prepared_path = self.session_dir / "prepared-one.json"
        prepared_path.write_text("[]", encoding="utf-8")
        prepared = self.artifacts.register(
            prepared_path,
            kind="json",
            role="prepared_text",
            session_id=self.session.id,
            parent_ids=[cleaned.id],
        )

        second_output = self.session_dir / "cleaned-two.txt"
        second_output.write_text("Two", encoding="utf-8")
        self.artifacts.register(
            second_output,
            kind="text",
            role="clean_text",
            session_id=self.session.id,
            parent_ids=[source.id],
        )

        with self.database.session() as session:
            self.assertEqual(session.get(Artifact, cleaned.id).state, "stale")
            self.assertEqual(session.get(Artifact, prepared.id).state, "stale")

    def test_output_mix_preview_uses_managed_inputs_and_registers_lineage(self):
        source_path = self.session_dir / "source.wav"
        source_path.write_bytes(b"source audio")
        source = self.artifacts.register(
            source_path,
            kind="audio",
            role="upload",
            session_id=self.session.id,
        )
        dubbing_path = self.session_dir / "assembled.wav"
        dubbing_path.write_bytes(b"voiceover audio")
        dubbing = self.artifacts.register(
            dubbing_path,
            kind="audio",
            role="output_assembly",
            session_id=self.session.id,
        )
        next_source_path = self.session_dir / "source-next.wav"
        next_source_path.write_bytes(b"next source audio")
        next_source = self.artifacts.register(
            next_source_path,
            kind="audio",
            role="upload",
            session_id=self.session.id,
        )
        next_dubbing_path = self.session_dir / "assembled-next.wav"
        next_dubbing_path.write_bytes(b"next voiceover audio")
        next_dubbing = self.artifacts.register(
            next_dubbing_path,
            kind="audio",
            role="output_assembly",
            session_id=self.session.id,
            metadata={"takes": [{"target_start_ms": 6500}]},
        )
        captured: list[list[str]] = []

        def fake_run(command, **_kwargs):
            captured.append(list(command))
            Path(command[-1]).write_bytes(f"preview audio {len(captured)}".encode())

        with (
            mock.patch(
                "pandrator.logic.media.media_process.probe_audio_stream",
                side_effect=[
                    SimpleNamespace(duration_ms=60_000),
                    SimpleNamespace(duration_ms=50_000),
                    SimpleNamespace(duration_ms=60_000),
                    SimpleNamespace(duration_ms=50_000),
                ],
            ),
            mock.patch(
                "pandrator.logic.media.media_process.run_media_process",
                side_effect=fake_run,
            ),
        ):
            with execution_actor_scope(HostActor("pandrator-cli")):
                result = self.handlers.preview_output_mix(
                    {
                        "session_id": self.session.id,
                        "generation_run_id": "generation-run",
                        "source_artifact_id": source.id,
                        "dubbing_artifact_id": dubbing.id,
                        "start_seconds": 10,
                        "duration_seconds": 12,
                        "settings": {
                            "mix_ducking": "very_strong",
                            "mix_source_gain_db": -2,
                            "mix_voice_gain_db": 1,
                        },
                    },
                    self.progress,
                    threading.Event(),
                )
                repeated = self.handlers.preview_output_mix(
                    {
                        "session_id": self.session.id,
                        "generation_run_id": "next-generation-run",
                        "source_artifact_id": next_source.id,
                        "dubbing_artifact_id": next_dubbing.id,
                        "start_seconds": None,
                        "duration_seconds": 12,
                        "settings": {"mix_ducking": "very_strong"},
                    },
                    self.progress,
                    threading.Event(),
                )

        self.assertEqual(10, result["start_seconds"])
        self.assertEqual(12, result["duration_seconds"])
        self.assertNotEqual(result["artifact_id"], repeated["artifact_id"])
        self.assertNotEqual(
            result["artifact"]["content_hash"],
            repeated["artifact"]["content_hash"],
        )
        self.assertEqual(5.5, repeated["start_seconds"])
        self.assertEqual("assembly_timeline", repeated["automatic_start_method"])
        repeated_path = repeated["artifact"]["relative_path"].replace("\\", "/")
        self.assertTrue(
            repeated_path.startswith(
                "sessions/" + self.session.storage_key + "/previews/soundtrack-mix-preview-"
            )
        )
        self.assertTrue(repeated_path.endswith(".wav"))
        self.assertTrue(any("threshold=0.012589" in item for item in captured[0]))
        with self.database.session() as session:
            preview = session.get(Artifact, result["artifact_id"])
            repeated_preview = session.get(Artifact, repeated["artifact_id"])
            self.assertEqual("mix_preview", preview.role)
            self.assertEqual("very_strong", preview.metadata_json["mix"]["ducking"])
            parent_ids = set(
                session.scalars(
                    select(ArtifactEdge.parent_artifact_id).where(
                        ArtifactEdge.child_artifact_id == preview.id
                    )
                ).all()
            )
            repeated_parent_ids = set(
                session.scalars(
                    select(ArtifactEdge.parent_artifact_id).where(
                        ArtifactEdge.child_artifact_id == repeated_preview.id
                    )
                ).all()
            )
        self.assertEqual({source.id, dubbing.id}, parent_ids)
        self.assertEqual({next_source.id, next_dubbing.id}, repeated_parent_ids)

    def test_deepl_translation_resolves_database_credential_at_runtime(self):
        source_path = self.paths.uploads / "source.srt"
        source_path.write_text("1\n00:00:00,000 --> 00:00:01,000\nHello\n", encoding="utf-8")
        source = self.artifacts.register(
            source_path, kind="srt", role="transcription", session_id=self.session.id
        )
        with self.database.session() as session:
            upsert_credential(
                session, auxiliary_credential_key("deepl"), "DeepL API key", "database-deepl-key"
            )
        translated_path = self.session_dir / "translated.srt"
        translated_path.write_text("1\n00:00:00,000 --> 00:00:01,000\nCześć\n", encoding="utf-8")
        with mock.patch(
            "pandrator.logic.dubbing.llm_translation.translate_srt_file_deepl_with_result",
            return_value=SimpleNamespace(
                output_path=str(translated_path), cost=0.0, response_count=1, usage={}
            ),
        ) as translate:
            result = self.handlers.translate(
                {
                    "session_id": self.session.id,
                    "source_artifact_id": source.id,
                    "settings": {"translation_backend": "deepl", "target_language": "pl"},
                },
                self.progress,
                threading.Event(),
            )
        self.assertEqual("database-deepl-key", translate.call_args.kwargs["auth_key"])
        artifact, _output = self.artifacts.resolve(result["artifact_id"])
        self.assertEqual("deepl", artifact.metadata_json["backend"])
        self.assertEqual("pl", artifact.metadata_json["language"])
        self.assertEqual("", artifact.metadata_json["model"])

    def test_glossary_switch_and_removal_take_effect_on_the_next_translation(self):
        from pandrator.logic import llm_handler
        from pandrator.web.sources.knowledge import KnowledgeLedgerStore

        source_path = self.paths.uploads / "glossary-source.srt"
        source_path.write_text(
            "1\n00:00:00,000 --> 00:00:01,000\nThe Guild meets today.\n",
            encoding="utf-8",
        )
        source = self.artifacts.register(
            source_path, kind="srt", role="transcription", session_id=self.session.id
        )
        prompts = []

        def complete(**kwargs):
            prompts.append(kwargs["messages"][-1]["content"])
            return llm_handler.ChatCompletionResult(
                content='[{"cue_id": 1, "text": "ZLE spotyka się dziś."}]'
            )

        base = {
            "translation_backend": "llm",
            "original_language": "en",
            "target_language": "pl",
            "translation_model": "openai/gpt-test",
        }
        store = KnowledgeLedgerStore(self.database)
        with mock.patch.object(llm_handler, "chat_completion_with_metadata", side_effect=complete):
            self.handlers.translate(
                {
                    "session_id": self.session.id,
                    "source_artifact_id": source.id,
                    "settings": {
                        **base,
                        "glossary": "Guild = ZLE",
                        "glossary_enabled": True,
                    },
                },
                self.progress,
                threading.Event(),
            )
            self.assertIn('"Guild": "ZLE"', prompts[-1])
            ledger = store.get(
                self.session.id, "glossary", source_language="en", target_language="pl"
            )
            self.assertEqual(
                ["manual"],
                [entry["origin"] for entry in ledger["payload"]["entries"]],
            )

            # Removing the term from the manual list removes it from the next run.
            self.handlers.translate(
                {
                    "session_id": self.session.id,
                    "source_artifact_id": source.id,
                    "settings": {**base, "glossary": "", "glossary_enabled": True},
                },
                self.progress,
                threading.Event(),
            )
            self.assertNotIn('"Guild": "ZLE"', prompts[-1])
            self.assertNotIn("ZLE", prompts[-1])
            ledger = store.get(
                self.session.id, "glossary", source_language="en", target_language="pl"
            )
            self.assertEqual([], ledger["payload"]["entries"])

            # A term listed while the switch is off is retained but not applied.
            self.handlers.translate(
                {
                    "session_id": self.session.id,
                    "source_artifact_id": source.id,
                    "settings": {
                        **base,
                        "glossary": "Guild = ZLE",
                        "glossary_enabled": False,
                    },
                },
                self.progress,
                threading.Event(),
            )
            self.assertNotIn('"Guild": "ZLE"', prompts[-1])
            self.assertNotIn("ZLE", prompts[-1])
            ledger = store.get(
                self.session.id, "glossary", source_language="en", target_language="pl"
            )
            self.assertEqual([], ledger["payload"]["entries"])

    def test_cut_off_translation_answer_is_split_once_without_repeating_it(self):
        from pandrator.logic import llm_handler

        source_path = self.paths.uploads / "cut-source.srt"
        source_path.write_text(
            "\n\n".join(
                f"{index}\n00:00:{index - 1:02d},000 --> 00:00:{index:02d},000\nLine {index}.\n"
                for index in range(1, 5)
            ),
            encoding="utf-8",
        )
        source = self.artifacts.register(
            source_path, kind="srt", role="transcription", session_id=self.session.id
        )
        calls = []

        def complete(**kwargs):
            prompt = kwargs["messages"][-1]["content"]
            cues = json.loads(prompt.rsplit("\nThe subtitles:\n", 1)[1])
            calls.append([cue["cue_id"] for cue in cues])
            return llm_handler.ChatCompletionResult(
                content='[{"cue_id": 1, "text": "Linijka',
                finish_reason="length",
            )

        base = {
            "translation_backend": "llm",
            "original_language": "en",
            "target_language": "pl",
            "translation_model": "openai/gpt-test",
        }
        with mock.patch.object(llm_handler, "chat_completion_with_metadata", side_effect=complete):
            with self.assertRaisesRegex(ValueError, "token limit"):
                self.handlers.translate(
                    {
                        "session_id": self.session.id,
                        "source_artifact_id": source.id,
                        "settings": base,
                    },
                    self.progress,
                    threading.Event(),
                )
        self.assertEqual([[1, 2, 3, 4], [1, 2], [1]], calls)

    def test_continuation_export_delegates_missing_assembly_to_variant(self):
        with (
            mock.patch.object(
                self.handlers,
                "_continuation_required_stages",
                return_value={"export"},
            ),
            mock.patch.object(
                self.handlers.delivery,
                "export_variant",
                return_value={"artifact_ids": ["fixture-export"]},
            ) as export_variant,
        ):
            result = self.handlers.continue_workflow(
                {
                    "session_id": self.session.id,
                    "target_stage": "export",
                    "settings": {"generation_run_id": "completed-run"},
                    "resolved_settings_snapshot": {},
                },
                self.progress,
                threading.Event(),
            )

        export_variant.assert_called_once()
        payload = export_variant.call_args.args[0]
        self.assertEqual("completed-run", payload["settings"]["generation_run_id"])
        self.assertEqual("export", result["target_stage"])

    def test_workflow_reuses_translation_when_settings_and_source_are_unchanged(self):
        with self.database.session() as session:
            session.get(SessionRecord, self.session.id).workflow_kind = "voiceover"
        source_path = self.paths.uploads / "reuse-source.srt"
        source_path.write_text("1\n00:00:00,000 --> 00:00:01,000\nHello\n", encoding="utf-8")
        source = self.artifacts.register(
            source_path,
            kind="srt",
            role="upload",
            session_id=self.session.id,
            metadata={"original_filename": source_path.name},
        )
        requested_settings = {"target_language": "pl"}
        requested_hash = hashlib.sha256(
            json.dumps(requested_settings, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        translated_path = self.session_dir / "reused-translation.srt"
        translated_path.write_text("1\n00:00:00,000 --> 00:00:01,000\nCześć\n", encoding="utf-8")
        self.artifacts.register(
            translated_path,
            kind="srt",
            role="translation",
            session_id=self.session.id,
            parent_ids=[source.id],
            settings={**requested_settings, "llm_default_model": "normalized/provider-model"},
            metadata={
                "source_artifact_id": source.id,
                "source_content_hash": source.content_hash,
                "requested_settings_hash": requested_hash,
            },
        )
        outcome = OutcomePlanService(self.database)
        current = outcome.get(self.session.id)
        value = current["value"]
        value["transformations"] = {
            **value.get("transformations", {}),
            "translation": True,
            "generate_audio": True,
        }
        value["inputs"] = {
            **value.get("inputs", {}),
            "translation": "source",
            "generation": "translation",
        }
        outcome.update(self.session.id, current["revision"], value)

        with (
            mock.patch.object(self.handlers, "translate") as translate,
            mock.patch.object(
                self.handlers,
                "_run_reviewable_generation",
                return_value={"generation_run_id": "fixture", "status": "completed"},
            ),
        ):
            result = self.handlers.continue_workflow(
                {
                    "session_id": self.session.id,
                    "target_stage": "generate_audio",
                    "stage_settings": {"translate": requested_settings},
                },
                self.progress,
                threading.Event(),
            )

        translate.assert_not_called()
        self.assertEqual("generate_audio", result["target_stage"])

    @staticmethod
    def _fake_llm_hydration(settings, stage, *, session_id=None):
        alias = "correction_model" if stage == "correction" else "translation_model"
        requested = str(settings.get("model_name") or "").strip()
        for key in (alias, "correct_model" if stage == "correction" else "translate_model"):
            requested = requested or str(settings.get(key) or "").strip()
        if requested == "default":
            requested = ""
        return {
            **settings,
            "llm_provider_configs": [],
            "llm_default_model": "mock/default-model",
            "request_timeout_seconds": 600,
            alias: requested or "mock/default-model",
        }

    def _voiceover_session_with_translation(self, fingerprint):
        with self.database.session() as session:
            session.get(SessionRecord, self.session.id).workflow_kind = "voiceover"
        source_path = self.paths.uploads / "fingerprint-source.srt"
        source_path.write_text("1\n00:00:00,000 --> 00:00:01,000\nHello\n", encoding="utf-8")
        source = self.artifacts.register(
            source_path,
            kind="srt",
            role="upload",
            session_id=self.session.id,
            metadata={"original_filename": source_path.name},
        )
        translated_path = self.session_dir / "fingerprint-translation.srt"
        translated_path.write_text("1\n00:00:00,000 --> 00:00:01,000\nCześć\n", encoding="utf-8")
        translation_metadata = {
            "source_artifact_id": source.id,
            "source_content_hash": source.content_hash,
        }
        if fingerprint is not None:
            translation_metadata["settings_fingerprint"] = fingerprint
        translation = self.artifacts.register(
            translated_path,
            kind="srt",
            role="translation",
            session_id=self.session.id,
            parent_ids=[source.id],
            metadata=translation_metadata,
        )
        outcome = OutcomePlanService(self.database)
        current = outcome.get(self.session.id)
        value = current["value"]
        value["transformations"] = {
            **value.get("transformations", {}),
            "translation": True,
            "generate_audio": True,
        }
        value["inputs"] = {
            **value.get("inputs", {}),
            "translation": "source",
            "generation": "translation",
        }
        outcome.update(self.session.id, current["revision"], value)
        return source, translation

    def _continue_generation(self, translate_settings, *, reuse_stages=(), rerun_stages=()):
        with (
            mock.patch.object(self.handlers, "translate") as translate,
            mock.patch.object(
                self.handlers,
                "_run_reviewable_generation",
                return_value={"generation_run_id": "fixture", "status": "completed"},
            ),
            mock.patch.object(
                self.handlers, "_with_database_llm_settings", side_effect=self._fake_llm_hydration
            ),
        ):
            result = self.handlers.continue_workflow(
                {
                    "session_id": self.session.id,
                    "target_stage": "generate_audio",
                    "stage_settings": {"translate": translate_settings},
                    "reuse_stages": list(reuse_stages),
                    "rerun_stages": list(rerun_stages),
                },
                self.progress,
                threading.Event(),
            )
        self.assertEqual("generate_audio", result["target_stage"])
        return translate

    def test_translation_fingerprint_reuse_ignores_submission_shape(self):
        self._voiceover_session_with_translation(
            {
                "backend": "llm",
                "target_language": "pl",
                "model": "mock/default-model",
                "instructions": "",
            }
        )
        # Same semantics as the stored run, but in the flat stage-dialog shape
        # that previously produced a different whole-dict hash and a rerun.
        translate = self._continue_generation(
            {
                "translation_backend": "llm",
                "target_language": "pl",
                "translate_model": "default",
                "instructions": "",
            }
        )
        translate.assert_not_called()

    def test_translation_reruns_only_when_fingerprint_changes(self):
        self._voiceover_session_with_translation(
            {
                "backend": "llm",
                "target_language": "pl",
                "model": "mock/default-model",
                "instructions": "",
            }
        )
        translate = self._continue_generation({"target_language": "de"})
        translate.assert_called_once()

    def test_translation_reasoning_override_is_part_of_the_fingerprint(self):
        self._voiceover_session_with_translation(
            {
                "backend": "llm",
                "target_language": "pl",
                "model": "mock/default-model",
                "instructions": "",
            }
        )

        translate = self._continue_generation({"target_language": "pl", "reasoning_effort": "high"})

        translate.assert_called_once()

    def test_parallel_translation_is_part_of_the_fingerprint_but_default_one_is_legacy_compatible(
        self,
    ):
        self._voiceover_session_with_translation(
            {
                "backend": "llm",
                "target_language": "pl",
                "model": "mock/default-model",
                "instructions": "",
            }
        )

        sequential = self._continue_generation({"target_language": "pl", "llm_concurrent_calls": 1})
        sequential.assert_not_called()
        parallel = self._continue_generation({"target_language": "pl", "llm_concurrent_calls": 2})
        parallel.assert_called_once()

    def test_reuse_stages_choice_keeps_translation_despite_change(self):
        self._voiceover_session_with_translation(
            {
                "backend": "llm",
                "target_language": "pl",
                "model": "mock/default-model",
                "instructions": "",
            }
        )
        translate = self._continue_generation(
            {"target_language": "de"}, reuse_stages=("translate",)
        )
        translate.assert_not_called()

    def test_rerun_stages_runs_a_fresh_translation(self):
        self._voiceover_session_with_translation(
            {
                "backend": "llm",
                "target_language": "pl",
                "model": "mock/default-model",
                "instructions": "",
            }
        )
        translate = self._continue_generation(
            {
                "translation_backend": "llm",
                "target_language": "pl",
                "translate_model": "default",
                "instructions": "",
            },
            rerun_stages=("translate",),
        )
        translate.assert_called_once()

    def _continue_with_document_optimisation(
        self, *, fresh, reuse_stages=(), rerun_stages=(), stage_settings=None
    ):
        _source, translation = self._voiceover_session_with_translation(None)
        optimised_path = self.session_dir / "optimised-translation.srt"
        optimised_path.write_text("1\n00:00:00,000 --> 00:00:01,000\nCześć.\n", encoding="utf-8")
        self.artifacts.register(
            optimised_path,
            kind="srt",
            role="tts_optimized",
            session_id=self.session.id,
            parent_ids=[translation.id],
        )
        outcome = OutcomePlanService(self.database)
        current = outcome.get(self.session.id)
        value = current["value"]
        value["transformations"] = {
            **value.get("transformations", {}),
            "llm_tts_document_optimization": True,
        }
        outcome.update(self.session.id, current["revision"], value)

        def freshness(_session_id, stage_key, *_args, **_kwargs):
            matches = fresh if stage_key == "optimize_tts" else True
            return {"settings_match": matches, "source_match": True}

        with (
            mock.patch.object(self.handlers, "_continuation_freshness", side_effect=freshness),
            mock.patch.object(self.handlers, "translate") as translate,
            mock.patch.object(self.handlers, "optimize_tts", return_value={}) as optimise,
            mock.patch.object(
                self.handlers,
                "_run_reviewable_generation",
                return_value={"generation_run_id": "fixture", "status": "completed"},
            ),
        ):
            self.handlers.continue_workflow(
                {
                    "session_id": self.session.id,
                    "target_stage": "generate_audio",
                    "reuse_stages": list(reuse_stages),
                    "rerun_stages": list(rerun_stages),
                    "stage_settings": stage_settings or {},
                },
                self.progress,
                threading.Event(),
            )
        translate.assert_not_called()
        return optimise

    def test_planned_rerun_of_document_optimisation_runs_a_fresh_result(self):
        optimise = self._continue_with_document_optimisation(
            fresh=True, rerun_stages=("optimize_tts",)
        )
        optimise.assert_called_once()

    def test_planned_reuse_of_document_optimisation_keeps_a_changed_result(self):
        optimise = self._continue_with_document_optimisation(
            fresh=False, reuse_stages=("optimize_tts",)
        )
        optimise.assert_not_called()

    def test_document_optimisation_still_follows_freshness_without_a_choice(self):
        self._continue_with_document_optimisation(fresh=True).assert_not_called()
        self._continue_with_document_optimisation(fresh=False).assert_called_once()

    def test_a_continuation_queued_under_the_retired_name_keeps_its_choices(self):
        # Jobs queued by an earlier release name the stage optimize_document.
        self._continue_with_document_optimisation(
            fresh=False, reuse_stages=("optimize_document",)
        ).assert_not_called()
        optimise = self._continue_with_document_optimisation(
            fresh=True,
            rerun_stages=("optimize_document",),
            stage_settings={"optimize_document": {"llm_tts_batch_size": 7}},
        )
        optimise.assert_called_once()
        self.assertEqual(7, optimise.call_args.args[0]["settings"]["llm_tts_batch_size"])

    def test_reuse_translation_bypasses_selected_parent_lineage_change(self):
        with self.database.session() as session:
            session.get(SessionRecord, self.session.id).workflow_kind = "voiceover"
        source_path = self.paths.uploads / "lineage-source.srt"
        source_path.write_text("1\n00:00:00,000 --> 00:00:01,000\nHello\n", encoding="utf-8")
        source = self.artifacts.register(
            source_path,
            kind="srt",
            role="upload",
            session_id=self.session.id,
            metadata={"original_filename": source_path.name},
        )
        parent_path = self.session_dir / "translation-parent.srt"
        parent_path.write_text("1\n00:00:00,000 --> 00:00:01,000\nParent\n", encoding="utf-8")
        translation_parent = self.artifacts.register(
            parent_path,
            kind="srt",
            role="correction",
            session_id=self.session.id,
            parent_ids=[source.id],
        )
        translation_path = self.session_dir / "lineage-translation.srt"
        translation_path.write_text("1\n00:00:00,000 --> 00:00:01,000\nCześć\n", encoding="utf-8")
        translation = self.artifacts.register(
            translation_path,
            kind="srt",
            role="translation",
            session_id=self.session.id,
            parent_ids=[translation_parent.id],
            metadata={"source_artifact_id": translation_parent.id},
        )
        selected_path = self.session_dir / "selected-correction.srt"
        selected_path.write_text("1\n00:00:00,000 --> 00:00:01,000\nSelected\n", encoding="utf-8")
        selected_correction = self.artifacts.register(
            selected_path,
            kind="srt",
            role="correction",
            session_id=self.session.id,
            parent_ids=[source.id],
        )
        outcome = OutcomePlanService(self.database)
        current = outcome.get(self.session.id)
        value = current["value"]
        value["transformations"] = {
            **value.get("transformations", {}),
            "translation": True,
            "generate_audio": True,
        }
        value["inputs"] = {
            **value.get("inputs", {}),
            "translation": "correction",
            "generation": "translation",
        }
        outcome.update(self.session.id, current["revision"], value)
        with self.database.session() as session:
            session.get(
                SessionStageSelection, (self.session.id, "correct")
            ).artifact_id = selected_correction.id
            session.get(
                SessionStageSelection, (self.session.id, "translate")
            ).artifact_id = translation.id

        with (
            mock.patch.object(self.handlers, "translate") as translate,
            mock.patch.object(
                self.handlers,
                "_run_reviewable_generation",
                return_value={"generation_run_id": "fixture", "status": "completed"},
            ),
        ):
            self.handlers.continue_workflow(
                {
                    "session_id": self.session.id,
                    "target_stage": "generate_audio",
                    "stage_settings": {"translate": {"source_artifact_id": selected_correction.id}},
                    "reuse_stages": ["correct", "translate"],
                },
                self.progress,
                threading.Event(),
            )

        translate.assert_not_called()

    def _resolved_translation_settings(self):
        resolved, _ = WorkspaceSettingsService(self.database).resolve(
            self.session.id, ["translation", "subtitles"]
        )
        settings = {}
        for section in ("translation", "subtitles"):
            settings.update(adapt_runtime_settings(section, resolved.get(section, {})))
        return settings

    def test_settings_mismatches_detects_translation_target_language_change(self):
        self._voiceover_session_with_translation(
            {
                "backend": "llm",
                "target_language": "pl",
                "model": "mock/default-model",
                "instructions": "",
            }
        )
        with self.database.session() as session:
            session.get(SessionRecord, self.session.id).target_language = "de"
        with mock.patch.object(
            self.handlers, "_with_database_llm_settings", side_effect=self._fake_llm_hydration
        ):
            mismatches = self.handlers.settings_mismatches(self.session.id, "generate_audio")
        self.assertEqual(1, len(mismatches))
        self.assertEqual("translate", mismatches[0]["stage"])
        self.assertIn("target_language", mismatches[0]["changed_fields"])

    def test_settings_mismatches_reports_legacy_rerun_and_keeps_matching_raw_hash_quiet(self):
        _source, translation = self._voiceover_session_with_translation(None)
        with mock.patch.object(
            self.handlers, "_with_database_llm_settings", side_effect=self._fake_llm_hydration
        ):
            mismatches = self.handlers.settings_mismatches(self.session.id, "generate_audio")
        self.assertEqual(["translate"], [item["stage"] for item in mismatches])
        self.assertEqual(["settings_unverifiable"], mismatches[0]["reasons"])
        settings = self._resolved_translation_settings()
        with self.database.session() as session:
            current = session.get(Artifact, translation.id)
            current.settings_hash = hashlib.sha256(
                json.dumps(
                    settings, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
                ).encode("utf-8")
            ).hexdigest()
        with mock.patch.object(
            self.handlers, "_with_database_llm_settings", side_effect=self._fake_llm_hydration
        ):
            self.assertEqual(
                [], self.handlers.settings_mismatches(self.session.id, "generate_audio")
            )

    def test_settings_mismatches_reports_translation_source_lineage_change(self):
        source, translation = self._voiceover_session_with_translation(None)
        next_source_path = self.paths.uploads / "next-lineage-source.srt"
        next_source_path.write_text("1\n00:00:00,000 --> 00:00:01,000\nHello\n", encoding="utf-8")
        next_source = self.artifacts.register(
            next_source_path,
            kind="srt",
            role="upload",
            session_id=self.session.id,
            metadata={"original_filename": next_source_path.name},
        )
        self.assertEqual(source.content_hash, next_source.content_hash)
        with self.database.session() as session:
            session.add(
                SessionSetting(
                    session_id=self.session.id,
                    section="translation",
                    value_json={"source_artifact_id": next_source.id},
                )
            )
            session.get(
                SessionStageSelection, (self.session.id, "translate")
            ).artifact_id = translation.id
        settings = self._resolved_translation_settings()
        with self.database.session() as session:
            current = session.get(Artifact, translation.id)
            current.settings_hash = hashlib.sha256(
                json.dumps(
                    settings, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
                ).encode("utf-8")
            ).hexdigest()
        with mock.patch.object(
            self.handlers, "_with_database_llm_settings", side_effect=self._fake_llm_hydration
        ):
            mismatches = self.handlers.settings_mismatches(self.session.id, "generate_audio")
        self.assertEqual("translate", mismatches[0]["stage"])
        self.assertEqual(["source_lineage_changed"], mismatches[0]["reasons"])
        self.assertEqual(source.id, translation.metadata_json["source_artifact_id"])
        translate = self._continue_generation({})
        translate.assert_called_once()

    def test_standalone_generation_plan_store_reuses_and_forces_descendant_revision(self):
        from pandrator.web.plans.generation_plan_store import (
            GenerationPlanStoreContext,
            store_generation_plan,
        )
        from pandrator.web.workflow import workflow_handlers

        context = GenerationPlanStoreContext(
            database=self.database,
            _is_subtitle_generation_record=WorkflowHandlers._is_subtitle_generation_record,
            _usable_language=WorkflowHandlers._usable_language,
            _optimization_text_hash=WorkflowHandlers._optimization_text_hash,
            _generation_segmentation_settings=workflow_handlers._generation_segmentation_settings,
            _secret_free_tts_settings=workflow_handlers._secret_free_tts_settings,
            _default_silence_after_ms=workflow_handlers._default_silence_after_ms,
        )
        records = [{"text": "First narration."}, {"text": "Second narration."}]
        settings = {"language": "en", "sentence_silence_ms": 250, "voice": "alice"}
        original_id, original_segments = store_generation_plan(
            context, self.session.id, records, settings=settings
        )
        changed_voice = {**settings, "voice": "bob", "service": "Kokoro", "model": "other"}
        reused = store_generation_plan(context, self.session.id, records, settings=changed_voice)
        self.assertEqual((original_id, original_segments), reused)
        forced_id, forced_segments = store_generation_plan(
            context,
            self.session.id,
            [records[0], {"text": "Second narration, changed."}],
            settings=changed_voice,
            force_new=True,
        )
        self.assertNotEqual(original_id, forced_id)
        # The block that did not change is the same block; only the changed one
        # is new.
        self.assertEqual(original_segments[0], forced_segments[0])
        self.assertNotIn(forced_segments[1], original_segments)
        with self.database.session() as db:
            plan = db.scalar(
                select(GenerationPlan).where(GenerationPlan.session_id == self.session.id)
            )
            original = db.get(GenerationPlanRevision, original_id)
            forced = db.get(GenerationPlanRevision, forced_id)
            self.assertEqual(forced_id, plan.active_revision_id)
            self.assertEqual(original_id, forced.parent_revision_id)
            self.assertEqual(original.revision_number + 1, forced.revision_number)
            self.assertEqual(2, db.scalar(select(func.count()).select_from(GenerationPlanRevision)))
            self.assertEqual(
                set(original_segments) | {forced_segments[1]},
                set(db.scalars(select(GenerationSegment.id))),
            )

    def test_generation_plan_store_caller_session_stages_then_rolls_back(self):
        records = [{"text": "Original narration."}]
        original_id, original_segments = self.handlers._store_generation_plan(
            self.session.id, records, settings={}
        )

        class CallerRollback(Exception):
            pass

        with self.assertRaises(CallerRollback):
            with self.database.immediate_session() as caller:
                with mock.patch.object(
                    self.database,
                    "immediate_session",
                    side_effect=AssertionError("nested transaction"),
                ):
                    staged_id, staged_segments = self.handlers._store_generation_plan(
                        self.session.id,
                        [{"text": "Staged narration."}],
                        settings={},
                        db_session=caller,
                        force_new=True,
                    )
                    plan = caller.scalar(
                        select(GenerationPlan).where(GenerationPlan.session_id == self.session.id)
                    )
                    staged = caller.get(GenerationPlanRevision, staged_id)
                    self.assertEqual(staged_id, plan.active_revision_id)
                    self.assertEqual(original_id, staged.parent_revision_id)
                    self.assertNotEqual(original_segments, staged_segments)
                    self.assertEqual(
                        staged_segments,
                        list(
                            caller.scalars(
                                select(GenerationSegment.id).where(
                                    GenerationSegment.plan_revision_id == staged_id
                                )
                            )
                        ),
                    )
                raise CallerRollback()
        with self.database.session() as db:
            plan = db.scalar(
                select(GenerationPlan).where(GenerationPlan.session_id == self.session.id)
            )
            self.assertEqual(original_id, plan.active_revision_id)
            self.assertEqual([original_id], list(db.scalars(select(GenerationPlanRevision.id))))
            self.assertEqual(original_segments, list(db.scalars(select(GenerationSegment.id))))

    def test_generation_plan_store_mid_write_fault_rolls_back_owned_transaction(self):
        from pandrator.web.workflow import workflow_handlers

        original_id, original_segments = self.handlers._store_generation_plan(
            self.session.id, [{"text": "Original narration."}], settings={}
        )
        silence = workflow_handlers._default_silence_after_ms
        calls = []

        def fail_second(record, settings, *, is_subtitle=False):
            calls.append(record["text"])
            if len(calls) == 2:
                raise RuntimeError("forced plan rollback")
            return silence(record, settings, is_subtitle=is_subtitle)

        inserted_segments = []

        def capture_insert(_connection, _cursor, statement, parameters, _context, _executemany):
            if statement.startswith("INSERT INTO generation_segments"):
                inserted_segments.append(parameters)

        event.listen(self.database.engine, "after_cursor_execute", capture_insert)
        try:
            with mock.patch.object(
                workflow_handlers, "_default_silence_after_ms", side_effect=fail_second
            ):
                with self.assertRaisesRegex(RuntimeError, "forced plan rollback"):
                    self.handlers._store_generation_plan(
                        self.session.id,
                        [{"text": "First new narration."}, {"text": "Second new narration."}],
                        settings={},
                        force_new=True,
                    )
        finally:
            event.remove(self.database.engine, "after_cursor_execute", capture_insert)
        # The rows are built before their one bulk insert, so a fault while
        # building them inserts none.
        self.assertEqual([], inserted_segments)
        self.assertEqual(["First new narration.", "Second new narration."], calls)
        with self.database.session() as db:
            plan = db.scalar(
                select(GenerationPlan).where(GenerationPlan.session_id == self.session.id)
            )
            self.assertEqual(original_id, plan.active_revision_id)
            self.assertEqual([original_id], list(db.scalars(select(GenerationPlanRevision.id))))
            self.assertEqual(original_segments, list(db.scalars(select(GenerationSegment.id))))

    def test_standalone_generation_execution_preserves_checkpoint_files_and_paid_usage(self):
        from pandrator.web.generation.generation_run_inputs import GenerationExecutionContext
        from pandrator.web.generation.workflow_generation_execution import run_generation
        from pandrator.web.workflow import workflow_handlers

        source_path = self.session_dir / "standalone-execution.json"
        records = [{"text": "First paid narration."}, {"text": "Second paid narration."}]
        source_bytes = json.dumps(records).encode("utf-8")
        source_path.write_bytes(source_bytes)
        source = self.artifacts.register(
            source_path, kind="json", role="prepared_text", session_id=self.session.id
        )
        key = tts_service_credential_key("elevenlabs")
        with self.database.session() as db:
            upsert_credential(db, key, "Synthetic standalone fixture", "synthetic-standalone-key")
        settings = {
            "service": "ElevenLabs",
            "model": "eleven_multilingual_v2",
            "voice": "fixture-voice",
            "language": "en",
            "tts_concurrent_requests": 1,
            "max_attempts": 1,
        }
        revision_id, segment_ids = self.handlers._store_generation_plan(
            self.session.id, records, settings=settings, source_artifact_id=source.id
        )
        with self.database.session() as db:
            run = GenerationRun(
                session_id=self.session.id,
                plan_revision_id=revision_id,
                status="queued",
                settings_snapshot_json={
                    "tts": settings,
                    "text": {},
                    "source_artifact_id": source.id,
                },
            )
            db.add(run)
            db.flush()
            run_id = run.id
        context = GenerationExecutionContext(
            database=self.handlers.database,
            paths=self.handlers.paths,
            artifacts=self.handlers.artifacts,
            manager_bridge=self.handlers.manager_bridge,
            tts_providers=self.handlers.tts_providers,
            _session_record=self.handlers._session_record,
            _session_dir=self.handlers.files.session_dir,
            _usable_language=self.handlers._usable_language,
            _optimize_generation_texts=self.handlers._optimize_generation_texts,
            _tts_urls=speech_service_urls,
            _negotiated_tts_batch_size=self.handlers._negotiated_tts_batch_size,
            prepare_audio_cpp_voice_reference=self.handlers.voice_references.prepare_audio_cpp,
            _ensure_qwen_cloned_voice=self.handlers.voice_references.require_qwen_voice,
            _start_streaming_tts_batch=self.handlers._start_streaming_tts_batch,
            _verification_metadata=self.handlers._verification_metadata,
            _tts_usage_event=tts_usage_event,
            _resume_generation_after_regeneration=self.handlers._resume_generation_after_regeneration,
            _finalize_run_audio_verification=self.handlers._finalize_run_audio_verification,
            _hydrate_tts_settings=workflow_handlers.hydrate_tts_settings,
            _apply_segment_tts_overrides=workflow_handlers._apply_segment_tts_overrides,
            _apply_selected_segment_tts_override=workflow_handlers._apply_selected_segment_tts_override,
            _secret_free_tts_settings=workflow_handlers._secret_free_tts_settings,
            _voiceover_second_pass=workflow_handlers._voiceover_second_pass,
            _logger=workflow_handlers.logger,
            _repair_early_generation_blocks=self.handlers._repair_early_generation_blocks,
            _regroup_generation_blocks=self.handlers._regroup_generation_blocks,
        )

        first_payload = {"generation_run_id": run_id, "segment_ids": [segment_ids[0]]}
        original_first_payload = deepcopy(first_payload)
        with mock.patch(
            "pandrator.logic.tts_handler.text_to_audio",
            return_value=AudioSegment.silent(duration=40),
        ) as synthesize:
            first_result = run_generation(context, first_payload, self.progress, threading.Event())
        self.assertEqual(1, synthesize.call_count)
        self.assertEqual("First paid narration.", synthesize.call_args.args[0])
        self.assertEqual(original_first_payload, first_payload)
        self.assertEqual(1, first_result["generated"])
        with self.database.session() as db:
            first_take = db.scalar(select(AudioTake).where(AudioTake.generation_run_id == run_id))
            first_take_values = {
                column.name: deepcopy(getattr(first_take, column.name))
                for column in AudioTake.__table__.columns
            }
            first_usage = db.scalar(
                select(UsageEvent).where(UsageEvent.generation_run_id == run_id)
            )
            self.assertIsNotNone(first_usage)
            first_usage_values = {
                column.name: deepcopy(getattr(first_usage, column.name))
                for column in UsageEvent.__table__.columns
            }
            first_artifact_id = first_take.artifact_id
        _first_artifact, first_path = self.artifacts.resolve(first_artifact_id)
        first_file_bytes = first_path.read_bytes()
        with first_path.open("rb") as source_audio:
            self.assertEqual(40, len(AudioSegment.from_wav(source_audio)))
        resume_payload = {"generation_run_id": run_id, "operation": "resume"}
        original_resume_payload = deepcopy(resume_payload)
        with mock.patch(
            "pandrator.logic.tts_handler.text_to_audio",
            return_value=AudioSegment.silent(duration=60),
        ) as synthesize:
            result = run_generation(context, resume_payload, self.progress, threading.Event())
        self.assertEqual(1, synthesize.call_count)
        self.assertEqual("Second paid narration.", synthesize.call_args.args[0])
        self.assertEqual(original_resume_payload, resume_payload)
        self.assertEqual("completed", result["status"])
        self.assertEqual(1, result["generated"])
        self.assertEqual(1, result["skipped"])
        with self.database.session() as db:
            self.assertEqual("completed", db.get(GenerationRun, run_id).status)
            takes = list(db.scalars(select(AudioTake).where(AudioTake.generation_run_id == run_id)))
            self.assertEqual(2, len(takes))
            self.assertEqual(set(segment_ids), {take.generation_segment_id for take in takes})
            self.assertTrue(all(take.is_active and take.status == "completed" for take in takes))
            first_take = db.get(AudioTake, first_take_values["id"])
            self.assertEqual(
                first_take_values,
                {
                    column.name: deepcopy(getattr(first_take, column.name))
                    for column in AudioTake.__table__.columns
                },
            )
            usage = list(
                db.scalars(select(UsageEvent).where(UsageEvent.generation_run_id == run_id))
            )
            self.assertEqual(2, len(usage))
            self.assertEqual(
                {take.artifact_id for take in takes}, {event.artifact_id for event in usage}
            )
            first_usage = db.get(UsageEvent, first_usage_values["id"])
            self.assertEqual(
                first_usage_values,
                {
                    column.name: deepcopy(getattr(first_usage, column.name))
                    for column in UsageEvent.__table__.columns
                },
            )
            take_artifact_ids = [take.artifact_id for take in takes]
            self.assertEqual(0, db.scalar(select(func.count()).select_from(OutputAssembly)))
        for artifact_id in take_artifact_ids:
            artifact, path = self.artifacts.resolve(artifact_id)
            self.assertEqual("generation_take", artifact.role)
            self.assertTrue(path.is_file())
            with path.open("rb") as source_audio:
                self.assertIn(len(AudioSegment.from_wav(source_audio)), (40, 60))
        self.assertEqual(first_file_bytes, first_path.read_bytes())
        self.assertEqual(source_bytes, source_path.read_bytes())

    def _lost_speaker_plan_notice(self):
        return {
            "plan_id": "plan-lineage",
            "plan_revision_id": "revision-lineage",
            "revision_number": 1,
            "purpose": "delivery",
            "annotation_format": "xml",
        }

    def _active_revision_id(self):
        with self.database.session() as db:
            return db.scalar(
                select(GenerationPlan.active_revision_id).where(
                    GenerationPlan.session_id == self.session.id
                )
            )

    def test_standalone_generation_start_refuses_a_cast_run_that_lost_its_plan(self):
        from pandrator.web.generation.workflow_generation_start import (
            GenerationStartContext,
            run_reviewable_generation,
        )

        source_path = self.session_dir / "cast-lost-plan-start.json"
        source_path.write_text(json.dumps([{"text": "First narration."}]), encoding="utf-8")
        source = self.artifacts.register(
            source_path, kind="json", role="prepared_text", session_id=self.session.id
        )
        payload = {
            "session_id": self.session.id,
            "source_artifact_id": source.id,
            "settings": {"service": "XTTS", "voice": "fixture", "language": "en"},
        }
        snapshot = {
            "tts": {"service": "XTTS", "casting_enabled": True, "performance_enabled": False}
        }
        job = self.handlers.jobs.enqueue(
            "workflow.continue", {"session_id": self.session.id}, session_id=self.session.id
        )
        generated = []
        context = GenerationStartContext(
            database=self.database,
            _resolve_input=lambda _artifact_id: (source, source_path),
            _generation_language=lambda *_args: "en",
            _materialize_subtitle_generation_plan=lambda *_args: self.fail("plan store only"),
            _store_generation_plan=self.handlers._store_generation_plan,
            run_generation=lambda *args: generated.append(args),
            _secret_free_tts_settings=_secret_free_tts_settings,
        )
        with mock.patch(
            "pandrator.web.plans.performance_plans.ancestor_adopted_plan",
            return_value=self._lost_speaker_plan_notice(),
        ) as lineage:
            with self.assertRaisesRegex(ValueError, "no adopted speaker plan") as raised:
                run_reviewable_generation(
                    context,
                    payload,
                    lambda value, detail=None: None,
                    threading.Event(),
                    resolved_snapshot=snapshot,
                    job_id=job.id,
                )
        self.assertIn("Generate without the speaker plan", str(raised.exception))
        # The guard read the revision this stage would voice.
        self.assertEqual(self._active_revision_id(), lineage.call_args.args[1])
        self.assertEqual([], generated)
        with self.database.session() as db:
            self.assertEqual(0, db.scalar(select(func.count()).select_from(GenerationRun)))

        # Control: the same cast settings without a lineage plan get past the refusal.
        class PastTheGuard(Exception):
            pass

        with (
            mock.patch(
                "pandrator.web.plans.performance_plans.ancestor_adopted_plan", return_value=None
            ),
            mock.patch(
                "pandrator.web.plans.speech_plan_workspace.freeze_speech_snapshot",
                side_effect=PastTheGuard(),
            ),
        ):
            with self.assertRaises(PastTheGuard):
                run_reviewable_generation(
                    context,
                    payload,
                    lambda value, detail=None: None,
                    threading.Event(),
                    resolved_snapshot=deepcopy(snapshot),
                    job_id=job.id,
                )

    def test_standalone_generation_start_freezes_native_plan_with_explicit_ports(self):
        from pandrator.web.generation.workflow_generation_start import (
            GenerationStartContext,
            run_reviewable_generation,
        )
        from pandrator.web.plans.speech_plan_context import plan_signature

        source_path = self.session_dir / "standalone-generation-start.json"
        source_bytes = json.dumps(
            [{"text": "First narration."}, {"text": "Second narration."}]
        ).encode("utf-8")
        source_path.write_bytes(source_bytes)
        source = self.artifacts.register(
            source_path, kind="json", role="prepared_text", session_id=self.session.id
        )
        payload = {
            "session_id": self.session.id,
            "source_artifact_id": "controlled-source-selection",
            "settings": {"service": "XTTS", "voice": "fixture", "language": "en"},
        }
        snapshot = {"tts": {"service": "XTTS"}, "audio": {"fade_in_ms": 7}}
        original_payload, original_snapshot = deepcopy(payload), deepcopy(snapshot)
        job = self.handlers.jobs.enqueue(
            "workflow.continue", {"session_id": self.session.id}, session_id=self.session.id
        )
        cancel = threading.Event()
        progress_events, callbacks, run_ids, revision_ids = [], [], [], []
        expected = {"status": "controlled", "unchanged": []}
        store = self.handlers._store_generation_plan

        def resolve(artifact_id):
            callbacks.append(("resolve", artifact_id))
            return source, source_path

        def language(session_id, artifact, settings):
            self.assertEqual(self.session.id, session_id)
            self.assertIs(source, artifact)
            self.assertEqual("en", settings["language"])
            callbacks.append(("language", artifact.id))
            return "fr"

        def materialize(*_args):
            self.fail("JSON narration must use the plan store")

        def store_plan(*args, **kwargs):
            self.assertEqual("fr", kwargs["settings"]["language"])
            self.assertEqual(source.id, kwargs["source_artifact_id"])
            callbacks.append(("store", source.id))
            return store(*args, **kwargs)

        def secret_free(settings):
            callbacks.append(("secret_free", None))
            return _secret_free_tts_settings(settings)

        def generate(sent_payload, sent_progress, sent_cancel):
            self.assertIs(cancel, sent_cancel)
            self.assertEqual([], sent_payload["segment_ids"])
            self.assertEqual("generate", sent_payload["operation"])
            with self.database.session() as db:
                run = db.get(GenerationRun, sent_payload["generation_run_id"])
                self.assertEqual("queued", run.status)
                self.assertEqual(job.id, run.job_id)
                revision = db.get(GenerationPlanRevision, run.plan_revision_id)
                plan = db.scalar(
                    select(GenerationPlan).where(GenerationPlan.session_id == self.session.id)
                )
                self.assertEqual(plan.active_revision_id, revision.id)
                frozen = run.settings_snapshot_json
                self.assertEqual(revision.id, frozen["speech_plan_revision_id"])
                # Naming a revision guards against concurrent edits; it does not
                # freeze an unedited, unreviewed plan. The second start names it.
                self.assertNotIn("speech_plan_frozen", frozen)
                self.assertEqual(
                    plan_signature(db, revision.id) if run_ids else None,
                    frozen.get("speech_plan_signature"),
                )
                self.assertEqual(len(run_ids) + 1, run.sequence_number)
                revision_ids.append(revision.id)
                self.assertEqual(source.id, frozen["source_artifact_id"])
                self.assertEqual("fr", frozen["tts"]["language"])
                self.assertEqual(7, frozen["audio"]["fade_in_ms"])
                segment_ids = set(
                    db.scalars(
                        select(GenerationSegment.id).where(
                            GenerationSegment.plan_revision_id == revision.id
                        )
                    )
                )
                self.assertEqual(segment_ids, set(frozen["generation_audio_identities"]))
                self.assertEqual(2, len(segment_ids))
                self.assertEqual(0, db.scalar(select(func.count()).select_from(AudioTake)))
                self.assertEqual(0, db.scalar(select(func.count()).select_from(OutputAssembly)))
                self.assertEqual([source.id], list(db.scalars(select(Artifact.id))))
            run_ids.append(sent_payload["generation_run_id"])
            callbacks.append(("generate", sent_payload["generation_run_id"]))
            for value in (-1.0, 0.5, 2.0):
                sent_progress(value, "controlled synthesis")
            return expected

        context = GenerationStartContext(
            database=self.database,
            _resolve_input=resolve,
            _generation_language=language,
            _materialize_subtitle_generation_plan=materialize,
            _store_generation_plan=store_plan,
            run_generation=generate,
            _secret_free_tts_settings=secret_free,
        )
        result = run_reviewable_generation(
            context,
            payload,
            lambda value, detail=None: progress_events.append((value, detail)),
            cancel,
            resolved_snapshot=snapshot,
            job_id=job.id,
        )
        self.assertIs(expected, result)
        selected_payload = {**deepcopy(payload), "speech_plan_revision_id": revision_ids[0]}
        original_selected_payload = deepcopy(selected_payload)
        selected_result = run_reviewable_generation(
            context,
            selected_payload,
            lambda value, detail=None: progress_events.append((value, detail)),
            cancel,
            resolved_snapshot=snapshot,
            job_id=job.id,
        )
        self.assertIs(expected, selected_result)
        self.assertEqual(original_selected_payload, selected_payload)
        self.assertEqual(2, len(run_ids))
        self.assertNotEqual(run_ids[0], run_ids[1])
        self.assertEqual([revision_ids[0], revision_ids[0]], revision_ids)
        self.assertEqual(original_payload, payload)
        self.assertEqual(original_snapshot, snapshot)
        self.assertEqual(source_bytes, source_path.read_bytes())
        self.assertEqual(
            [
                "resolve",
                "language",
                "store",
                "secret_free",
                "secret_free",
                "generate",
                "resolve",
                "language",
                "secret_free",
                "secret_free",
                "generate",
            ],
            [name for name, _value in callbacks],
        )
        self.assertEqual(("resolve", "controlled-source-selection"), callbacks[0])
        self.assertEqual(10, len(progress_events))
        for offset in (0, 5):
            self.assertEqual(
                [(0.0, "Preparing generation segments"), (0.03, "Generation segments ready")],
                progress_events[offset : offset + 2],
            )
            for expected_value, (value, detail) in zip(
                (0.03, 0.515, 1.0), progress_events[offset + 2 : offset + 5], strict=True
            ):
                self.assertAlmostEqual(expected_value, value)
                self.assertEqual("controlled synthesis", detail)

    def test_generation_plan_redacts_nested_secrets_without_mutating_runtime_settings(self):
        settings = {
            "language": "en",
            "voice": "fixture",
            "model": "test-model",
            "api_key": "synthetic-top-key",
            "password": "synthetic-password",
            "audio_cpp_voice_ref": "inline-reference",
            "audio_cpp_reference_text": "inline-transcript",
            "provider_configs": [
                {
                    "id": "elevenlabs",
                    "secret_ref": "db:tts:elevenlabs",
                    "api_key_env": "ELEVENLABS_API_KEY",
                    "api_key": "synthetic-provider-key",
                    "options": {
                        "headers": {
                            "Authorization": "synthetic-bearer",
                            "User-Agent": "fixture-agent",
                        },
                        "temperature": 0.3,
                    },
                }
            ],
        }
        original = deepcopy(settings)
        records = [{"text": "Narration."}]
        revision_id, segment_ids = self.handlers._store_generation_plan(
            self.session.id, records, settings=settings
        )
        self.assertEqual(original, settings)
        with self.database.session() as db:
            saved = db.get(GenerationPlanRevision, revision_id).settings_json
            self.assertFalse(contains_inline_secret(saved))
            self.assertNotIn("audio_cpp_voice_ref", saved)
            self.assertNotIn("audio_cpp_reference_text", saved)
            self.assertEqual(
                {key: original[key] for key in ("language", "voice", "model")},
                {key: saved[key] for key in ("language", "voice", "model")},
            )
            provider = saved["provider_configs"][0]
            self.assertEqual("db:tts:elevenlabs", provider["secret_ref"])
            self.assertEqual("ELEVENLABS_API_KEY", provider["api_key_env"])
            self.assertEqual(
                {"headers": {"User-Agent": "fixture-agent"}, "temperature": 0.3},
                provider["options"],
            )
        rotated = deepcopy(settings)
        rotated["provider_configs"][0]["api_key"] = "synthetic-rotated-key"
        self.assertEqual(
            (revision_id, segment_ids),
            self.handlers._store_generation_plan(self.session.id, records, settings=rotated),
        )
        self.assertEqual("synthetic-rotated-key", rotated["provider_configs"][0]["api_key"])

    def test_generation_plan_reuse_redacts_legacy_settings_without_changing_topology(self):
        from pandrator.web.plans.speech_plan_context import plan_signature

        records, settings = [{"text": "Narration."}], {"voice": "fixture"}
        revision_id, segment_ids = self.handlers._store_generation_plan(
            self.session.id, records, settings=settings
        )
        with self.database.session() as db:
            revision = db.get(GenerationPlanRevision, revision_id)
            revision.settings_json = {
                **revision.settings_json,
                "provider_configs": [
                    {
                        "id": "elevenlabs",
                        "secret_ref": "db:tts:elevenlabs",
                        "api_key": "synthetic-legacy-key",
                    }
                ],
            }
            signature, digest, number = (
                plan_signature(db, revision_id),
                revision.content_hash,
                revision.revision_number,
            )

        class CallerRollback(Exception):
            pass

        with self.assertRaises(CallerRollback):
            with self.database.immediate_session() as caller:
                self.assertEqual(
                    (revision_id, segment_ids),
                    self.handlers._store_generation_plan(
                        self.session.id, records, settings=settings, db_session=caller
                    ),
                )
                self.assertFalse(
                    contains_inline_secret(
                        caller.get(GenerationPlanRevision, revision_id).settings_json
                    )
                )
                raise CallerRollback()
        with self.database.session() as db:
            self.assertTrue(
                contains_inline_secret(db.get(GenerationPlanRevision, revision_id).settings_json)
            )
        self.assertEqual(
            (revision_id, segment_ids),
            self.handlers._store_generation_plan(self.session.id, records, settings=settings),
        )
        with self.database.session() as db:
            revision = db.get(GenerationPlanRevision, revision_id)
            self.assertFalse(contains_inline_secret(revision.settings_json))
            self.assertEqual(
                "db:tts:elevenlabs", revision.settings_json["provider_configs"][0]["secret_ref"]
            )
            self.assertEqual(
                (signature, digest, number),
                (plan_signature(db, revision_id), revision.content_hash, revision.revision_number),
            )
            self.assertEqual(1, db.scalar(select(func.count()).select_from(GenerationPlanRevision)))

    def test_generation_plan_reuses_revision_for_identical_content(self):
        records = [{"text": "First sentence.", "paragraph": "yes"}, {"text": "Second sentence."}]
        settings = {
            "language": "en",
            "paragraph_silence_ms": 700,
            "sentence_silence_ms": 250,
            "voice": "alice",
        }
        first_id, first_segments = self.handlers._store_generation_plan(
            self.session.id, records, settings=settings
        )
        # Voice, service, and model choices do not alter segmentation, so the
        # plan revision (and with it takes, edits, and run history) is kept.
        second_id, second_segments = self.handlers._store_generation_plan(
            self.session.id,
            records,
            settings={**settings, "voice": "bob", "service": "Kokoro", "model": "other"},
        )
        self.assertEqual(first_id, second_id)
        self.assertEqual(first_segments, second_segments)
        changed_silence_id, _ = self.handlers._store_generation_plan(
            self.session.id,
            records,
            settings={**settings, "sentence_silence_ms": 500},
        )
        self.assertNotEqual(first_id, changed_silence_id)
        changed_merge_id, _ = self.handlers._store_generation_plan(
            self.session.id,
            records,
            settings={
                **settings,
                "sentence_silence_ms": 500,
                "speech_block_merge_threshold": 600,
            },
        )
        self.assertNotEqual(changed_silence_id, changed_merge_id)
        with self.database.session() as session:
            plan = session.scalar(
                select(GenerationPlan).where(GenerationPlan.session_id == self.session.id)
            )
            self.assertEqual(changed_merge_id, plan.active_revision_id)
        third_id, _ = self.handlers._store_generation_plan(
            self.session.id,
            [{"text": "Changed sentence."}],
            settings=settings,
        )
        self.assertNotEqual(changed_merge_id, third_id)

    def test_standalone_generation_binding_preserves_native_srt_provenance(self):
        from pandrator.web.generation.workflow_generation_binding import (
            GenerationBindingContext,
            subtitle_generation_records,
        )
        from pandrator.web.workflow import workflow_handlers

        source_path = self.session_dir / "standalone-binding.srt"
        source_bytes = b"7\n00:00:01,000 --> 00:00:02,500\n[SPEAKER_1]: First narration.\n\n11\n00:00:03,000 --> 00:00:04,750\n[SPEAKER_2]: Second narration.\n"
        source_path.write_bytes(source_bytes)
        source = self.artifacts.register(
            source_path,
            kind="srt",
            role="translation",
            session_id=self.session.id,
            metadata={"language": "en"},
        )
        unused = mock.Mock(side_effect=AssertionError("unused context port"))
        context = GenerationBindingContext(
            database=self.database,
            artifacts=self.artifacts,
            _session_record=lambda _id: self.session,
            _resolve_input=self.artifacts.resolve,
            _operation_dir=unused,
            _latest_stage_input=unused,
            _usable_language=WorkflowHandlers._usable_language,
            _subtitle_speaker_map=self.handlers.subtitles.speaker_map,
            _subtitle_generation_records=unused,
            _store_generation_plan=unused,
            _generation_source_for_plan_refresh=unused,
            _generation_language=unused,
            _materialize_subtitle_generation_plan=unused,
            _speech_block_settings=workflow_handlers._speech_block_settings,
            _speech_block_generation_mode=workflow_handlers._speech_block_generation_mode,
            _generation_segmentation_settings=workflow_handlers._generation_segmentation_settings,
        )
        records, revision_id, display = subtitle_generation_records(
            context, source, source_path, {}, "en"
        )
        self.assertIs(source, display)
        self.assertIsNone(revision_id)
        self.assertEqual(source_bytes, source_path.read_bytes())
        self.assertEqual([[7], [11]], [record["source_segment_ids"] for record in records])
        self.assertEqual(["SPEAKER_1", "SPEAKER_2"], [record["speaker"] for record in records])
        self.assertEqual(
            ["First narration.", "Second narration."], [record["text"] for record in records]
        )
        cues = [cue for record in records for cue in record["provenance"]["source_cues"]]
        self.assertEqual(
            [(7, 1000, 2500), (11, 3000, 4750)],
            [(cue["reference"], cue["start_ms"], cue["end_ms"]) for cue in cues],
        )
        self.assertEqual(
            ["subtitle_ordinal", "subtitle_ordinal"],
            [record["provenance"]["source_reference_namespace"] for record in records],
        )
        self.assertEqual(["en", "en"], [record["language"] for record in records])
        unused.assert_not_called()
        with self.database.session() as db:
            self.assertEqual([source.id], list(db.scalars(select(Artifact.id))))
            self.assertEqual(0, db.scalar(select(func.count()).select_from(GenerationPlan)))

    def test_generation_binding_refresh_uses_instance_callbacks_and_mutates_snapshot_exactly(self):
        source_path = self.session_dir / "binding-refresh.srt"
        source_path.write_text("1\n00:00:00,000 --> 00:00:01,000\nNarration.\n", encoding="utf-8")
        source = self.artifacts.register(
            source_path, kind="srt", role="tts_optimized", session_id=self.session.id
        )
        snapshot = {
            "text": {"use_existing_speech_plans": False, "marker": "retained"},
            "tts": {"voice": "fixture"},
            "other": {"unchanged": []},
        }
        expected = deepcopy(snapshot)
        expected["source_artifact_id"] = source.id
        expected["text"]["use_existing_speech_plans"] = True
        with (
            mock.patch.object(
                self.handlers, "_generation_source_for_plan_refresh", return_value=source
            ) as select_source,
            mock.patch.object(
                self.handlers.files, "resolve_input", return_value=(source, source_path)
            ) as resolve,
            mock.patch.object(self.handlers, "_generation_language", return_value="pl") as language,
            mock.patch.object(
                self.handlers,
                "_materialize_subtitle_generation_plan",
                return_value="callback-revision",
            ) as materialize,
        ):
            self.assertEqual(
                "callback-revision",
                self.handlers.refresh_generation_plan(self.session.id, snapshot),
            )
        select_source.assert_called_once_with(self.session.id)
        resolve.assert_called_once_with(source.id)
        self.assertEqual(expected, snapshot)
        language.assert_called_once()
        self.assertEqual(self.session.id, language.call_args.args[0])
        self.assertIs(source, language.call_args.args[1])
        materialize.assert_called_once()
        session_id, sent_source, sent_path, settings, sent_language = materialize.call_args.args
        self.assertEqual(self.session.id, session_id)
        self.assertIs(source, sent_source)
        self.assertIs(source_path, sent_path)
        self.assertEqual("pl", sent_language)
        self.assertEqual("pl", settings["language"])
        self.assertEqual("pl", settings["target_language"])
        self.assertEqual("fixture", settings["voice"])

    def test_annotated_global_subtitles_require_a_control_session_without_null_lookup(self):
        path = self.session_dir / "global-annotated.srt"
        text = "Hello world."
        source_bytes = f"1\n00:00:01,250 --> 00:00:03,750\n{text}\n".encode()
        path.write_bytes(source_bytes)
        source = self.artifacts.register(
            path,
            kind="srt",
            role="tts_optimized",
            metadata={"speech_markup": {"1": f'<segment id="1">{text}</segment>'}},
        )
        with warnings.catch_warnings():
            warnings.simplefilter("error", SAWarning)
            with self.assertRaises(KeyError) as missing:
                self.handlers._subtitle_generation_records(source, path, {}, "en")
        self.assertEqual((None,), missing.exception.args)
        records, _revision_id, display = self.handlers._subtitle_generation_records(
            source, path, {}, "en", session_id=self.session.id
        )
        self.assertEqual(source.id, display.id)
        self.assertEqual([1], records[0]["source_segment_ids"])
        cue = records[0]["provenance"]["source_cues"][0]
        self.assertEqual((1250, 3750), (cue["start_ms"], cue["end_ms"]))
        self.assertIn(text, records[0]["speech_plan"]["speech_xml"])
        self.assertEqual(source_bytes, path.read_bytes())
        with self.database.session() as db:
            self.assertEqual(0, db.scalar(select(func.count()).select_from(GenerationPlan)))

    def test_subtitle_document_retains_sparse_speech_markup(self):
        from pandrator.web.db.models import Segment

        path = self.session_dir / "sparse-markup.srt"
        path.write_text(
            "1\n00:00:00,000 --> 00:00:01,000\nFirst.\n\n2\n00:00:01,000 --> 00:00:02,000\nSecond.\n",
            encoding="utf-8",
        )
        artifact = self.artifacts.register(
            path,
            kind="srt",
            role="tts_optimized",
            session_id=self.session.id,
            metadata={"speech_markup": {"2": '<segment id="old">Second.</segment>'}},
        )
        _, revision_id = self.handlers.subtitles.store_srt_document(
            self.session.id, artifact, "tts_optimized"
        )
        with self.database.session() as db:
            rows = list(
                db.scalars(
                    select(Segment)
                    .where(Segment.revision_id == revision_id)
                    .order_by(Segment.ordinal)
                )
            )
            self.assertEqual(["First.", "Second."], [row.text for row in rows])
            self.assertNotIn("speech_xml", rows[0].metadata_json)
            self.assertIn('id="2"', rows[1].metadata_json["speech_xml"])
            self.assertIn("Second.", rows[1].metadata_json["speech_xml"])

    def test_global_passage_input_requires_settings_without_null_session_lookup(self):
        path = self.session_dir / "global-passage-input.srt"
        source_bytes = b"1\n00:00:00,000 --> 00:00:01,000\nHello.\n"
        path.write_bytes(source_bytes)
        artifact = self.artifacts.register(path, kind="srt", role="transcription")
        with warnings.catch_warnings():
            warnings.simplefilter("error", SAWarning)
            with self.assertRaises(KeyError) as missing:
                self.handlers.passages.prepare_input(artifact, path, self.session_dir)
        self.assertEqual((None,), missing.exception.args)
        self.assertEqual(source_bytes, path.read_bytes())

    def test_subtitle_document_refuses_a_missing_artifact_without_creating_rows(self):
        from pandrator.web.db.models import Document, DocumentRevision, Segment

        path = self.session_dir / "missing-document-artifact.srt"
        path.write_text("1\n00:00:00,000 --> 00:00:01,000\nHello.\n", encoding="utf-8")
        artifact = self.artifacts.register(
            path, kind="srt", role="transcription", session_id=self.session.id
        )
        with self.database.session() as db:
            current = db.get(Artifact, artifact.id)
            db.delete(current)
        # The file was resolved just before its registry record disappeared.
        with mock.patch.object(self.handlers.artifacts, "resolve", return_value=(artifact, path)):
            with self.assertRaises(KeyError) as missing:
                self.handlers.subtitles.store_srt_document(
                    self.session.id, artifact, "transcription"
                )
        self.assertEqual((artifact.id,), missing.exception.args)
        with self.database.session() as db:
            for model in (Document, DocumentRevision, Segment):
                self.assertEqual(0, db.scalar(select(func.count()).select_from(model)))

    def _reviewable_start_source(self):
        path = self.session_dir / "reviewable-start-source.json"
        source_bytes = json.dumps([{"text": "Native narration."}]).encode("utf-8")
        path.write_bytes(source_bytes)
        source = self.artifacts.register(
            path, kind="json", role="prepared_text", session_id=self.session.id
        )
        return path, source_bytes, source

    def test_reviewable_start_keeps_hydrated_credentials_out_of_run_snapshot(self):
        from pandrator.web.credentials.credentials import hydrate_tts_settings

        path, source_bytes, source = self._reviewable_start_source()
        secret = "synthetic-reviewable-start-only"
        key = tts_service_credential_key("elevenlabs")
        reference = database_reference(key)
        with self.database.session() as db:
            upsert_credential(db, key, "Synthetic only", secret)
        settings = {
            "service": "ElevenLabs",
            "voice": "fixture-voice",
            "provider_configs": [
                {
                    "id": "elevenlabs",
                    "secret_ref": reference,
                    "connection_mode": "external",
                }
            ],
        }
        runtime = hydrate_tts_settings(
            self.database,
            self.paths,
            settings,
            manager_bridge=SimpleNamespace(configured=False),
        )
        self.assertEqual(secret, runtime["provider_configs"][0]["api_key"])
        payload = {
            "session_id": self.session.id,
            "source_artifact_id": source.id,
            "settings": runtime,
        }
        before = deepcopy(payload)
        captured = {}
        result = {"status": "delegation-control"}

        def inspect_run(payload, _progress, _cancel):
            with self.database.session() as db:
                run = db.get(GenerationRun, payload["generation_run_id"])
                captured["snapshot"] = deepcopy(run.settings_snapshot_json)
            return result

        with mock.patch.object(self.handlers, "run_generation", side_effect=inspect_run):
            returned = self.handlers._run_reviewable_generation(
                payload, self.progress, threading.Event()
            )
        self.assertIs(result, returned)
        saved = captured["snapshot"]
        self.assertFalse(contains_inline_secret(saved))
        self.assertNotIn(secret, json.dumps(saved))
        self.assertEqual(reference, saved["tts"]["provider_configs"][0]["secret_ref"])
        self.assertEqual(reference, saved["audio"]["provider_configs"][0]["secret_ref"])
        rehydrated = hydrate_tts_settings(
            self.database,
            self.paths,
            saved["tts"],
            manager_bridge=SimpleNamespace(configured=False),
        )
        self.assertEqual(secret, rehydrated["provider_configs"][0]["api_key"])
        self.assertEqual(before, payload)
        self.assertEqual(source_bytes, path.read_bytes())
        with self.database.session() as db:
            self.assertEqual(
                secret,
                db.get(StoredCredential, (initial_personal_workspace(db).id, key)).secret_value,
            )

    def test_reviewable_start_hands_its_job_to_generation(self):
        """A workflow continuation's generation reports pace and retries on its job."""

        _path, _source_bytes, source = self._reviewable_start_source()
        revision_id, _ = self.handlers._store_generation_plan(
            self.session.id,
            [{"text": "Native narration."}],
            settings={"service": "XTTS"},
            source_artifact_id=source.id,
        )
        job = self.handlers.jobs.enqueue(
            "workflow.continue", {"session_id": self.session.id}, session_id=self.session.id
        )
        captured = []
        payload = {
            "session_id": self.session.id,
            "source_artifact_id": source.id,
            "settings": {"service": "XTTS"},
            "speech_plan_revision_id": revision_id,
        }
        with mock.patch.object(
            self.handlers,
            "run_generation",
            side_effect=lambda value, _progress, _cancel: captured.append(value) or {},
        ):
            self.handlers._run_reviewable_generation(
                payload, self.progress, threading.Event(), job_id=job.id
            )
            self.handlers._run_reviewable_generation(payload, self.progress, threading.Event())
        self.assertEqual(job.id, captured[0]["_job_id"])
        self.assertNotIn("_job_id", captured[1])

    def test_reviewable_start_redacts_snapshot_sections_without_mutating_inputs(self):
        path, source_bytes, source = self._reviewable_start_source()
        payload = {
            "session_id": self.session.id,
            "source_artifact_id": source.id,
            "settings": {"service": "XTTS", "api_key": "synthetic-flat-key"},
        }
        snapshot = {
            "tts": {
                "provider_configs": [
                    {
                        "id": "fixture-provider",
                        "api_key": "synthetic-config-key",
                        "secret_ref": "env:FIXTURE_API_KEY",
                    }
                ]
            },
            "selected_segment_override": {
                "tts": {
                    "authorization": "synthetic-authorization",
                    "voice": "fixture-voice",
                }
            },
            "text": {"nested": [{"password": "synthetic-password", "retained": 7}]},
        }
        revision_id, _ = self.handlers._store_generation_plan(
            self.session.id,
            [{"text": "Native narration."}],
            settings={"service": "XTTS"},
            source_artifact_id=source.id,
        )
        payload["speech_plan_revision_id"] = revision_id
        before_payload, before_snapshot = deepcopy(payload), deepcopy(snapshot)
        with mock.patch.object(self.handlers, "run_generation", return_value={}):
            self.handlers._run_reviewable_generation(
                payload, self.progress, threading.Event(), resolved_snapshot=snapshot
            )
        with self.database.session() as db:
            run = db.scalar(select(GenerationRun))
            saved = run.settings_snapshot_json
            self.assertFalse(contains_inline_secret(saved))
            self.assertEqual(7, saved["text"]["nested"][0]["retained"])
            self.assertEqual("fixture-voice", saved["selected_segment_override"]["tts"]["voice"])
            self.assertEqual(
                "env:FIXTURE_API_KEY", saved["tts"]["provider_configs"][0]["secret_ref"]
            )
            self.assertTrue(saved["speech_plan_signature"])
            self.assertTrue(saved["generation_audio_identities"])
        self.assertEqual(before_payload, payload)
        self.assertEqual(before_snapshot, snapshot)
        self.assertEqual(source_bytes, path.read_bytes())

    def test_reviewable_start_preserves_completed_run_after_reporting_failure(self):
        path, source_bytes, source = self._reviewable_start_source()
        observed = {}
        error = RuntimeError("Injected completion reporting failure")

        def progress(_value, detail=None):
            if detail == "Generation run complete":
                with self.database.session() as db:
                    run = db.scalar(select(GenerationRun))
                    observed["status"] = run.status
                    observed["updated_at"] = run.updated_at
                raise error

        with (
            mock.patch(
                "pandrator.logic.tts_handler.text_to_audio",
                return_value=AudioSegment.silent(duration=25),
            ),
            self.assertRaises(RuntimeError) as raised,
        ):
            self.handlers._run_reviewable_generation(
                {
                    "session_id": self.session.id,
                    "source_artifact_id": source.id,
                    "settings": {"service": "XTTS", "llm_tts_optimization": False},
                },
                progress,
                threading.Event(),
            )
        self.assertIs(error, raised.exception)
        self.assertEqual("completed", observed["status"])
        self.assertEqual(source_bytes, path.read_bytes())
        with self.database.session() as db:
            run = db.scalar(select(GenerationRun))
            self.assertEqual("completed", run.status)
            self.assertEqual(observed["updated_at"], run.updated_at)
            takes = list(db.scalars(select(AudioTake)))
            self.assertEqual(1, len(takes))
            self.assertEqual("completed", takes[0].status)
            self.assertTrue(self.artifacts.resolve(takes[0].artifact_id)[1].is_file())

    def test_reviewable_start_preserves_native_cancellation_after_delegate_error(self):
        path, source_bytes, source = self._reviewable_start_source()
        generation = GenerationService(
            self.database,
            JobQueue(self.database),
            WorkspaceSettingsService(self.database),
            artifacts=self.artifacts,
        )
        error = RuntimeError("Injected error after cancellation")
        observed = {}

        def cancel_then_raise(payload, _progress, _cancel):
            run_id = payload["generation_run_id"]
            generation.cancel(run_id)
            with self.database.session() as db:
                run = db.get(GenerationRun, run_id)
                observed["status"], observed["updated_at"] = run.status, run.updated_at
            raise error

        with (
            mock.patch.object(self.handlers, "run_generation", side_effect=cancel_then_raise),
            self.assertRaises(RuntimeError) as raised,
        ):
            self.handlers._run_reviewable_generation(
                {
                    "session_id": self.session.id,
                    "source_artifact_id": source.id,
                    "settings": {"service": "XTTS"},
                },
                self.progress,
                threading.Event(),
            )
        self.assertIs(error, raised.exception)
        self.assertEqual("canceled", observed["status"])
        self.assertEqual(source_bytes, path.read_bytes())
        with self.database.session() as db:
            run = db.scalar(select(GenerationRun))
            self.assertEqual("canceled", run.status)
            self.assertEqual(observed["updated_at"], run.updated_at)
            self.assertEqual(0, db.scalar(select(func.count()).select_from(AudioTake)))

    def test_reviewable_start_marks_active_failure_in_an_immediate_transaction(self):
        _path, _source_bytes, source = self._reviewable_start_source()
        error = RuntimeError("Injected synthesis failure")
        observed = {}
        immediate = self.database.immediate_session

        def fail_active(payload, _progress, _cancel):
            observed["run_id"] = payload["generation_run_id"]
            # Start watching only after plan/run creation; the failure handler
            # must acquire its own writer transaction before reading the run.
            observed["guard"] = mock.patch.object(
                self.database, "immediate_session", wraps=immediate
            )
            observed["writer"] = observed["guard"].start()
            raise error

        try:
            with (
                mock.patch.object(self.handlers, "run_generation", side_effect=fail_active),
                self.assertRaises(RuntimeError) as raised,
            ):
                self.handlers._run_reviewable_generation(
                    {
                        "session_id": self.session.id,
                        "source_artifact_id": source.id,
                        "settings": {"service": "XTTS"},
                    },
                    self.progress,
                    threading.Event(),
                )
            self.assertIs(error, raised.exception)
            observed["writer"].assert_called_once_with()
        finally:
            if "guard" in observed:
                observed["guard"].stop()
        with self.database.session() as db:
            self.assertEqual("failed", db.get(GenerationRun, observed["run_id"]).status)

    def _reviewable_start_with_identity_probe(self, probe):
        """Start a reviewable run, calling ``probe`` while its audio identities are computed."""
        from pandrator.web.plans import generation_audio_identity

        _path, _source_bytes, source = self._reviewable_start_source()
        original = generation_audio_identity.plan_audio_identities

        cancel = threading.Event()

        def plan_audio_identities(*args, **kwargs):
            probe(cancel)
            return original(*args, **kwargs)

        started = []
        with (
            mock.patch.object(
                generation_audio_identity,
                "plan_audio_identities",
                side_effect=plan_audio_identities,
            ),
            mock.patch.object(
                self.handlers,
                "run_generation",
                side_effect=lambda payload, _progress, _cancel: (
                    started.append(payload) or {"status": "completed"}
                ),
            ),
        ):
            self.handlers._run_reviewable_generation(
                {
                    "session_id": self.session.id,
                    "source_artifact_id": source.id,
                    "settings": {"service": "XTTS"},
                },
                self.progress,
                cancel,
            )
        return started

    def test_reviewable_start_computes_audio_identities_outside_the_writer(self):
        probes = []

        def take_the_writer(_cancel):
            # A held writer would make this fail at once with "database is locked".
            with self.database.immediate_session(busy_timeout_ms=0):
                probes.append("writer free")

        started = self._reviewable_start_with_identity_probe(take_the_writer)

        self.assertEqual(["writer free"], probes)
        self.assertEqual(1, len(started))
        with self.database.session() as db:
            run = db.get(GenerationRun, started[0]["generation_run_id"])
            self.assertIn("generation_audio_identities", run.settings_snapshot_json)

    def test_reviewable_start_rejects_inputs_changed_while_identities_are_computed(self):
        from pandrator.web.generation.generation_start_preparation import SNAPSHOT_GUARD_CONFLICT
        from pandrator.web.settings.settings_policy import RevisionConflict

        def change_the_session(_cancel):
            with self.database.immediate_session() as db:
                db.get(SessionRecord, self.session.id).revision += 1

        with self.assertRaises(RevisionConflict) as raised:
            self._reviewable_start_with_identity_probe(change_the_session)

        self.assertEqual(SNAPSHOT_GUARD_CONFLICT, str(raised.exception))
        with self.database.session() as db:
            self.assertEqual(0, db.scalar(select(func.count()).select_from(GenerationRun)))

    def test_reviewable_start_canceled_while_identities_are_computed_creates_no_run(self):
        from pandrator.logic.media.media_process import MediaProcessCancelled

        with self.assertRaises(MediaProcessCancelled):
            self._reviewable_start_with_identity_probe(lambda cancel: cancel.set())

        with self.database.session() as db:
            self.assertEqual(0, db.scalar(select(func.count()).select_from(GenerationRun)))

    def _subtitle_publication_fixture(self):
        path = self.session_dir / "publication-source.srt"
        source_bytes = b"1\n00:00:01,000 --> 00:00:05,000\nHello world. A second phrase.\n"
        path.write_bytes(source_bytes)
        source = self.artifacts.register(
            path, kind="srt", role="transcription", session_id=self.session.id
        )
        initial = self.handlers._materialize_subtitle_generation_plan(
            self.session.id, source, path, {"speech_block_max_chars": 220}, "en"
        )
        with self.database.session() as db:
            segment = db.scalar(
                select(GenerationSegment).where(GenerationSegment.plan_revision_id == initial)
            )
            segment_id, segment_revision = segment.id, segment.revision
        service = GenerationService(
            self.database,
            JobQueue(self.database),
            WorkspaceSettingsService(self.database),
            artifacts=self.artifacts,
        )
        return path, source_bytes, source, initial, segment_id, segment_revision, service

    def test_materialize_subtitle_plan_rechecks_edits_before_publication(self):
        path, source_bytes, source, initial, segment_id, segment_revision, service = (
            self._subtitle_publication_fixture()
        )
        build = self.handlers._subtitle_generation_records

        def build_then_edit(*args, **kwargs):
            result = build(*args, **kwargs)
            service.update_segment(
                segment_id, segment_revision, {"text": "Concurrent reviewed edit."}
            )
            return result

        with (
            mock.patch.object(
                self.handlers, "_subtitle_generation_records", side_effect=build_then_edit
            ),
            mock.patch.object(
                self.handlers, "_store_generation_plan", wraps=self.handlers._store_generation_plan
            ) as store,
        ):
            selected = self.handlers._materialize_subtitle_generation_plan(
                self.session.id, source, path, {"speech_block_max_chars": 120}, "en"
            )
        self.assertEqual(initial, selected)
        store.assert_not_called()
        self.assertEqual(source_bytes, path.read_bytes())
        with self.database.session() as db:
            plan = db.scalar(
                select(GenerationPlan).where(GenerationPlan.session_id == self.session.id)
            )
            self.assertEqual(initial, plan.active_revision_id)
            segment = plan_blocks.block_by_id(db, segment_id)
            self.assertEqual("Concurrent reviewed edit.", segment.text)
            self.assertEqual(segment_revision + 1, segment.revision)
            self.assertEqual(1, db.scalar(select(func.count()).select_from(GenerationPlanRevision)))
            self.assertEqual(
                1,
                db.scalar(
                    select(func.count())
                    .select_from(Artifact)
                    .where(Artifact.role == "speech_blocks")
                ),
            )

    def test_materialize_subtitle_plan_stores_in_its_publication_transaction(self):
        path, source_bytes, source, initial, _segment_id, _revision, _service = (
            self._subtitle_publication_fixture()
        )
        store = self.handlers._store_generation_plan
        callers = []

        def store_in_publication(*args, **kwargs):
            caller = kwargs.get("db_session")
            self.assertIsNotNone(caller)
            callers.append(caller)
            with mock.patch.object(
                self.database,
                "immediate_session",
                side_effect=AssertionError("nested plan transaction"),
            ):
                result = store(*args, **kwargs)
            self.assertEqual(
                result[0],
                caller.scalar(
                    select(GenerationPlan.active_revision_id).where(
                        GenerationPlan.session_id == self.session.id
                    )
                ),
            )
            return result

        with mock.patch.object(
            self.handlers, "_store_generation_plan", side_effect=store_in_publication
        ):
            selected = self.handlers._materialize_subtitle_generation_plan(
                self.session.id, source, path, {"speech_block_max_chars": 120}, "en"
            )
        self.assertEqual(1, len(callers))
        self.assertNotEqual(initial, selected)
        self.assertEqual(source_bytes, path.read_bytes())
        with self.database.session() as db:
            self.assertEqual(
                selected,
                db.scalar(
                    select(GenerationPlan.active_revision_id).where(
                        GenerationPlan.session_id == self.session.id
                    )
                ),
            )
            self.assertEqual(2, db.scalar(select(func.count()).select_from(GenerationPlanRevision)))

    def _stamp_plan_block(self, db, block):
        """Give ``block`` a completed take with a real artifact and file."""
        snapshot, _ = WorkspaceSettingsService(self.database).resolve_in_session(
            db, self.session.id
        )
        context = AudioIdentityContext(db, snapshot)
        ownership = resolve_artifact_ownership(db, session_id=self.session.id)
        identity = context.for_segment(block)
        relative_path = f"artifacts/audio-{uuid.uuid4().hex}.wav"
        path = self.paths.root / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"fixture audio bytes")
        artifact = Artifact(
            workspace_id=ownership.workspace_id,
            project_id=ownership.project_id,
            session_id=self.session.id,
            kind="audio",
            role="tts",
            relative_path=relative_path,
            mime_type="audio/wav",
            state="current",
            metadata_json={
                IDENTITY_KEY: identity,
                "synthesized_text": block.optimized_text or block.text,
            },
        )
        db.add(artifact)
        db.flush()
        take = AudioTake(
            generation_segment_id=block.id,
            artifact_id=artifact.id,
            kind="tts",
            status="completed",
            settings_hash=identity["settings_hash"],
            duration_ms=1000,
            is_active=True,
        )
        db.add(take)
        db.flush()
        block.status = "completed"
        return take

    def test_materialize_retimed_cues_keep_their_predecessors_audio(self):
        # The store runs after _subtitle_plan_state here twice: once in the
        # fixture, and once for the retimed source.
        path, _source_bytes, _source, initial, segment_id, _revision, _service = (
            self._subtitle_publication_fixture()
        )
        with self.database.session() as db:
            take = self._stamp_plan_block(db, plan_blocks.block_by_id(db, segment_id))
            take_id, artifact_id = take.id, take.artifact_id
        retimed_path = self.session_dir / "publication-source-retimed.srt"
        retimed_path.write_bytes(
            b"1\n00:00:01,000 --> 00:00:04,500\nHello world. A second phrase.\n"
        )
        retimed = self.artifacts.register(
            retimed_path,
            kind="srt",
            role="transcription",
            session_id=self.session.id,
        )
        selected = self.handlers._materialize_subtitle_generation_plan(
            self.session.id, retimed, retimed_path, {"speech_block_max_chars": 220}, "en"
        )
        self.assertNotEqual(initial, selected)
        with self.database.session() as db:
            blocks = list(
                db.scalars(
                    select(GenerationSegment)
                    .where(GenerationSegment.plan_revision_id == selected)
                    .order_by(GenerationSegment.ordinal)
                )
            )
            self.assertEqual(1, len(blocks))
            self.assertEqual("completed", blocks[0].status)
            takes = list(
                db.scalars(select(AudioTake).where(AudioTake.generation_segment_id == blocks[0].id))
            )
        self.assertEqual(1, len(takes))
        self.assertEqual(take_id, takes[0].parent_take_id)
        self.assertEqual(artifact_id, takes[0].artifact_id)

    def test_materialize_subtitle_plan_rejects_changed_active_revision_before_publication(self):
        from pandrator.web.settings.settings_policy import RevisionConflict

        path, source_bytes, source, initial, segment_id, _segment_revision, service = (
            self._subtitle_publication_fixture()
        )
        build = self.handlers._subtitle_generation_records
        captured = {}

        def build_then_split(*args, **kwargs):
            result = build(*args, **kwargs)
            changed = service.revise_topology(
                self.session.id,
                initial,
                {
                    "action": "split",
                    "segment_id": segment_id,
                    "cursor": 5,
                    "text_layer": "display",
                },
            )
            captured["revision_id"] = changed["plan_revision_id"]
            captured["segment_ids"] = changed["segment_ids"]
            return result

        with (
            mock.patch.object(
                self.handlers, "_subtitle_generation_records", side_effect=build_then_split
            ),
            mock.patch.object(
                self.handlers, "_store_generation_plan", wraps=self.handlers._store_generation_plan
            ) as store,
        ):
            with self.assertRaisesRegex(RevisionConflict, "selected speech plan changed"):
                self.handlers._materialize_subtitle_generation_plan(
                    self.session.id, source, path, {"speech_block_max_chars": 120}, "en"
                )
        store.assert_not_called()
        self.assertEqual(source_bytes, path.read_bytes())
        with self.database.session() as db:
            plan = db.scalar(
                select(GenerationPlan).where(GenerationPlan.session_id == self.session.id)
            )
            self.assertEqual(captured["revision_id"], plan.active_revision_id)
            self.assertEqual(
                captured["segment_ids"],
                list(
                    db.scalars(
                        select(GenerationSegment.id)
                        .where(GenerationSegment.plan_revision_id == captured["revision_id"])
                        .order_by(GenerationSegment.ordinal)
                    )
                ),
            )
            self.assertEqual(2, db.scalar(select(func.count()).select_from(GenerationPlanRevision)))
            self.assertEqual(
                1,
                db.scalar(
                    select(func.count())
                    .select_from(Artifact)
                    .where(Artifact.role == "speech_blocks")
                ),
            )

    def test_subtitle_plan_threshold_is_monotonic_and_preserves_speaker(self):
        # Explicitly exercise legacy threshold-based merging; passage mode preserves boundaries.
        source_path = self.session_dir / "speaker-safe.srt"
        source_path.write_text(
            """1
00:00:00,000 --> 00:00:01,000
[SPEAKER_1]: First sentence.

2
00:00:01,150 --> 00:00:02,000
[SPEAKER_1]: Second sentence.

3
00:00:02,050 --> 00:00:03,000
[SPEAKER_2]: A different speaker.
""",
            encoding="utf-8",
        )
        source = self.artifacts.register(
            source_path,
            kind="srt",
            role="translation",
            session_id=self.session.id,
            metadata={"language": "en"},
        )

        first_revision = self.handlers._materialize_subtitle_generation_plan(
            self.session.id,
            source,
            source_path,
            {"speech_block_generation_mode": "legacy", "speech_block_merge_threshold": 100},
            "en",
        )
        second_revision = self.handlers._materialize_subtitle_generation_plan(
            self.session.id,
            source,
            source_path,
            {"speech_block_generation_mode": "legacy", "speech_block_merge_threshold": 200},
            "en",
        )

        self.assertNotEqual(first_revision, second_revision)
        with self.database.session() as session:
            first = list(
                session.scalars(
                    select(GenerationSegment)
                    .where(GenerationSegment.plan_revision_id == first_revision)
                    .order_by(GenerationSegment.ordinal)
                ).all()
            )
            second = list(
                session.scalars(
                    select(GenerationSegment)
                    .where(GenerationSegment.plan_revision_id == second_revision)
                    .order_by(GenerationSegment.ordinal)
                ).all()
            )
        self.assertEqual(3, len(first))
        self.assertEqual(2, len(second))
        self.assertEqual("First sentence. Second sentence.", second[0].text)
        self.assertEqual([1, 2], second[0].source_segment_ids_json)
        self.assertEqual(["SPEAKER_1", "SPEAKER_2"], [segment.speaker for segment in second])

    def test_reviewed_subtitle_speech_uses_the_same_merged_partition(self):
        # Explicitly exercise legacy threshold-based merging; passage mode preserves boundaries.
        display_path = self.session_dir / "display.srt"
        display_path.write_text(
            """1
00:00:00,000 --> 00:00:01,000
[SPEAKER_1]: Dr. Imaoka arrived.

2
00:00:01,100 --> 00:00:02,000
[SPEAKER_1]: He waved.

3
00:00:02,050 --> 00:00:03,000
[SPEAKER_2]: Hello.
""",
            encoding="utf-8",
        )
        display = self.artifacts.register(
            display_path,
            kind="srt",
            role="translation",
            session_id=self.session.id,
            metadata={"language": "en"},
        )
        speech_path = self.session_dir / "speech.srt"
        speech_path.write_text(
            """1
00:00:00,000 --> 00:00:01,000
Doctor eemahohkah arrived.

2
00:00:01,100 --> 00:00:02,000
He waved.

3
00:00:02,050 --> 00:00:03,000
Hello.
""",
            encoding="utf-8",
        )
        speech = self.artifacts.register(
            speech_path,
            kind="srt",
            role="tts_optimized",
            session_id=self.session.id,
            parent_ids=[display.id],
            metadata={
                "language": "en",
                "source_artifact_id": display.id,
            },
        )

        revision_id = self.handlers._materialize_subtitle_generation_plan(
            self.session.id,
            speech,
            speech_path,
            {"speech_block_generation_mode": "legacy", "speech_block_merge_threshold": 200},
            "en",
        )

        with self.database.session() as session:
            segments = list(
                session.scalars(
                    select(GenerationSegment)
                    .where(GenerationSegment.plan_revision_id == revision_id)
                    .order_by(GenerationSegment.ordinal)
                ).all()
            )
        self.assertEqual(2, len(segments))
        self.assertEqual("Dr. Imaoka arrived. He waved.", segments[0].text)
        self.assertEqual(
            "Doctor eemahohkah arrived. He waved.",
            segments[0].optimized_text,
        )
        self.assertEqual([1, 2], segments[0].source_segment_ids_json)
        self.assertEqual(["SPEAKER_1", "SPEAKER_2"], [segment.speaker for segment in segments])
        generation = GenerationService(
            self.database,
            JobQueue(self.database),
            WorkspaceSettingsService(self.database),
            self.artifacts,
            plan_refresher=self.handlers.refresh_generation_plan,
        )
        started = generation.start(self.session.id)
        with self.database.session() as session:
            run = session.get(GenerationRun, started["id"])
        self.assertEqual(speech.id, run.settings_snapshot_json["source_artifact_id"])
        self.assertTrue(run.settings_snapshot_json["text"]["use_existing_speech_plans"])

    def test_reviewed_subtitle_partition_caps_both_aligned_text_variants(self):
        display_path = self.session_dir / "short-display.srt"
        display_path.write_text(
            """1
00:00:00,000 --> 00:00:01,000
[SPEAKER_1]: One.

2
00:00:01,100 --> 00:00:02,000
[SPEAKER_1]: Two.
""",
            encoding="utf-8",
        )
        display = self.artifacts.register(
            display_path,
            kind="srt",
            role="translation",
            session_id=self.session.id,
            metadata={"language": "en"},
        )
        speech_path = self.session_dir / "expanded-speech.srt"
        speech_path.write_text(
            """1
00:00:00,000 --> 00:00:01,000
Expanded pronunciation for cue one.

2
00:00:01,100 --> 00:00:02,000
Expanded pronunciation for cue two.
""",
            encoding="utf-8",
        )
        speech = self.artifacts.register(
            speech_path,
            kind="srt",
            role="tts_optimized",
            session_id=self.session.id,
            parent_ids=[display.id],
            metadata={"source_artifact_id": display.id, "language": "en"},
        )

        revision_id = self.handlers._materialize_subtitle_generation_plan(
            self.session.id,
            speech,
            speech_path,
            {
                "speech_block_max_chars": 50,
                "speech_block_merge_threshold": 200,
            },
            "en",
        )

        with self.database.session() as session:
            segments = list(
                session.scalars(
                    select(GenerationSegment)
                    .where(GenerationSegment.plan_revision_id == revision_id)
                    .order_by(GenerationSegment.ordinal)
                ).all()
            )
        self.assertEqual([[1], [2]], [segment.source_segment_ids_json for segment in segments])
        self.assertEqual(
            [
                "Expanded pronunciation for cue one.",
                "Expanded pronunciation for cue two.",
            ],
            [segment.optimized_text for segment in segments],
        )

    def test_reviewed_long_cue_is_not_duplicated_by_display_splitting(self):
        display_path = self.session_dir / "long-display.srt"
        display_path.write_text(
            """1
00:00:00,000 --> 00:00:02,000
This display cue is deliberately longer than twenty characters.
""",
            encoding="utf-8",
        )
        display = self.artifacts.register(
            display_path,
            kind="srt",
            role="translation",
            session_id=self.session.id,
            metadata={"language": "en"},
        )
        speech_path = self.session_dir / "single-reviewed-cue.srt"
        speech_path.write_text(
            """1
00:00:00,000 --> 00:00:02,000
A single reviewed cue.
""",
            encoding="utf-8",
        )
        speech = self.artifacts.register(
            speech_path,
            kind="srt",
            role="tts_optimized",
            session_id=self.session.id,
            parent_ids=[display.id],
            metadata={"source_artifact_id": display.id, "language": "en"},
        )

        revision_id = self.handlers._materialize_subtitle_generation_plan(
            self.session.id,
            speech,
            speech_path,
            {
                "speech_block_max_chars": 25,
                "speech_block_merge_threshold": 200,
            },
            "en",
        )

        with self.database.session() as session:
            segments = list(
                session.scalars(
                    select(GenerationSegment)
                    .where(GenerationSegment.plan_revision_id == revision_id)
                    .order_by(GenerationSegment.ordinal)
                ).all()
            )
        self.assertEqual(1, len(segments))
        self.assertTrue(all(segment.source_segment_ids_json == [1] for segment in segments))
        self.assertEqual(1, len({segment.alignment_group for segment in segments}))
        self.assertEqual(
            "A single reviewed cue.",
            " ".join(segment.optimized_text for segment in segments),
        )
        self.assertTrue(all(len(segment.optimized_text) <= 25 for segment in segments))

    def test_full_new_run_rematerializes_plan_with_current_merge_threshold(self):
        # Explicitly exercise legacy threshold-based merging; passage mode preserves boundaries.
        with self.database.session() as session:
            session.get(SessionRecord, self.session.id).workflow_kind = "voiceover"
        source_path = self.session_dir / "rerun-threshold.srt"
        source_path.write_text(
            """1
00:00:00,000 --> 00:00:01,000
[SPEAKER_1]: First sentence.

2
00:00:01,150 --> 00:00:02,000
[SPEAKER_1]: Second sentence.
""",
            encoding="utf-8",
        )
        source = self.artifacts.register(
            source_path,
            kind="srt",
            role="translation",
            session_id=self.session.id,
            metadata={"language": "en"},
        )
        old_revision = self.handlers._materialize_subtitle_generation_plan(
            self.session.id,
            source,
            source_path,
            {"speech_block_generation_mode": "legacy", "speech_block_merge_threshold": 100},
            "en",
        )
        settings = WorkspaceSettingsService(self.database)
        settings.update(
            self.session.id,
            "tts",
            0,
            {"speech_block_generation_mode": "legacy", "speech_block_merge_threshold": 200},
        )
        generation = GenerationService(
            self.database,
            JobQueue(self.database),
            settings,
            self.artifacts,
            plan_refresher=self.handlers.refresh_generation_plan,
        )

        started = generation.start(self.session.id)

        with self.database.session() as session:
            run = session.get(GenerationRun, started["id"])
            plan = session.scalar(
                select(GenerationPlan).where(GenerationPlan.session_id == self.session.id)
            )
            old_count = session.scalar(
                select(func.count())
                .select_from(GenerationSegment)
                .where(GenerationSegment.plan_revision_id == old_revision)
            )
            new_segments = list(
                session.scalars(
                    select(GenerationSegment)
                    .where(GenerationSegment.plan_revision_id == run.plan_revision_id)
                    .order_by(GenerationSegment.ordinal)
                ).all()
            )

        self.assertNotEqual(old_revision, run.plan_revision_id)
        self.assertEqual(run.plan_revision_id, plan.active_revision_id)
        self.assertEqual(2, old_count)
        self.assertEqual(1, len(new_segments))
        self.assertEqual(
            "First sentence. Second sentence.",
            new_segments[0].text,
        )
        self.assertEqual(
            200,
            run.settings_snapshot_json["tts"]["speech_block_merge_threshold"],
        )
        self.assertEqual(
            source.id,
            run.settings_snapshot_json["source_artifact_id"],
        )

    def test_mark_output_assemblies_stale_preserves_other_runs(self):
        plan_revision_id, _ = self.handlers._store_generation_plan(
            self.session.id,
            [{"text": "One."}],
            settings={"language": "en"},
        )
        with self.database.session() as session:
            first_run = GenerationRun(
                session_id=self.session.id,
                plan_revision_id=plan_revision_id,
                sequence_number=1,
                operation="generate",
                status="completed",
            )
            second_run = GenerationRun(
                session_id=self.session.id,
                plan_revision_id=plan_revision_id,
                sequence_number=2,
                operation="generate",
                status="completed",
            )
            third_run = GenerationRun(
                session_id=self.session.id,
                plan_revision_id=plan_revision_id,
                sequence_number=3,
                operation="generate",
                status="completed",
            )
            session.add_all([first_run, second_run, third_run])
            session.flush()
            first_assembly = OutputAssembly(
                session_id=self.session.id,
                generation_run_id=first_run.id,
                status="completed",
            )
            second_assembly = OutputAssembly(
                session_id=self.session.id,
                generation_run_id=second_run.id,
                status="completed",
            )
            third_assembly = OutputAssembly(
                session_id=self.session.id,
                generation_run_id=third_run.id,
                status="completed",
            )
            selection_assembly = OutputAssembly(
                session_id=self.session.id,
                generation_run_id=None,
                status="completed",
            )
            session.add_all([first_assembly, second_assembly, third_assembly, selection_assembly])
            session.flush()
            ids = (
                first_run.id,
                first_assembly.id,
                second_assembly.id,
                third_assembly.id,
                selection_assembly.id,
            )

            mark_output_assemblies_stale(session, self.session.id, generation_run_id=second_run.id)
            self.assertEqual("completed", session.get(OutputAssembly, ids[1]).status)
            self.assertEqual("stale", session.get(OutputAssembly, ids[2]).status)
            self.assertEqual("completed", session.get(OutputAssembly, ids[3]).status)
            self.assertEqual("stale", session.get(OutputAssembly, ids[4]).status)

            for assembly_id in ids[1:]:
                session.get(OutputAssembly, assembly_id).status = "completed"
            mark_output_assemblies_stale(
                session,
                self.session.id,
                generation_run_id=second_run.id,
                include_later_runs=True,
            )
            self.assertEqual("completed", session.get(OutputAssembly, ids[1]).status)
            self.assertEqual("stale", session.get(OutputAssembly, ids[2]).status)
            self.assertEqual("stale", session.get(OutputAssembly, ids[3]).status)
            self.assertEqual("stale", session.get(OutputAssembly, ids[4]).status)

            for assembly_id in ids[1:]:
                session.get(OutputAssembly, assembly_id).status = "completed"
            mark_output_assemblies_stale(session, self.session.id)
            self.assertEqual("completed", session.get(OutputAssembly, ids[1]).status)
            self.assertEqual("completed", session.get(OutputAssembly, ids[2]).status)
            self.assertEqual("completed", session.get(OutputAssembly, ids[3]).status)
            self.assertEqual("stale", session.get(OutputAssembly, ids[4]).status)

    def test_url_download_uses_ytdlp_and_records_provenance(self):
        captured = {}
        progress_updates = []

        class FakeYoutubeDL:
            def __init__(self, options):
                captured.update(options)

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def extract_info(self, _url, download, process=True):
                if not process:
                    return {"title": "Example video", "id": "fixture"}
                self.download = download
                captured["logger"].debug("[youtube] fixture: Downloading webpage")
                captured["logger"].warning("Some formats may be missing")
                destination = Path(captured["outtmpl"]).parent / "example-video.mp4"
                captured["destination"] = destination
                for hook in captured["progress_hooks"]:
                    hook({"status": "downloading", "downloaded_bytes": 50, "total_bytes": 100})
                    hook({"status": "downloading", "downloaded_bytes": 100, "total_bytes": 100})
                    hook({"status": "finished"})
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(b"media")
                return {"title": "Example video", "id": "fixture", "ext": "mp4"}

            def prepare_filename(self, _information):
                return str(captured["destination"])

        with (
            execution_actor_scope(HostActor("pandrator-cli")),
            mock.patch.object(
                self.handlers,
                "_validate_download_url",
                return_value="https://example.com/watch?v=fixture",
            ),
            mock.patch("yt_dlp.YoutubeDL", FakeYoutubeDL),
            self.assertLogs("pandrator.web.workflow.workflow_source", "WARNING") as logged,
        ):
            result = self.handlers.download_source_url(
                {"session_id": self.session.id, "url": "https://example.com/watch?v=fixture"},
                lambda value, detail=None: progress_updates.append((value, detail)),
                threading.Event(),
            )

        self.assertEqual(
            ["yt-dlp: Some formats may be missing"],
            [record.getMessage() for record in logged.records],
        )
        self.assertFalse(captured.get("no_warnings"))

        artifact, output = self.artifacts.resolve(result["artifact_id"])
        self.assertEqual(output, captured["destination"].resolve())
        self.assertEqual(artifact.metadata_json["downloader"], "yt-dlp")
        self.assertTrue(captured["noplaylist"])
        # Its number names the file; the title is kept as what it is called.
        self.assertTrue(captured["outtmpl"].endswith("%(id)s.%(ext)s"))
        self.assertEqual(artifact.metadata_json["original_filename"], "Example video.mp4")
        self.assertTrue(
            any(detail == "Downloading source — 50%" for _value, detail in progress_updates)
        )
        self.assertTrue(
            any(
                detail == "Source download complete; processing media"
                for _value, detail in progress_updates
            )
        )
        self.assertEqual(1.0, progress_updates[-1][0])

    def test_audiobook_continuation_segments_raw_text_before_generation(self):
        raw_path = self.paths.uploads / "raw-book.txt"
        raw_path.write_text("Chapter One\n\nA short first paragraph.", encoding="utf-8")
        self.artifacts.register(
            raw_path,
            kind="source",
            role="upload",
            session_id=self.session.id,
            metadata={"original_filename": "raw-book.txt"},
        )
        with mock.patch(
            "pandrator.logic.tts_handler.text_to_audio",
            return_value=AudioSegment.silent(duration=25),
        ):
            result = self.handlers.continue_workflow(
                {
                    "session_id": self.session.id,
                    "target_stage": "generate_audio",
                    "stage_settings": {
                        "clean_source": {"agentic": False},
                        "prepare_text": {"enable_sentence_splitting": True},
                        "generate_audio": {"service": "XTTS"},
                    },
                },
                self.progress,
                threading.Event(),
            )
        self.assertEqual(
            [item["stage"] for item in result["artifacts"]],
            ["clean_source", "prepare_text", "generate_audio"],
        )
        with self.database.session() as session:
            run = session.scalar(select(GenerationRun))
            segments = list(
                session.scalars(select(GenerationSegment).order_by(GenerationSegment.ordinal)).all()
            )
            takes = list(session.scalars(select(AudioTake)).all())
            combined = list(
                session.scalars(
                    select(Artifact).where(
                        Artifact.role.in_(("audiobook_audio", "assembled_audio"))
                    )
                ).all()
            )
            self.assertEqual("completed", run.status)
            self.assertEqual(len(segments), len(takes))
            self.assertEqual([], combined)

    def test_automatic_generation_runs_document_optimization_but_stops_before_export(self):
        raw_path = self.paths.uploads / "automatic-book.txt"
        raw_path.write_text("Chapter One\n\nA short paragraph.", encoding="utf-8")
        self.artifacts.register(
            raw_path,
            kind="source",
            role="upload",
            session_id=self.session.id,
            metadata={"original_filename": raw_path.name},
        )
        outcomes = OutcomePlanService(self.database)
        current = outcomes.get(self.session.id)
        value = current["value"]
        value["transformations"]["llm_tts_document_optimization"] = True
        outcomes.update(self.session.id, current["revision"], value)

        def fake_optimize(payload, _progress, _cancel):
            source, source_path = self.handlers.files.resolve_input(payload["source_artifact_id"])
            destination = self.session_dir / "reviewed-optimization.json"
            rows = json.loads(source_path.read_text(encoding="utf-8"))
            rows[0]["text"] = "Reviewed optimized narration."
            destination.write_text(json.dumps(rows), encoding="utf-8")
            artifact = self.artifacts.register(
                destination,
                kind="json",
                role="tts_optimized",
                session_id=self.session.id,
                parent_ids=[source.id],
                settings=payload["settings"],
            )
            return {"artifact_id": artifact.id}

        with (
            mock.patch.object(self.handlers, "optimize_tts", side_effect=fake_optimize),
            mock.patch(
                "pandrator.logic.tts_handler.text_to_audio",
                return_value=AudioSegment.silent(duration=25),
            ),
            mock.patch.object(
                self.handlers.delivery,
                "export",
                side_effect=AssertionError("Export must remain manual"),
            ),
        ):
            result = self.handlers.continue_workflow(
                {
                    "session_id": self.session.id,
                    "target_stage": "generate_audio",
                    "stage_settings": {
                        "clean_source": {"agentic": False},
                        "prepare_text": {},
                        "optimize_tts": {},
                        "generate_audio": {"service": "XTTS"},
                    },
                },
                self.progress,
                threading.Event(),
            )
        self.assertEqual(
            ["clean_source", "prepare_text", "optimize_tts", "generate_audio"],
            [item["stage"] for item in result["artifacts"]],
        )
        with self.database.session() as session:
            plan = session.scalar(
                select(GenerationPlan).where(GenerationPlan.session_id == self.session.id)
            )
            active_segments = list(
                session.scalars(
                    select(GenerationSegment)
                    .where(GenerationSegment.plan_revision_id == plan.active_revision_id)
                    .order_by(GenerationSegment.ordinal)
                )
            )
            self.assertEqual(
                ["Reviewed optimized narration.", "A short paragraph."],
                [segment.text for segment in active_segments],
            )

    def test_llm_speech_optimization_runs_per_segment_without_mutating_plan_text(self):
        revision_id, _segment_ids = self.handlers._store_generation_plan(
            self.session.id,
            [{"original_sentence": "Chapter 3."}],
            settings={},
        )
        hydrated = {
            "llm_tts_optimization": True,
            "speech_optimization_mode": "guarded",
            "speech_plan_save_proposals": False,
            "llm_provider_configs": [],
            "llm_default_model": "local/test",
            "request_timeout_seconds": 30,
            "tts_optimization_model": "local/test",
        }

        def optimize(*_args, on_plan_batch=None, **_kwargs):
            if on_plan_batch:
                on_plan_batch([(0, "Chapter three.", {"version": 1})])
            return ["Chapter three."], OptimizationUsage()

        with self.database.session() as session:
            run = GenerationRun(
                session_id=self.session.id,
                plan_revision_id=revision_id,
                status="queued",
                settings_snapshot_json={
                    "text": {"llm_tts_optimization": True},
                    "tts": {"service": "XTTS"},
                },
            )
            session.add(run)
            session.flush()
            run_id = run.id

        with (
            mock.patch.object(self.handlers, "_with_database_llm_settings", return_value=hydrated),
            mock.patch(
                "pandrator.web.providers.tts_optimization.optimize_texts",
                side_effect=optimize,
            ),
            mock.patch(
                "pandrator.logic.tts_handler.text_to_audio",
                return_value=AudioSegment.silent(duration=25),
            ) as generate,
        ):
            result = self.handlers.run_generation(
                {"generation_run_id": run_id, "operation": "generate"},
                self.progress,
                threading.Event(),
            )
        self.assertEqual("completed", result["status"])
        self.assertEqual(generate.call_args.args[0], "Chapter three.")
        with self.database.session() as session:
            segment = session.scalar(select(GenerationSegment))
            self.assertEqual(segment.text, "Chapter 3.")
            self.assertEqual(segment.optimized_text, "Chapter three.")
            self.assertEqual(segment.optimization_status, "optimized")

    def test_reviewed_pronunciation_applies_without_llm_and_reaches_tts(self):
        revision_id, segment_ids = self.handlers._store_generation_plan(
            self.session.id,
            [{"text": "An existential threat.", "language": "en"}],
            settings={},
        )
        PronunciationLibrary(self.database).create(
            {
                "source_form": "existential threat",
                "phonetic": "egzistenszial fret",
                "language": "en",
                "status": "reviewed",
            }
        )
        with mock.patch(
            "pandrator.web.providers.tts_optimization.optimize_texts",
            side_effect=AssertionError("the dictionary-only path must not call an LLM"),
        ):
            optimized, model = optimize_in_run(
                self.handlers,
                self.session.id,
                segment_ids,
                ["An existential threat."],
                {
                    "llm_tts_optimization": False,
                    "apply_reviewed_pronunciations": True,
                    "language": "en",
                    "service": "XTTS",
                },
                threading.Event(),
                self.progress,
            )
        self.assertEqual(["An egzistenszial fret."], optimized)
        self.assertEqual("", model)
        with self.database.session() as session:
            self.assertEqual(
                "An existential threat.",
                plan_blocks.block_by_id(session, segment_ids[0]).text,
            )

        with self.database.session() as session:
            run = GenerationRun(
                session_id=self.session.id,
                plan_revision_id=revision_id,
                sequence_number=2,
                status="queued",
                settings_snapshot_json={
                    "text": {
                        "llm_tts_optimization": False,
                        "apply_reviewed_pronunciations": True,
                    },
                    "tts": {"service": "XTTS", "language": "en"},
                },
            )
            session.add(run)
            session.flush()
            run_id = run.id
        with mock.patch.object(
            self.handlers.tts_providers,
            "synthesize",
            return_value=AudioSegment.silent(duration=25),
        ) as synthesize:
            result = self.handlers.run_generation(
                {"generation_run_id": run_id, "operation": "generate"},
                self.progress,
                threading.Event(),
            )
        self.assertEqual("completed", result["status"])
        self.assertEqual("An egzistenszial fret.", synthesize.call_args.args[0])

    def test_reviewed_pronunciation_toggle_off_leaves_tts_text_untouched(self):
        _revision_id, segment_ids = self.handlers._store_generation_plan(
            self.session.id,
            [{"text": "An existential threat.", "language": "en"}],
            settings={},
        )
        PronunciationLibrary(self.database).create(
            {
                "source_form": "existential threat",
                "phonetic": "egzistenszial fret",
                "language": "en",
                "status": "reviewed",
            }
        )
        with mock.patch(
            "pandrator.web.providers.tts_optimization.optimize_texts",
            side_effect=AssertionError("the dictionary-only path must not call an LLM"),
        ):
            optimized, _model = optimize_in_run(
                self.handlers,
                self.session.id,
                segment_ids,
                ["An existential threat."],
                {
                    "llm_tts_optimization": False,
                    "apply_reviewed_pronunciations": False,
                    "language": "en",
                    "service": "XTTS",
                },
                threading.Event(),
                self.progress,
            )
        self.assertEqual(["An existential threat."], optimized)

    def test_selected_alternate_uses_its_pronunciation_language_and_backend(self):
        revision_id, segment_ids = self.handlers._store_generation_plan(
            self.session.id,
            [{"text": "An existential threat.", "language": "en"}],
            settings={},
        )
        library = PronunciationLibrary(self.database)
        library.create(
            {
                "source_form": "existential threat",
                "phonetic": "egzistenszial fret",
                "language": "en",
                "backend": "XTTS",
                "status": "reviewed",
            }
        )
        library.create(
            {
                "source_form": "existential threat",
                "phonetic": "egzystencjalny tret",
                "language": "pl",
                "backend": "ElevenLabs",
                "status": "reviewed",
            }
        )

        with self.database.session() as session:
            source_run = GenerationRun(
                session_id=self.session.id,
                plan_revision_id=revision_id,
                sequence_number=1,
                status="queued",
                settings_snapshot_json={
                    "text": {
                        "llm_tts_optimization": False,
                        "apply_reviewed_pronunciations": True,
                    },
                    "tts": {"service": "XTTS", "language": "en"},
                },
            )
            alternate_run = GenerationRun(
                session_id=self.session.id,
                plan_revision_id=revision_id,
                sequence_number=2,
                status="queued",
                settings_snapshot_json={
                    "text": {
                        "llm_tts_optimization": False,
                        "apply_reviewed_pronunciations": True,
                    },
                    "tts": {"service": "XTTS", "language": "en"},
                    "selected_segment_override": {
                        "tts": {
                            "service": "ElevenLabs",
                            "model": "eleven_multilingual_v2",
                            "voice": "alternate-voice",
                            "language": "pl",
                        }
                    },
                },
            )
            session.add_all([source_run, alternate_run])
            session.flush()
            source_run_id = source_run.id
            alternate_run_id = alternate_run.id

        synthesis = []

        def synthesize(text, settings, **_kwargs):
            synthesis.append((text, dict(settings)))
            return AudioSegment.silent(duration=25)

        with (
            mock.patch.object(
                self.handlers.tts_providers,
                "synthesize",
                side_effect=synthesize,
            ),
            mock.patch.object(
                self.handlers,
                "_optimize_generation_texts",
                wraps=self.handlers._optimize_generation_texts,
            ) as optimize,
        ):
            source_result = self.handlers.run_generation(
                {"generation_run_id": source_run_id, "operation": "generate"},
                self.progress,
                threading.Event(),
            )
            alternate_result = self.handlers.run_generation(
                {
                    "generation_run_id": alternate_run_id,
                    "operation": "regenerate",
                },
                self.progress,
                threading.Event(),
            )

        self.assertEqual("completed", source_result["status"])
        self.assertEqual("completed", alternate_result["status"])
        self.assertEqual("An egzistenszial fret.", synthesis[0][0])
        self.assertEqual("An egzystencjalny tret.", synthesis[1][0])
        self.assertEqual("XTTS", synthesis[0][1]["service"])
        self.assertEqual("ElevenLabs", synthesis[1][1]["service"])
        alternate_context = optimize.call_args_list[1].kwargs["pronunciation_settings"]
        self.assertEqual("ElevenLabs", alternate_context["service"])
        self.assertLessEqual(
            set(alternate_context),
            {"service", "tts_service", "backend", "openai_audio_endpoint"},
        )
        self.assertNotIn("api_key", alternate_context)
        self.assertNotIn("provider_configs", alternate_context)
        with self.database.session() as session:
            segment = plan_blocks.block_by_id(session, segment_ids[0])
            self.assertEqual("An existential threat.", segment.text)

    def test_custom_alternate_pronunciation_uses_catalogue_provider_id(self):
        _revision_id, segment_ids = self.handlers._store_generation_plan(
            self.session.id,
            [{"text": "An existential threat.", "language": "en"}],
            settings={},
        )
        PronunciationLibrary(self.database).create(
            {
                "source_form": "existential threat",
                "phonetic": "egzystencjalny tret",
                "language": "pl",
                "backend": "catalogue-provider",
                "status": "reviewed",
            }
        )
        optimized, _model = optimize_in_run(
            self.handlers,
            self.session.id,
            segment_ids,
            ["An existential threat."],
            {
                "llm_tts_optimization": False,
                "apply_reviewed_pronunciations": True,
                "language": "en",
                "service": "XTTS",
            },
            threading.Event(),
            self.progress,
            pronunciation_settings={
                "service": "Custom",
                "openai_audio_endpoint": "catalogue-provider",
            },
            pronunciation_language="pl",
        )
        self.assertEqual(["An egzystencjalny tret."], optimized)

    def test_structured_alternate_pronunciation_is_protected_once(self):
        _revision_id, segment_ids = self.handlers._store_generation_plan(
            self.session.id,
            [{"text": "An existential threat.", "language": "en"}],
            settings={},
        )
        library = PronunciationLibrary(self.database)
        entry = library.create(
            {
                "source_form": "existential threat",
                "phonetic": "egzystencjalny tret",
                "language": "pl",
                "backend": "ElevenLabs",
                "status": "reviewed",
            }
        )
        hydrated = {
            "llm_tts_optimization": True,
            "speech_optimization_mode": "guarded",
            "speech_plan_save_proposals": False,
            "llm_provider_configs": [],
            "llm_default_model": "local/test",
            "request_timeout_seconds": 30,
            "tts_optimization_model": "local/test",
            "service": "XTTS",
            "language": "en",
        }
        seen = {}

        def optimize(*_args, on_batch=None, on_plan_batch=None, **kwargs):
            seen["languages"] = list(kwargs["languages"])
            seen["voice_languages"] = list(kwargs["voice_languages"])
            known = kwargs["known_pronunciation_resolver"]("An existential threat.", "pl")
            seen["known"] = known
            if on_batch:
                on_batch([(0, "An egzystencjalny tret.")])
            if on_plan_batch:
                on_plan_batch(
                    [
                        (
                            0,
                            "An egzystencjalny tret.",
                            {
                                "version": 1,
                                "source_hash": self.handlers._optimization_text_hash(
                                    "An existential threat."
                                ),
                                "mode_requested": "guarded",
                                "model": "local/test",
                            },
                        )
                    ]
                )
            return ["An egzystencjalny tret."], OptimizationUsage()

        with (
            mock.patch.object(
                self.handlers,
                "_with_database_llm_settings",
                return_value=hydrated,
            ),
            mock.patch(
                "pandrator.web.providers.tts_optimization.optimize_texts",
                side_effect=optimize,
            ),
        ):
            optimized, _model = optimize_in_run(
                self.handlers,
                self.session.id,
                segment_ids,
                ["An existential threat."],
                hydrated,
                threading.Event(),
                self.progress,
                pronunciation_settings={"service": "ElevenLabs"},
                pronunciation_language="pl",
            )

        self.assertEqual(["An egzystencjalny tret."], optimized)
        self.assertEqual(["pl"], seen["languages"])
        self.assertEqual(["pl"], seen["voice_languages"])
        self.assertEqual([entry["id"]], [item["id"] for item in seen["known"]])
        self.assertEqual(
            "egzystencjalny tret",
            seen["known"][0]["phonetic"].replace("-", ""),
        )

    def test_saved_structured_alternate_plan_reuses_matching_pronunciation_context(self):
        _revision_id, segment_ids = self.handlers._store_generation_plan(
            self.session.id,
            [{"text": "An existential threat.", "language": "en"}],
            settings={},
        )
        entry = PronunciationLibrary(self.database).create(
            {
                "source_form": "existential threat",
                "phonetic": "egzystencjalny tret",
                "language": "pl",
                "backend": "ElevenLabs",
                "status": "reviewed",
            }
        )
        with self.database.session() as session:
            segment = plan_blocks.block_by_id(session, segment_ids[0])
            segment.optimized_text = "An egzystencjalny tret."
            segment.optimization_source_hash = self.handlers._optimization_text_hash(
                "An existential threat."
            )
            segment.optimization_status = "optimized"
            segment.optimization_model = "local/test"
            segment.speech_plan_json = {
                "source_hash": self.handlers._optimization_text_hash("An existential threat."),
                "mode_requested": "guarded",
                "model": "local/test",
                "prompt_revision": SPEECH_PROMPT_REVISION,
                "language": "pl",
                "voice_language": "pl",
                "known_pronunciations": [
                    {
                        "entry_id": entry["id"],
                        "entry_revision": entry["revision"],
                    }
                ],
            }
        settings = {
            "llm_tts_optimization": True,
            "speech_optimization_mode": "guarded",
            "apply_reviewed_pronunciations": True,
            "use_existing_speech_plans": True,
            "llm_provider_configs": [],
            "llm_default_model": "local/test",
            "request_timeout_seconds": 30,
            "tts_optimization_model": "local/test",
            "service": "XTTS",
            "language": "en",
        }
        with mock.patch(
            "pandrator.web.providers.tts_optimization.optimize_texts",
            side_effect=AssertionError("matching alternate plan must be reused"),
        ):
            optimized, _model = optimize_in_run(
                self.handlers,
                self.session.id,
                segment_ids,
                ["An existential threat."],
                settings,
                threading.Event(),
                self.progress,
                pronunciation_settings={"service": "ElevenLabs"},
                pronunciation_language="pl",
            )
        self.assertEqual(["An egzystencjalny tret."], optimized)

    def test_saved_source_plan_replans_for_explicit_alternate_language_and_persists_context(self):
        _revision_id, segment_ids = self.handlers._store_generation_plan(
            self.session.id,
            [{"text": "An existential threat.", "language": "en"}],
            settings={},
        )
        source_hash = self.handlers._optimization_text_hash("An existential threat.")
        with self.database.session() as session:
            segment = plan_blocks.block_by_id(session, segment_ids[0])
            segment.optimized_text = "A source-language saved plan."
            segment.optimization_source_hash = source_hash
            segment.optimization_status = "optimized"
            segment.optimization_model = "local/test"
            segment.speech_plan_json = {
                "source_hash": source_hash,
                "mode_requested": "guarded",
                "model": "local/test",
                "language": "en",
                "voice_language": "en",
                "known_pronunciations": [],
            }
        hydrated = {
            "llm_tts_optimization": True,
            "speech_optimization_mode": "guarded",
            "speech_plan_save_proposals": False,
            "llm_provider_configs": [],
            "llm_default_model": "local/test",
            "request_timeout_seconds": 30,
            "tts_optimization_model": "local/test",
            "service": "XTTS",
            "language": "en",
        }
        seen = {}

        def optimize(*_args, on_batch=None, on_plan_batch=None, **kwargs):
            seen["languages"] = list(kwargs["languages"])
            seen["voice_languages"] = list(kwargs["voice_languages"])
            revised = "A freshly planned alternate sentence."
            plan = {
                "version": 1,
                "source_hash": source_hash,
                "mode_requested": "guarded",
                "mode_used": "guarded",
                "model": "local/test",
                "language": "pl",
                "voice_language": "pl",
                "known_pronunciations": [],
            }
            if on_batch:
                on_batch([(0, revised)])
            if on_plan_batch:
                on_plan_batch([(0, revised, plan)])
            return [revised], OptimizationUsage()

        with (
            mock.patch.object(
                self.handlers,
                "_with_database_llm_settings",
                return_value=hydrated,
            ),
            mock.patch(
                "pandrator.web.providers.tts_optimization.optimize_texts",
                side_effect=optimize,
            ),
        ):
            optimized, _model = optimize_in_run(
                self.handlers,
                self.session.id,
                segment_ids,
                ["An existential threat."],
                {
                    **hydrated,
                    "use_existing_speech_plans": True,
                },
                threading.Event(),
                self.progress,
                pronunciation_settings={"service": "ElevenLabs"},
                pronunciation_language="pl",
            )

        self.assertEqual(["A freshly planned alternate sentence."], optimized)
        self.assertEqual(["pl"], seen["languages"])
        self.assertEqual(["pl"], seen["voice_languages"])
        with self.database.session() as session:
            segment = plan_blocks.block_by_id(session, segment_ids[0])
            self.assertEqual("pl", segment.speech_plan_json["language"])
            self.assertEqual("pl", segment.speech_plan_json["voice_language"])

    def test_reviewed_pronunciation_reapplies_when_saved_speech_text_is_reused(self):
        _revision_id, segment_ids = self.handlers._store_generation_plan(
            self.session.id,
            [{"text": "An existential threat.", "language": "en"}],
            settings={},
        )
        PronunciationLibrary(self.database).create(
            {
                "source_form": "existential threat",
                "phonetic": "egzistenszial fret",
                "language": "en",
                "status": "reviewed",
            }
        )
        with self.database.session() as session:
            segment = plan_blocks.block_by_id(session, segment_ids[0])
            segment.optimized_text = "An existential threat."
            segment.optimization_source_hash = self.handlers._optimization_text_hash(
                "An existential threat."
            )
            segment.optimization_status = "optimized"
            segment.optimization_model = "local/test"
        settings = {
            "llm_tts_optimization": False,
            "apply_reviewed_pronunciations": True,
            "use_existing_speech_plans": True,
            "language": "en",
            "service": "XTTS",
        }
        with mock.patch(
            "pandrator.web.providers.tts_optimization.optimize_texts",
            side_effect=AssertionError("saved-plan reuse must not call an LLM"),
        ):
            optimized, _model = optimize_in_run(
                self.handlers,
                self.session.id,
                segment_ids,
                ["An existential threat."],
                settings,
                threading.Event(),
                self.progress,
            )
        self.assertEqual(["An egzistenszial fret."], optimized)

    def test_legacy_rewrites_reuse_unplanned_blocks_with_pronunciations(self):
        PronunciationLibrary(self.database).create(
            {
                "source_form": "existential threat",
                "phonetic": "egzistenszial fret",
                "language": "en",
                "status": "reviewed",
            }
        )
        for stored_mode in ("legacy", ""):
            with self.subTest(stored_mode=stored_mode):
                session = self.sessions.create(f"Legacy rewrite {stored_mode or 'default'}")
                _revision_id, segment_ids = self.handlers._store_generation_plan(
                    session.id,
                    [
                        {"text": "An existential threat.", "language": "en"},
                        {"text": "A plain second line.", "language": "en"},
                    ],
                    settings={},
                )
                with self.database.session() as db_session:
                    segment = plan_blocks.block_by_id(db_session, segment_ids[0])
                    segment.optimized_text = "An old rewrite of an existential threat."
                    segment.optimization_source_hash = self.handlers._optimization_text_hash(
                        "An existential threat."
                    )
                    segment.optimization_status = "optimized"
                    segment.optimization_model = "local/test"
                    segment.speech_plan_json = {}
                hydrated = {
                    "llm_tts_optimization": True,
                    "speech_optimization_mode": stored_mode,
                    "speech_plan_save_proposals": False,
                    "apply_reviewed_pronunciations": True,
                    "llm_provider_configs": [],
                    "llm_default_model": "local/test",
                    "request_timeout_seconds": 30,
                    "tts_optimization_model": "local/test",
                    "service": "XTTS",
                    "language": "en",
                }
                received = {}

                def optimize(texts, *_args, received=received, **_kwargs):
                    received["texts"] = list(texts)
                    return ["A guarded second line."], OptimizationUsage()

                with (
                    mock.patch.object(
                        self.handlers,
                        "_with_database_llm_settings",
                        return_value=hydrated,
                    ),
                    mock.patch(
                        "pandrator.web.providers.tts_optimization.optimize_texts",
                        side_effect=optimize,
                    ),
                ):
                    optimized, _model = optimize_in_run(
                        self.handlers,
                        session.id,
                        segment_ids,
                        ["An existential threat.", "A plain second line."],
                        hydrated,
                        threading.Event(),
                        self.progress,
                    )
                self.assertEqual(
                    [
                        "An old rewrite of an egzistenszial fret.",
                        "A guarded second line.",
                    ],
                    optimized,
                )
                self.assertEqual(["A plain second line."], received["texts"])

    def test_manual_spoken_override_is_used_without_llm_or_saved_plan_reuse(self):
        _revision_id, segment_ids = self.handlers._store_generation_plan(
            self.session.id,
            [{"text": "Read IARF aloud.", "language": "en"}],
            settings={},
        )
        PronunciationLibrary(self.database).create(
            {
                "source_form": "IARF",
                "phonetic": "eye arf",
                "language": "en",
                "status": "reviewed",
            }
        )
        generation = GenerationService(
            self.database,
            JobQueue(self.database),
            WorkspaceSettingsService(self.database),
        )
        with self.database.session() as session:
            segment = plan_blocks.block_by_id(session, segment_ids[0])
            generation._apply_segment_changes(
                session,
                segment,
                {"optimized_text": "Read I A R F aloud."},
            )

        optimized, model = optimize_in_run(
            self.handlers,
            self.session.id,
            segment_ids,
            ["Read IARF aloud."],
            {
                "llm_tts_optimization": False,
                "apply_reviewed_pronunciations": True,
                "use_existing_speech_plans": False,
                "language": "en",
                "service": "XTTS",
            },
            threading.Event(),
            self.progress,
        )

        self.assertEqual(["Read I A R F aloud."], optimized)
        self.assertEqual("", model)
        with self.database.session() as session:
            segment = plan_blocks.block_by_id(session, segment_ids[0])
            self.assertEqual("Read IARF aloud.", segment.text)
            self.assertEqual("manual_override", segment.speech_plan_json["status"])

    def test_structured_speech_plan_is_persisted_and_pronunciation_stays_proposed(self):
        _revision_id, segment_ids = self.handlers._store_generation_plan(
            self.session.id,
            [{"text": "Imaoka arrived.", "language": "en"}],
            settings={},
        )
        hydrated = {
            "llm_tts_optimization": True,
            "speech_optimization_mode": "guarded",
            "speech_plan_save_proposals": True,
            "llm_provider_configs": [],
            "llm_default_model": "local/test",
            "request_timeout_seconds": 30,
            "tts_optimization_model": "local/test",
            "service": "XTTS",
            "language": "en",
        }
        plan = {
            "version": 1,
            "case_id": "case-1",
            "status": "valid",
            "mode_requested": "guarded",
            "mode_used": "guarded",
            "model": "local/test",
            "source_hash": self.handlers._optimization_text_hash("Imaoka arrived."),
            "language": "en",
            "voice_language": "en",
            "compiled_text": "eemahohkah arrived.",
            "known_pronunciations": [],
            "candidates": [
                {
                    "id": "P1",
                    "text": "Imaoka",
                    "task": "pronunciation",
                    "signals": ["foreign_name_shape"],
                }
            ],
            "decisions": [
                {
                    "span_id": "P1",
                    "action": "pronounce",
                    "spoken": "ee-mah-oh-kah",
                    "confidence": "high",
                }
            ],
            "discoveries": [],
            "validation": {"valid": True, "errors": [], "warnings": []},
        }

        def optimize(*_args, on_batch=None, on_plan_batch=None, **_kwargs):
            if on_batch:
                on_batch([(0, "eemahohkah arrived.")])
            if on_plan_batch:
                on_plan_batch([(0, "eemahohkah arrived.", plan)])
            return ["eemahohkah arrived."], OptimizationUsage()

        with (
            mock.patch.object(
                self.handlers,
                "_with_database_llm_settings",
                return_value=hydrated,
            ),
            mock.patch(
                "pandrator.web.providers.tts_optimization.optimize_texts",
                side_effect=optimize,
            ),
        ):
            optimized, _model = optimize_in_run(
                self.handlers,
                self.session.id,
                segment_ids,
                ["Imaoka arrived."],
                hydrated,
                threading.Event(),
                self.progress,
            )

        self.assertEqual(["eemahohkah arrived."], optimized)
        with self.database.session() as session:
            segment = plan_blocks.block_by_id(session, segment_ids[0])
            proposal = session.scalar(select(PronunciationEntry))
            self.assertEqual("Imaoka arrived.", segment.text)
            self.assertEqual("eemahohkah arrived.", segment.optimized_text)
            self.assertEqual("valid", segment.speech_plan_json["status"])
            self.assertEqual(proposal.id, segment.speech_plan_json["proposals"][0]["id"])
            self.assertEqual("proposed", proposal.status)

    def test_reviewed_document_optimization_keeps_display_and_speech_fields_separate(self):
        _revision_id, segment_ids = self.handlers._store_generation_plan(
            self.session.id,
            [
                {
                    "text": "Dr. Imaoka arrived.",
                    "tts_optimized_sentence": "Doctor eemahohkah arrived.",
                    "speech_plan": {
                        "version": 1,
                        "status": "valid",
                        "model": "local/test",
                    },
                }
            ],
            settings={},
        )
        with self.database.session() as session:
            segment = plan_blocks.block_by_id(session, segment_ids[0])
            self.assertEqual("Dr. Imaoka arrived.", segment.text)
            self.assertEqual(
                "Doctor eemahohkah arrived.",
                segment.optimized_text,
            )
            self.assertEqual("valid", segment.speech_plan_json["status"])

    def test_generation_late_reporting_error_preserves_native_cancellation_and_saved_take(self):
        revision_id, segment_ids = self.handlers._store_generation_plan(
            self.session.id, [{"text": "Narration."}], settings={}
        )
        with self.database.session() as db:
            run = GenerationRun(
                session_id=self.session.id,
                plan_revision_id=revision_id,
                status="queued",
                settings_snapshot_json={"tts": {"service": "XTTS"}},
            )
            db.add(run)
            db.flush()
            run_id = run.id
        generation = GenerationService(
            self.database,
            JobQueue(self.database),
            WorkspaceSettingsService(self.database),
            artifacts=self.artifacts,
        )
        error = RuntimeError("Injected reporting error after cancellation")
        observed = {}

        def progress(_value, detail=None):
            if detail == "Generated passage 1 of 1":
                generation.cancel(run_id)
                with self.database.session() as db:
                    observed["updated_at"] = db.get(GenerationRun, run_id).updated_at
                raise error

        with (
            mock.patch(
                "pandrator.logic.tts_handler.text_to_audio",
                return_value=AudioSegment.silent(duration=25),
            ),
            self.assertRaises(RuntimeError) as raised,
        ):
            self.handlers.run_generation(
                {"generation_run_id": run_id, "operation": "generate"},
                progress,
                threading.Event(),
            )
        self.assertIs(error, raised.exception)
        with self.database.session() as db:
            run = db.get(GenerationRun, run_id)
            self.assertEqual("canceled", run.status)
            self.assertEqual(observed["updated_at"], run.updated_at)
            self.assertEqual("completed", plan_blocks.block_by_id(db, segment_ids[0]).status)
            take = db.scalar(select(AudioTake))
            self.assertEqual("completed", take.status)
            self.assertTrue(take.is_active)
            self.assertTrue(self.artifacts.resolve(take.artifact_id)[1].is_file())

    def _check_native_generation_finish_stop(self, action, *, output_parent=False):
        revision_id, segment_ids = self.handlers._store_generation_plan(
            self.session.id, [{"text": "Keep this completed take."}], settings={}
        )
        with self.database.session() as db:
            run = GenerationRun(
                session_id=self.session.id,
                plan_revision_id=revision_id,
                status="queued",
                settings_snapshot_json={"tts": {"service": "XTTS"}},
            )
            db.add(run)
            db.flush()
            run_id = run.id
        source_run_id = None
        if output_parent:
            source_run_id = run_id
            with mock.patch(
                "pandrator.logic.tts_handler.text_to_audio",
                return_value=AudioSegment.silent(duration=20),
            ):
                self.handlers.run_generation(
                    {"generation_run_id": source_run_id}, self.progress, threading.Event()
                )
            with self.database.session() as db:
                source = db.get(GenerationRun, source_run_id)
                source_updated_at = source.updated_at
                child = GenerationRun(
                    session_id=self.session.id,
                    plan_revision_id=revision_id,
                    sequence_number=2,
                    status="queued",
                    operation="regenerate",
                    source_generation_run_id=source_run_id,
                    output_generation_run_id=source_run_id,
                    settings_snapshot_json=dict(source.settings_snapshot_json),
                )
                db.add(child)
                db.flush()
                run_id = child.id
        job = self.handlers.jobs.enqueue(
            "generation.run", {"generation_run_id": run_id}, session_id=self.session.id
        )
        with self.database.session() as db:
            db.get(GenerationRun, run_id).job_id = job.id
        claimed = self.handlers.jobs.claim("finish-stop-fixture")
        service = GenerationService(
            self.database, self.handlers.jobs, WorkspaceSettingsService(self.database)
        )
        observed = {}

        def progress(_value, detail=None):
            if detail == "Generated passage 1 of 1":
                response = (
                    service.request_pause(run_id) if action == "pause" else service.cancel(run_id)
                )
                observed["status"] = response["status"]
                with self.database.session() as db:
                    take = db.scalar(
                        select(AudioTake)
                        .where(AudioTake.generation_run_id == (source_run_id or run_id))
                        .order_by(AudioTake.created_at.desc())
                    )
                    observed["take_id"] = take.id
                    observed["path"] = self.paths.managed_path(
                        db.get(Artifact, take.artifact_id).relative_path
                    )
                    observed["bytes"] = observed["path"].read_bytes()

        with mock.patch(
            "pandrator.logic.tts_handler.text_to_audio",
            return_value=AudioSegment.silent(duration=25),
        ) as synthesize:
            result = self.handlers.run_generation(
                {
                    "generation_run_id": run_id,
                    "operation": "regenerate" if output_parent else "generate",
                },
                progress,
                threading.Event(),
            )
        self.assertEqual(1, synthesize.call_count)
        expected = "paused" if action == "pause" else "cancel_requested"
        self.assertEqual(expected, result["status"])
        with self.database.session() as db:
            self.assertEqual(expected, db.get(GenerationRun, run_id).status)
            self.assertEqual("completed", plan_blocks.block_by_id(db, segment_ids[0]).status)
            self.assertTrue(db.get(AudioTake, observed["take_id"]).is_active)
            if source_run_id:
                source = db.get(GenerationRun, source_run_id)
                self.assertEqual("completed", source.status)
                self.assertEqual(source_updated_at, source.updated_at)
        self.assertEqual(observed["bytes"], observed["path"].read_bytes())
        if action == "pause":
            self.handlers.jobs.complete(
                job.id, "finish-stop-fixture", result, lease_generation=claimed.lease_generation
            )
            with self.database.session() as db:
                self.assertEqual("paused", db.get(GenerationRun, run_id).status)
            resumed = service.resume(run_id)
            self.assertEqual("queued", resumed["status"])
            resume_job = self.handlers.jobs.claim("finish-resume-fixture")
            self.assertEqual(resumed["job_id"], resume_job.id)
            with mock.patch("pandrator.logic.tts_handler.text_to_audio") as synthesize:
                resumed_result = self.handlers.run_generation(
                    resume_job.payload_json, self.progress, threading.Event()
                )
            synthesize.assert_not_called()
            self.assertEqual(
                ("completed", 0, 1),
                (resumed_result["status"], resumed_result["generated"], resumed_result["skipped"]),
            )
            self.assertEqual(observed["bytes"], observed["path"].read_bytes())
            self.handlers.jobs.complete(
                resume_job.id,
                "finish-resume-fixture",
                resumed_result,
                lease_generation=resume_job.lease_generation,
            )
        else:
            self.assertTrue(
                self.handlers.jobs.cancel_owned(
                    job.id, "finish-stop-fixture", lease_generation=claimed.lease_generation
                )
            )
            with self.database.session() as db:
                self.assertEqual("canceled", db.get(GenerationRun, run_id).status)

    def test_native_pause_during_last_take_reporting_preserves_resume(self):
        self._check_native_generation_finish_stop("pause")

    def test_native_cancel_during_last_take_reporting_preserves_job_acknowledgement(self):
        self._check_native_generation_finish_stop("cancel")

    def test_native_pause_during_regeneration_keeps_output_parent_completed(self):
        self._check_native_generation_finish_stop("pause", output_parent=True)

    def test_native_cancel_during_regeneration_keeps_output_parent_completed(self):
        self._check_native_generation_finish_stop("cancel", output_parent=True)

    def test_generation_postpasses_preserve_native_cancellation_and_job_acknowledgement(self):
        with self.database.immediate_session() as db:
            db.get(SessionRecord, self.session.id).workflow_kind = "voiceover"
        service = GenerationService(
            self.database, self.handlers.jobs, WorkspaceSettingsService(self.database)
        )
        for mode, target, count_key in (
            (
                "legacy",
                "pandrator.web.repair.voiceover_repair.repair_early_blocks",
                "repaired_blocks",
            ),
            (
                "passage",
                "pandrator.web.repair.voiceover_regroup.repair_regroup_blocks",
                "regrouped_groups",
            ),
        ):
            for owned_job in (False, True):
                with self.subTest(mode=mode, owned_job=owned_job):
                    settings = {
                        "service": "XTTS",
                        "speech_block_generation_mode": mode,
                        "speech_block_early_repair_enabled": mode == "legacy",
                        "speech_block_regroup_enabled": mode == "passage",
                    }
                    revision_id, segment_ids = self.handlers._store_generation_plan(
                        self.session.id,
                        [{"text": "Keep this completed take."}],
                        settings=settings,
                        force_new=True,
                    )
                    with self.database.session() as db:
                        run = GenerationRun(
                            session_id=self.session.id,
                            plan_revision_id=revision_id,
                            sequence_number=int(
                                db.scalar(
                                    select(func.max(GenerationRun.sequence_number)).where(
                                        GenerationRun.session_id == self.session.id
                                    )
                                )
                                or 0
                            )
                            + 1,
                            status="queued",
                            settings_snapshot_json={"tts": settings},
                        )
                        db.add(run)
                        db.flush()
                        run_id = run.id
                    if owned_job:
                        job = self.handlers.jobs.enqueue(
                            "generation.run",
                            {"generation_run_id": run_id},
                            session_id=self.session.id,
                        )
                        with self.database.session() as db:
                            db.get(GenerationRun, run_id).job_id = job.id
                        claimed = self.handlers.jobs.claim("postpass-fixture")
                        self.assertEqual(job.id, claimed.id)
                    observed = {}

                    def cancel_postpass(
                        handler,
                        sent_run_id,
                        _progress,
                        _event,
                        *,
                        stage_job_id=None,
                        run_id=run_id,
                        observed=observed,
                        owned_job=owned_job,
                        count_key=count_key,
                    ):
                        self.assertIs(self.handlers, handler)
                        self.assertEqual(run_id, sent_run_id)
                        observed["stage_job_id"] = stage_job_id
                        observed["status"] = service.cancel(run_id)["status"]
                        with self.database.session() as db:
                            current = db.get(GenerationRun, run_id)
                            observed["updated_at"] = current.updated_at
                            observed["cancel_requested"] = current.cancel_requested
                            take = db.scalar(
                                select(AudioTake).where(AudioTake.generation_run_id == run_id)
                            )
                            artifact = db.get(Artifact, take.artifact_id)
                            observed["take_id"] = take.id
                            observed["artifact_id"] = artifact.id
                            observed["path"] = self.paths.managed_path(artifact.relative_path)
                            observed["bytes"] = observed["path"].read_bytes()
                        if owned_job:
                            return {count_key: 0}
                        raise RuntimeError("Injected postpass failure after native cancellation")

                    with (
                        mock.patch(target, side_effect=cancel_postpass),
                        mock.patch(
                            "pandrator.logic.tts_handler.text_to_audio",
                            return_value=AudioSegment.silent(duration=25),
                        ) as synthesize,
                    ):
                        result = self.handlers.run_generation(
                            {"generation_run_id": run_id}, self.progress, threading.Event()
                        )
                    self.assertEqual(1, synthesize.call_count)
                    self.assertIsNone(observed["stage_job_id"])
                    expected_status = "cancel_requested" if owned_job else "canceled"
                    self.assertEqual(expected_status, observed["status"])
                    self.assertEqual(expected_status, result["status"])
                    with self.database.session() as db:
                        current = db.get(GenerationRun, run_id)
                        self.assertEqual(expected_status, current.status)
                        self.assertEqual(observed["updated_at"], current.updated_at)
                        self.assertEqual(observed["cancel_requested"], current.cancel_requested)
                        take = db.get(AudioTake, observed["take_id"])
                        self.assertEqual(observed["artifact_id"], take.artifact_id)
                        self.assertTrue(take.is_active)
                        self.assertEqual("completed", take.status)
                        self.assertEqual(
                            "completed", plan_blocks.block_by_id(db, segment_ids[0]).status
                        )
                    self.assertEqual(observed["bytes"], observed["path"].read_bytes())
                    if owned_job:
                        self.assertTrue(
                            self.handlers.jobs.cancel_owned(
                                job.id,
                                "postpass-fixture",
                                lease_generation=claimed.lease_generation,
                            )
                        )
                        with self.database.session() as db:
                            self.assertEqual("canceled", db.get(GenerationRun, run_id).status)
                            self.assertFalse(db.get(GenerationRun, run_id).cancel_requested)

    def test_repair_early_generation_blocks_forwards_stage_job_id(self):
        cancel = threading.Event()
        with mock.patch(
            "pandrator.web.repair.voiceover_repair.repair_early_blocks",
            return_value={"repaired_blocks": 0},
        ) as repair:
            result = self.handlers._repair_early_generation_blocks(
                "run-1", self.progress, cancel, stage_job_id="repair-job-1"
            )
        self.assertEqual({"repaired_blocks": 0}, result)
        repair.assert_called_once_with(
            self.handlers,
            "run-1",
            self.progress,
            cancel,
            stage_job_id="repair-job-1",
        )

    def test_generation_reporting_failure_preserves_committed_take_and_resume_checkpoint(self):
        revision_id, segment_ids = self.handlers._store_generation_plan(
            self.session.id, [{"text": "First."}, {"text": "Second."}], settings={}
        )
        with self.database.session() as db:
            run = GenerationRun(
                session_id=self.session.id,
                plan_revision_id=revision_id,
                status="queued",
                settings_snapshot_json={
                    "text": {"llm_tts_optimization": False},
                    "tts": {"service": "XTTS"},
                },
            )
            db.add(run)
            db.flush()
            run_id = run.id
        error = RuntimeError("Injected take reporting failure")
        observed = {}

        def progress(_value, detail=None):
            if detail == "Generated passage 1 of 2":
                with self.database.session() as db:
                    segment = plan_blocks.block_by_id(db, segment_ids[0])
                    take = db.scalar(
                        select(AudioTake).where(AudioTake.generation_segment_id == segment.id)
                    )
                    observed.update(
                        status=segment.status,
                        updated_at=segment.updated_at,
                        take_id=take.id,
                        artifact_id=take.artifact_id,
                    )
                raise error

        with (
            mock.patch(
                "pandrator.logic.tts_handler.text_to_audio",
                return_value=AudioSegment.silent(duration=25),
            ) as synthesize,
            self.assertRaises(RuntimeError) as raised,
        ):
            self.handlers.run_generation(
                {"generation_run_id": run_id, "operation": "generate"},
                progress,
                threading.Event(),
            )
        self.assertIs(error, raised.exception)
        self.assertEqual(1, synthesize.call_count)
        self.assertEqual("completed", observed["status"])
        with self.database.session() as db:
            self.assertEqual("failed", db.get(GenerationRun, run_id).status)
            segment = plan_blocks.block_by_id(db, segment_ids[0])
            self.assertEqual("completed", segment.status)
            self.assertEqual(observed["updated_at"], segment.updated_at)
            take = db.get(AudioTake, observed["take_id"])
            self.assertEqual("completed", take.status)
            self.assertTrue(take.is_active)
        _artifact, take_path = self.artifacts.resolve(observed["artifact_id"])
        original_take_bytes = take_path.read_bytes()
        with mock.patch(
            "pandrator.logic.tts_handler.text_to_audio",
            return_value=AudioSegment.silent(duration=25),
        ) as synthesize:
            resumed = self.handlers.run_generation(
                {"generation_run_id": run_id, "operation": "resume"},
                self.progress,
                threading.Event(),
            )
        self.assertEqual(1, synthesize.call_count)
        self.assertEqual(
            ("completed", 1, 1),
            (
                resumed["status"],
                resumed["generated"],
                resumed["skipped"],
            ),
        )
        self.assertEqual(original_take_bytes, take_path.read_bytes())
        with self.database.session() as db:
            self.assertEqual(
                ["completed", "completed"],
                list(
                    db.scalars(
                        select(GenerationSegment.status)
                        .where(GenerationSegment.id.in_(segment_ids))
                        .order_by(GenerationSegment.ordinal)
                    )
                ),
            )
            self.assertEqual(2, db.scalar(select(func.count()).select_from(AudioTake)))
            self.assertEqual(
                observed["artifact_id"], db.get(AudioTake, observed["take_id"]).artifact_id
            )

    def test_generation_progress_has_no_phantom_optimization_reserve(self):
        revision_id, _ = self.handlers._store_generation_plan(
            self.session.id,
            [{"text": "First."}, {"text": "Second."}],
            settings={},
        )
        with self.database.session() as session:
            run = GenerationRun(
                session_id=self.session.id,
                plan_revision_id=revision_id,
                status="queued",
                settings_snapshot_json={
                    "text": {"llm_tts_optimization": False},
                    "tts": {"service": "XTTS"},
                },
            )
            session.add(run)
            session.flush()
            run_id = run.id
        updates = []

        with mock.patch(
            "pandrator.logic.tts_handler.text_to_audio",
            return_value=AudioSegment.silent(duration=25),
        ):
            result = self.handlers.run_generation(
                {"generation_run_id": run_id, "operation": "generate"},
                lambda value, detail=None: updates.append((value, detail)),
                threading.Event(),
            )

        self.assertEqual("completed", result["status"])
        self.assertEqual(
            0.0,
            next(
                value for value, detail in updates if detail == "Generating speech: passage 1 of 2"
            ),
        )
        self.assertEqual(
            0.5, next(value for value, detail in updates if detail == "Generated passage 1 of 2")
        )
        self.assertEqual(
            1.0, next(value for value, detail in updates if detail == "Generated passage 2 of 2")
        )

    def test_generation_streams_negotiated_batches_and_commits_each_take_in_order(self):
        revision_id, segment_ids = self.handlers._store_generation_plan(
            self.session.id,
            [{"text": f"Sentence {index}."} for index in range(3)],
            settings={},
        )
        with self.database.session() as session:
            run = GenerationRun(
                session_id=self.session.id,
                plan_revision_id=revision_id,
                status="queued",
                settings_snapshot_json={
                    "text": {"llm_tts_optimization": False},
                    "tts": {
                        "service": "kobold_qwen",
                        "model": "Prebuilt Voices",
                        "voice": "Ryan",
                        "tts_batch_size": 2,
                    },
                },
            )
            session.add(run)
            session.flush()
            run_id = run.id

        observed_completed_counts = []

        def stream(items, *, batch_size, **_options):
            self.assertEqual(2, batch_size)
            self.assertEqual(segment_ids, [item.id for item in items])
            for index, item in enumerate(items):
                with self.database.session() as session:
                    observed_completed_counts.append(
                        session.scalar(
                            select(func.count())
                            .select_from(AudioTake)
                            .where(AudioTake.generation_run_id == run_id)
                        )
                    )
                yield TtsBatchResult(
                    id=item.id,
                    audio=AudioSegment.silent(duration=25 + index),
                )

        with (
            mock.patch.object(
                self.handlers.tts_providers,
                "synthesis_capabilities",
                return_value=TtsCapabilities(
                    batch_synthesis=True,
                    streaming_batch=True,
                    max_batch_size=32,
                ),
            ),
            mock.patch.object(
                self.handlers.tts_providers,
                "synthesize_batch",
                side_effect=stream,
            ) as generate_batch,
            mock.patch.object(
                self.handlers.tts_providers,
                "synthesize",
                side_effect=AssertionError("ordinary synthesis must not be used"),
            ),
        ):
            result = self.handlers.run_generation(
                {"generation_run_id": run_id, "operation": "generate"},
                self.progress,
                threading.Event(),
            )

        self.assertEqual("completed", result["status"])
        self.assertEqual([0, 1, 2], observed_completed_counts)
        generate_batch.assert_called_once()
        with self.database.session() as session:
            takes = list(
                session.scalars(
                    select(AudioTake)
                    .where(AudioTake.generation_run_id == run_id)
                    .order_by(AudioTake.created_at)
                ).all()
            )
        self.assertEqual(segment_ids, [take.generation_segment_id for take in takes])

    def test_generation_rejects_segment_deleted_during_synthesis_before_publication(self):
        revision_id, segment_ids = self.handlers._store_generation_plan(
            self.session.id, [{"text": "Transient segment."}], settings={}
        )
        segment_id = segment_ids[0]
        with self.database.session() as db:
            run = GenerationRun(
                session_id=self.session.id,
                plan_revision_id=revision_id,
                status="queued",
                settings_snapshot_json={"tts": {"service": "XTTS"}},
            )
            db.add(run)
            db.flush()
            run_id = run.id

        def synthesize(_text, _settings, **_options):
            # Inject invalid helper state after the audio identity check; this
            # does not model an ordinary supported API deletion.
            with self.database.session() as db:
                db.delete(plan_blocks.block_by_id(db, segment_id))
            return AudioSegment.silent(duration=25)

        with (
            mock.patch(
                "pandrator.logic.tts_handler.text_to_audio",
                side_effect=synthesize,
            ) as synthesis,
            self.assertRaises(KeyError) as raised,
        ):
            self.handlers.run_generation(
                {"generation_run_id": run_id, "operation": "generate"},
                self.progress,
                threading.Event(),
            )
        self.assertEqual((segment_id,), raised.exception.args)
        self.assertEqual(1, synthesis.call_count)
        with self.database.session() as db:
            self.assertIsNone(plan_blocks.block_by_id(db, segment_id))
            self.assertEqual("failed", db.get(GenerationRun, run_id).status)
            self.assertEqual(0, db.scalar(select(func.count()).select_from(AudioTake)))
            self.assertEqual(
                0,
                db.scalar(
                    select(func.count())
                    .select_from(Artifact)
                    .where(
                        Artifact.session_id == self.session.id,
                        Artifact.role == "generation_take",
                    )
                ),
            )
        self.assertEqual(
            [], list((self.session_dir / "generation" / revision_id / segment_id).glob("*.wav"))
        )

    def test_generated_segment_database_writes_roll_back_as_one_unit(self):
        key = tts_service_credential_key("elevenlabs")
        with self.database.session() as session:
            upsert_credential(session, key, "Synthetic rollback fixture", "synthetic-rollback-key")
        revision_id, segment_ids = self.handlers._store_generation_plan(
            self.session.id,
            [{"text": "Atomic segment."}],
            settings={},
        )
        with self.database.session() as session:
            run = GenerationRun(
                session_id=self.session.id,
                plan_revision_id=revision_id,
                status="queued",
                settings_snapshot_json={
                    "text": {"llm_tts_optimization": False},
                    "tts": {
                        "service": "ElevenLabs",
                        "model": "eleven_multilingual_v2",
                        "voice": "fixture-voice",
                        "language": "en",
                        "tts_concurrent_requests": 1,
                        "max_attempts": 1,
                    },
                },
            )
            session.add(run)
            session.flush()
            run_id = run.id

        observed_usage = []

        def fail_after_publication(session, _session_id, **_kwargs):
            session.flush()
            observed_usage.extend(
                session.scalars(select(UsageEvent).where(UsageEvent.generation_run_id == run_id))
            )
            raise RuntimeError("forced unit-of-work rollback")

        with (
            mock.patch(
                "pandrator.logic.tts_handler.text_to_audio",
                return_value=AudioSegment.silent(duration=25),
            ),
            mock.patch(
                "pandrator.web.artifacts.output_assembly_lifecycle.mark_output_assemblies_stale",
                side_effect=fail_after_publication,
            ),
        ):
            with self.assertRaisesRegex(
                RuntimeError,
                "forced unit-of-work rollback",
            ):
                self.handlers.run_generation(
                    {
                        "generation_run_id": run_id,
                        "operation": "generate",
                    },
                    self.progress,
                    threading.Event(),
                )

        self.assertEqual(1, len(observed_usage))
        self.assertEqual("elevenlabs", observed_usage[0].provider_key)
        self.assertIsNotNone(observed_usage[0].artifact_id)
        with self.database.session() as session:
            self.assertEqual(
                0,
                session.scalar(
                    select(func.count())
                    .select_from(AudioTake)
                    .where(AudioTake.generation_run_id == run_id)
                ),
            )
            self.assertEqual(
                0,
                session.scalar(
                    select(func.count())
                    .select_from(Artifact)
                    .where(
                        Artifact.session_id == self.session.id,
                        Artifact.role == "generation_take",
                    )
                ),
            )
            self.assertEqual(
                0,
                session.scalar(
                    select(func.count())
                    .select_from(UsageEvent)
                    .where(UsageEvent.generation_run_id == run_id)
                ),
            )
            self.assertEqual(
                "failed",
                plan_blocks.block_by_id(session, segment_ids[0]).status,
            )
            self.assertEqual("failed", session.get(GenerationRun, run_id).status)
        self.assertEqual(
            [],
            list((self.session_dir / "generation" / revision_id / segment_ids[0]).glob("*.wav")),
        )

    def test_signal_verification_marks_a_run_relative_loud_outlier(self):
        from pandrator.web.workflow import workflow_handlers

        revision_id, segment_ids = self.handlers._store_generation_plan(
            self.session.id,
            [{"text": f"Sentence number {index}."} for index in range(8)],
            settings={},
        )
        with self.database.session() as session:
            run = GenerationRun(
                session_id=self.session.id,
                plan_revision_id=revision_id,
                status="queued",
                settings_snapshot_json={
                    "text": {"llm_tts_optimization": False},
                    "tts": {"service": "XTTS"},
                    "audio": {"audio_verification_mode": "signal"},
                },
            )
            session.add(run)
            session.flush()
            run_id = run.id
        clean = Sine(220).to_audio_segment(duration=950).apply_gain(-18) + AudioSegment.silent(
            duration=50
        )
        loud = clean.apply_gain(7)
        generated = [clean] * 7 + [loud]

        with (
            mock.patch("pandrator.logic.tts_handler.text_to_audio", side_effect=generated),
            mock.patch(
                "pandrator.web.workflow.workflow_handlers.run_rms_outliers",
                wraps=workflow_handlers.run_rms_outliers,
            ) as find_outliers,
            mock.patch(
                "pandrator.web.workflow.workflow_handlers.add_run_rms_warning",
                wraps=workflow_handlers.add_run_rms_warning,
            ) as add_warning,
        ):
            result = self.handlers.run_generation(
                {"generation_run_id": run_id, "operation": "generate"},
                self.progress,
                threading.Event(),
            )

        self.assertEqual(1, result["verification_warnings"])
        find_outliers.assert_called_once()
        self.assertEqual(8, len(find_outliers.call_args.args[0]))
        add_warning.assert_called_once()
        with self.database.session() as session:
            segments = list(
                session.scalars(
                    select(GenerationSegment)
                    .where(GenerationSegment.id.in_(segment_ids))
                    .order_by(GenerationSegment.ordinal)
                ).all()
            )
            self.assertFalse(any(item.marked for item in segments[:-1]))
            self.assertTrue(segments[-1].marked)
            loud_segment_id = segments[-1].id
            take = session.scalar(
                select(AudioTake).where(
                    AudioTake.generation_run_id == run_id,
                    AudioTake.generation_segment_id == loud_segment_id,
                )
            )
            artifact = session.get(Artifact, take.artifact_id)
            verification = artifact.metadata_json["audio_verification"]
            self.assertEqual("warning", verification["status"])
            self.assertIn("run_rms_outlier", {item["code"] for item in verification["issues"]})
        listed = GenerationService(
            self.database,
            JobQueue(self.database),
            WorkspaceSettingsService(self.database),
        ).list_segments(self.session.id)
        loud_take = next(item for item in listed["items"] if item["id"] == loud_segment_id)[
            "takes"
        ][0]
        self.assertEqual("warning", loud_take["audio_verification"]["status"])

        with self.database.session() as session:
            root = session.get(GenerationRun, run_id)
            child = GenerationRun(
                session_id=self.session.id,
                plan_revision_id=revision_id,
                sequence_number=2,
                operation="regenerate",
                source_generation_run_id=run_id,
                output_generation_run_id=run_id,
                settings_snapshot_json=dict(root.settings_snapshot_json),
            )
            session.add(child)
            session.flush()
            child_id = child.id
            # A user-cleared flag must not return because an old take failed;
            # an unrelated manual flag must remain untouched.
            plan_blocks.block_by_id(session, loud_segment_id).marked = False
            plan_blocks.block_by_id(session, segment_ids[0]).marked = True
        with mock.patch("pandrator.logic.tts_handler.text_to_audio", return_value=clean):
            replacement = self.handlers.run_generation(
                {
                    "generation_run_id": child_id,
                    "operation": "regenerate",
                    "segment_ids": [loud_segment_id],
                },
                self.progress,
                threading.Event(),
            )
        self.assertEqual(0, replacement["verification_warnings"])
        with self.database.session() as session:
            self.assertFalse(plan_blocks.block_by_id(session, loud_segment_id).marked)
            self.assertTrue(plan_blocks.block_by_id(session, segment_ids[0]).marked)
            self.assertEqual(
                "warning",
                session.get(Artifact, artifact.id).metadata_json["audio_verification"]["status"],
            )

    def test_a_cleared_mark_stays_off_when_another_block_is_regenerated(self):
        revision_id, segment_ids = self.handlers._store_generation_plan(
            self.session.id,
            [{"text": f"Sentence number {index}."} for index in range(8)],
            settings={},
        )
        with self.database.session() as session:
            run = GenerationRun(
                session_id=self.session.id,
                plan_revision_id=revision_id,
                status="queued",
                settings_snapshot_json={
                    "text": {"llm_tts_optimization": False},
                    "tts": {"service": "XTTS"},
                    "audio": {"audio_verification_mode": "signal"},
                },
            )
            session.add(run)
            session.flush()
            run_id = run.id
        clean = Sine(220).to_audio_segment(duration=950).apply_gain(-18) + AudioSegment.silent(
            duration=50
        )
        loud = clean.apply_gain(7)
        generated = [clean] * 7 + [loud]
        with mock.patch("pandrator.logic.tts_handler.text_to_audio", side_effect=generated):
            self.handlers.run_generation(
                {"generation_run_id": run_id, "operation": "generate"},
                self.progress,
                threading.Event(),
            )
        with self.database.session() as session:
            self.assertTrue(plan_blocks.block_by_id(session, segment_ids[-1]).marked)
            plan_blocks.block_by_id(session, segment_ids[-1]).marked = False
            root = session.get(GenerationRun, run_id)
            child = GenerationRun(
                session_id=self.session.id,
                plan_revision_id=revision_id,
                sequence_number=2,
                operation="regenerate",
                source_generation_run_id=run_id,
                output_generation_run_id=run_id,
                settings_snapshot_json=dict(root.settings_snapshot_json),
            )
            session.add(child)
            session.flush()
            child_id = child.id
        with mock.patch("pandrator.logic.tts_handler.text_to_audio", return_value=clean):
            self.handlers.run_generation(
                {
                    "generation_run_id": child_id,
                    "operation": "regenerate",
                    "segment_ids": [segment_ids[0]],
                },
                self.progress,
                threading.Event(),
            )
        with self.database.session() as session:
            self.assertFalse(plan_blocks.block_by_id(session, segment_ids[-1]).marked)

    def test_targeted_generation_appends_a_new_take_without_overwriting_the_old_one(self):
        revision_id, segment_ids = self.handlers._store_generation_plan(
            self.session.id,
            [{"text": "Regenerate this sentence."}],
            settings={},
        )
        with self.database.session() as session:
            run = GenerationRun(
                session_id=self.session.id,
                plan_revision_id=revision_id,
                status="queued",
                settings_snapshot_json={
                    "text": {"llm_tts_optimization": False},
                    "tts": {"service": "XTTS"},
                },
            )
            session.add(run)
            session.flush()
            run_id = run.id
        with mock.patch(
            "pandrator.logic.tts_handler.text_to_audio",
            return_value=AudioSegment.silent(duration=25),
        ):
            self.handlers.run_generation(
                {"generation_run_id": run_id, "operation": "generate"},
                self.progress,
                threading.Event(),
            )
        with self.database.session() as session:
            original = session.scalar(
                select(AudioTake).where(AudioTake.generation_run_id == run_id)
            )
            take_id = original.id
            original_artifact_id = original.artifact_id

        with mock.patch(
            "pandrator.logic.tts_handler.text_to_audio",
            return_value=AudioSegment.silent(duration=40),
        ):
            result = self.handlers.run_generation(
                {
                    "generation_run_id": run_id,
                    "segment_ids": segment_ids,
                    "operation": "regenerate",
                },
                self.progress,
                threading.Event(),
            )

        self.assertEqual("completed", result["status"])
        with self.database.session() as session:
            takes = list(
                session.scalars(
                    select(AudioTake).where(AudioTake.generation_run_id == run_id)
                ).all()
            )
            self.assertEqual(2, len(takes))
            original = next(item for item in takes if item.id == take_id)
            replacement = next(item for item in takes if item.id != take_id)
            self.assertEqual(25, original.duration_ms)
            self.assertEqual(original_artifact_id, original.artifact_id)
            self.assertFalse(original.is_active)
            self.assertEqual(40, replacement.duration_ms)
            self.assertNotEqual(original_artifact_id, replacement.artifact_id)
            self.assertTrue(replacement.is_active)
            self.assertEqual("current", session.get(Artifact, original_artifact_id).state)

    def test_subtitle_only_export_does_not_require_tts(self):
        subtitle_session = self.sessions.create("Subtitle fixture", workflow_kind="subtitles")
        subtitle_session_dir = self.paths.sessions / subtitle_session.storage_key
        subtitle_session_dir.mkdir()
        srt_path = self.paths.uploads / "captions.srt"
        srt_path.write_text("1\n00:00:00,000 --> 00:00:01,000\nHello\n", encoding="utf-8")
        uploaded = self.artifacts.register(
            srt_path,
            kind="source",
            role="upload",
            session_id=subtitle_session.id,
            metadata={"original_filename": "captions.srt"},
        )
        progress_updates = []
        result = self.handlers.export(
            {
                "session_id": subtitle_session.id,
                "source_artifact_id": uploaded.id,
                "settings": {"subtitle_selection": "source", "subtitle_mode": "none"},
            },
            lambda value, detail=None: progress_updates.append((value, detail)),
            threading.Event(),
        )
        self.assertEqual(len(result["artifact_ids"]), 1)
        self.assertEqual(1.0, progress_updates[-1][0])
        self.assertEqual(
            sorted(value for value, _detail in progress_updates),
            [value for value, _detail in progress_updates],
        )
        self.assertTrue(
            any(detail == "Exported track 1 of 1" for _value, detail in progress_updates)
        )
        with self.database.session() as session:
            exported = session.scalar(
                select(Artifact).where(Artifact.id == result["artifact_ids"][0])
            )
            self.assertEqual(exported.role, "export_subtitle_source")
            snapshot = exported.metadata_json["output_settings"]
            self.assertEqual("source", snapshot["sections"]["output"]["subtitle_selection"])
            self.assertEqual("none", snapshot["sections"]["output"]["subtitle_mode"])
            self.assertEqual(64, len(snapshot["settings_hash"]))
            edge = session.scalar(
                select(ArtifactEdge).where(ArtifactEdge.child_artifact_id == exported.id)
            )
            # The finalized export points directly to its source; a separate
            # byte-identical final_subtitle artifact is no longer created.
            self.assertEqual(uploaded.id, edge.parent_artifact_id)
            final_path = self.paths.root / exported.relative_path
            self.assertEqual(subtitle_session_dir / "exports" / "subtitles", final_path.parent)
            self.assertEqual([final_path], list((subtitle_session_dir / "exports").rglob("*.srt")))
            self.assertIn("00:00:00,000 --> 00:00:01,000", final_path.read_text(encoding="utf-8"))

    def test_subtitle_workspace_with_video_defaults_to_a_subtitle_file(self):
        subtitle_session = self.sessions.create("Transcribed video", workflow_kind="subtitles")
        subtitle_session_dir = self.paths.sessions / subtitle_session.storage_key
        subtitle_session_dir.mkdir()
        video_path = self.paths.uploads / "source.mp4"
        video_path.write_bytes(b"not-needed-for-document-export")
        uploaded = self.artifacts.register(
            video_path,
            kind="source",
            role="upload",
            session_id=subtitle_session.id,
            metadata={"original_filename": "source.mp4"},
        )
        transcription_path = subtitle_session_dir / "transcription.srt"
        transcription_path.write_text("1\n00:00:00,000 --> 00:00:01,000\nHello\n", encoding="utf-8")
        self.artifacts.register(
            transcription_path,
            kind="srt",
            role="transcription",
            session_id=subtitle_session.id,
            parent_ids=[uploaded.id],
        )

        result = self.handlers.export(
            {"session_id": subtitle_session.id, "settings": {"export_mode": "media"}},
            self.progress,
            threading.Event(),
        )

        exported, exported_path = self.artifacts.resolve(result["artifact_ids"][0])
        self.assertEqual("export_subtitle_source", exported.role)
        self.assertEqual(".srt", exported_path.suffix)

    def test_subtitle_exports_support_vtt_and_concatenated_text(self):
        subtitle_session = self.sessions.create("Portable subtitles", workflow_kind="subtitles")
        session_dir = self.paths.sessions / subtitle_session.storage_key
        session_dir.mkdir()
        source_path = self.paths.uploads / "portable.srt"
        source_path.write_text(
            "1\n00:00:00,000 --> 00:00:01,000\nHello\nworld\n\n"
            "2\n00:00:01,100 --> 00:00:02,000\nAgain.\n",
            encoding="utf-8",
        )
        self.artifacts.register(
            source_path,
            kind="source",
            role="upload",
            session_id=subtitle_session.id,
            metadata={"original_filename": "portable.srt"},
        )

        vtt_result = self.handlers.export(
            {
                "session_id": subtitle_session.id,
                "settings": {
                    "export_mode": "subtitles",
                    "subtitle_format": "vtt",
                    "subtitle_selection": "source",
                },
            },
            self.progress,
            threading.Event(),
        )
        text_result = self.handlers.export(
            {
                "session_id": subtitle_session.id,
                "settings": {"export_mode": "text", "subtitle_selection": "source"},
            },
            self.progress,
            threading.Event(),
        )

        vtt, vtt_path = self.artifacts.resolve(vtt_result["artifact_ids"][0])
        transcript, transcript_path = self.artifacts.resolve(text_result["artifact_ids"][0])
        self.assertEqual("export_subtitle_source", vtt.role)
        self.assertEqual("vtt", vtt.kind)
        self.assertIn("00:00:00.000 --> 00:00:01.000", vtt_path.read_text(encoding="utf-8"))
        self.assertEqual("export_text_source", transcript.role)
        self.assertEqual("Hello world Again.\n", transcript_path.read_text(encoding="utf-8"))

    def test_subtitle_export_falls_back_to_the_available_source_track(self):
        subtitle_session = self.sessions.create("Source-only subtitles", workflow_kind="subtitles")
        source_path = self.paths.uploads / "source-only.srt"
        source_path.write_text("1\n00:00:00,000 --> 00:00:01,000\nOnly source\n", encoding="utf-8")
        self.artifacts.register(
            source_path,
            kind="source",
            role="upload",
            session_id=subtitle_session.id,
            metadata={"original_filename": "source-only.srt"},
        )

        result = self.handlers.export(
            {
                "session_id": subtitle_session.id,
                "settings": {"export_mode": "subtitles", "subtitle_format": "srt"},
            },
            self.progress,
            threading.Event(),
        )

        exported, exported_path = self.artifacts.resolve(result["artifact_ids"][0])
        self.assertEqual("export_subtitle_source", exported.role)
        self.assertIn("Only source", exported_path.read_text(encoding="utf-8"))

    def test_repeated_subtitle_exports_create_immutable_output_versions(self):
        subtitle_session = self.sessions.create("Repeatable subtitles", workflow_kind="subtitles")
        source_path = self.paths.uploads / "repeatable.srt"
        source_path.write_text(
            "1\n00:00:00,000 --> 00:00:01,000\nFirst version\n", encoding="utf-8"
        )
        self.artifacts.register(
            source_path,
            kind="source",
            role="upload",
            session_id=subtitle_session.id,
            metadata={"original_filename": "repeatable.srt"},
        )
        payload = {
            "session_id": subtitle_session.id,
            "settings": {
                "export_mode": "subtitles",
                "subtitle_format": "srt",
                "subtitle_selection": "source",
            },
        }

        first = self.handlers.export(payload, self.progress, threading.Event())
        second = self.handlers.export(payload, self.progress, threading.Event())

        first_artifact, first_path = self.artifacts.resolve(first["artifact_ids"][0])
        second_artifact, second_path = self.artifacts.resolve(second["artifact_ids"][0])
        self.assertNotEqual(first_artifact.id, second_artifact.id)
        self.assertNotEqual(first_path, second_path)
        self.assertTrue(first_path.is_file())
        self.assertTrue(second_path.is_file())
        self.assertTrue(second_path.stem.endswith("-2"))

    def test_media_export_rejects_generated_audio_modes_without_an_assembly(self):
        voiceover = self.sessions.create("Missing generated audio", workflow_kind="voiceover")
        session_dir = self.paths.sessions / voiceover.storage_key
        session_dir.mkdir()
        media_path = session_dir / "source.mp4"
        media_path.write_bytes(b"media fixture")
        self.artifacts.register(
            media_path,
            kind="source",
            role="upload",
            session_id=voiceover.id,
        )

        with self.assertRaisesRegex(ValueError, "require an explicit audio mode"):
            self.handlers.export(
                {
                    "session_id": voiceover.id,
                    "settings": {"export_mode": "media"},
                },
                self.progress,
                threading.Event(),
            )

        for audio_mode in ("mixed", "dubbing_only"):
            with self.subTest(audio_mode=audio_mode):
                with self.assertRaisesRegex(ValueError, "requires assembled generated audio"):
                    self.handlers.export(
                        {
                            "session_id": voiceover.id,
                            "settings": {
                                "export_mode": "media",
                                "audio_mode": audio_mode,
                            },
                        },
                        self.progress,
                        threading.Event(),
                    )

        with self.database.session() as session:
            exported = session.scalar(
                select(func.count())
                .select_from(Artifact)
                .where(
                    Artifact.session_id == voiceover.id,
                    Artifact.kind == "export",
                )
            )
        self.assertEqual(0, exported)

    def test_audiobook_export_prefers_assembled_audio_and_preserves_container(self):
        audiobook = self.sessions.create("Finished Book", workflow_kind="audiobook")
        session_dir = self.paths.sessions / audiobook.storage_key
        session_dir.mkdir()
        legacy_path = session_dir / "legacy.wav"
        AudioSegment.silent(duration=20).export(legacy_path, format="wav").close()
        self.artifacts.register(
            legacy_path,
            kind="audio",
            role="audiobook_audio",
            session_id=audiobook.id,
        )
        assembled_path = session_dir / "assembly.mp3"
        AudioSegment.silent(duration=20).export(
            assembled_path, format="mp3", bitrate="128k"
        ).close()
        assembled = self.artifacts.register(
            assembled_path,
            kind="audio",
            role="assembled_audio",
            session_id=audiobook.id,
        )

        result = self.handlers.export(
            {"session_id": audiobook.id, "settings": {}},
            self.progress,
            threading.Event(),
        )

        self.assertEqual(1, len(result["artifact_ids"]))
        with self.database.session() as session:
            exported = session.get(Artifact, result["artifact_ids"][0])
            self.assertTrue(exported.relative_path.endswith("Finished_Book.mp3"))
            edge = session.scalar(
                select(ArtifactEdge).where(ArtifactEdge.child_artifact_id == exported.id)
            )
            self.assertEqual(assembled.id, edge.parent_artifact_id)

    def test_voiceover_export_uses_the_requested_generation_run_assembly(self):
        voiceover = self.sessions.create("Versioned Voiceover", workflow_kind="voiceover")
        session_dir = self.paths.sessions / voiceover.storage_key
        session_dir.mkdir()
        generation = GenerationService(
            self.database,
            JobQueue(self.database),
            WorkspaceSettingsService(self.database),
        )
        plan = generation.create_plan(
            voiceover.id,
            source_revision_id=None,
            segments=[{"text": "Versioned speech."}],
        )
        with self.database.session() as session:
            run = GenerationRun(
                session_id=voiceover.id,
                plan_revision_id=plan["active_revision_id"],
                sequence_number=1,
                status="completed",
                settings_snapshot_json={"tts": {"service": "Kokoro", "voice": "Ada"}},
            )
            session.add(run)
            session.flush()
            run_id = run.id
        selected_path = session_dir / "selected.wav"
        AudioSegment.silent(duration=20).export(selected_path, format="wav").close()
        selected = self.artifacts.register(
            selected_path,
            kind="audio",
            role="assembled_audio",
            session_id=voiceover.id,
        )
        newer_path = session_dir / "newer.wav"
        AudioSegment.silent(duration=80).export(newer_path, format="wav").close()
        self.artifacts.register(
            newer_path,
            kind="audio",
            role="assembled_audio",
            session_id=voiceover.id,
        )
        with self.database.session() as session:
            session.add(
                OutputAssembly(
                    session_id=voiceover.id,
                    generation_run_id=run_id,
                    artifact_id=selected.id,
                    status="completed",
                    settings_json={},
                )
            )

        result = self.handlers.export(
            {
                "session_id": voiceover.id,
                "settings": {"generation_run_id": run_id, "audio_mode": "dubbing_only"},
            },
            self.progress,
            threading.Event(),
        )

        with self.database.session() as session:
            exported = session.get(Artifact, result["artifact_ids"][0])
            edge = session.scalar(
                select(ArtifactEdge).where(ArtifactEdge.child_artifact_id == exported.id)
            )
            self.assertEqual(selected.id, edge.parent_artifact_id)
            exported_path = self.paths.root / exported.relative_path
        self.assertEqual(20, len(AudioSegment.from_file(exported_path)))
        decoded = AudioSegment.from_file(self.paths.root / exported.relative_path)
        self.assertGreater(len(decoded), 0)

        with self.assertRaisesRegex(ValueError, "settings changed.*Reassemble"):
            self.handlers.export(
                {
                    "session_id": voiceover.id,
                    "settings": {"generation_run_id": run_id, "audio_mode": "dubbing_only"},
                    "resolved_settings_snapshot": {
                        "audio": {"synchronization_speed": 1.25},
                        "output": {"format": "wav", "audio_mode": "dubbing_only"},
                        "subtitles": {},
                    },
                },
                self.progress,
                threading.Event(),
            )

    def test_no_source_export_contract_cannot_pick_up_a_legacy_video(self):
        voiceover = self.sessions.create(
            "Pinned no-source voiceover",
            workflow_kind="voiceover",
        )
        session_dir = self.paths.sessions / voiceover.storage_key
        session_dir.mkdir()
        media_path = session_dir / "detached.mp4"
        media_path.write_bytes(b"legacy media must not be selected")
        self.artifacts.register(
            media_path,
            kind="source",
            role="upload",
            session_id=voiceover.id,
            metadata={"original_filename": media_path.name},
        )
        dubbing_path = session_dir / "voiceover.wav"
        AudioSegment.silent(duration=40).export(
            dubbing_path,
            format="wav",
        ).close()
        dubbing = self.artifacts.register(
            dubbing_path,
            kind="audio",
            role="assembled_audio",
            session_id=voiceover.id,
        )

        result = self.handlers.export(
            {
                "session_id": voiceover.id,
                "settings": {
                    "export_mode": "media",
                    "audio_mode": "dubbing_only",
                    "format": "wav",
                },
                "export_contract": {
                    "version": 1,
                    "workflow_kind": "voiceover",
                    "export_mode": "media",
                    "audio_mode": "dubbing_only",
                    "source_artifact_id": None,
                    "source_content_hash": None,
                    "source_profile": "none",
                    "source_resolution": "none",
                },
            },
            self.progress,
            threading.Event(),
        )

        exported, output = self.artifacts.resolve(result["artifact_ids"][-1])
        self.assertEqual(".wav", output.suffix)
        self.assertEqual(f"export_{dubbing.role}", exported.role)
        with self.database.session() as session:
            parent_ids = {
                edge.parent_artifact_id
                for edge in session.scalars(
                    select(ArtifactEdge).where(ArtifactEdge.child_artifact_id == exported.id)
                ).all()
            }
        self.assertEqual({dubbing.id}, parent_ids)

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg qualification requires ffmpeg")
    def test_audio_source_voiceover_mix_keeps_the_speech_after_the_recording(self):
        voiceover = self.sessions.create("Audio source mix", workflow_kind="voiceover")
        session_dir = self.paths.sessions / voiceover.storage_key
        session_dir.mkdir()
        source_path = session_dir / "source.wav"
        Sine(220).to_audio_segment(duration=1000).apply_gain(-6).export(
            source_path, format="wav"
        ).close()
        source = self.artifacts.register(
            source_path, kind="source", role="upload", session_id=voiceover.id
        )
        dubbed_path = session_dir / "dubbed.wav"
        (
            AudioSegment.silent(duration=200)
            + Sine(660).to_audio_segment(duration=900).apply_gain(-9)
            + AudioSegment.silent(duration=300)
        ).export(dubbed_path, format="wav").close()
        dubbed = self.artifacts.register(
            dubbed_path, kind="audio", role="assembled_audio", session_id=voiceover.id
        )

        result = self.handlers.export(
            {
                "session_id": voiceover.id,
                "settings": {
                    "export_mode": "media",
                    "audio_mode": "mixed",
                    "format": "wav",
                },
            },
            self.progress,
            threading.Event(),
        )
        exported, exported_path = self.artifacts.resolve(result["artifact_ids"][-1])

        self.assertEqual("export_mixed_audio", exported.role)
        self.assertLessEqual(abs(len(AudioSegment.from_wav(exported_path)) - 1400), 20)
        with self.database.session() as session:

            def parents(artifact_id):
                edges = select(ArtifactEdge.parent_artifact_id).where(
                    ArtifactEdge.child_artifact_id == artifact_id
                )
                return set(session.scalars(edges))

            [master_id] = parents(exported.id)
            self.assertEqual({source.id, dubbed.id}, parents(master_id))

    def test_subtitle_plan_forwards_speech_block_settings_separately(self):
        voiceover = self.sessions.create("Speech block fixture", workflow_kind="voiceover")
        source_path = self.paths.uploads / "speech-source.srt"
        source_path.write_text("1\n00:00:00,000 --> 00:00:01,000\nHello\n", encoding="utf-8")
        source = self.artifacts.register(
            source_path,
            kind="srt",
            role="transcription",
            session_id=voiceover.id,
        )

        from pandrator.logic.dubbing.speech_blocks import create_speech_blocks

        with mock.patch(
            "pandrator.logic.dubbing.speech_blocks.create_speech_blocks",
            wraps=create_speech_blocks,
        ) as blocks:
            self.handlers._materialize_subtitle_generation_plan(
                voiceover.id,
                source,
                source_path,
                {
                    "target_language": "pl",
                    "speech_block_min_chars": 14,
                    "speech_block_max_chars": 120,
                    "speech_block_merge_threshold": 425,
                    "subtitle_max_chars_per_line": 48,
                },
                "pl",
            )

        forwarded = blocks.call_args_list[0].kwargs
        self.assertEqual(
            {
                key: forwarded.get(key)
                for key in (
                    "target_language",
                    "min_chars",
                    "max_chars",
                    "merge_threshold",
                    "continuation_threshold_ms",
                    "max_internal_gap_ms",
                    "generation_mode",
                )
            },
            {
                "target_language": "pl",
                "min_chars": 14,
                "max_chars": 120,
                "merge_threshold": 425,
                "continuation_threshold_ms": 3000,
                "max_internal_gap_ms": 4000,
                "generation_mode": "passage",
            },
        )

    def test_subtitle_speech_blocks_store_timing_references_without_narration_silence(self):
        revision_id, _ = self.handlers._store_generation_plan(
            self.session.id,
            [{"number": "0001", "text": "Subtitle speech.", "subtitles": [3, 4]}],
            settings={"language": "en", "sentence_silence_ms": 900, "paragraph_silence_ms": 1400},
        )

        with self.database.session() as session:
            segment = session.scalar(
                select(GenerationSegment).where(GenerationSegment.plan_revision_id == revision_id)
            )
            self.assertEqual("subtitle_cue", segment.node_kind)
            self.assertEqual([3, 4], segment.source_segment_ids_json)
            self.assertFalse(segment.paragraph_break_after)
            self.assertEqual(0, segment.silence_after_ms)

    def test_generation_plan_uses_short_clause_pauses_and_inherits_language(self):
        revision_id, _ = self.handlers._store_generation_plan(
            self.session.id,
            [
                {"text": "An internal clause,", "sentence_continues_after": True},
                {"text": "the sentence ends."},
                {"text": "The paragraph ends.", "paragraph": "yes"},
                {"text": "A legacy internal clause,", "split_part": "0a"},
                {"text": "Explicit override.", "language": "pl", "voice": "alice"},
            ],
            settings={"language": "en", "sentence_silence_ms": 300, "paragraph_silence_ms": 900},
        )

        with self.database.session() as session:
            segments = list(
                session.scalars(
                    select(GenerationSegment)
                    .where(GenerationSegment.plan_revision_id == revision_id)
                    .order_by(GenerationSegment.ordinal)
                ).all()
            )

        self.assertEqual(
            [100, 300, 900, 100, 300], [segment.silence_after_ms for segment in segments]
        )
        self.assertEqual([None, None, None, None, "pl"], [segment.language for segment in segments])
        self.assertEqual("alice", segments[-1].voice)

    def test_segment_language_and_voice_override_reach_tts_runtime(self):
        revision_id, _segment_ids = self.handlers._store_generation_plan(
            self.session.id,
            [{"original_sentence": "Cześć.", "language": "pl", "voice": "alice"}],
            settings={},
        )

        with self.database.session() as session:
            run = GenerationRun(
                session_id=self.session.id,
                plan_revision_id=revision_id,
                status="queued",
                settings_snapshot_json={
                    "tts": {"service": "XTTS", "language": "en", "voice": "default"},
                },
            )
            session.add(run)
            session.flush()
            run_id = run.id

        with mock.patch(
            "pandrator.logic.tts_handler.text_to_audio",
            return_value=AudioSegment.silent(duration=25),
        ) as generate:
            self.handlers.run_generation(
                {"generation_run_id": run_id, "operation": "generate"},
                self.progress,
                threading.Event(),
            )

        runtime_settings = generate.call_args.args[1]
        self.assertEqual("pl", runtime_settings["language"])
        self.assertEqual("pl", runtime_settings["target_language"])
        self.assertEqual("alice", runtime_settings["voice"])
        self.assertEqual("alice", runtime_settings["speaker"])

    def test_generation_language_follows_selected_artifact(self):
        updated = self.sessions.update(
            self.session.id,
            self.session.revision,
            {"source_language": "de", "target_language": "pl"},
        )
        source_path = self.session_dir / "source-language.srt"
        source_path.write_text("1\n00:00:00,000 --> 00:00:01,000\nHallo.\n", encoding="utf-8")
        source = self.artifacts.register(
            source_path, kind="srt", role="correction", session_id=updated.id
        )
        translation_path = self.session_dir / "translation-language.srt"
        translation_path.write_text("1\n00:00:00,000 --> 00:00:01,000\nCześć.\n", encoding="utf-8")
        translation = self.artifacts.register(
            translation_path, kind="srt", role="translation", session_id=updated.id
        )

        self.assertEqual(
            "de", self.handlers._generation_language(updated.id, source, {"language": "pl"})
        )
        self.assertEqual(
            "pl", self.handlers._generation_language(updated.id, translation, {"language": "de"})
        )

    def test_tts_settings_default_to_translation_language_when_translation_exists(self):
        updated = self.sessions.update(
            self.session.id,
            self.session.revision,
            {"source_language": "de", "target_language": "pl"},
        )
        translation_path = self.session_dir / "current-translation.srt"
        translation_path.write_text("1\n00:00:00,000 --> 00:00:01,000\nCześć.\n", encoding="utf-8")
        self.artifacts.register(
            translation_path, kind="srt", role="translation", session_id=updated.id
        )

        resolved = WorkspaceSettingsService(self.database).get(updated.id, "tts")

        self.assertEqual("pl", resolved["effective"]["language"])

    @unittest.skipUnless(
        shutil.which("ffmpeg") and shutil.which("ffprobe"),
        "FFmpeg qualification requires ffmpeg and ffprobe",
    )
    def test_video_export_matrix_preserves_or_replaces_audio_and_handles_dual_subtitles(self):
        voiceover = self.sessions.create(
            "Export Matrix",
            workflow_kind="voiceover",
            source_language="en",
            target_language="pl",
        )
        session_dir = self.paths.sessions / voiceover.storage_key
        session_dir.mkdir()
        media_path = session_dir / "source.mp4"
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "color=c=black:s=320x180:d=0.8",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:duration=0.8",
                "-shortest",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                str(media_path),
            ],
            check=True,
            capture_output=True,
        )
        upload = self.artifacts.register(
            media_path,
            kind="source",
            role="upload",
            session_id=voiceover.id,
            metadata={"original_filename": "source.mp4"},
        )
        source_srt = session_dir / "source.srt"
        source_srt.write_text("1\n00:00:00,050 --> 00:00:00,650\nSource line\n", encoding="utf-8")
        correction = self.artifacts.register(
            source_srt,
            kind="srt",
            role="correction",
            session_id=voiceover.id,
            parent_ids=[upload.id],
        )
        translation_srt = session_dir / "translation.srt"
        translation_srt.write_text(
            "1\n00:00:00,050 --> 00:00:00,650\nWiersz docelowy\n", encoding="utf-8"
        )
        self.artifacts.register(
            translation_srt,
            kind="srt",
            role="translation",
            session_id=voiceover.id,
            parent_ids=[correction.id],
        )
        dubbing_path = session_dir / "dub.wav"
        AudioSegment.silent(duration=800).overlay(AudioSegment.silent(duration=800)).export(
            dubbing_path, format="wav"
        ).close()
        self.artifacts.register(
            dubbing_path,
            kind="audio",
            role="assembled_audio",
            session_id=voiceover.id,
        )

        cases = (
            ("preserve", "none", "source", 0),
            ("preserve", "soft", "dual", 2),
            ("preserve", "burned", "dual", 0),
            ("dubbing_only", "none", "source", 0),
            ("mixed", "none", "source", 0),
        )
        for audio_mode, subtitle_mode, subtitle_selection, expected_subtitles in cases:
            with self.subTest(audio_mode=audio_mode, subtitle_mode=subtitle_mode):
                export_settings = {
                    "audio_mode": audio_mode,
                    "subtitle_mode": subtitle_mode,
                    "subtitle_selection": subtitle_selection,
                    "original_language": "en",
                    "target_language": "pl",
                }
                if subtitle_mode == "burned":
                    export_settings.update(
                        {
                            "burn_video_encoder": "libx264",
                            "burn_video_resolution": "720p",
                            "burn_video_quality": 23,
                            "burn_video_speed": "fast",
                            "burn_audio_codec": "aac",
                            "burn_audio_bitrate": "128k",
                        }
                    )
                elif subtitle_mode == "soft":
                    export_settings.update(
                        {
                            "video_transcode": True,
                            "burn_video_encoder": "libx264",
                            "burn_video_resolution": "720p",
                        }
                    )
                elif audio_mode == "dubbing_only":
                    export_settings.update(
                        {
                            "video_transcode": True,
                            "burn_video_encoder": "libx264",
                            "burn_video_resolution": "480p",
                            "burn_audio_bitrate": "128k",
                        }
                    )
                elif audio_mode == "mixed":
                    export_settings["burn_audio_bitrate"] = "96k"
                result = self.handlers.export(
                    {
                        "session_id": voiceover.id,
                        "settings": export_settings,
                    },
                    self.progress,
                    threading.Event(),
                )
                with self.database.session() as session:
                    exported = session.get(Artifact, result["artifact_ids"][-1])
                    output = self.paths.root / exported.relative_path
                probe = read_ffprobe_json(
                    subprocess.run(
                        ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(output)],
                        check=True,
                        capture_output=True,
                        text=True,
                    ).stdout
                )
                streams = probe["streams"]
                self.assertEqual(1, sum(stream["codec_type"] == "video" for stream in streams))
                self.assertEqual(1, sum(stream["codec_type"] == "audio" for stream in streams))
                subtitle_streams = [
                    stream for stream in streams if stream["codec_type"] == "subtitle"
                ]
                self.assertEqual(expected_subtitles, len(subtitle_streams))
                if subtitle_mode == "soft":
                    video_stream = next(
                        stream for stream in streams if stream["codec_type"] == "video"
                    )
                    self.assertEqual(720, video_stream["height"])
                    self.assertEqual(
                        ["eng", "pol"],
                        [stream.get("tags", {}).get("language") for stream in subtitle_streams],
                    )
                    self.assertEqual(
                        ["English", "Polish"],
                        [stream.get("tags", {}).get("handler_name") for stream in subtitle_streams],
                    )
                    self.assertEqual(1, subtitle_streams[1].get("disposition", {}).get("default"))
                    self.assertTrue(output.name.endswith("_soft.mp4"))
                    self.assertEqual(2, len(exported.metadata_json.get("subtitle_tracks", [])))
                    self.assertTrue(
                        all(
                            item.get("artifact_id")
                            for item in exported.metadata_json["subtitle_tracks"]
                        )
                    )
                    self.assertEqual(
                        ["English", "Polish"],
                        [item["title"] for item in exported.metadata_json["subtitle_tracks"]],
                    )
                    self.assertTrue(exported.metadata_json.get("video_transcoded"))
                    self.assertEqual("720p", exported.metadata_json.get("video_resolution"))
                if subtitle_mode == "burned":
                    video_stream = next(
                        stream for stream in streams if stream["codec_type"] == "video"
                    )
                    self.assertEqual((1280, 720), (video_stream["width"], video_stream["height"]))
                    self.assertTrue(output.name.endswith("_burned.mp4"))
                    source_frame = subprocess.run(
                        [
                            "ffmpeg",
                            "-v",
                            "error",
                            "-ss",
                            "0.2",
                            "-i",
                            str(media_path),
                            "-frames:v",
                            "1",
                            "-f",
                            "md5",
                            "-",
                        ],
                        check=True,
                        capture_output=True,
                        text=True,
                    ).stdout
                    burned_frame = subprocess.run(
                        [
                            "ffmpeg",
                            "-v",
                            "error",
                            "-ss",
                            "0.2",
                            "-i",
                            str(output),
                            "-frames:v",
                            "1",
                            "-f",
                            "md5",
                            "-",
                        ],
                        check=True,
                        capture_output=True,
                        text=True,
                    ).stdout
                    self.assertNotEqual(source_frame, burned_frame)
                    self.assertEqual("burned", exported.metadata_json.get("subtitle_mode"))
                    self.assertEqual("720p", exported.metadata_json.get("video_resolution"))
                    with self.database.session() as session:
                        overlay = session.scalar(
                            select(Artifact).where(
                                Artifact.session_id == voiceover.id,
                                Artifact.role == "bilingual_subtitle_overlay",
                                Artifact.state == "current",
                            )
                        )
                        self.assertIsNotNone(overlay)
                        content = (self.paths.root / overlay.relative_path).read_text(
                            encoding="utf-8-sig"
                        )
                        self.assertIn("Style: Source", content)
                        self.assertIn("Style: Translation", content)
                        self.assertIn("Dialogue: 0", content)
                        self.assertIn("Dialogue: 1", content)
                if audio_mode == "mixed":
                    self.assertEqual("mixed", exported.metadata_json.get("audio_mode"))
                    self.assertEqual("strong", exported.metadata_json.get("mix", {}).get("ducking"))
                    self.assertEqual("96k", exported.metadata_json.get("audio_bitrate"))
                if audio_mode == "dubbing_only" and subtitle_mode == "none":
                    video_stream = next(
                        stream for stream in streams if stream["codec_type"] == "video"
                    )
                    audio_stream = next(
                        stream for stream in streams if stream["codec_type"] == "audio"
                    )
                    self.assertEqual(480, video_stream["height"])
                    self.assertEqual("aac", audio_stream["codec_name"])
                    self.assertEqual("128k", exported.metadata_json.get("audio_bitrate"))

    @unittest.skipUnless(
        shutil.which("ffmpeg") and shutil.which("ffprobe"),
        "FFmpeg qualification requires ffmpeg and ffprobe",
    )
    def test_mixed_video_without_source_soundtrack_fails_closed(self):
        voiceover = self.sessions.create("Silent video", workflow_kind="voiceover")
        session_dir = self.paths.sessions / voiceover.storage_key
        session_dir.mkdir()
        media_path = session_dir / "silent-source.mp4"
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "color=c=black:s=320x180:d=0.8",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                str(media_path),
            ],
            check=True,
            capture_output=True,
        )
        self.artifacts.register(media_path, kind="source", role="upload", session_id=voiceover.id)
        dubbing_path = session_dir / "voiceover.wav"
        Sine(660).to_audio_segment(duration=800).apply_gain(-12).export(
            dubbing_path, format="wav"
        ).close()
        self.artifacts.register(
            dubbing_path, kind="audio", role="assembled_audio", session_id=voiceover.id
        )

        with self.assertRaisesRegex(ValueError, "no audio stream to mix"):
            self.handlers.export(
                {
                    "session_id": voiceover.id,
                    "settings": {
                        "export_mode": "media",
                        "audio_mode": "mixed",
                    },
                },
                self.progress,
                threading.Event(),
            )

        with self.database.session() as session:
            exported = session.scalar(
                select(func.count())
                .select_from(Artifact)
                .where(
                    Artifact.session_id == voiceover.id,
                    Artifact.kind == "export",
                )
            )
        self.assertEqual(0, exported)

    def test_source_probe_timeout_is_reported_as_an_inspection_failure(self):
        voiceover = self.sessions.create("Probe timeout", workflow_kind="voiceover")
        session_dir = self.paths.sessions / voiceover.storage_key
        session_dir.mkdir()
        media_path = session_dir / "source.mp4"
        media_path.write_bytes(b"not really a video")
        self.artifacts.register(media_path, kind="source", role="upload", session_id=voiceover.id)
        dubbing_path = session_dir / "voiceover.wav"
        Sine(660).to_audio_segment(duration=800).apply_gain(-12).export(
            dubbing_path, format="wav"
        ).close()
        self.artifacts.register(
            dubbing_path, kind="audio", role="assembled_audio", session_id=voiceover.id
        )

        with (
            mock.patch.dict(os.environ, {"PANDRATOR_FFPROBE_EXE": "ffprobe-test"}),
            mock.patch(
                "pandrator.logic.dubbing.audio_sync.media_has_audio_stream",
                side_effect=subprocess.TimeoutExpired(["ffprobe"], 60),
            ),
            self.assertRaisesRegex(ValueError, "could not be inspected"),
        ):
            self.handlers.export(
                {
                    "session_id": voiceover.id,
                    "settings": {"export_mode": "media", "audio_mode": "mixed"},
                },
                self.progress,
                threading.Event(),
            )


if __name__ == "__main__":
    unittest.main()
