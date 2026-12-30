"""Persisted prerequisite decisions and CLI queueing without an execution graph."""

from __future__ import annotations

import hashlib
import importlib
import json
import sqlite3
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy import select
from sqlalchemy.pool import Pool

from pandrator.runtime import DataPaths
from pandrator.web import cli
from pandrator.web.accounts.identity import initial_personal_workspace
from pandrator.web.credentials.credentials import database_reference
from pandrator.web.db.database import SCHEMA_HEAD, Database
from pandrator.web.db.models import (
    Artifact,
    ArtifactEdge,
    Job,
    OutcomePlan,
    Provider,
    ProviderModel,
    SessionRecord,
    SessionSetting,
    SessionSource,
    SessionStageSelection,
    SourceAsset,
    StoredCredential,
)
from pandrator.web.jobs.workflow_fingerprints import _stage_settings_fingerprint
from pandrator.web.legacy_migration import GENERATION_PROMOTION_VERSION
from pandrator.web.projects.artifact_identity import resolve_artifact_ownership
from pandrator.web.projects.identity import create_session_project
from pandrator.web.settings.settings_policy import BUILTIN_DEFAULTS, adapt_runtime_settings
from pandrator.web.settings.workspace_settings import WorkspaceSettingsService
from pandrator.web.workflow.workflow_handlers import WorkflowHandlers
from pandrator.web.workflow.workflow_prerequisites import WorkflowPrerequisiteService
from tests.web_test_support import prepare_web_test_data_root

FINGERPRINT = {
    "backend": "llm",
    "target_language": "pl",
    "model": "openai/fixture-model",
    "instructions": "",
}
EXECUTION_CONSTRUCTORS = (
    "pandrator.web.workflow.workflow_handlers.ArtifactService",
    "pandrator.web.media_edit.media_edit.MediaEditService",
    "pandrator.web.providers.tts_providers.TtsProviderRegistry",
    "pandrator.web.workflow.workflow_handlers.JobQueue",
    "pandrator.web.transcription.quick_transcription.QuickTranscriptionService",
    "pandrator.web.subtitles.subtitle_evidence.SubtitleEvidenceService",
    "pandrator.web.workflow.job_handler_domains.build_workflow_handler_registry",
)


@dataclass
class Graph:
    database: Database
    paths: DataPaths
    connection: sqlite3.Connection
    pool: Pool

    @contextmanager
    def unmodified(self) -> Iterator[None]:
        rows = list(self.connection.iterdump())
        directories = sorted(
            str(p.relative_to(self.paths.root)) for p in self.paths.root.rglob("*") if p.is_dir()
        )
        try:
            yield
        finally:
            assert list(self.connection.iterdump()) == rows
            assert (
                sorted(
                    str(p.relative_to(self.paths.root))
                    for p in self.paths.root.rglob("*")
                    if p.is_dir()
                )
                == directories
            )
            assert self.connection.execute("SELECT 1").fetchone() == (1,)
            assert self.database.engine.pool is self.pool


def artifact(
    session,
    identifier: str,
    role: str,
    *,
    session_id: str = "voice",
    metadata: dict[str, Any] | None = None,
) -> Artifact:
    ownership = resolve_artifact_ownership(session, session_id=session_id)
    return Artifact(
        id=identifier,
        session_id=session_id,
        workspace_id=ownership.workspace_id,
        project_id=ownership.project_id,
        kind="srt",
        role=role,
        relative_path=f"uploads/{identifier}.srt",
        content_hash="same-content",
        metadata_json=metadata or {},
    )


@pytest.fixture
def graph(tmp_path: Path) -> Iterator[Graph]:
    paths = prepare_web_test_data_root(tmp_path)
    paths.migration_marker.write_text(
        json.dumps(
            {
                "status": "complete",
                "web_schema": SCHEMA_HEAD,
                "generation_promotion_version": GENERATION_PROMOTION_VERSION,
            }
        ),
        encoding="utf-8",
    )
    database = Database(paths.database)
    try:
        with database.session() as session:
            voice = SessionRecord(
                id="voice",
                storage_key="voice",
                name="Fixture",
                workflow_kind="voiceover",
                target_language="pl",
                included_stages_json=["translate", "generate_audio"],
            )
            foreign = SessionRecord(
                id="foreign",
                storage_key="foreign",
                name="Foreign",
                workflow_kind="voiceover",
            )
            create_session_project(session, voice)
            create_session_project(session, foreign)
            session.add_all(
                [
                    Provider(
                        workspace_id=initial_personal_workspace(session).id,
                        id="fixture-provider",
                        provider_key="openai",
                        label="Fixture",
                        secret_ref=database_reference("fixture-llm"),
                    ),
                    StoredCredential(
                        workspace_id=initial_personal_workspace(session).id,
                        key="fixture-llm",
                        label="Synthetic test credential",
                        secret_value="synthetic-fixture-credential",
                    ),
                ]
            )
            session.flush()
            session.add_all(
                [
                    ProviderModel(
                        id="fixture-model",
                        provider_id="fixture-provider",
                        model_id="fixture-model",
                        is_default=True,
                        is_active=True,
                    ),
                    artifact(
                        session, "source", "upload", metadata={"original_filename": "source.srt"}
                    ),
                    artifact(
                        session,
                        "translated",
                        "translation",
                        metadata={
                            "source_artifact_id": "source",
                            "source_content_hash": "same-content",
                            "settings_fingerprint": FINGERPRINT,
                        },
                    ),
                    OutcomePlan(
                        session_id="voice",
                        value_json={
                            "inputs": {"translation": "source", "generation": "translation"},
                            "transformations": {"translation": True, "generate_audio": True},
                        },
                    ),
                ]
            )
            session.flush()
            session.add(
                SessionStageSelection(
                    session_id="voice", stage_key="translate", artifact_id="translated"
                )
            )
        for identifier in ("source", "translated"):
            (paths.uploads / f"{identifier}.srt").write_text(
                "1\n00:00:00,000 --> 00:00:01,000\nFixture\n", encoding="utf-8"
            )
        with database.engine.connect() as checkout:
            checkout.exec_driver_sql("SELECT 1")
            native = checkout.connection.driver_connection
            assert isinstance(native, sqlite3.Connection)
        yield Graph(database, paths, native, database.engine.pool)
    finally:
        database.dispose()


@pytest.fixture(params=["workflow", "prerequisites"])
def owner(request: pytest.FixtureRequest, graph: Graph) -> Iterator[Any]:
    with ExitStack() as stack:
        if request.param == "workflow":
            value = WorkflowHandlers(graph.database, graph.paths)
            stack.callback(value.tts_providers.close)
        else:
            for name in EXECUTION_CONSTRUCTORS:
                stack.enter_context(
                    patch(name, side_effect=AssertionError("execution graph constructed"))
                )
            module = importlib.import_module("pandrator.web.workflow.workflow_prerequisites")
            value = module.WorkflowPrerequisiteService(graph.database, graph.paths)
        yield value


def mismatch(
    *,
    stored: dict[str, Any] | None = FINGERPRINT,
    current: dict[str, Any] | None = FINGERPRINT,
    reasons: list[str],
    fields: list[str] | None = None,
    stage: str = "translate",
) -> list[dict[str, Any]]:
    return [
        {
            "stage": stage,
            "changed_fields": fields or [],
            "reasons": reasons,
            "stored": stored,
            "current": current,
        }
    ]


def raw_translation_settings(graph: Graph) -> dict[str, Any]:
    resolved, _ = WorkspaceSettingsService(graph.database).resolve(
        "voice", ["translation", "subtitles"]
    )
    settings: dict[str, Any] = {}
    for section in ("translation", "subtitles"):
        settings.update(adapt_runtime_settings(section, resolved[section]))
    return settings


def dispatch_metadata(
    *,
    dispatch_kind: str = "translation",
    language: str | None = "pl",
    fingerprint: bool = True,
    source_artifact_id: str = "source",
) -> dict[str, Any]:
    metadata: dict[str, Any] = {
        "source_artifact_id": source_artifact_id,
        "source_content_hash": "same-content",
        "dispatch_run_id": f"dispatch-{dispatch_kind}",
        "dispatch_kind": dispatch_kind,
    }
    if language is not None:
        metadata["language"] = language
    if fingerprint:
        metadata["settings_fingerprint"] = (
            {"executor": "dispatch", "dispatch_kind": dispatch_kind}
            if dispatch_kind == "correction"
            else {
                "executor": "dispatch",
                "dispatch_kind": dispatch_kind,
                "target_language": language,
            }
        )
    return metadata


def freshness_entry(owner: Any, stage: str) -> dict[str, Any]:
    entries = {entry["stage"]: entry for entry in owner.prerequisite_freshness("voice")}
    return entries[stage]


def set_metadata(graph: Graph, artifact_id: str, metadata: dict[str, Any]) -> None:
    with graph.database.session() as session:
        row = session.get(Artifact, artifact_id)
        assert row is not None
        row.metadata_json = metadata


def test_semantic_reuse_and_changed_language(owner: Any, graph: Graph) -> None:
    with graph.unmodified():
        assert owner.settings_mismatches("voice") == []
    with graph.database.session() as session:
        record = session.get(SessionRecord, "voice")
        assert record is not None
        record.target_language = "de"
    with graph.unmodified():
        assert owner.settings_mismatches("voice") == mismatch(
            current={**FINGERPRINT, "target_language": "de"},
            reasons=["settings_changed"],
            fields=["target_language"],
        )


def test_legacy_raw_hash_fallback(owner: Any, graph: Graph) -> None:
    with graph.database.session() as session:
        row = session.get(Artifact, "translated")
        assert row is not None
        row.metadata_json = {"source_artifact_id": "source"}
    with graph.unmodified():
        assert owner.settings_mismatches("voice") == mismatch(
            stored=None, current=None, reasons=["settings_unverifiable"]
        )
    settings = raw_translation_settings(graph)
    digest = hashlib.sha256(
        json.dumps(
            settings, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
        ).encode()
    ).hexdigest()
    with graph.database.session() as session:
        row = session.get(Artifact, "translated")
        assert row is not None
        row.settings_hash = digest
    with graph.unmodified():
        assert owner.settings_mismatches("voice") == []


@pytest.mark.parametrize("with_edge", [False, True])
def test_translation_same_bytes_require_source_identity_or_edge(
    owner: Any, graph: Graph, with_edge: bool
) -> None:
    with graph.database.session() as session:
        session.add(artifact(session, "replacement", "upload"))
        session.flush()
        session.add(
            SessionSetting(
                session_id="voice",
                section="translation",
                value_json={"source_artifact_id": "replacement"},
            )
        )
        if with_edge:
            session.add(
                ArtifactEdge(parent_artifact_id="replacement", child_artifact_id="translated")
            )
    with graph.unmodified():
        assert owner.settings_mismatches("voice") == (
            [] if with_edge else mismatch(reasons=["source_lineage_changed"])
        )


def test_attached_foreign_translation_input_is_safe(owner: Any, graph: Graph) -> None:
    with graph.database.session() as session:
        session.add(artifact(session, "foreign-input", "upload", session_id="foreign"))
        session.flush()
    with graph.unmodified():
        assert owner._requested_translation_input("voice", "foreign-input") is None
    with graph.database.session() as session:
        session.add(
            SourceAsset(
                workspace_id=session.get_one(Artifact, "foreign-input").workspace_id,
                id="attached",
                artifact_id="foreign-input",
                display_name="Fixture",
                kind="srt",
            )
        )
        session.flush()
        session.add(SessionSource(session_id="voice", source_asset_id="attached"))
    with graph.unmodified():
        attached = owner._requested_translation_input("voice", "foreign-input")
        assert attached is not None and attached.id == "foreign-input"
        assert owner._requested_translation_input("voice", "missing") is None


def test_audiobook_historical_selection_is_read_without_files(owner: Any, graph: Graph) -> None:
    with graph.database.session() as session:
        record = session.get(SessionRecord, "voice")
        assert record is not None
        record.workflow_kind = "audiobook"
        record.included_stages_json = ["prepare_text", "generate_audio"]
        session.add(artifact(session, "prepared", "prepared_text"))
        session.flush()
        row = session.get(Artifact, "prepared")
        assert row is not None
        row.state = "stale"
        session.add(
            SessionStageSelection(
                session_id="voice", stage_key="prepare_text", artifact_id="prepared"
            )
        )
    with graph.unmodified():
        assert owner.settings_mismatches("voice") == mismatch(
            stage="prepare_text", stored=None, current=None, reasons=["settings_unverifiable"]
        )
        assert not (graph.paths.sessions / "voice").exists()


def test_real_stored_llm_hydration_and_instance_override(owner: Any, graph: Graph) -> None:
    settings = {"translation_model": "default"}
    with graph.unmodified():
        hydrated = owner._with_database_llm_settings(settings, "translation")
        assert hydrated["translation_model"] == "openai/fixture-model"
        assert hydrated["llm_provider_configs"][0]["api_key"] == "synthetic-fixture-credential"
        assert settings == {"translation_model": "default"}
        assert owner._current_stage_fingerprint("translate", settings) == {
            **FINGERPRINT,
            "target_language": "",
        }
    with patch.object(
        owner, "_with_database_llm_settings", side_effect=ValueError("provider unavailable")
    ):
        with graph.unmodified():
            assert owner.settings_mismatches("voice") == []


def test_dispatch_translation_result_is_reused(owner: Any, graph: Graph) -> None:
    set_metadata(graph, "translated", dispatch_metadata())
    with graph.unmodified():
        assert owner.settings_mismatches("voice") == []
        entry = freshness_entry(owner, "translate")
    assert entry["settings_match"] is True
    assert entry["settings_evidence"] == "dispatch_result"
    assert entry["reasons"] == []


def test_legacy_dispatch_translation_is_reused_from_metadata(owner: Any, graph: Graph) -> None:
    set_metadata(graph, "translated", dispatch_metadata(fingerprint=False))
    with graph.unmodified():
        assert owner.settings_mismatches("voice") == []
        entry = freshness_entry(owner, "translate")
    assert entry["settings_evidence"] == "dispatch_result"


def test_dispatch_translation_target_language_change_reruns(owner: Any, graph: Graph) -> None:
    set_metadata(graph, "translated", dispatch_metadata(language="de"))
    with graph.unmodified():
        assert owner.settings_mismatches("voice") == mismatch(
            stored={"target_language": "de"},
            current={"target_language": "pl"},
            reasons=["settings_changed"],
            fields=["target_language"],
        )
        entry = freshness_entry(owner, "translate")
    assert entry["settings_evidence"] is None


def test_dispatch_correction_result_is_reused(owner: Any, graph: Graph) -> None:
    with graph.database.session() as session:
        session.add(
            artifact(
                session,
                "corrected",
                "correction",
                metadata=dispatch_metadata(dispatch_kind="correction"),
            )
        )
        outcome = session.get(OutcomePlan, "voice")
        assert outcome is not None
        outcome.value_json = {
            "inputs": {"translation": "correction", "generation": "translation"},
            "transformations": {
                "correction": True,
                "translation": True,
                "generate_audio": True,
            },
        }
        session.add(
            SessionStageSelection(session_id="voice", stage_key="correct", artifact_id="corrected")
        )
        session.flush()
        translated = session.get(Artifact, "translated")
        assert translated is not None
        translated.metadata_json = {
            **(translated.metadata_json or {}),
            "source_artifact_id": "corrected",
        }
    with graph.unmodified():
        assert owner.settings_mismatches("voice") == []
        entry = freshness_entry(owner, "correct")
    assert entry["settings_evidence"] == "dispatch_result"


def select_reviewed_revision(graph: Graph, *, language: str = "pl", reviewed: bool = True) -> None:
    """Select a saved review of the translation, as subtitle_review stores it.

    It records no fingerprint and no source: its edge leads to the revision
    it was saved from, and only that one links to the stage's input.
    """

    with graph.database.session() as session:
        session.add(
            artifact(
                session,
                "reviewed",
                "translation",
                metadata={"language": language, "reviewed": reviewed},
            )
        )
        session.flush()
        session.add(ArtifactEdge(parent_artifact_id="translated", child_artifact_id="reviewed"))
        selection = session.scalar(
            select(SessionStageSelection).where(
                SessionStageSelection.session_id == "voice",
                SessionStageSelection.stage_key == "translate",
            )
        )
        assert selection is not None
        selection.artifact_id = "reviewed"
    (graph.paths.uploads / "reviewed.srt").write_text(
        "1\n00:00:00,000 --> 00:00:01,000\nFixture\n", encoding="utf-8"
    )


def test_reviewed_translation_is_reused(owner: Any, graph: Graph) -> None:
    select_reviewed_revision(graph)
    with graph.unmodified():
        assert owner.settings_mismatches("voice") == []
        entry = freshness_entry(owner, "translate")
    assert entry["settings_match"] is True
    assert entry["settings_evidence"] == "reviewed_revision"


def test_reviewed_translation_in_another_language_reruns(owner: Any, graph: Graph) -> None:
    select_reviewed_revision(graph, language="de")
    with graph.unmodified():
        assert owner.settings_mismatches("voice") == mismatch(
            stored={"target_language": "de"},
            current={"target_language": "pl"},
            reasons=["settings_changed"],
            fields=["target_language"],
        )


def test_reviewed_translation_of_a_replaced_source_reruns(owner: Any, graph: Graph) -> None:
    select_reviewed_revision(graph)
    with graph.database.session() as session:
        session.add(artifact(session, "replacement", "upload"))
        session.flush()
        session.add(
            SessionSetting(
                session_id="voice",
                section="translation",
                value_json={"source_artifact_id": "replacement"},
            )
        )
    with graph.unmodified():
        entry = freshness_entry(owner, "translate")
    assert entry["reasons"] == ["source_lineage_changed"]


def test_unreviewed_artifact_without_evidence_still_reruns(owner: Any, graph: Graph) -> None:
    select_reviewed_revision(graph, reviewed=False)
    with graph.unmodified():
        entry = freshness_entry(owner, "translate")
    assert entry["settings_match"] is False
    assert entry["reasons"] == ["settings_unverifiable"]


@pytest.mark.parametrize("fingerprint", ["current", "before_output_role", "none"])
def test_a_corrected_translation_stands_for_the_translation_stage(
    owner: Any, graph: Graph, fingerprint: str
) -> None:
    # A correction run on a translation publishes a corrected translation;
    # continuing must keep it rather than translate again over it.
    metadata = dispatch_metadata(dispatch_kind="correction", fingerprint=fingerprint != "none")
    if fingerprint == "current":
        metadata["settings_fingerprint"] = {
            "executor": "dispatch",
            "dispatch_kind": "correction",
            "output_role": "translation",
            "target_language": "pl",
        }
    set_metadata(graph, "translated", metadata)
    with graph.unmodified():
        assert owner.settings_mismatches("voice") == []
        entry = freshness_entry(owner, "translate")
    assert entry["settings_match"] is True
    assert entry["settings_evidence"] == "dispatch_result"


def test_a_corrected_translation_in_another_language_reruns(owner: Any, graph: Graph) -> None:
    set_metadata(
        graph,
        "translated",
        dispatch_metadata(dispatch_kind="correction", language="de"),
    )
    with graph.unmodified():
        assert owner.settings_mismatches("voice") == mismatch(
            stored={"target_language": "de"},
            current={"target_language": "pl"},
            reasons=["settings_changed"],
            fields=["target_language"],
        )


def test_dispatch_evidence_for_another_stage_is_ignored(owner: Any, graph: Graph) -> None:
    # A translation run's result cannot stand for the correction stage.
    with graph.database.session() as session:
        session.add(
            artifact(
                session,
                "corrected",
                "correction",
                metadata=dispatch_metadata(),
            )
        )
        outcome = session.get(OutcomePlan, "voice")
        assert outcome is not None
        outcome.value_json = {
            "inputs": {"translation": "correction", "generation": "translation"},
            "transformations": {
                "correction": True,
                "translation": True,
                "generate_audio": True,
            },
        }
        session.add(
            SessionStageSelection(session_id="voice", stage_key="correct", artifact_id="corrected")
        )
    with graph.unmodified():
        entry = freshness_entry(owner, "correct")
    assert entry["settings_match"] is False
    assert entry["reasons"] == ["settings_unverifiable"]
    assert entry["settings_evidence"] is None


def test_dispatch_translation_result_still_requires_source_lineage(
    owner: Any, graph: Graph
) -> None:
    set_metadata(graph, "translated", dispatch_metadata())
    with graph.database.session() as session:
        session.add(
            artifact(
                session,
                "replacement",
                "upload",
                metadata={"original_filename": "source.srt"},
            )
        )
        session.flush()
        session.add(
            SessionSetting(
                session_id="voice",
                section="translation",
                value_json={"source_artifact_id": "replacement"},
            )
        )
    with graph.unmodified():
        assert owner.settings_mismatches("voice") == mismatch(
            stored={
                "executor": "dispatch",
                "dispatch_kind": "translation",
                "target_language": "pl",
            },
            current=None,
            reasons=["source_lineage_changed"],
        )
        entry = freshness_entry(owner, "translate")
    assert entry["settings_evidence"] == "dispatch_result"


def test_uncomputable_current_settings_reports_its_evidence(owner: Any, graph: Graph) -> None:
    with patch.object(
        owner, "_with_database_llm_settings", side_effect=ValueError("provider unavailable")
    ):
        with graph.unmodified():
            assert owner.settings_mismatches("voice") == []
            entry = freshness_entry(owner, "translate")
    assert entry["settings_match"] is True
    assert entry["settings_evidence"] == "current_settings_unavailable"


def test_unknown_session_and_stage_keep_original_errors(owner: Any, graph: Graph) -> None:
    with graph.unmodified():
        with pytest.raises(ValueError, match="Unknown continuation stage: missing"):
            owner.settings_mismatches("voice", "missing")
        with pytest.raises(ValueError, match="Session not found: missing"):
            owner.settings_mismatches("missing")


@pytest.mark.parametrize("inputs", [None, [], "invalid"])
def test_legacy_non_mapping_inputs_keep_fallback(owner: Any, graph: Graph, inputs: Any) -> None:
    with graph.database.session() as session:
        outcome = session.get(OutcomePlan, "voice")
        assert outcome is not None
        outcome.value_json = {**outcome.value_json, "inputs": inputs}
    with graph.unmodified():
        assert owner.settings_mismatches("voice") == []


def test_parallel_fingerprints_keep_integer_values(owner: Any, graph: Graph) -> None:
    with graph.unmodified():
        translation = owner._current_stage_fingerprint(
            "translate", {"target_language": "pl", "llm_concurrent_calls": 2}
        )
        assert translation == {**FINGERPRINT, "llm_concurrent_calls": 2}
        correction = owner._current_stage_fingerprint("correct", {"llm_concurrent_calls": 2})
        assert correction is not None
        assert correction["llm_concurrent_calls"] == 2
        assert isinstance(correction["llm_concurrent_calls"], int)


def test_cli_queues_native_reuse_job_without_full_handlers(
    graph: Graph, capsys: pytest.CaptureFixture[str]
) -> None:
    with graph.database.session() as session:
        record = session.get(SessionRecord, "voice")
        assert record is not None
        record.target_language = "de"
    args = cli.build_parser().parse_args(
        [
            "--data-dir",
            str(graph.paths.root),
            "--json",
            "workflow",
            "run",
            "voice",
            "generate_audio",
        ]
    )
    with patch.object(
        cli, "WorkflowHandlers", side_effect=AssertionError("full execution graph constructed")
    ):
        assert args.handler(args) == 0
    output = capsys.readouterr()
    emitted = json.loads(output.out)
    with graph.database.session() as session:
        job = session.get(Job, emitted["id"])
        assert job is not None and job.status == "queued"
        assert job.payload_json["reuse_stages"] == ["translate"]
    assert "Reusing the existing translate output even though target_language changed" in output.err


# A transcript as Pandrator 0.21 recorded it: with the services on offer then, an
# option that is gone since, and without those that are new.
RECORDED_TRANSCRIPTION = {
    "stt_engine": "parakeet",
    "stt_model_quantization": "q8_0",
    "stt_language": "en",
    "stt_compute_backend": "vulkan",
    "stt_chunk_overlap_seconds": 3,
    "moss_max_chunk_seconds": 90,
    "boundary_correction_enabled": False,
    "provider_configs": [{"id": "a-service", "languages": ["en"], "description": "Older text"}],
}
CHOSEN_TRANSCRIPTION = {
    "stt_engine": "parakeet",
    "stt_model_quantization": "q8_0",
    "stt_language": "en",
}


def finished_stage(graph: Graph, *, metadata: dict[str, Any], chosen: dict[str, Any], stage: str):
    """The project with a finished first stage, its settings saved before it ran."""
    book = stage == "clean_source"
    saved = datetime(2026, 1, 1, tzinfo=UTC)
    with graph.database.session() as session:
        record = session.get(SessionRecord, "voice")
        source = session.get(Artifact, "source")
        assert record is not None and source is not None
        record.workflow_kind = "audiobook" if book else "voiceover"
        record.included_stages_json = [stage, "generate_audio"]
        source.metadata_json = {"original_filename": "book.txt" if book else "talk.mp4"}
        role = "clean_text" if book else "transcription"
        result = artifact(
            session, "finished", role, metadata={"source_artifact_id": "source", **metadata}
        )
        result.settings_hash = "the hash of an earlier version"
        result.created_at = saved + timedelta(days=1)
        session.add(result)
        session.flush()
        session.add_all(
            [
                SessionStageSelection(session_id="voice", stage_key=stage, artifact_id="finished"),
                SessionSetting(
                    session_id="voice",
                    section="source_cleaning" if book else "stt",
                    value_json=chosen,
                    updated_at=saved,
                ),
            ]
        )


def save_again(graph: Graph, section: str, value: dict[str, Any]) -> None:
    with graph.database.session() as session:
        row = session.get(SessionSetting, ("voice", section))
        if row is None:
            row = SessionSetting(session_id="voice", section=section)
            session.add(row)
        row.value_json = value
        row.updated_at = datetime(2026, 1, 3, tzinfo=UTC)


def test_an_update_of_pandrator_does_not_transcribe_again(owner: Any, graph: Graph) -> None:
    finished_stage(
        graph,
        stage="transcribe",
        metadata={"requested_settings": RECORDED_TRANSCRIPTION},
        chosen=CHOSEN_TRANSCRIPTION,
    )
    with graph.unmodified():
        entry = freshness_entry(owner, "transcribe")
    assert entry["settings_evidence"] == "recorded_settings"
    assert entry["reasons"] == []

    # Neither the hardware nor another recogniser's option changes the text.
    save_again(
        graph,
        "stt",
        {
            **CHOSEN_TRANSCRIPTION,
            "stt_compute_backend": "cpu",
            "moss_max_chunk_seconds": 60,
        },
    )
    assert freshness_entry(owner, "transcribe")["settings_match"] is True


def test_a_changed_recogniser_is_named(owner: Any, graph: Graph) -> None:
    finished_stage(
        graph,
        stage="transcribe",
        metadata={"requested_settings": RECORDED_TRANSCRIPTION},
        chosen=CHOSEN_TRANSCRIPTION,
    )
    save_again(graph, "stt", {**CHOSEN_TRANSCRIPTION, "stt_engine": "whisper"})
    entry = freshness_entry(owner, "transcribe")
    assert entry["reasons"] == ["settings_changed"]
    assert entry["changed_fields"] == ["stt_engine"]
    assert (entry["stored"], entry["current"]) == (
        {"stt_engine": "parakeet"},
        {"stt_engine": "whisper"},
    )


def test_changed_caption_limits_are_named(owner: Any, graph: Graph) -> None:
    finished_stage(
        graph,
        stage="transcribe",
        metadata={"requested_settings": {**RECORDED_TRANSCRIPTION, "subtitle_max_lines": 2}},
        chosen=CHOSEN_TRANSCRIPTION,
    )
    save_again(graph, "subtitles", {"max_lines": 1})
    assert freshness_entry(owner, "transcribe")["changed_fields"] == ["max_lines"]


@pytest.mark.parametrize("stage", ["clean_source", "transcribe"])
def test_a_text_without_a_record_is_kept_while_its_settings_are_untouched(
    owner: Any, graph: Graph, stage: str
) -> None:
    chosen = CHOSEN_TRANSCRIPTION if stage == "transcribe" else {"remove_footnotes": True}
    finished_stage(graph, stage=stage, metadata={}, chosen=chosen)
    with graph.unmodified():
        entry = freshness_entry(owner, stage)
    assert entry["settings_evidence"] == "settings_untouched"

    save_again(graph, "subtitles" if stage == "transcribe" else "text", {})
    assert freshness_entry(owner, stage)["reasons"] == ["settings_unverifiable"]


def test_a_run_with_other_settings_than_the_saved_ones_cleans_again(graph: Graph) -> None:
    finished_stage(graph, stage="clean_source", metadata={}, chosen={"remove_footnotes": False})
    service = WorkflowPrerequisiteService(graph.database, graph.paths)
    with graph.database.session() as session:
        existing = session.get(Artifact, "finished")
        source = session.get(Artifact, "source")
        session.expunge_all()
    settings = {
        **BUILTIN_DEFAULTS["source_cleaning"],
        **BUILTIN_DEFAULTS["text"],
    }
    kept = service._continuation_freshness("voice", "clean_source", settings, existing, source)
    assert kept["settings_evidence"] == "settings_untouched"
    asked = service._continuation_freshness(
        "voice", "clean_source", {**settings, "epub_table_mode": "rows"}, existing, source
    )
    assert asked["settings_match"] is False


def test_a_cleaned_text_ignores_settings_of_later_steps(owner: Any, graph: Graph) -> None:
    finished_stage(
        graph,
        stage="clean_source",
        metadata={"requested_settings": {"remove_footnotes": True, "max_iterations": 9}},
        chosen={"remove_footnotes": True},
    )
    # The length of a block matters later; without a model there are no rounds.
    save_again(graph, "text", {"max_sentence_length": 90, "remove_footnotes": True})
    assert freshness_entry(owner, "clean_source")["settings_evidence"] == "recorded_settings"

    save_again(graph, "text", {"remove_footnotes": False})
    assert freshness_entry(owner, "clean_source")["changed_fields"] == ["remove_footnotes"]


def test_a_text_cleaned_in_one_phase_is_not_taken_for_all_of_them() -> None:
    def fingerprint(**settings: Any) -> dict[str, Any]:
        return _stage_settings_fingerprint(
            "clean_source", {"agentic": True, "model_name": "m", **settings}
        )

    every_phase = fingerprint()
    assert fingerprint(phase_names=[]) == every_phase
    assert fingerprint(phase_names=["metadata"]) == fingerprint(phase_names=["metadata"])
    assert fingerprint(phase_names=["metadata"]) != every_phase
    # Without a model there are no phases.
    assert _stage_settings_fingerprint(
        "clean_source", {"phase_names": ["metadata"]}
    ) == _stage_settings_fingerprint("clean_source", {})
