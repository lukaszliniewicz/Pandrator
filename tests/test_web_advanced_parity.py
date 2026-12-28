import io
import json
import os
import tempfile
import threading
import unittest
from datetime import UTC, datetime, timedelta
from unittest import mock

import pytest
from sqlalchemy import select

from pandrator.logic import xtts_trainer_handler
from pandrator.logic.source_cleaning.deterministic import (
    EpubExtractionError,
    EpubExtractionResult,
    EpubSourceProbe,
)
from pandrator.web.accounts.identity import initial_personal_workspace
from pandrator.web.api import create_app
from pandrator.web.artifacts import ArtifactService
from pandrator.web.auth import BootstrapTokenStore
from pandrator.web.database import Database
from pandrator.web.job_identity import job_creation_ownership
from pandrator.web.jobs import JobQueue
from pandrator.web.models import (
    Artifact,
    GenerationPlan,
    GenerationPlanRevision,
    GenerationRun,
    Job,
    Provider,
    ProviderModel,
    TrainingRun,
    UsageEvent,
    WorkspaceSetting,
    utcnow,
)
from pandrator.web.outcome_plans import OutcomePlanService
from pandrator.web.provider_settings import build_llm_settings
from pandrator.web.sessions import SessionService
from pandrator.web.usage_identity import usage_creation_ownership
from pandrator.web.workflow_handlers import WorkflowHandlers
from pandrator.web.workflow_stages import _job_run_metrics
from pandrator.web.workflows import WorkflowService
from tests.web_test_support import prepare_web_test_data_root


class ProviderSettingsTests(unittest.TestCase):
    def test_database_models_preserve_zero_temperature_reasoning_and_secret_reference(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = prepare_web_test_data_root(directory)
            database = Database(paths.database)
            os.environ["PANDRATOR_TEST_KEY"] = "secret-value"
            try:
                with database.session() as session:
                    provider = Provider(workspace_id=initial_personal_workspace(session).id,
                                        provider_key="openai", label="OpenAI", secret_ref="env:PANDRATOR_TEST_KEY", options_json={"request_options": {"organization": "pandrator"}})
                    session.add(provider)
                    session.flush()
                    session.add(ProviderModel(provider_id=provider.id, model_id="gpt-test", is_default=True, default_temperature=0.0, default_reasoning_effort="custom-fast"))
                settings, model = build_llm_settings(database, paths, request_timeout_seconds=777)
                self.assertEqual(model, "openai/gpt-test")
                record = settings.provider_configs[0]["models"][0]
                self.assertEqual(record["default_temperature"], 0.0)
                self.assertEqual(record["default_reasoning_effort"], "custom-fast")
                self.assertEqual(settings.provider_configs[0]["api_key_env"], "PANDRATOR_TEST_KEY")
                self.assertNotIn("secret-value", str(settings.provider_configs))
                self.assertEqual(settings.provider_configs[0]["request_options"], {"organization": "pandrator"})
                self.assertEqual(settings.request_timeout_seconds, 777)
            finally:
                os.environ.pop("PANDRATOR_TEST_KEY", None)
                database.dispose()


class AdvancedApiTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        prepare_web_test_data_root(self.temporary.name)
        bootstrap = BootstrapTokenStore()
        token = bootstrap.issue()
        self.app = create_app(data_root=self.temporary.name, testing=True, bootstrap_tokens=bootstrap)
        self.client = self.app.test_client()
        self.csrf = self.client.post("/api/v1/auth/bootstrap", json={"token": token}).get_json()["csrf_token"]

    def tearDown(self):
        self.app.extensions["pandrator"]["database"].dispose()
        self.temporary.cleanup()

    def upload(self, name: str, body: bytes = b"fixture") -> str:
        response = self.client.post(
            "/api/v1/uploads",
            data={"file": (io.BytesIO(body), name)},
            content_type="multipart/form-data",
            headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(response.status_code, 201)
        return response.get_json()["artifact_id"]

    def test_training_creation_is_durable_and_cancelable(self):
        source_id = self.upload("training.wav")
        created = self.client.post(
            "/api/v1/training",
            json={"model_name": "narrator", "source_artifact_id": source_id, "settings": {"epochs": 2}},
            headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(created.status_code, 202)
        payload = created.get_json()
        self.assertEqual(payload["kind"], "training.xtts")
        canceled = self.client.post(
            f"/api/v1/training/{payload['training_id']}/cancel",
            headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(canceled.status_code, 202)
        database = self.app.extensions["pandrator"]["database"]
        with database.session() as session:
            record = session.get(TrainingRun, payload["training_id"])
            self.assertEqual(record.status, "canceled")
            self.assertEqual(session.get(Job, record.job_id).status, "canceled")

    def test_optimization_review_creates_a_new_immutable_artifact(self):
        database = self.app.extensions["pandrator"]["database"]
        paths = self.app.extensions["pandrator"]["paths"]
        record = SessionService(database).create("Review")
        session_dir = paths.sessions / record.storage_key
        session_dir.mkdir(parents=True, exist_ok=True)
        source_path = session_dir / "optimized.json"
        source_path.write_text(json.dumps([{"source_text": "Room 101", "text": "Room one zero one"}]), encoding="utf-8")
        source = ArtifactService(database, paths).register(source_path, kind="json", role="tts_optimized", session_id=record.id)
        response = self.client.post(
            f"/api/v1/artifacts/{source.id}/optimization-review",
            json={"items": [{"index": 0, "text": "Room one oh one"}]},
            headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(201, response.status_code)
        reviewed, reviewed_path = ArtifactService(database, paths).resolve(response.get_json()["id"])
        self.assertNotEqual(source.id, reviewed.id)
        self.assertTrue(reviewed.metadata_json["reviewed"])
        self.assertEqual("Room one oh one", json.loads(reviewed_path.read_text(encoding="utf-8"))[0]["text"])

    def test_interrupted_training_can_retry_with_the_same_sources_and_settings(self):
        source_id = self.upload("training.wav")
        text_id = self.upload("training.txt", b"Transcript")
        created = self.client.post(
            "/api/v1/training",
            json={"model_name": "narrator", "source_artifact_id": source_id, "source_text_artifact_id": text_id, "settings": {"epochs": 3}},
            headers={"X-CSRF-Token": self.csrf},
        ).get_json()
        database = self.app.extensions["pandrator"]["database"]
        with database.session() as session:
            previous = session.get(TrainingRun, created["training_id"])
            previous.status = "interrupted"
        retried = self.client.post(
            f"/api/v1/training/{created['training_id']}/retry",
            headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(202, retried.status_code)
        with database.session() as session:
            record = session.get(TrainingRun, retried.get_json()["training_id"])
            self.assertEqual(source_id, record.source_artifact_id)
            self.assertEqual(text_id, record.source_text_artifact_id)
            self.assertEqual({"epochs": 3}, record.settings_json)

    def test_rvc_upload_and_conversion_are_managed_jobs(self):
        weights = self.upload("voice.pth")
        index = self.upload("voice.index")
        audio = self.upload("voice.wav")
        uploaded = self.client.post(
            "/api/v1/rvc/models",
            json={"pth_artifact_id": weights, "index_artifact_id": index},
            headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(uploaded.status_code, 202)
        self.assertEqual(uploaded.get_json()["kind"], "rvc.model.upload")
        converted = self.client.post(
            "/api/v1/rvc/convert",
            json={"source_artifact_id": audio, "settings": {"rvc_model": "voice"}},
            headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(converted.status_code, 202)
        self.assertEqual(converted.get_json()["kind"], "rvc.convert")


@pytest.mark.usefixtures("host_execution_actor", "host_model_acquisition")
class TrainingHandlerTests(unittest.TestCase):
    @staticmethod
    def publish_fixture(paths, callback):
        trainer_root = paths.root / "fixture-trainer"
        bundle = trainer_root / "narrator" / "models" / "xtts-final"
        bundle.mkdir(parents=True)
        for name in xtts_trainer_handler.XTTS_MODEL_BUNDLE_FILENAMES:
            (bundle / name).write_bytes(b"tiny model fixture")
        return xtts_trainer_handler._copy_trained_model(
            "narrator",
            {"trainer_dir": str(trainer_root), "xtts_models_dir": str(paths.models / "xtts")},
            publish_callback=callback,
        )

    def test_training_requires_its_terminal_record(self):
        # Synthetic disappearance checks the required-row invariant; the
        # supported training API does not delete an active training record.
        for canceled in (False, True):
            with self.subTest(canceled=canceled), tempfile.TemporaryDirectory() as directory:
                paths = prepare_web_test_data_root(directory)
                database = Database(paths.database)
                try:
                    source_path = paths.uploads / "voice.wav"
                    source_path.write_bytes(b"training source")
                    source = ArtifactService(database, paths).register(source_path, kind="audio", role="upload")
                    with database.session() as session:
                        training = TrainingRun(workspace_id=source.workspace_id, source_artifact_id=source.id, model_name="narrator")
                        session.add(training)
                        session.flush()
                        training_id = training.id
                    cancel = threading.Event()

                    def train(*_args, _database=database, _training_id=training_id,
                              _canceled=canceled, _cancel=cancel, _paths=paths, **_kwargs):
                        with _database.session() as session:
                            session.delete(session.get(TrainingRun, _training_id))
                        if _canceled:
                            _cancel.set()
                        return self.publish_fixture(_paths, _kwargs["publish_callback"])

                    with mock.patch("pandrator.logic.xtts_trainer_handler.start_training", side_effect=train):
                        with self.assertRaisesRegex(ValueError, "Training record not found"):
                            WorkflowHandlers(database, paths).train_xtts(
                                {"training_id": training_id, "source_artifact_id": source.id,
                                 "model_name": "narrator"},
                                lambda *_args: None, cancel,
                            )
                    with database.session() as session:
                        self.assertIsNone(session.get(TrainingRun, training_id))
                    self.assertEqual(b"training source", source_path.read_bytes())
                finally:
                    database.dispose()

    def test_training_cancellation_and_failure_preserve_terminal_states(self):
        for canceled in (False, True):
            with self.subTest(canceled=canceled), tempfile.TemporaryDirectory() as directory:
                paths = prepare_web_test_data_root(directory)
                database = Database(paths.database)
                try:
                    source_path = paths.uploads / "voice.wav"
                    source_path.write_bytes(b"training source")
                    source = ArtifactService(database, paths).register(source_path, kind="audio", role="upload")
                    with database.session() as session:
                        training = TrainingRun(workspace_id=source.workspace_id, source_artifact_id=source.id, model_name="narrator")
                        session.add(training)
                        session.flush()
                        training_id = training.id
                    cancel = threading.Event()

                    def train(*_args, _canceled=canceled, _cancel=cancel, **_kwargs):
                        if _canceled:
                            _cancel.set()
                        return False, "trainer stopped"

                    with mock.patch("pandrator.logic.xtts_trainer_handler.start_training", side_effect=train):
                        handler = WorkflowHandlers(database, paths)
                        payload = {"training_id": training_id, "source_artifact_id": source.id,
                                   "model_name": "narrator"}
                        if canceled:
                            self.assertEqual({}, handler.train_xtts(payload, lambda *_args: None, cancel))
                        else:
                            with self.assertRaisesRegex(RuntimeError, "trainer stopped"):
                                handler.train_xtts(payload, lambda *_args: None, cancel)
                    with database.session() as session:
                        record = session.get(TrainingRun, training_id)
                        assert record is not None
                        self.assertEqual("canceled" if canceled else "failed", record.status)
                        self.assertIsNone(record.output_artifact_id)
                        self.assertEqual(None if canceled else "trainer stopped", record.error_message)
                    self.assertEqual(b"training source", source_path.read_bytes())
                finally:
                    database.dispose()

    def test_successful_training_leaves_xtts_catalogue_to_wrapper_registry(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = prepare_web_test_data_root(directory)
            database = Database(paths.database)
            try:
                source_path = paths.uploads / "voice.wav"
                source_path.write_bytes(b"training source")
                source = ArtifactService(database, paths).register(source_path, kind="audio", role="upload")
                with database.session() as session:
                    training = TrainingRun(workspace_id=source.workspace_id, source_artifact_id=source.id, model_name="narrator", settings_json={"epochs": 2})
                    session.add(training)
                    session.flush()
                    training_id = training.id
                def train(*_args, **kwargs):
                    return self.publish_fixture(paths, kwargs["publish_callback"])

                with mock.patch("pandrator.logic.xtts_trainer_handler.start_training", side_effect=train):
                    result = WorkflowHandlers(database, paths).train_xtts(
                        {
                            "training_id": training_id,
                            "source_artifact_id": source.id,
                            "model_name": "narrator",
                            "settings": {"epochs": 2},
                        },
                        lambda *_args: None,
                        threading.Event(),
                    )
                with database.session() as session:
                    record = session.get(TrainingRun, training_id)
                    assert record is not None
                    self.assertEqual("succeeded", record.status)
                    self.assertEqual(result["artifact_id"], record.output_artifact_id)
                    artifact = session.get(Artifact, record.output_artifact_id)
                    assert artifact is not None
                    self.assertEqual("xtts_model", artifact.role)
                    workspace_id = initial_personal_workspace(session).id
                    defaults = session.get(WorkspaceSetting, (workspace_id, "services.tts"))
                    if defaults is not None:
                        providers = defaults.value_json.get("provider_configs", [])
                        xtts = next(
                            (item for item in providers if item.get("id") == "xtts"),
                            {"models": []},
                        )
                        self.assertNotIn("narrator", xtts.get("models", []))
            finally:
                database.dispose()


class AgenticCleaningTests(unittest.TestCase):
    def test_pdf_cleaning_applies_saved_ocr_configuration(self):
        import pymupdf as fitz

        with tempfile.TemporaryDirectory() as directory:
            paths = prepare_web_test_data_root(directory)
            database = Database(paths.database)
            try:
                session_record = SessionService(database).create("PDF OCR settings")
                (paths.sessions / session_record.storage_key).mkdir()
                source_path = paths.uploads / "book.pdf"
                pdf = fitz.open()
                page = pdf.new_page()
                page.insert_text((72, 72), "A native text layer for deterministic extraction.")
                pdf.save(source_path)
                pdf.close()
                source = ArtifactService(database, paths).register(
                    source_path,
                    kind="source",
                    role="upload",
                    session_id=session_record.id,
                )
                WorkflowHandlers(database, paths).clean_source(
                    {
                        "session_id": session_record.id,
                        "source_artifact_id": source.id,
                        "settings": {
                            "pdf_ocr_mode": "off",
                            "pdf_ocr_language": "pl",
                            "pdf_ocr_dpi": 333,
                            "pdf_remove_toc": False,
                            "pdf_remove_repeated_marginals": False,
                        },
                    },
                    lambda *_args: None,
                    threading.Event(),
                )
                report = json.loads(
                    (paths.sessions / session_record.storage_key / "source_ingestion" / "ingestion_report.json").read_text(encoding="utf-8")
                )
                self.assertEqual(
                    {"ocr_mode": "off", "ocr_language": "pl", "ocr_dpi": 333, "use_cache": True},
                    report["config"],
                )
            finally:
                database.dispose()

    def test_agentic_cleaning_writes_report_and_usage(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = prepare_web_test_data_root(directory)
            database = Database(paths.database)
            try:
                session_record = SessionService(database).create("Agentic")
                (paths.sessions / session_record.storage_key).mkdir()
                source_path = paths.uploads / "book.txt"
                source_path.write_text("Chapter One\n\nA beginning.", encoding="utf-8")
                source = ArtifactService(database, paths).register(source_path, kind="source", role="upload", session_id=session_record.id)
                with database.session() as session:
                    provider = Provider(workspace_id=initial_personal_workspace(session).id,
                                        provider_key="openai", label="Local", base_url="http://127.0.0.1:1234/v1")
                    session.add(provider)
                    session.flush()
                    session.add(ProviderModel(provider_id=provider.id, model_id="test", is_default=True))
                from pandrator.logic.source_cleaning.models import PipelineResult

                pipeline = PipelineResult(llm_usage={"prompt_tokens": 10, "completion_tokens": 4, "token_details": {"cached_tokens": 3}, "models": ["openai/test"], "cost_usd": 0.01, "cost_sources": ["custom_rates"]})
                with mock.patch("pandrator.logic.source_cleaning.run_cleaning_pipeline", return_value=pipeline):
                    result = WorkflowHandlers(database, paths).clean_source(
                        {"session_id": session_record.id, "source_artifact_id": source.id, "settings": {"agentic": True, "phase_names": ["metadata"]}},
                        lambda *_args: None,
                        threading.Event(),
                    )
                self.assertEqual(result["report"]["pipeline"]["llm_usage"]["prompt_tokens"], 10)
                with database.session() as session:
                    usage = session.scalar(select(UsageEvent).where(UsageEvent.stage == "source_cleaning"))
                    assert usage is not None
                    self.assertEqual(
                        (source.workspace_id, session_record.project_id),
                        (usage.workspace_id, usage.project_id),
                    )
                    self.assertEqual(usage.cached_input_tokens, 3)
                    self.assertEqual(usage.cost_source, "custom_rates")
            finally:
                database.dispose()

    def test_agentic_epub_uses_deterministic_text_as_its_working_document(self):
        from pandrator.logic.source_cleaning.models import PipelineResult
        from pandrator.logic.source_cleaning.pdf_text_adapter import (
            build_source_document_from_text,
        )

        with tempfile.TemporaryDirectory() as directory:
            paths = prepare_web_test_data_root(directory)
            database = Database(paths.database)
            try:
                session_record = SessionService(database).create("EPUB baseline")
                (paths.sessions / session_record.storage_key).mkdir()
                source_path = paths.uploads / "book.epub"
                source_path.write_bytes(b"test fixture")
                source = ArtifactService(database, paths).register(
                    source_path,
                    kind="source",
                    role="upload",
                    session_id=session_record.id,
                )
                with database.session() as session:
                    provider = Provider(
                        workspace_id=initial_personal_workspace(session).id,
                        provider_key="openai",
                        label="Local",
                        base_url="http://127.0.0.1:1234/v1",
                    )
                    session.add(provider)
                    session.flush()
                    session.add(
                        ProviderModel(
                            provider_id=provider.id,
                            model_id="test",
                            is_default=True,
                        )
                    )
                cleaned = "[[Chapter]]Chapter One\n\nNarration remains."
                agent_document = build_source_document_from_text(
                    cleaned,
                    source_path=str(source_path),
                    filename=source_path.name,
                )
                agent_document.source_type = "epub_cleaned_text"
                agent_document.blocks[0].text = "Chapter One"
                agent_document.blocks[0].role_candidates.append(
                    "deterministic_chapter"
                )
                chapter_operation = {
                    "op": "mark_chapter",
                    "block_id": agent_document.blocks[0].block_id,
                    "title": "Chapter One",
                    "reason": "deterministic embedded chapter marker",
                }
                pipeline = PipelineResult()
                with (
                    mock.patch(
                        "pandrator.logic.file_handler.extract_text_from_epub",
                        return_value=cleaned,
                    ),
                    mock.patch(
                        "pandrator.logic.source_cleaning.build_cleaned_epub_source_document",
                        return_value=agent_document,
                    ) as build_agent_document,
                    mock.patch(
                        "pandrator.logic.source_cleaning.propose_embedded_chapter_operations",
                        return_value=[chapter_operation],
                    ),
                    mock.patch(
                        "pandrator.logic.source_cleaning.run_cleaning_pipeline",
                        return_value=pipeline,
                    ) as run_pipeline,
                ):
                    result = WorkflowHandlers(database, paths).clean_source(
                        {
                            "session_id": session_record.id,
                            "source_artifact_id": source.id,
                            "settings": {"agentic": True, "phase_names": ["metadata"]},
                        },
                        lambda *_args: None,
                        threading.Event(),
                    )

                build_agent_document.assert_called_once_with(str(source_path), cleaned)
                self.assertIs(run_pipeline.call_args.args[0], agent_document)
                self.assertEqual(
                    run_pipeline.call_args.kwargs["config"].baseline_operations,
                    [chapter_operation],
                )
                _artifact, output_path = ArtifactService(database, paths).resolve(
                    result["artifact_id"]
                )
                self.assertEqual(output_path.read_text(encoding="utf-8"), cleaned)
            finally:
                database.dispose()

    def test_epub_cleaning_rejects_unsupported_empty_input_before_artifacts(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = prepare_web_test_data_root(directory)
            database = Database(paths.database)
            try:
                session_record = SessionService(database).create("Encrypted EPUB")
                (paths.sessions / session_record.storage_key).mkdir()
                source_path = paths.uploads / "book.epub"
                source_path.write_bytes(b"test fixture")
                source = ArtifactService(database, paths).register(
                    source_path,
                    kind="source",
                    role="upload",
                    session_id=session_record.id,
                )
                failure = EpubExtractionError(
                    EpubExtractionResult(
                        text="",
                        category="encrypted",
                        error_code="epub_encrypted",
                        message="Encrypted narrative resources require keys.",
                        probe=EpubSourceProbe(
                            narrative_document_count=1,
                            encrypted_narrative_resources=("EPUB/body.xhtml",),
                        ),
                    )
                )

                with (
                    mock.patch(
                        "pandrator.logic.file_handler.extract_text_from_epub",
                        side_effect=failure,
                    ),
                    self.assertRaises(EpubExtractionError) as raised,
                ):
                    WorkflowHandlers(database, paths).clean_source(
                        {
                            "session_id": session_record.id,
                            "source_artifact_id": source.id,
                            "settings": {"agentic": False},
                        },
                        lambda *_args: None,
                        threading.Event(),
                    )

                self.assertEqual("epub_encrypted", raised.exception.code)
                with database.session() as session:
                    generated = list(
                        session.scalars(
                            select(Artifact).where(
                                Artifact.session_id == session_record.id,
                                Artifact.role.in_(["extracted_text", "clean_text"]),
                            )
                        )
                    )
                self.assertFalse(generated)
            finally:
                database.dispose()

    def test_clean_source_forwards_epub_narration_modes(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = prepare_web_test_data_root(directory)
            database = Database(paths.database)
            try:
                session_record = SessionService(database).create("Narration modes")
                (paths.sessions / session_record.storage_key).mkdir()
                source_path = paths.uploads / "book.epub"
                source_path.write_bytes(b"test fixture")
                source = ArtifactService(database, paths).register(
                    source_path,
                    kind="source",
                    role="upload",
                    session_id=session_record.id,
                )
                with mock.patch(
                    "pandrator.logic.file_handler.extract_text_from_epub",
                    return_value="Narration text.",
                ) as extract:
                    WorkflowHandlers(database, paths).clean_source(
                        {
                            "session_id": session_record.id,
                            "source_artifact_id": source.id,
                            "settings": {
                                "agentic": False,
                                "epub_table_mode": "rows",
                                "epub_image_mode": "captions",
                            },
                        },
                        lambda *_args: None,
                        threading.Event(),
                    )

                extract.assert_called_once_with(
                    str(source_path),
                    remove_footnotes=False,
                    filter_citations=True,
                    epub_table_mode="rows",
                    epub_image_mode="captions",
                )
            finally:
                database.dispose()

    def test_agentic_pdf_exposes_deterministic_operations_to_pipeline_review(self):
        import pymupdf as fitz

        from pandrator.logic.source_cleaning.models import PipelineResult

        with tempfile.TemporaryDirectory() as directory:
            paths = prepare_web_test_data_root(directory)
            database = Database(paths.database)
            try:
                session_record = SessionService(database).create("PDF baseline")
                (paths.sessions / session_record.storage_key).mkdir()
                source_path = paths.uploads / "book.pdf"
                pdf = fitz.open()
                page = pdf.new_page()
                page.insert_text((72, 72), "Chapter One")
                pdf.save(source_path)
                pdf.close()
                source = ArtifactService(database, paths).register(
                    source_path,
                    kind="source",
                    role="upload",
                    session_id=session_record.id,
                )
                with database.session() as session:
                    provider = Provider(
                        workspace_id=initial_personal_workspace(session).id,
                        provider_key="openai",
                        label="Local",
                        base_url="http://127.0.0.1:1234/v1",
                    )
                    session.add(provider)
                    session.flush()
                    session.add(
                        ProviderModel(
                            provider_id=provider.id,
                            model_id="test",
                            is_default=True,
                        )
                    )
                deterministic = [
                    {"op": "mark_chapter", "start_line": 1, "title": "Chapter One"}
                ]
                with (
                    mock.patch(
                        "pandrator.logic.source_cleaning.propose_deterministic_operations",
                        return_value=deterministic,
                    ),
                    mock.patch(
                        "pandrator.logic.source_cleaning.run_cleaning_pipeline",
                        return_value=PipelineResult(),
                    ) as run_pipeline,
                ):
                    WorkflowHandlers(database, paths).clean_source(
                        {
                            "session_id": session_record.id,
                            "source_artifact_id": source.id,
                            "settings": {
                                "agentic": True,
                                "phase_names": ["chapter_marking"],
                            },
                        },
                        lambda *_args: None,
                        threading.Event(),
                    )

                self.assertEqual(
                    run_pipeline.call_args.kwargs["config"].baseline_operations,
                    deterministic,
                )
            finally:
                database.dispose()


class SourceAwareWorkflowTests(unittest.TestCase):
    def test_running_job_metrics_treat_naive_sqlite_timestamp_as_utc(self):
        job = Job(
            kind="workflow.continue",
            status="running",
            started_at=datetime(2026, 9, 4, 10, 0),  # noqa: DTZ001
        )
        with mock.patch(
            "pandrator.web.workflow_stages.utcnow",
            return_value=datetime(2026, 9, 4, 10, 2, 30, tzinfo=UTC),
        ):
            metrics = _job_run_metrics(job)

        self.assertEqual("2026-09-04T10:00:00+00:00", metrics["started_at"])
        self.assertIsNone(metrics["finished_at"])
        self.assertEqual(150.0, metrics["duration_seconds"])

    def test_disabled_inline_optimization_does_not_borrow_generation_metrics(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = prepare_web_test_data_root(directory)
            database = Database(paths.database)
            try:
                record = SessionService(database).create(
                    "No optimization metrics",
                    workflow_kind="voiceover",
                )
                source_path = paths.uploads / "source.srt"
                source_path.write_text(
                    "1\n00:00:00,000 --> 00:00:01,000\nHello\n",
                    encoding="utf-8",
                )
                ArtifactService(database, paths).register(
                    source_path,
                    kind="srt",
                    role="upload",
                    session_id=record.id,
                    metadata={"original_filename": source_path.name},
                )
                with database.session() as session:
                    ownership = job_creation_ownership(session, session_id=record.id)
                    job = Job(
                        kind="generation.run",
                        workspace_id=ownership.workspace_id,
                        project_id=ownership.project_id,
                        session_id=record.id,
                        status="running",
                        started_at=datetime(2026, 9, 4, 10, 0),  # noqa: DTZ001
                    )
                    plan = GenerationPlan(session_id=record.id)
                    session.add_all([job, plan])
                    session.flush()
                    revision = GenerationPlanRevision(
                        plan_id=plan.id,
                        revision_number=1,
                        settings_json={},
                        content_hash="no-optimization-metrics",
                    )
                    session.add(revision)
                    session.flush()
                    plan.active_revision_id = revision.id
                    session.add(
                        GenerationRun(
                            session_id=record.id,
                            plan_revision_id=revision.id,
                            job_id=job.id,
                            sequence_number=1,
                            status="running",
                        )
                    )

                stages = WorkflowService(database, JobQueue(database)).snapshot(
                    record.id
                )["stages"]
                optimization = next(
                    item for item in stages if item["key"] == "optimize_tts"
                )
                generation = next(
                    item for item in stages if item["key"] == "generate_audio"
                )
                self.assertFalse(optimization["enabled"])
                self.assertIsNone(optimization["run_metrics"])
                self.assertIsNotNone(generation["run_metrics"])
            finally:
                database.dispose()

    def test_srt_workflow_omits_transcription_and_renumbers_cards(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = prepare_web_test_data_root(directory)
            database = Database(paths.database)
            try:
                record = SessionService(database).create("SRT", workflow_kind="subtitles")
                source_path = paths.uploads / "captions.srt"
                source_path.write_text("1\n00:00:00,000 --> 00:00:01,000\nHello\n", encoding="utf-8")
                ArtifactService(database, paths).register(source_path, kind="source", role="upload", session_id=record.id, metadata={"original_filename":"captions.srt"})
                stages = WorkflowService(database, JobQueue(database)).snapshot(record.id)["stages"]
                self.assertEqual(stages[0]["key"], "correct")
                self.assertEqual([item["number"] for item in stages], list(range(1, len(stages)+1)))
                self.assertEqual(["correct", "translate", "preview", "export"], [item["key"] for item in stages])
                self.assertNotIn("generate_audio", {item["key"] for item in stages})
            finally:
                database.dispose()

    def test_enabled_document_optimization_locks_generation_until_its_artifact_exists(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = prepare_web_test_data_root(directory)
            database = Database(paths.database)
            try:
                record = SessionService(database).create("Review first", workflow_kind="voiceover")
                source_path = paths.uploads / "captions.srt"
                source_path.write_text("1\n00:00:00,000 --> 00:00:01,000\nHello\n", encoding="utf-8")
                upload = ArtifactService(database, paths).register(source_path, kind="srt", role="upload", session_id=record.id, metadata={"original_filename":"captions.srt"})
                # Subtitle-first sessions register the immutable timed source before work.
                from pandrator.web.subtitle_sources import (
                    adopt_subtitle_source_in_session,
                )
                with database.session() as session:
                    adopt_subtitle_source_in_session(
                        session, ArtifactService(database, paths), record.id, upload.id
                    )
                outcomes = OutcomePlanService(database)
                current = outcomes.get(record.id)
                value = current["value"]
                value["transformations"]["llm_tts_document_optimization"] = True
                value["inputs"]["generation"] = "source"
                outcomes.update(record.id, current["revision"], value)
                with database.session() as session:
                    usage_owner = usage_creation_ownership(session, session_id=record.id)
                    session.add(
                        UsageEvent(
                            workspace_id=usage_owner.workspace_id,
                            project_id=usage_owner.project_id,
                            session_id=record.id,
                            stage="tts_optimization",
                            provider_key="local",
                            model_id="local/test-model",
                            input_tokens=8,
                            cached_input_tokens=2,
                            output_tokens=5,
                            cost_usd=0.0,
                            cost_source="local",
                        )
                    )
                service = WorkflowService(database, JobQueue(database))
                stages = service.snapshot(record.id)["stages"]
                optimization = next(item for item in stages if item["key"] == "optimize_tts")
                self.assertEqual("ready", optimization["status"])
                self.assertTrue(optimization["executable"])
                self.assertFalse(optimization["toggle_only"])
                self.assertEqual("document", optimization["optimization_timing"])
                self.assertEqual(13, optimization["usage"]["total_tokens"])
                self.assertEqual(0.0, optimization["usage"]["cost_usd"])
                self.assertEqual("unavailable", next(item for item in stages if item["key"] == "generate_audio")["status"])
                optimized_path = paths.sessions / record.storage_key / "optimized.srt"
                optimized_path.parent.mkdir(parents=True, exist_ok=True)
                optimized_path.write_text(source_path.read_text(encoding="utf-8"), encoding="utf-8")
                ArtifactService(database, paths).register(optimized_path, kind="srt", role="tts_optimized", session_id=record.id, parent_ids=[upload.id])
                self.assertEqual("ready", next(item for item in service.snapshot(record.id)["stages"] if item["key"] == "generate_audio")["status"])
            finally:
                database.dispose()

    def test_stage_metrics_aggregate_the_whole_llm_job_and_duration(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = prepare_web_test_data_root(directory)
            database = Database(paths.database)
            try:
                record = SessionService(database).create(
                    "Measured correction", workflow_kind="subtitles"
                )
                source_path = paths.uploads / "measured.srt"
                source_path.write_text(
                    "1\n00:00:00,000 --> 00:00:01,000\nHelo\n",
                    encoding="utf-8",
                )
                source = ArtifactService(database, paths).register(
                    source_path,
                    kind="srt",
                    role="upload",
                    session_id=record.id,
                    metadata={"original_filename": source_path.name},
                )
                correction_path = paths.artifacts / "measured-correction.srt"
                correction_path.write_text(
                    "1\n00:00:00,000 --> 00:00:01,000\nHello\n",
                    encoding="utf-8",
                )
                correction = ArtifactService(database, paths).register(
                    correction_path,
                    kind="srt",
                    role="correction",
                    session_id=record.id,
                    parent_ids=[source.id],
                )
                started = utcnow()
                with database.session() as session:
                    ownership = job_creation_ownership(session, session_id=record.id)
                    job = Job(
                        kind="workflow.continue",
                        workspace_id=ownership.workspace_id,
                        project_id=ownership.project_id,
                        session_id=record.id,
                        status="completed",
                        started_at=started,
                        finished_at=started + timedelta(seconds=95),
                    )
                    session.add(job)
                    session.flush()
                    usage_owner = usage_creation_ownership(
                        session, session_id=record.id, job_id=job.id, artifact_id=correction.id
                    )
                    session.add_all(
                        [
                            UsageEvent(
                                workspace_id=usage_owner.workspace_id,
                                project_id=usage_owner.project_id,
                                session_id=record.id,
                                job_id=job.id,
                                stage="web_research",
                                provider_key="vertex_ai",
                                model_id="gemini-3-flash",
                                input_tokens=100,
                                output_tokens=20,
                                cost_usd=0.03,
                            ),
                            UsageEvent(
                                workspace_id=usage_owner.workspace_id,
                                project_id=usage_owner.project_id,
                                session_id=record.id,
                                job_id=job.id,
                                artifact_id=correction.id,
                                stage="correction",
                                provider_key="vertex_ai",
                                model_id="gemini-3-flash",
                                input_tokens=900,
                                cached_input_tokens=400,
                                output_tokens=200,
                                cost_usd=0.27,
                            ),
                        ]
                    )

                correction_stage = next(
                    item
                    for item in WorkflowService(database, JobQueue(database)).snapshot(
                        record.id
                    )["stages"]
                    if item["key"] == "correct"
                )

                self.assertEqual(1220, correction_stage["usage"]["total_tokens"])
                self.assertEqual(400, correction_stage["usage"]["cached_input_tokens"])
                self.assertAlmostEqual(0.3, correction_stage["usage"]["cost_usd"])
                self.assertEqual(95.0, correction_stage["run_metrics"]["duration_seconds"])
            finally:
                database.dispose()

    def test_completed_generation_run_unlocks_export_before_audio_is_assembled(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = prepare_web_test_data_root(directory)
            database = Database(paths.database)
            try:
                record = SessionService(database).create("Ready to export", workflow_kind="audiobook")
                with database.session() as session:
                    plan = GenerationPlan(session_id=record.id)
                    session.add(plan)
                    session.flush()
                    revision = GenerationPlanRevision(
                        plan_id=plan.id,
                        revision_number=1,
                        settings_json={},
                        content_hash="completed-run",
                    )
                    session.add(revision)
                    session.flush()
                    plan.active_revision_id = revision.id
                    run = GenerationRun(
                        session_id=record.id,
                        plan_revision_id=revision.id,
                        sequence_number=1,
                        status="completed",
                    )
                    session.add(run)
                    session.flush()
                    run_id = run.id
                workflows = WorkflowService(database, JobQueue(database))
                stages = workflows.snapshot(record.id)["stages"]
                export = next(item for item in stages if item["key"] == "export")
                self.assertEqual("ready", export["status"])
                self.assertTrue(export["executable"])
                resolved = workflows.resolve_stage(
                    record.id,
                    "export",
                    {"generation_run_id": run_id},
                )
                self.assertEqual("export.variant", resolved.job_kind)
                self.assertIsNone(resolved.source_artifact_id)
            finally:
                database.dispose()

    def test_export_resolution_rejects_unready_generation_run(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = prepare_web_test_data_root(directory)
            database = Database(paths.database)
            try:
                record = SessionService(database).create(
                    "Not ready to export",
                    workflow_kind="audiobook",
                )
                with database.session() as session:
                    plan = GenerationPlan(session_id=record.id)
                    session.add(plan)
                    session.flush()
                    revision = GenerationPlanRevision(
                        plan_id=plan.id,
                        revision_number=1,
                        settings_json={},
                        content_hash="queued-run",
                    )
                    session.add(revision)
                    session.flush()
                    plan.active_revision_id = revision.id
                    run = GenerationRun(
                        session_id=record.id,
                        plan_revision_id=revision.id,
                        sequence_number=1,
                        status="queued",
                    )
                    session.add(run)
                    session.flush()
                    run_id = run.id
                workflows = WorkflowService(database, JobQueue(database))
                with self.assertRaisesRegex(
                    ValueError,
                    "Only a completed generation run can be exported",
                ):
                    workflows.resolve_stage(
                        record.id,
                        "export",
                        {"generation_run_id": run_id},
                    )
            finally:
                database.dispose()

    def test_reusable_source_is_copied_as_a_managed_dependency(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = prepare_web_test_data_root(directory)
            database = Database(paths.database)
            try:
                first = SessionService(database).create("First")
                second = SessionService(database).create("Second")
                (paths.sessions / second.storage_key).mkdir()
                source_path = paths.uploads / "book.txt"
                source_path.write_text("Text", encoding="utf-8")
                source = ArtifactService(database, paths).register(source_path, kind="source", role="upload", session_id=first.id)
                result = WorkflowHandlers(database, paths).reuse_source({"session_id":second.id,"artifact_id":source.id}, lambda *_:None, threading.Event())
                copied, copied_path = ArtifactService(database, paths).resolve(result["artifact_id"])
                self.assertEqual(copied.session_id, second.id)
                self.assertEqual(copied_path.read_text(encoding="utf-8"), "Text")
            finally:
                database.dispose()

    def test_url_download_rejects_local_network_targets(self):
        with self.assertRaisesRegex(ValueError, "non-public"):
            WorkflowHandlers._validate_download_url("http://127.0.0.1/private")
        # A public hostname resolving to a private address is refused at download time,
        # after the route has already accepted the URL's scheme and host.
        private = [(2, 1, 6, "", ("10.1.2.3", 80))]
        with mock.patch("socket.getaddrinfo", return_value=private):
            with self.assertRaisesRegex(ValueError, "non-public"):
                WorkflowHandlers._validate_download_url("https://video.invalid/watch?v=1")
        public = [(2, 1, 6, "", ("93.184.216.34", 443))]
        with mock.patch("socket.getaddrinfo", return_value=public):
            self.assertEqual(
                "https://video.invalid/watch?v=1",
                WorkflowHandlers._validate_download_url("https://video.invalid/watch?v=1"),
            )


if __name__ == "__main__":
    unittest.main()
