"""Selected-language operations retain authority, guards and exact child receipts."""

from __future__ import annotations

import json
import os
import sqlite3
import uuid
from copy import deepcopy
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import patch

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import func, inspect, select

from pandrator.web.accounts.auth import BootstrapTokenStore, Principal
from pandrator.web.accounts.execution_actor import actor_from_principal, execution_actor_scope
from pandrator.web.api import create_app
from pandrator.web.application_services import ApplicationServices
from pandrator.web.cast import plan_blocks
from pandrator.web.db import models as m
from pandrator.web.db.database import Database, sqlite_url
from pandrator.web.generation.workflow_generation_binding import _subtitle_plan_state
from pandrator.web.http.route_context import RouteContext
from pandrator.web.http_lifecycle import ApiGuards
from pandrator.web.jobs.jobs import Worker
from pandrator.web.languages.project_operation_routes import (
    PROJECT_OPERATION_SCHEMAS,
    project_operation_paths,
    register_project_operation_routes,
)
from pandrator.web.languages.project_operations import (
    ProjectOperationError,
    TranslationProjectOperationService,
)
from pandrator.web.languages.project_readiness import enrich_project_payload
from pandrator.web.languages.translation_projects import (
    create_branches_in_session,
    create_project_in_session,
    get_project,
)
from pandrator.web.plans.speech_plan_context import plan_signature
from pandrator.web.plans.speech_plan_source import TIMING_ONLY_WARNING, source_signatures
from pandrator.web.plans.speech_plan_workspace import review_speech_plan, speech_plan_status
from pandrator.web.providers.tts_providers import TtsCapabilities
from pandrator.web.settings.settings_policy import RevisionConflict
from tests.web_test_support import assemblies_of, prepare_web_test_data_root


@pytest.fixture
def case(tmp_path):
    prepare_web_test_data_root(tmp_path)
    bootstrap = BootstrapTokenStore()
    token = bootstrap.issue()
    app = create_app(
        data_root=tmp_path,
        testing=True,
        bootstrap_tokens=bootstrap,
        public_origin="https://pandrator.example",
    )
    services = cast(ApplicationServices, app.extensions["pandrator"]["services"])
    if not any(rule.rule.endswith("/operations/preview") for rule in app.url_map.iter_rules()):
        guards = ApiGuards(app, services, testing=True, script_policy="'self'")
        register_project_operation_routes(app, RouteContext(services, guards, Path("/tmp")))
    client = app.test_client()
    csrf = client.post("/api/v1/auth/bootstrap", json={"token": token}).get_json()["csrf_token"]
    target = services.identity.snapshot(observed_origin="https://pandrator.example/").model_dump(
        mode="json"
    )
    with client.session_transaction() as browser_state:
        resolved = services.auth.browser_sessions.resolve(browser_state["auth_session"])
    assert resolved is not None
    principal = Principal(
        resolved.subject,
        resolved.kind,
        resolved.scopes,
        None,
        "loopback",
        target["instance_id"],
        user_id=resolved.user_id,
        auth_revision=resolved.auth_revision,
        browser_session_id=resolved.session_id,
        client_id=resolved.client_id,
    )
    source = services.sessions.create(
        "EN",
        workflow_kind="subtitles",
        source_language="en",
        included_stages=["correct", "translate", "export"],
    )
    directory = services.paths.sessions / source.storage_key
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "corrected.srt"
    path.write_text("1\n00:00:00,000 --> 00:00:01,000\nHello.\n", encoding="utf-8")
    checkpoint = services.artifacts.register(
        path, kind="srt", role="correction", session_id=source.id, metadata={"language": "en"}
    )
    with services.database.immediate_session() as db:
        project = create_project_in_session(
            db, source.id, checkpoint.id, "Languages", source.revision, paths=services.paths
        )["project"]
    with services.database.immediate_session() as db:
        project = create_branches_in_session(
            db,
            project["id"],
            project["revision"],
            [{"target_language": lang} for lang in ("ja", "pl", "de")],
            session_forks=services.session_forks,
            paths=services.paths,
            created_directories=[],
        )["project"]
    operation_service = TranslationProjectOperationService(services)
    with execution_actor_scope(actor_from_principal(principal)):
        yield SimpleNamespace(
            app=app,
            client=client,
            headers={"X-CSRF-Token": csrf},
            services=services,
            database=services.database,
            target=target,
            principal=principal,
            project=project,
            branches=project["branches"],
            source=source,
            checkpoint=checkpoint,
            operations=operation_service,
            root=tmp_path,
        )
    services.database.dispose()


def preview(case, action="translate", branches=None, key="preview-operation-1", **kwargs):
    return case.operations.preview(
        case.project["id"],
        [branch["id"] for branch in (branches or case.branches)],
        expected_project_revision=case.project["revision"],
        action=action,
        principal=case.principal,
        target_identity=case.target,
        idempotency_key=key,
        **kwargs,
    )


def execute(case, operation, key="execute-operation-1", **kwargs):
    accepted = sorted(
        {
            value
            for child in operation["children"]
            for value in child.get("preview", {}).get("required_confirmations", [])
        }
    )
    return case.operations.execute(
        operation["id"],
        operation["preview_digest"],
        accepted,
        principal=case.principal,
        target_identity=case.target,
        idempotency_key=key,
        **kwargs,
    )


def jobs(case):
    with case.database.session() as db:
        return list(db.scalars(select(m.Job).order_by(m.Job.created_at)))


def set_settings(case, sid, section, values):
    service = case.services.workspace_settings
    current = service.get(sid, section)
    return service.patch(sid, section, current["revision"], values)


def artifact(case, branch, *, role="translation", parent_id=None, settings=None):
    with case.database.session() as db:
        session_record = db.get(m.SessionRecord, branch["session_id"])
    directory = case.services.paths.sessions / session_record.storage_key
    path = case.services.artifacts.next_available_path(directory / f"{role}.srt")
    path.write_text("1\n00:00:00,000 --> 00:00:01,000\nTranslated.\n", encoding="utf-8")
    return case.services.artifacts.register(
        path,
        kind="srt",
        role=role,
        session_id=branch["session_id"],
        parent_ids=[parent_id or branch["source_checkpoint_artifact_id"]],
        settings=settings,
        metadata={
            "language": branch["target_language"],
            "source_artifact_id": parent_id or branch["source_checkpoint_artifact_id"],
        },
    )


def finish_job(case, job_id, result):
    # Exercise JobQueue.complete's actual succeeded status/result projection.
    with case.database.immediate_session() as db:
        job = db.get(m.Job, job_id)
        job.status = "running"
        job.lease_owner = "fixture-worker"
        job.lease_generation = 1
        job.lease_expires_at = m.utcnow() + timedelta(minutes=1)
    case.services.jobs.complete(job_id, "fixture-worker", result, lease_generation=1)


def _voiceover_branch(case, branch):
    with case.database.session() as db:
        session_record = db.get(m.SessionRecord, branch["session_id"])
        session_record.workflow_kind = "voiceover"
        session_record.included_stages_json = ["translate", "generate_audio", "export"]
        outcome = db.get(m.OutcomePlan, branch["session_id"])
        value = deepcopy(outcome.value_json)
        value["transformations"]["generate_audio"] = True
        value["deliverables"]["voiceover"] = True
        outcome.value_json = value
    set_settings(
        case,
        branch["session_id"],
        "tts",
        {
            "service": "gemini",
            "model": "gemini-2.5-flash-tts",
            "voice": "Kore",
            "voice_mode_version": 1,
            "casting_enabled": False,
            "performance_enabled": False,
            "language": branch["target_language"],
        },
    )


def reviewed_plan(case, branch, *, reviewed=True):
    _voiceover_branch(case, branch)
    translated = artifact(case, branch)
    plan = case.services.generation.create_plan(
        branch["session_id"],
        source_revision_id=None,
        settings={
            "_source_artifact_id": translated.id,
            "_source_content_hash": translated.content_hash,
            "_prepared_for_review": True,
        },
        segments=[{"text": "Translated.", "language": branch["target_language"]}],
    )
    revision_id = plan["active_revision_id"]
    if reviewed:
        with case.database.immediate_session() as db:
            review_speech_plan(
                db,
                branch["session_id"],
                revision_id=revision_id,
                content_signature=plan_signature(db, revision_id),
            )
    return revision_id, translated


def _reusable_take_metadata(case, db, branch, segment, **metadata):
    from pandrator.web.plans.generation_audio_identity import (
        IDENTITY_KEY,
        AudioIdentityContext,
        identity_for_storage,
    )

    snapshot, _ = case.services.workspace_settings.resolve_in_session(db, branch["session_id"])
    identity = identity_for_storage(AudioIdentityContext(db, snapshot).for_segment(segment))
    return {**metadata, IDENTITY_KEY: identity}


def _srt_time(milliseconds: int) -> str:
    hours, rest = divmod(milliseconds, 3_600_000)
    minutes, rest = divmod(rest, 60_000)
    seconds, millis = divmod(rest, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def _timed_translation(case, branch, *, name, cues):
    """A translation artifact whose document revision holds exactly ``cues``."""
    with case.database.session() as db:
        record = db.get(m.SessionRecord, branch["session_id"])
    directory = case.services.paths.sessions / record.storage_key
    path = case.services.artifacts.next_available_path(directory / name)
    path.write_text(
        "".join(
            f"{index + 1}\n{_srt_time(start)} --> {_srt_time(end)}\n{text}\n\n"
            for index, (start, end, text) in enumerate(cues)
        ),
        encoding="utf-8",
    )
    registered = case.services.artifacts.register(
        path,
        kind="srt",
        role="translation",
        session_id=branch["session_id"],
        parent_ids=[branch["source_checkpoint_artifact_id"]],
        metadata={"language": branch["target_language"]},
    )
    with case.database.immediate_session() as db:
        document = m.Document(
            session_id=branch["session_id"],
            stage="translation",
            language=branch["target_language"],
        )
        db.add(document)
        db.flush()
        revision = m.DocumentRevision(
            document_id=document.id,
            revision_number=1,
            content_hash=registered.content_hash,
        )
        db.add(revision)
        db.flush()
        document.active_revision_id = revision.id
        for ordinal, (start, end, text) in enumerate(cues):
            db.add(
                m.Segment(
                    revision_id=revision.id,
                    ordinal=ordinal,
                    node_kind="subtitle_cue",
                    start_ms=start,
                    end_ms=end,
                    text=text,
                )
            )
        db.get(m.Artifact, registered.id).metadata_json = {
            "language": branch["target_language"],
            "revision_id": revision.id,
        }
    with case.database.session() as db:
        signatures = source_signatures(db, db.get(m.Artifact, registered.id))
    return registered, revision.id, signatures


def test_plan_source_compatibility_agrees_across_status_readiness_start_and_run(case):
    branch = case.branches[0]
    _voiceover_branch(case, branch)
    original, source_revision_id, original_signatures = _timed_translation(
        case, branch, name="translation.srt", cues=[(1000, 3000, "Translated.")]
    )
    retimed, _, retimed_signatures = _timed_translation(
        case, branch, name="retimed.srt", cues=[(1000, 2920, "Translated.")]
    )
    assert original_signatures["text"] == retimed_signatures["text"]
    assert original_signatures["timing"] != retimed_signatures["timing"]
    plan = case.services.generation.create_plan(
        branch["session_id"],
        source_revision_id=source_revision_id,
        settings={
            "_source_artifact_id": original.id,
            "_source_content_hash": original.content_hash,
            "_source_text_signature": original_signatures["text"],
            "_source_timing_signature": original_signatures["timing"],
            "_prepared_for_review": True,
        },
        segments=[{"text": "Translated.", "language": branch["target_language"]}],
    )
    revision_id = plan["active_revision_id"]
    with case.database.immediate_session() as db:
        review_speech_plan(
            db,
            branch["session_id"],
            revision_id=revision_id,
            content_signature=plan_signature(db, revision_id),
        )
    expectations = {
        "exact": {
            "_source_artifact_id": retimed.id,
            "_source_content_hash": retimed.content_hash,
        },
        "timing_only": {
            "_source_artifact_id": original.id,
            "_source_content_hash": original.content_hash,
            "_source_text_signature": original_signatures["text"],
            "_source_timing_signature": original_signatures["timing"],
        },
        "incompatible": {
            "_source_artifact_id": original.id,
            "_source_content_hash": original.content_hash,
            "_source_text_signature": "different-spoken-text",
            "_source_timing_signature": original_signatures["timing"],
        },
    }
    for compatibility, settings in expectations.items():
        with case.database.immediate_session() as db:
            db.get(m.GenerationPlanRevision, revision_id).settings_json = {
                **settings,
                "_prepared_for_review": True,
            }
        status = speech_plan_status(case.services, branch["session_id"], summary=True)
        assert status["current_input"]["artifact_id"] == retimed.id
        assert status["source_compatibility"] == compatibility
        with case.database.session() as db:
            project = enrich_project_payload(
                case.services, get_project(db, case.project["id"]), session=db
            )
        readiness = next(
            item for item in project["project"]["branches"] if item["id"] == branch["id"]
        )["readiness"]
        generation_readiness = readiness["generation"]
        readiness = readiness["speech_plan"]
        assert readiness["source_compatibility"] == compatibility
        assert readiness["status"] == (
            "stale" if compatibility == "incompatible" else "completed"
        ), (compatibility, readiness)
        with case.database.session() as db:
            if compatibility == "incompatible":
                with pytest.raises(ValueError, match="different subtitle source"):
                    _subtitle_plan_state(db, branch["session_id"], retimed.id, "")
            else:
                assert (
                    _subtitle_plan_state(db, branch["session_id"], retimed.id, "")[1] == revision_id
                )
        operation = preview(
            case,
            "generate",
            branches=[branch],
            key=f"source-compatibility-{compatibility}",
        )
        child = operation["children"][0]
        if compatibility == "incompatible":
            assert operation["eligible_count"] == 0
            assert child["state"] == "skipped" and child["reason"]
            assert status["can_generate"] is False
        else:
            assert operation["eligible_count"] == 1, child
            assert child["preview"]["source_compatibility"] == compatibility
            assert status["can_generate"] is True
        if compatibility == "timing_only":
            assert status["warning"] == TIMING_ONLY_WARNING
            assert child["preview"]["warnings"] == [TIMING_ONLY_WARNING]
            # Advice about timing must not make generation look blocked or stale.
            assert generation_readiness["status"] not in {"blocked", "stale"}
            assert TIMING_ONLY_WARNING not in generation_readiness["reasons"]
        elif compatibility == "exact":
            assert status["warning"] is None
            assert child["preview"]["warnings"] == []
        else:
            assert "different text version" in status["warning"]


def test_preview_skips_blocked_language_and_replays_without_jobs(case):
    set_settings(case, case.branches[1]["session_id"], "translation", {"target_language": "fr"})
    operation = preview(case)
    assert operation["status"] == "preview"
    assert operation["eligible_count"] == operation["child_job_count"] == 2
    assert operation["skipped_count"] == 1
    assert [child["target_language"] for child in operation["children"]] == ["ja", "pl", "de"]
    assert jobs(case) == []
    repeated = preview(case)
    assert repeated["id"] == operation["id"]
    with case.database.session() as db:
        assert db.scalar(select(func.count()).select_from(m.TranslationProjectOperation)) == 1
        assert db.scalar(select(func.count()).select_from(m.WorkflowExecutionPlan)) == 2
    started = execute(case, operation)
    assert started["status"] == "running"
    assert len(jobs(case)) == 2
    replayed = execute(case, operation)
    assert [child.get("job_id") for child in started["children"]] == [
        child.get("job_id") for child in replayed["children"]
    ]
    assert len(jobs(case)) == 2


def _replace_file(path: Path, text: str) -> None:
    # Managed files change only by replacement. Branches share unchanged source
    # files by hard link, so an in-place write would not model a real change.
    staged = path.with_name(f".{path.name}.changed")
    staged.write_text(text, encoding="utf-8")
    os.replace(staged, path)


def test_changed_project_source_does_not_move_pinned_branch_inputs(case):
    operation = preview(case)
    path = case.services.paths.managed_path(case.checkpoint.relative_path)
    _replace_file(path, "Changed project source")
    with case.database.session() as db:
        db.get(m.Artifact, case.checkpoint.id).state = "historical"
        db.get(m.SessionRecord, case.source.id).revision += 1
    result = execute(case, operation)
    assert all(child["state"] == "queued" for child in result["children"])
    assert {job.payload_json["source_artifact_id"] for job in jobs(case)} == {
        branch["source_checkpoint_artifact_id"] for branch in case.branches
    }


@pytest.mark.parametrize("change", ["file", "settings", "checkpoint", "trashed"])
def test_child_guard_changes_block_only_that_child(case, change):
    operation = preview(case)
    branch = case.branches[0]
    with case.database.session() as db:
        row = db.get(m.TranslationProjectBranch, branch["id"])
        if change == "checkpoint":
            row.source_content_hash = "changed"
        if change == "trashed":
            db.get(m.SessionRecord, branch["session_id"]).trashed_at = m.utcnow()
        if change == "file":
            checkpoint = db.get(m.Artifact, row.source_checkpoint_artifact_id)
            _replace_file(case.services.paths.managed_path(checkpoint.relative_path), "changed")
    if change == "settings":
        set_settings(case, branch["session_id"], "translation", {"target_language": "fr"})
    result = execute(case, operation)
    assert result["children"][0]["state"] == "blocked"
    assert len(jobs(case)) == 2


@pytest.mark.parametrize(
    "change", ["project", "expiry", "target", "digest", "integrity", "foreign"]
)
def test_operation_guards_enqueue_nothing(case, change):
    operation = preview(case)
    principal, target, digest = case.principal, case.target, operation["preview_digest"]
    with case.database.session() as db:
        row = db.get(m.TranslationProjectOperation, operation["id"])
        if change == "project":
            db.get(m.TranslationProject, case.project["id"]).revision += 1
        elif change == "expiry":
            row.expires_at = m.utcnow() - timedelta(seconds=1)
        elif change == "integrity":
            value = deepcopy(row.preview_json)
            value["project_revision"] += 1
            row.preview_json = value
    if change == "target":
        target = {**target, "instance_id": "another-instance"}
    elif change == "digest":
        digest = "0" * 64
    elif change == "foreign":
        issued = case.services.auth.browser_sessions.issue(
            case.principal.user_id,
            case.principal.auth_revision,
            subject="another-owner",
            principal_kind="owner_session",
            scopes=case.principal.scopes,
            idle_seconds=3600,
            absolute_seconds=7200,
        )
        resolved = case.services.auth.browser_sessions.resolve(issued.raw_token)
        assert resolved is not None
        principal = Principal(
            resolved.subject,
            resolved.kind,
            resolved.scopes,
            None,
            "loopback",
            target["instance_id"],
            user_id=resolved.user_id,
            auth_revision=resolved.auth_revision,
            browser_session_id=resolved.session_id,
            client_id=resolved.client_id,
        )
    with pytest.raises((ProjectOperationError, RevisionConflict)):
        case.operations.execute(
            operation["id"],
            digest,
            ["external_provider", "estimated_cost_unknown"],
            principal=principal,
            target_identity=target,
            idempotency_key="guard-execution-key",
        )
    assert jobs(case) == []


def test_crash_after_enqueue_recovers_in_new_service_without_duplicate(case):
    operation = preview(case)
    with patch.object(
        case.operations, "_link_child", side_effect=RuntimeError("simulated process death")
    ):
        with pytest.raises(RuntimeError, match="process death"):
            execute(case, operation)
    assert len(jobs(case)) == 1
    case.operations = TranslationProjectOperationService(case.services)
    result = execute(case, operation)
    assert len(jobs(case)) == 3
    assert len({child["job_id"] for child in result["children"]}) == 3


def test_cancel_recovers_unlinked_committed_job_and_blocks_pending(case):
    operation = preview(case)
    with patch.object(case.operations, "_link_child", side_effect=RuntimeError("process death")):
        with pytest.raises(RuntimeError):
            execute(case, operation)
    case.operations = TranslationProjectOperationService(case.services)
    result = case.operations.cancel(
        operation["id"],
        principal=case.principal,
        target_identity=case.target,
        idempotency_key="cancel-crashed-key",
    )
    assert result["status"] == "canceled"
    assert len(jobs(case)) == 1 and jobs(case)[0].status == "canceled"
    execute(case, operation)
    assert len(jobs(case)) == 1


def test_cancellation_between_children_prevents_next_enqueue(case):
    operation = preview(case)
    original = case.operations._link_child

    def cancel_after_link(*args, **kwargs):
        original(*args, **kwargs)
        case.operations.cancel(
            operation["id"],
            principal=case.principal,
            target_identity=case.target,
            idempotency_key="cancel-between-children",
        )

    with patch.object(case.operations, "_link_child", side_effect=cancel_after_link):
        result = execute(case, operation)
    assert result["status"] == "canceled"
    assert len(jobs(case)) == 1


def test_actual_success_result_and_failed_only_retry_preserve_completed(case):
    started = execute(case, preview(case))
    good = artifact(case, case.branches[0])
    finish_job(case, started["children"][0]["job_id"], {"artifact_id": good.id})
    with case.database.session() as db:
        db.get(m.Job, started["children"][1]["job_id"]).status = "failed"
        db.get(m.Job, started["children"][2]["job_id"]).status = "canceled"
    state = case.operations.get(
        started["id"], principal=case.principal, target_identity=case.target
    )
    assert state["status"] == "partial"
    assert state["children"][0]["state"] == "completed"
    assert state["children"][0]["result"]["artifact_id"] == good.id
    retried = case.operations.retry_preview(
        started["id"],
        principal=case.principal,
        target_identity=case.target,
        expected_project_revision=case.project["revision"],
        idempotency_key="retry-preview-operation",
    )
    assert retried["existing_count"] == 1 and retried["retrying_count"] == 2
    assert retried["children"][0]["retained"]["result"]["artifact_id"] == good.id
    execute(case, retried, key="execute-retry-operation")
    assert len(jobs(case)) == 5
    with case.database.session() as db:
        assert db.get(m.Artifact, good.id).state == "current"


@pytest.mark.parametrize("wrong", ["language", "source", "missing", "receipt"])
def test_translation_requires_matching_produced_artifact_receipt(case, wrong):
    branch = case.branches[0]
    started = execute(case, preview(case, branches=[branch]))
    produced = artifact(case, branch)
    if wrong in {"language", "source"}:
        with case.database.session() as db:
            item = db.get(m.Artifact, produced.id)
            metadata = deepcopy(item.metadata_json)
            if wrong == "language":
                metadata.pop("language")
            else:
                metadata["source_artifact_id"] = case.checkpoint.id
            item.metadata_json = metadata
    elif wrong == "missing":
        case.services.paths.managed_path(produced.relative_path).unlink()
    result = {} if wrong == "receipt" else {"artifact_id": produced.id}
    finish_job(case, started["children"][0]["job_id"], result)
    state = case.operations.get(
        started["id"], principal=case.principal, target_identity=case.target
    )
    assert state["children"][0]["state"] == "failed"
    assert "result" not in state["children"][0]


def test_cancel_running_and_completed_children_preserves_success(case):
    started = execute(case, preview(case))
    good = artifact(case, case.branches[0])
    finish_job(case, started["children"][0]["job_id"], {"artifact_id": good.id})
    with case.database.session() as db:
        db.get(m.Job, started["children"][1]["job_id"]).status = "running"
    canceled = case.operations.cancel(
        started["id"],
        principal=case.principal,
        target_identity=case.target,
        idempotency_key="cancel-running-operation",
    )
    assert canceled["status"] == "canceling"
    assert [child["state"] for child in canceled["children"]] == [
        "completed",
        "canceling",
        "canceled",
    ]
    replayed = case.operations.cancel(
        started["id"],
        principal=case.principal,
        target_identity=case.target,
        idempotency_key="cancel-running-operation",
    )
    assert replayed["revision"] == canceled["revision"]
    assert jobs(case)[0].status == "succeeded"


def test_generation_requires_review_and_does_not_prepare_or_approve(case):
    branch = case.branches[0]
    revision_id, _ = reviewed_plan(case, branch, reviewed=False)
    with patch.object(
        case.services.generation,
        "plan_refresher",
        side_effect=AssertionError("Implicit preparation"),
    ):
        blocked = preview(case, "generate", branches=[branch])
        assert blocked["eligible_count"] == 0
        with case.database.immediate_session() as db:
            assert db.get(m.SpeechPlanReview, revision_id) is None
            review_speech_plan(
                db,
                branch["session_id"],
                revision_id=revision_id,
                content_signature=plan_signature(db, revision_id),
            )
        operation = preview(case, "generate", branches=[branch], key="reviewed-generation-preview")
        assert operation["eligible_count"] == 1
        assert operation["children"][0]["preview"]["language_preflight"]
        started = execute(case, operation)
    assert started["children"][0]["generation_run_id"]
    assert jobs(case)[0].kind == "generation.run"
    execute(case, operation)
    assert len(jobs(case)) == 1


@pytest.mark.parametrize("change", ["review", "input", "settings"])
def test_generation_rechecks_captured_review_input_settings(case, change):
    branch = case.branches[0]
    revision_id, _ = reviewed_plan(case, branch)
    operation = preview(case, "generate", branches=[branch])
    assert operation["eligible_count"] == 1
    if change == "review":
        with case.database.session() as db:
            db.delete(db.get(m.SpeechPlanReview, revision_id))
    elif change == "input":
        artifact(case, branch)
    else:
        set_settings(case, branch["session_id"], "tts", {"voice": "Puck"})
    result = execute(case, operation)
    assert result["children"][0]["state"] == "blocked"
    assert jobs(case) == []


def test_generation_crash_receipt_is_recovered_and_canceled(case):
    branch = case.branches[0]
    reviewed_plan(case, branch)
    operation = preview(case, "generate", branches=[branch])
    with patch.object(case.operations, "_link_child", side_effect=RuntimeError("process death")):
        with pytest.raises(RuntimeError):
            execute(case, operation)
    case.operations = TranslationProjectOperationService(case.services)
    canceled = case.operations.cancel(
        operation["id"],
        principal=case.principal,
        target_identity=case.target,
        idempotency_key="cancel-generation-crash",
    )
    assert canceled["children"][0]["state"] == "canceled"
    with case.database.session() as db:
        assert (
            db.get(m.GenerationRun, canceled["children"][0]["generation_run_id"]).status
            == "canceled"
        )
    assert len(jobs(case)) == 1


@pytest.mark.parametrize("authority", ["wrapper", "in_session", "operation"])
def test_running_generation_cancel_authorities_agree_and_preserve_completed(case, authority):
    branch = case.branches[0]
    reviewed_plan(case, branch)
    started = execute(case, preview(case, "generate", branches=[branch]))
    child = started["children"][0]
    with case.database.session() as db:
        db.get(m.Job, child["job_id"]).status = "running"
        db.get(m.GenerationRun, child["generation_run_id"]).status = "running"
    if authority == "wrapper":
        case.services.generation.cancel(child["generation_run_id"])
    elif authority == "in_session":
        with case.database.immediate_session() as db:
            case.services.generation.cancel_in_session(db, child["generation_run_id"])
    else:
        case.operations.cancel(
            started["id"],
            principal=case.principal,
            target_identity=case.target,
            idempotency_key="cancel-running-generation",
        )
    with case.database.session() as db:
        run = db.get(m.GenerationRun, child["generation_run_id"])
        assert run.cancel_requested is True and run.status == "cancel_requested"
        assert db.get(m.Job, child["job_id"]).status == "cancel_requested"
    finish_job(case, child["job_id"], {})
    completed = case.operations.cancel(
        started["id"],
        principal=case.principal,
        target_identity=case.target,
        idempotency_key="cancel-completed-generation",
    )
    assert completed["children"][0]["state"] == "completed"
    assert completed["status"] == "completed"
    with case.database.session() as db:
        run = db.get(m.GenerationRun, child["generation_run_id"])
        assert run.status == "completed" and run.cancel_requested is False


def test_generation_actual_language_preflight_blocks_unsupported_model(case):
    branch = case.branches[0]
    reviewed_plan(case, branch)
    set_settings(case, branch["session_id"], "tts", {"service": "silero", "silero_model": "v3_en"})
    operation = preview(case, "generate", branches=[branch])
    assert operation["eligible_count"] == 0
    assert "does not support" in operation["children"][0]["reason"]
    assert jobs(case) == []


def test_subtitle_export_needs_translation_but_no_audio_and_uses_plural_receipts(case):
    for branch in case.branches:
        artifact(case, branch)
    operation = preview(case, "export", export_kind="subtitles")
    assert operation["eligible_count"] == 3
    assert all(child["preview"]["execution_mode"] == "direct" for child in operation["children"])
    started = execute(case, operation)
    worker = Worker(
        case.services.jobs, "bulk-subtitle-export-test", case.services.workflow_handlers.handlers()
    )
    for _child in started["children"]:
        assert worker.run_once()
    for child in started["children"]:
        with case.database.session() as db:
            job = db.get(m.Job, child["job_id"])
            assert job.status == "succeeded", job.error_message
            settings = job.payload_json["settings"]
            assert settings["export_mode"] == "subtitles"
            assert settings["subtitle_mode"] == "translation"
            assert settings["subtitle_format"] == "srt"
            assert settings["subtitle_selection"] == "translation"
            assert not list(db.scalars(select(m.GenerationRun)))
            produced = job.result_json
        with case.database.session() as db:
            exported = db.get(m.Artifact, produced["artifact_ids"][0])
            assert exported.role == "export_subtitle_translation"
            assert exported.metadata_json["language"] == child["target_language"]
    result = case.operations.get(
        operation["id"], principal=case.principal, target_identity=case.target
    )
    assert result["status"] == "completed"
    assert all(
        child["result"]["artifact_ids"] == [child["result"]["artifact_id"]]
        for child in result["children"]
    )
    canceled = case.operations.cancel(
        operation["id"],
        principal=case.principal,
        target_identity=case.target,
        idempotency_key="cancel-completed-export",
    )
    assert canceled["status"] == "completed"


@pytest.mark.parametrize("wrong", ["role", "settings", "missing"])
def test_export_cannot_claim_wrong_or_missing_artifact_completion(case, wrong):
    branch = case.branches[0]
    translated = artifact(case, branch)
    started = execute(case, preview(case, "export", branches=[branch], export_kind="subtitles"))
    with case.database.session() as db:
        settings = db.get(m.Job, started["children"][0]["job_id"]).payload_json["settings"]
    produced = artifact(
        case,
        branch,
        role="translation" if wrong == "role" else "export_subtitle_translation",
        parent_id=translated.id,
        settings={} if wrong == "settings" else settings,
    )
    if wrong == "missing":
        case.services.paths.managed_path(produced.relative_path).unlink()
    finish_job(case, started["children"][0]["job_id"], {"artifact_ids": [produced.id]})
    result = case.operations.get(
        started["id"], principal=case.principal, target_identity=case.target
    )
    assert result["children"][0]["state"] == "failed"
    assert "result" not in result["children"][0]


def _add_project_branches(case, languages):
    from pandrator.web.languages.translation_projects import create_branches_in_session

    directories: list[Path] = []
    try:
        with case.database.immediate_session() as db:
            result = create_branches_in_session(
                db,
                case.project["id"],
                case.project["revision"],
                [{"target_language": language} for language in languages],
                session_forks=case.services.session_forks,
                paths=case.services.paths,
                created_directories=directories,
            )
    except Exception:
        for directory in directories:
            import shutil

            shutil.rmtree(directory, ignore_errors=True)
        raise
    case.project = result["project"]
    case.branches = case.project["branches"]
    return case.project


def test_translation_operation_refuses_a_target_equal_to_the_source(case):
    branch = case.branches[0]
    with case.database.immediate_session() as db:
        branch_row = db.get(m.TranslationProjectBranch, branch["id"])
        record = db.get(m.SessionRecord, branch["session_id"])
        record.target_language = "en"
        branch_row.target_language = "en"
        setting = db.get(m.SessionSetting, (branch["session_id"], "translation"))
        setting.value_json = {
            **dict(setting.value_json or {}),
            "source_language": "en",
            "target_language": "en",
        }
    with pytest.raises(ProjectOperationError) as caught:
        preview(case)
    assert caught.value.status_code == 422
    assert "Choose a different target language" in str(caught.value)
    assert jobs(case) == []


def test_edited_translations_stay_completed_and_retry_offers_only_the_failed_language(
    case, monkeypatch
):
    _add_project_branches(case, ["es", "it"])
    assert len(case.branches) == 5
    started = execute(case, preview(case))
    failed_index = 2
    for index, child in enumerate(started["children"]):
        if index == failed_index:
            with case.database.immediate_session() as db:
                db.get(m.Job, child["job_id"]).status = "failed"
            continue
        produced = artifact(case, case.branches[index])
        finish_job(case, child["job_id"], {"artifact_id": produced.id})
    for index, branch in enumerate(case.branches):
        if index != failed_index:
            artifact(case, branch)
    state = case.operations.get(
        started["id"], principal=case.principal, target_identity=case.target
    )
    assert state["status"] == "partial"
    assert [child["state"] for child in state["children"]] == [
        "completed",
        "completed",
        "failed",
        "completed",
        "completed",
    ]
    retried = case.operations.retry_preview(
        started["id"],
        principal=case.principal,
        target_identity=case.target,
        expected_project_revision=case.project["revision"],
        idempotency_key="retry-after-edits",
    )
    assert retried["existing_count"] == 4
    assert retried["eligible_count"] == 1
    assert [child["state"] for child in retried["children"]] == [
        "existing",
        "existing",
        "pending",
        "existing",
        "existing",
    ]
    # Somebody else changes one of the finished languages before the others are started.
    looked = []

    def first_one_conflicts(capture, _principal):
        looked.append(capture)
        if len(looked) == 1:
            raise RevisionConflict("The speech plan changed.")
        return False

    monkeypatch.setattr(case.operations, "_recording_is_missing", first_one_conflicts)
    executed = execute(case, retried, key="execute-retry-after-edits")
    assert [child["state"] for child in executed["children"]] == [
        "blocked",
        "existing",
        "queued",
        "existing",
        "existing",
    ]
    assert executed["children"][0]["reason"] == "The speech plan changed."


def test_superseded_agent_run_does_not_block_the_next_translation(case):
    branch = case.branches[0]
    dispatch = create_dispatch(case, branch)
    with case.database.immediate_session() as db:
        run = db.get(m.DispatchRun, dispatch["id"])
        run.completed_batch_count = 1
        run.status = "superseded"
    operation = preview(case, branches=[branch])
    assert operation["eligible_count"] == 1
    assert operation["children"][0]["state"] == "pending"
    assert "preview" in operation["children"][0]


def test_cancelled_agent_run_ends_the_operation(case):
    branch = case.branches[0]
    started = execute(case, preview(case, branches=[branch]))
    dispatch = create_dispatch(case, branch)
    finish_job(case, started["children"][0]["job_id"], {"dispatch_run_id": dispatch["id"]})
    with case.database.immediate_session() as db:
        db.get(m.DispatchRun, dispatch["id"]).status = "cancelled"
    state = case.operations.get(
        started["id"], principal=case.principal, target_identity=case.target
    )
    assert state["status"] == "canceled"
    assert state["children"][0]["state"] == "canceled"


def test_subtitle_export_for_a_mixed_voiceover_reads_as_completed(case):
    from pandrator.web.jobs.jobs import Worker

    branch = case.branches[0]
    _voiceover_branch(case, branch)
    translation = artifact(case, branch)
    artifact(case, branch, role="assembled_audio")
    operation = preview(
        case, "export", branches=[branch], export_kind="subtitles", key="mixed-voiceover-export"
    )
    assert operation["eligible_count"] == 1
    started = execute(case, operation)
    worker = Worker(
        case.services.jobs,
        "mixed-voiceover-export-worker",
        case.services.workflow_handlers.handlers(),
    )
    while worker.run_once():
        pass
    with case.database.session() as db:
        job = db.get(m.Job, started["children"][0]["job_id"])
        assert job.status == "succeeded", job.error_message
        assert db.get(m.Artifact, translation.id).state == "current"
        exported = db.get(m.Artifact, (job.result_json or {}).get("artifact_ids", [None])[0])
        assert exported is not None and exported.role.startswith("export_subtitle_")
    result = case.operations.get(
        started["id"], principal=case.principal, target_identity=case.target
    )
    assert result["status"] == "completed"
    assert result["children"][0]["state"] == "completed"
    assert result["children"][0]["result"]["artifact_ids"] == [exported.id]


def test_worker_refuses_an_export_after_its_pinned_source_is_replaced(case):
    from pandrator.web.jobs.jobs import Worker

    branch = case.branches[0]
    translation = artifact(case, branch)
    operation = preview(
        case, "export", branches=[branch], export_kind="subtitles", key="replaced-source-export"
    )
    started = execute(case, operation)
    with case.database.immediate_session() as db:
        db.get(m.Artifact, translation.id).content_hash = "replaced-after-preview"
    worker = Worker(
        case.services.jobs,
        "replaced-source-worker",
        case.services.workflow_handlers.handlers(),
    )
    while worker.run_once():
        pass
    with case.database.session() as db:
        job = db.get(m.Job, started["children"][0]["job_id"])
        assert job.status == "failed"
        assert "captured by this export changed" in str(job.error_message)


def test_finished_export_receipt_does_not_walk_its_ancestry(case):
    from sqlalchemy import event

    from pandrator.web.jobs.jobs import Worker

    branch = case.branches[0]
    artifact(case, branch)
    operation = preview(
        case, "export", branches=[branch], export_kind="subtitles", key="constant-query-export"
    )
    started = execute(case, operation)
    worker = Worker(
        case.services.jobs,
        "constant-query-export-worker",
        case.services.workflow_handlers.handlers(),
    )
    while worker.run_once():
        pass
    with case.database.session() as db:
        job = db.get(m.Job, started["children"][0]["job_id"])
        assert job.status == "succeeded", job.error_message
        exported_id = job.result_json["artifact_ids"][0]

    def count_selects():
        statements = []

        def listener(_connection, _cursor, statement, _parameters, _context, _executemany):
            if statement.lstrip().upper().startswith("SELECT"):
                statements.append(statement)

        event.listen(case.database.engine, "before_cursor_execute", listener)
        try:
            case.operations.get(
                started["id"], principal=case.principal, target_identity=case.target
            )
        finally:
            event.remove(case.database.engine, "before_cursor_execute", listener)
        return len(statements)

    shallow = count_selects()
    extra_ancestors = []
    for index in range(30):
        extra_ancestors.append(artifact(case, branch, role=f"generation_take_{index}").id)
    with case.database.immediate_session() as db:
        for index, parent_id in enumerate(extra_ancestors):
            child_id = (
                extra_ancestors[index + 1] if index + 1 < len(extra_ancestors) else exported_id
            )
            db.add(m.ArtifactEdge(parent_artifact_id=parent_id, child_artifact_id=child_id))
    deep = count_selects()
    assert deep == shallow


def create_dispatch(case, branch):
    with case.database.session() as db:
        source = db.get(m.Artifact, branch["source_checkpoint_artifact_id"])
    case.services.workflow_handlers.subtitles.store_srt_document(
        branch["session_id"], source, "correction", language="en"
    )
    with case.database.immediate_session() as db:
        return case.services.dispatch.create_in_session(
            db,
            session_id=branch["session_id"],
            kind="translation",
            source_artifact_id=source.id,
            source_language="en",
            target_language=branch["target_language"],
            instructions="",
            char_limit=1000,
            max_segments_per_batch=10,
            no_remove_subtitles=True,
            context_before=0,
            context_after=0,
            timing_context_mode="none",
            substantial_gap_ms=2000,
            glossary={},
        )


def test_passive_dispatch_stays_awaiting_agent_and_partial_retry_is_manual(case):
    started = execute(case, preview(case))
    branch = case.branches[0]
    dispatch = create_dispatch(case, branch)
    finish_job(case, started["children"][0]["job_id"], {"dispatch_run_id": dispatch["id"]})
    state = case.operations.get(
        started["id"], principal=case.principal, target_identity=case.target
    )
    assert state["children"][0]["state"] == "awaiting_agent"
    assert state["children"][0]["run_id"] == dispatch["id"]
    assert state["children"][0]["manual_resume_required"]
    canceled = case.operations.cancel(
        started["id"],
        principal=case.principal,
        target_identity=case.target,
        idempotency_key="cancel-passive-operation",
    )
    assert canceled["status"] == "canceling"
    assert canceled["children"][0]["state"] == "awaiting_agent"
    with case.database.session() as db:
        run = db.get(m.DispatchRun, dispatch["id"])
        run.completed_batch_count = 1
        run.status = "failed"
    retried = case.operations.retry_preview(
        started["id"],
        principal=case.principal,
        target_identity=case.target,
        expected_project_revision=case.project["revision"],
        idempotency_key="retry-passive-operation",
    )
    assert retried["children"][0]["state"] == "skipped"
    assert retried["children"][0]["manual_resume_required"]
    assert retried["children"][0]["dispatch_run_id"] == dispatch["id"]
    execute(case, retried, key="execute-passive-retry")
    assert len(jobs(case)) == 5


def test_atomic_workflow_guard_blocks_cancel_committed_before_enqueue(case):
    operation = preview(case)
    original = case.services.workflow_plans.execute
    canceled = False

    def cancel_before_transaction(**kwargs):
        nonlocal canceled
        if not canceled:
            case.operations.cancel(
                operation["id"],
                principal=case.principal,
                target_identity=case.target,
                idempotency_key="atomic-cancellation-key",
            )
            canceled = True
        return original(**kwargs)

    with patch.object(
        case.services.workflow_plans, "execute", side_effect=cancel_before_transaction
    ):
        result = execute(case, operation)
    assert result["status"] == "canceled"
    assert jobs(case) == []


def test_routes_strict_schema_idempotency_and_foreign_principal(case):
    url = f"/api/v1/translation-projects/{case.project['id']}/operations/preview"
    body = {
        "selected_branch_ids": [branch["id"] for branch in case.branches],
        "expected_project_revision": case.project["revision"],
        "action": "translate",
    }
    missing = case.client.post(url, json=body, headers=case.headers)
    assert missing.status_code == 400
    headers = {**case.headers, "Idempotency-Key": "http-preview-operation"}
    bad = case.client.post(url, json={**body, "api_key": "secret-never-returned"}, headers=headers)
    assert bad.status_code == 422 and "secret-never-returned" not in bad.get_data(as_text=True)
    created = case.client.post(url, json=body, headers=headers)
    assert created.status_code == 201, created.get_json()
    assert jobs(case) == []
    assert (
        case.client.post(url, json=body, headers=headers).get_json()["id"]
        == created.get_json()["id"]
    )
    for name, model in PROJECT_OPERATION_SCHEMAS.items():
        schema = model.model_json_schema(ref_template="#/components/schemas/{model}")
        assert schema["additionalProperties"] is False, name
    assert len(project_operation_paths()) == 6


def test_missing_confirmations_and_invalid_branch_selection_enqueue_nothing(case):
    operation = preview(case)
    required = {
        value
        for child in operation["children"]
        for value in child["preview"]["required_confirmations"]
    }
    assert required
    with pytest.raises(ProjectOperationError, match="confirmation"):
        case.operations.execute(
            operation["id"],
            operation["preview_digest"],
            [],
            principal=case.principal,
            target_identity=case.target,
            idempotency_key="unconfirmed-operation",
        )
    duplicate = [case.branches[0]["id"]] * 2
    with pytest.raises(ValueError, match="unique"):
        case.operations.preview(
            case.project["id"],
            duplicate,
            expected_project_revision=case.project["revision"],
            action="translate",
            principal=case.principal,
            target_identity=case.target,
            idempotency_key="duplicate-preview",
        )
    with pytest.raises(ProjectOperationError, match="belong"):
        case.operations.preview(
            case.project["id"],
            [case.source.id],
            expected_project_revision=case.project["revision"],
            action="translate",
            principal=case.principal,
            target_identity=case.target,
            idempotency_key="foreign-branch-preview",
        )
    assert jobs(case) == []


def test_public_preview_redacts_nested_provider_secrets(case):
    original = case.services.workflow_plans.create

    def with_secret(**kwargs):
        plan = original(**kwargs)
        plan["selected_providers"].append({"api_key": "provider-secret-never-returned"})
        return plan

    with patch.object(case.services.workflow_plans, "create", side_effect=with_secret):
        operation = preview(case)
    assert "provider-secret-never-returned" not in json.dumps(operation)


def test_migration_up_down_on_disposable_database_copy(case, tmp_path):
    copied_path = tmp_path / "migration-copy.sqlite3"
    config = Config()
    config.set_main_option(
        "script_location", str(Path(__file__).parents[1] / "pandrator/web/migrations")
    )
    config.set_main_option("sqlalchemy.url", sqlite_url(copied_path))
    command.upgrade(config, "0052_translation_project_operations")

    tables_to_copy = (
        "users",
        "workspaces",
        "workspace_memberships",
        "projects",
        "sessions",
        "artifacts",
        "translation_projects",
        "translation_project_branches",
    )
    required_shared_columns = {
        "users": ("id",),
        "workspaces": ("id",),
        "workspace_memberships": ("workspace_id", "user_id"),
        "projects": ("id", "workspace_id", "source_session_id"),
        "sessions": ("id", "project_id"),
        "artifacts": ("id", "workspace_id", "project_id", "session_id"),
        "translation_projects": (
            "id",
            "project_root_id",
            "source_session_id",
            "checkpoint_artifact_id",
        ),
        "translation_project_branches": (
            "id",
            "project_id",
            "session_id",
            "source_checkpoint_artifact_id",
        ),
    }
    source_uri = f"{case.database.path.resolve().as_uri()}?mode=ro"
    with sqlite3.connect(source_uri, uri=True) as source:
        source.execute("PRAGMA query_only=ON")
        source.execute("BEGIN")
        with sqlite3.connect(copied_path) as destination:
            destination.execute("PRAGMA foreign_keys=OFF")
            assert destination.execute("PRAGMA foreign_keys").fetchone() == (0,)
            assert destination.execute("SELECT version_num FROM alembic_version").fetchone() == (
                "0052_translation_project_operations",
            )
            destination.execute("BEGIN")
            try:
                for table in tables_to_copy:
                    quoted_table = '"' + table.replace('"', '""') + '"'
                    source_columns = [
                        row[1] for row in source.execute(f"PRAGMA table_info({quoted_table})")
                    ]
                    target_columns = [
                        row[1] for row in destination.execute(f"PRAGMA table_info({quoted_table})")
                    ]
                    if not source_columns or not target_columns:
                        raise RuntimeError(f"Required project-graph table {table!r} is missing.")
                    source_column_names = set(source_columns)
                    shared_columns = [
                        column for column in target_columns if column in source_column_names
                    ]
                    missing_columns = set(required_shared_columns[table]) - set(shared_columns)
                    if missing_columns:
                        raise RuntimeError(
                            f"Project-graph table {table!r} lacks shared required "
                            f"columns: {sorted(missing_columns)!r}."
                        )
                    quoted_columns = ", ".join(
                        '"' + column.replace('"', '""') + '"' for column in shared_columns
                    )
                    rows = source.execute(f"SELECT {quoted_columns} FROM {quoted_table}").fetchall()
                    if rows:
                        placeholders = ", ".join("?" for _ in shared_columns)
                        destination.executemany(
                            f"INSERT INTO {quoted_table} ({quoted_columns}) "
                            f"VALUES ({placeholders})",
                            rows,
                        )
                destination.commit()
            except BaseException:
                destination.rollback()
                destination.execute("PRAGMA foreign_keys=ON")
                raise
            destination.execute("PRAGMA foreign_keys=ON")
            assert destination.execute("PRAGMA foreign_keys").fetchone() == (1,)
            assert destination.execute("PRAGMA foreign_key_check").fetchall() == []

    command.downgrade(config, "0051_translation_projects")
    copied = Database(copied_path)
    try:
        assert not inspect(copied.engine).has_table("translation_project_operations")
    finally:
        copied.dispose()
    command.upgrade(config, "0052_translation_project_operations")
    copied = Database(copied_path)
    try:
        assert inspect(copied.engine).has_table("translation_project_operations")
        with copied.session() as db:
            assert db.scalar(select(func.count()).select_from(m.TranslationProjectBranch)) == 3
    finally:
        copied.dispose()
    assert "secret-never-returned" not in json.dumps(project_operation_paths())


def _refresh_headers(case):
    record, raw = case.services.auth.create_api_token(
        "IARF Network refresh test",
        scopes=frozenset({"app.read", "app.write", "app.run"}),
        user_id=case.principal.user_id,
    )
    return record, {"Authorization": f"Bearer {raw}"}


def _refresh_body(case, branch, translated, **overrides):
    body = {
        "selected_branch_ids": [branch["id"]],
        "expected_project_revision": case.project["revision"],
        "action": "refresh_outputs",
        "expected_translation_artifact_ids": {branch["id"]: translated.id},
        "outputs": ["dub_audio", "subtitles"],
        "override_hold_ids": [],
        "override_note": "",
    }
    body.update(overrides)
    return body


def _refresh_preview(case, headers, body, key=None):
    return case.client.post(
        f"/api/v1/translation-projects/{case.project['id']}/operations/preview",
        json=body,
        headers={**headers, "Idempotency-Key": key or str(uuid.uuid4())},
    )


def _refresh_execute(case, headers, operation, key=None, accepted=None):
    if accepted is None:
        accepted = sorted(
            {
                value
                for child in operation["children"]
                for value in child.get("preview", {}).get("required_confirmations", [])
            }
        )
    return case.client.post(
        f"/api/v1/translation-project-operations/{operation['id']}/execute",
        json={
            "preview_digest": operation["preview_digest"],
            "accepted_confirmations": list(accepted),
        },
        headers={**headers, "Idempotency-Key": key or str(uuid.uuid4())},
    )


def _refresh_hold(case, headers, branch, label="Gudrun review"):
    response = case.client.post(
        f"/api/v1/translation-branches/{branch['id']}/holds",
        json={
            "holder": "iarf-network",
            "ref": "subtitle.track-9:de",
            "label": label,
            "expires_at": None,
            "request_key": str(uuid.uuid4()),
        },
        headers=headers,
    )
    assert response.status_code == 201, response.get_json()
    return response.get_json()["hold"]


def _give_translation_revision(case, artifact_record):
    with case.database.immediate_session() as db:
        document = m.Document(
            session_id=artifact_record.session_id,
            stage="translation",
            language="de",
        )
        db.add(document)
        db.flush()
        revision = m.DocumentRevision(
            document_id=document.id,
            revision_number=1,
            content_hash=artifact_record.content_hash,
        )
        db.add(revision)
        db.flush()
        document.active_revision_id = revision.id
        stored = db.get(m.Artifact, artifact_record.id)
        stored.metadata_json = {
            **dict(stored.metadata_json or {}),
            "revision_id": revision.id,
        }
        return revision.id


def test_refresh_outputs_refusals_order_override_records_and_s7_outputs(case):
    branch = case.branches[0]
    _voiceover_branch(case, branch)
    revision_id, translated = reviewed_plan(case, branch, reviewed=False)
    translation_revision_id = _give_translation_revision(case, translated)
    token_record, headers = _refresh_headers(case)
    hold = _refresh_hold(case, headers, branch)

    # 1. A moved or unexpected translation is refused first, even with a hold
    # and an unreviewed plan.
    moved = _refresh_preview(
        case,
        headers,
        _refresh_body(
            case,
            branch,
            translated,
            expected_translation_artifact_ids={branch["id"]: "another-artifact"},
        ),
    )
    assert moved.status_code == 409, moved.get_json()
    assert moved.get_json()["error"]["code"] == "translation_moved"
    selected = moved.get_json()["error"]["details"]["selected_translation"]
    assert selected["artifact_id"] == translated.id
    assert selected["revision_id"] == translation_revision_id
    assert selected["revision"] == 1
    assert selected["content_hash"] == translated.content_hash

    # 2. A live hold not named (or named without a note) refuses before the
    # speech plan gate.
    held = _refresh_preview(case, headers, _refresh_body(case, branch, translated))
    assert held.status_code == 409, held.get_json()
    assert held.get_json()["error"]["code"] == "review_hold_active"
    assert held.get_json()["error"]["details"] == {"holds": [hold]}
    assert hold["label"] in held.get_json()["error"]["message"]
    unnamed = _refresh_preview(
        case,
        headers,
        _refresh_body(case, branch, translated, override_hold_ids=[hold["id"]], override_note="  "),
    )
    assert unnamed.status_code == 409
    assert unnamed.get_json()["error"]["code"] == "review_hold_active"

    # 3. With the hold covered but the plan unreviewed, the plan gate refuses.
    overridden = _refresh_body(
        case,
        branch,
        translated,
        override_hold_ids=[hold["id"]],
        override_note="Reviewed head, override for this refresh.",
    )
    plan_refused = _refresh_preview(case, headers, overridden)
    assert plan_refused.status_code == 409, plan_refused.get_json()
    error = plan_refused.get_json()["error"]
    assert error["code"] == "speech_plan_review_required"
    assert error["details"] == {
        "speech_plan": {
            "revision_id": revision_id,
            "reviewed": False,
            "matches": True,
        }
    }

    with case.database.immediate_session() as db:
        review_speech_plan(
            db,
            branch["session_id"],
            revision_id=revision_id,
            content_signature=plan_signature(db, revision_id),
        )

    preview_response = _refresh_preview(case, headers, overridden)
    assert preview_response.status_code == 201, preview_response.get_json()
    operation = preview_response.get_json()
    assert operation["action"] == "refresh_outputs"
    assert operation["eligible_count"] == 1
    child = operation["children"][0]
    assert child["state"] == "pending"
    assert child["preview"]["blocks_total"] == 1
    assert child["preview"]["blocks_to_generate"] == 1
    assert child["preview"]["speech_plan"] == {
        "revision_id": revision_id,
        "reviewed": True,
        "matches": True,
    }
    assert isinstance(child["preview"]["estimate"], dict)
    assert child["preview"]["required_confirmations"] == [
        "external_provider",
        "estimated_cost_unknown",
    ]
    assert child["preview"]["external_services"]
    assert jobs(case) == []

    started = _refresh_execute(case, headers, operation)
    assert started.status_code == 202, started.get_json()
    started_body = started.get_json()
    assert started_body["children"][0]["state"] == "queued"
    assert len(jobs(case)) == 1
    assert jobs(case)[0].kind == "outputs.refresh"
    refresh_keys = set(jobs(case)[0].resource_keys_json)
    assert f"session:{branch['session_id']}" in refresh_keys
    assert any(key.startswith("service:tts:") for key in refresh_keys)

    requested = []

    def synthesize(text, _settings, **_options):
        requested.append(text)
        from pydub import AudioSegment

        return AudioSegment.silent(duration=20)

    worker = Worker(
        case.services.jobs,
        "refresh-operation-worker",
        case.services.workflow_handlers.handlers(),
    )
    with (
        patch.object(
            case.services.workflow_handlers.tts_providers, "synthesize", side_effect=synthesize
        ),
        patch.object(
            case.services.workflow_handlers.tts_providers,
            "synthesis_capabilities",
            return_value=TtsCapabilities(batch_synthesis=False, streaming_batch=False),
        ),
    ):
        while worker.run_once():
            pass

    finished = case.client.get(
        f"/api/v1/translation-project-operations/{operation['id']}", headers=headers
    )
    assert finished.status_code == 200, finished.get_json()
    finished_body = finished.get_json()
    assert finished_body["status"] == "completed", finished_body
    assert finished_body["children"][0]["state"] == "completed", finished_body["children"][0]
    assert requested == ["Translated."]
    assert [job.kind for job in jobs(case)] == ["outputs.refresh"]

    # The override is recorded on the hold with Attribution A and rises its revision.
    with case.database.session() as db:
        row = db.get(m.TranslationBranchHold, hold["id"])
        assert row is not None
        assert row.revision == hold["revision"] + 1
        assert len(row.overrides_json) == 1
        entry = row.overrides_json[0]
        assert entry["operation_id"] == operation["id"]
        assert entry["note"] == "Reviewed head, override for this refresh."
        assert entry["attribution"] == {
            "actor": {
                "user_id": case.principal.user_id,
                "via": "token",
                "token_id": token_record.id,
            },
            "on_behalf_of": None,
            "note": "Reviewed head, override for this refresh.",
        }

    audio_response = case.client.get(
        f"/api/v1/translation-branches/{branch['id']}/outputs?kind=dub_audio",
        headers=headers,
    )
    assert audio_response.status_code == 200, audio_response.get_json()
    audio_items = audio_response.get_json()["items"]
    assert len(audio_items) == 1
    audio_item = audio_items[0]
    assert audio_item["source_translation_artifact_id"] == translated.id
    assert audio_item["source_translation_revision"] == 1
    assert audio_item["operation_id"] == operation["id"]
    assert audio_item["sha256"] and audio_item["size_bytes"] > 0

    subtitle_response = case.client.get(
        f"/api/v1/translation-branches/{branch['id']}/outputs?kind=subtitles",
        headers=headers,
    )
    assert subtitle_response.status_code == 200, subtitle_response.get_json()
    subtitle_items = subtitle_response.get_json()["items"]
    assert len(subtitle_items) == 1
    subtitle_item = subtitle_items[0]
    assert subtitle_item["source_translation_artifact_id"] == translated.id
    assert subtitle_item["source_translation_revision"] == 1
    assert subtitle_item["operation_id"] == operation["id"]
    assert subtitle_item["sha256"] and subtitle_item["size_bytes"] > 0

    # A later plain preview without the override is refused by the same live hold.
    after = _refresh_preview(case, headers, _refresh_body(case, branch, translated))
    assert after.status_code == 409
    assert after.get_json()["error"]["code"] == "review_hold_active"

    # With all audio reusable, no external-provider confirmation is required.
    reusable = _refresh_preview(
        case,
        headers,
        _refresh_body(
            case,
            branch,
            translated,
            outputs=["dub_audio"],
            override_hold_ids=[hold["id"]],
            override_note="Reviewed head, override for this refresh.",
        ),
    )
    assert reusable.status_code == 201, reusable.get_json()
    reusable_child = reusable.get_json()["children"][0]
    assert reusable_child["preview"]["blocks_to_generate"] == 0
    assert reusable_child["preview"]["required_confirmations"] == []


def test_refresh_video_tail_policy_ask_refuses_dub_video_preview(case, monkeypatch):
    from pandrator.web.exports.output_assembly import OUTPUT_ASSEMBLY_ALGORITHM_VERSION

    branch = case.branches[0]
    revision_id, translated = reviewed_plan(case, branch, reviewed=True)
    with case.database.session() as db:
        segment = db.scalar(
            select(m.GenerationSegment).where(m.GenerationSegment.plan_revision_id == revision_id)
        )
        assert segment is not None
        segment_id = segment.id
        record = db.get(m.SessionRecord, branch["session_id"])
        session_dir = case.services.paths.sessions / record.storage_key
        audio_settings = case.services.workspace_settings.get_in_session(
            db, branch["session_id"], "audio"
        )["effective"]
        take_metadata = _reusable_take_metadata(case, db, branch, segment, duration_ms=5_000)
    session_dir.mkdir(parents=True, exist_ok=True)
    take_path = session_dir / "cached-take.wav"
    take_path.write_bytes(b"RIFF cached take")
    take_artifact = case.services.artifacts.register(
        take_path,
        kind="audio",
        role="generation_take",
        session_id=branch["session_id"],
        metadata=take_metadata,
    )
    with case.database.immediate_session() as db:
        plan_blocks.block_by_id(db, segment_id).status = "completed"
        take = m.AudioTake(
            generation_segment_id=segment_id,
            artifact_id=take_artifact.id,
            kind="tts",
            status="completed",
            duration_ms=5_000,
            is_active=True,
            revision=1,
        )
        db.add(take)
        db.flush()
        db.add(
            m.OutputAssembly(
                session_id=branch["session_id"],
                status="completed",
                settings_json={
                    "plan_revision_id": revision_id,
                    "duration_ms": 5_000,
                    "resolved": {
                        "audio": audio_settings,
                        "output": {},
                        "assembly_algorithm": OUTPUT_ASSEMBLY_ALGORITHM_VERSION,
                    },
                    "takes": [
                        {
                            "segment_id": segment_id,
                            "take_id": take.id,
                            "artifact_id": take_artifact.id,
                            "duration_ms": 5_000,
                        }
                    ],
                },
            )
        )
    _token_record, headers = _refresh_headers(case)
    video_path = session_dir / "video.mp4"
    video_path.write_bytes(b"fake source video")
    video_artifact = case.services.artifacts.register(
        video_path,
        kind="mp4",
        role="upload",
        session_id=branch["session_id"],
        metadata={"original_filename": "video.mp4"},
    )
    asset = case.services.source_library.ensure_for_artifact(
        video_artifact.id, display_name="video.mp4", kind="mp4"
    )
    case.services.source_library.attach(branch["session_id"], asset.id, role="media")
    monkeypatch.setattr(
        "pandrator.web.exports.soundtrack_export.probe_soundtrack_media",
        lambda *args, **kwargs: {
            "has_video": True,
            "video_duration": 1.0,
            "duration": 1.0,
            "fps": 25.0,
        },
    )
    body = _refresh_body(case, branch, translated, outputs=["dub_video"])
    refused = _refresh_preview(case, headers, body)
    assert refused.status_code == 409, refused.get_json()
    error = refused.get_json()["error"]
    assert error["code"] == "video_tail_decision_required"
    assert "video_tail_extension_policy" in error["message"]
    assert error["details"]["policy"] == "ask"
    assert error["details"]["overrun_ms"] == 4_000

    updated_settings = set_settings(
        case,
        branch["session_id"],
        "output",
        {"video_tail_extension_policy": "extend"},
    )
    assert updated_settings["effective"]["video_tail_extension_policy"] == "extend"
    allowed = _refresh_preview(case, headers, body)
    assert allowed.status_code == 201, allowed.get_json()


def test_hold_between_preview_and_execute_blocks_only_that_child(case):
    selected = case.branches[:2]
    operation = preview(case, branches=selected)
    from pandrator.web.jobs.review_holds import create_hold

    with case.database.immediate_session() as db:
        create_hold(
            db,
            selected[0]["id"],
            holder="iarf-network",
            ref="subtitle.track-9:ja",
            label="Late hold",
            expires_at=None,
            attribution={
                "actor": {
                    "user_id": case.principal.user_id,
                    "via": "token",
                    "token_id": None,
                },
                "on_behalf_of": None,
                "note": "",
            },
            request_key="late-hold-preview-key",
        )
    result = execute(case, operation)
    assert result["children"][0]["state"] == "blocked"
    assert result["children"][0]["reason"]
    assert [hold["label"] for hold in result["children"][0]["holds"]] == ["Late hold"]
    assert result["children"][1]["state"] == "queued"
    assert len(jobs(case)) == 1
    with case.database.immediate_session() as db:
        job = db.get(m.Job, result["children"][1]["job_id"])
        job.status = "failed"
        job.error_code = "test_failed"
        job.error_message = "test failure"
    final = case.operations.get(
        operation["id"], principal=case.principal, target_identity=case.target
    )
    assert final["status"] in {"partial", "failed"}
    assert final["children"][0]["state"] == "blocked"
    assert final["children"][1]["state"] == "failed"


def test_refresh_audio_mode_is_explicit_in_preview_and_job(case, monkeypatch):
    branch = case.branches[0]
    _revision_id, translated = reviewed_plan(case, branch, reviewed=True)
    _token_record, headers = _refresh_headers(case)
    original_get = case.services.workspace_settings.get_in_session
    selected_mode = {"audio_mode": "mixed"}

    def output_with_mode(db, session_id, section):
        snapshot = original_get(db, session_id, section)
        if section != "output":
            return snapshot
        effective = dict(snapshot["effective"])
        effective["audio_mode"] = selected_mode["audio_mode"]
        return {**snapshot, "effective": effective}

    monkeypatch.setattr(case.services.workspace_settings, "get_in_session", output_with_mode)
    mixed_operation = None
    for configured, expected in (
        ("preserve", "dubbing_only"),
        ("dubbing_only", "dubbing_only"),
        ("mixed", "mixed"),
    ):
        selected_mode["audio_mode"] = configured
        response = _refresh_preview(
            case,
            headers,
            _refresh_body(case, branch, translated, outputs=["dub_audio"]),
        )
        assert response.status_code == 201, response.get_json()
        operation = response.get_json()
        assert operation["children"][0]["preview"]["audio_mode"] == expected
        if configured == "mixed":
            mixed_operation = operation
    assert mixed_operation is not None
    started = _refresh_execute(case, headers, mixed_operation)
    assert started.status_code == 202, started.get_json()
    queued = [job for job in jobs(case) if job.kind == "outputs.refresh"]
    assert len(queued) == 1
    assert queued[0].payload_json["audio_mode"] == "mixed"


def test_refresh_hold_between_preview_and_execute_blocks_child_with_holds(case):
    selected = case.branches[:2]
    translations = {}
    for branch in selected:
        _revision_id, translated = reviewed_plan(case, branch, reviewed=True)
        translations[branch["id"]] = translated
    _token_record, headers = _refresh_headers(case)
    body = _refresh_body(
        case,
        selected[0],
        translations[selected[0]["id"]],
        selected_branch_ids=[branch["id"] for branch in selected],
        expected_translation_artifact_ids={
            branch["id"]: translations[branch["id"]].id for branch in selected
        },
        outputs=["subtitles"],
    )
    preview_response = _refresh_preview(case, headers, body)
    assert preview_response.status_code == 201, preview_response.get_json()
    operation = preview_response.get_json()
    from pandrator.web.jobs.review_holds import create_hold

    with case.database.immediate_session() as db:
        create_hold(
            db,
            selected[0]["id"],
            holder="iarf-network",
            ref="subtitle.track-9:de",
            label="Late refresh hold",
            expires_at=None,
            attribution={
                "actor": {
                    "user_id": case.principal.user_id,
                    "via": "token",
                    "token_id": None,
                },
                "on_behalf_of": None,
                "note": "",
            },
            request_key="late-refresh-hold-key",
        )
    accepted = sorted(
        {
            value
            for child in operation["children"]
            for value in child.get("preview", {}).get("required_confirmations", [])
        }
    )
    started = case.client.post(
        f"/api/v1/translation-project-operations/{operation['id']}/execute",
        json={
            "preview_digest": operation["preview_digest"],
            "accepted_confirmations": accepted,
        },
        headers={**headers, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert started.status_code == 202, started.get_json()
    result = started.get_json()
    assert result["children"][0]["state"] == "blocked", result["children"][0]
    assert [hold["label"] for hold in result["children"][0]["holds"]] == ["Late refresh hold"]
    assert result["children"][0]["reason"]
    assert result["children"][1]["state"] == "queued"
    assert len([job for job in jobs(case) if job.kind == "outputs.refresh"]) == 1


def test_refresh_retry_preflight_skips_retained_completed_children(case):
    selected = case.branches[:2]
    translations = {}
    for branch in selected:
        _revision_id, translated = reviewed_plan(case, branch, reviewed=True)
        translations[branch["id"]] = translated
    _token_record, headers = _refresh_headers(case)
    body = _refresh_body(
        case,
        selected[0],
        translations[selected[0]["id"]],
        selected_branch_ids=[branch["id"] for branch in selected],
        expected_translation_artifact_ids={
            branch["id"]: translations[branch["id"]].id for branch in selected
        },
        outputs=["subtitles"],
    )
    preview_response = _refresh_preview(case, headers, body)
    assert preview_response.status_code == 201, preview_response.get_json()
    operation = preview_response.get_json()
    accepted = sorted(
        {
            value
            for child in operation["children"]
            for value in child.get("preview", {}).get("required_confirmations", [])
        }
    )
    started = case.client.post(
        f"/api/v1/translation-project-operations/{operation['id']}/execute",
        json={
            "preview_digest": operation["preview_digest"],
            "accepted_confirmations": accepted,
        },
        headers={**headers, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert started.status_code == 202, started.get_json()
    refresh_jobs = [job for job in jobs(case) if job.kind == "outputs.refresh"]
    assert len(refresh_jobs) == 2
    completed_branch = selected[0]["id"]
    completed_job = next(
        job for job in refresh_jobs if job.payload_json["branch_id"] == completed_branch
    )
    failed_job = next(job for job in refresh_jobs if job is not completed_job)
    finish_job(
        case,
        completed_job.id,
        {
            "outputs": [],
            "operation_id": operation["id"],
            "translation_artifact_id": translations[completed_branch].id,
            "translation_revision": 1,
        },
    )
    with case.database.immediate_session() as db:
        failed = db.get(m.Job, failed_job.id)
        failed.status = "failed"
        failed.error_code = "test_failed"
        failed.error_message = "test failure"
    from pandrator.web.jobs.review_holds import create_hold

    with case.database.immediate_session() as db:
        create_hold(
            db,
            completed_branch,
            holder="iarf-network",
            ref="subtitle.track-9:de",
            label="Completed branch hold",
            expires_at=None,
            attribution={
                "actor": {
                    "user_id": case.principal.user_id,
                    "via": "token",
                    "token_id": None,
                },
                "on_behalf_of": None,
                "note": "",
            },
            request_key="completed-branch-hold-key",
        )
    current = case.client.get(
        f"/api/v1/translation-project-operations/{operation['id']}",
        headers=headers,
    )
    assert current.status_code == 200, current.get_json()
    assert current.get_json()["children"][0]["state"] == "completed"
    retried = case.client.post(
        f"/api/v1/translation-project-operations/{operation['id']}/retry-preview",
        json={"expected_project_revision": case.project["revision"]},
        headers={**headers, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert retried.status_code == 201, retried.get_json()
    retried_body = retried.get_json()
    assert retried_body["existing_count"] == 1, retried_body
    assert retried_body["children"][0]["state"] == "existing"
    assert retried_body["children"][1]["state"] == "pending"


def test_refresh_retry_preview_filters_expected_translations_to_surviving_branches(case):
    selected = case.branches[:2]
    translations = {}
    for branch in selected:
        _revision_id, translated = reviewed_plan(case, branch, reviewed=True)
        translations[branch["id"]] = translated
    _token_record, headers = _refresh_headers(case)
    body = _refresh_body(
        case,
        selected[0],
        translations[selected[0]["id"]],
        selected_branch_ids=[branch["id"] for branch in selected],
        expected_translation_artifact_ids={
            branch["id"]: translations[branch["id"]].id for branch in selected
        },
        outputs=["subtitles"],
    )
    preview_response = _refresh_preview(case, headers, body)
    assert preview_response.status_code == 201, preview_response.get_json()
    operation = preview_response.get_json()
    removed = selected[0]["id"]
    with case.database.immediate_session() as db:
        stored = db.get(m.TranslationProjectOperation, operation["id"])
        children = deepcopy(stored.children_json)
        children[0]["session_deleted"] = True
        stored.children_json = children
        branch = db.get(m.TranslationProjectBranch, removed)
        db.delete(branch)
    retried = case.client.post(
        f"/api/v1/translation-project-operations/{operation['id']}/retry-preview",
        json={"expected_project_revision": case.project["revision"]},
        headers={**headers, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert retried.status_code == 201, retried.get_json()
    retried_body = retried.get_json()
    assert [child["branch_id"] for child in retried_body["children"]] == [selected[1]["id"]]


def test_refresh_execute_requires_disclosed_external_provider_confirmations(case):
    branch = case.branches[0]
    _revision_id, translated = reviewed_plan(case, branch, reviewed=True)
    _token_record, headers = _refresh_headers(case)
    body = _refresh_body(case, branch, translated, outputs=["dub_audio"])
    preview_response = _refresh_preview(case, headers, body)
    assert preview_response.status_code == 201, preview_response.get_json()
    operation = preview_response.get_json()
    child = operation["children"][0]
    assert child["preview"]["required_confirmations"] == [
        "external_provider",
        "estimated_cost_unknown",
    ]
    assert any(item["section"] == "tts" for item in child["preview"]["selected_providers"])
    refused = _refresh_execute(case, headers, operation, accepted=[])
    assert refused.status_code == 409, refused.get_json()
    assert refused.get_json()["error"]["code"] == "confirmation_required"
    assert jobs(case) == []


def test_refresh_timing_only_translation_stamps_captured_translation_lineage(case):
    from pandrator.web.artifacts.artifact_selection import choose_artifact
    from pandrator.web.db import models as m

    branch = case.branches[0]
    _voiceover_branch(case, branch)
    original, original_revision_id, original_signatures = _timed_translation(
        case, branch, name="original.srt", cues=[(1000, 3000, "Translated.")]
    )
    retimed, retimed_revision_id, retimed_signatures = _timed_translation(
        case, branch, name="retimed.srt", cues=[(1000, 2920, "Translated.")]
    )
    assert original_signatures["timing"] != retimed_signatures["timing"]
    with case.database.immediate_session() as db:
        db.get(m.DocumentRevision, retimed_revision_id).revision_number = 2
        choose_artifact(db, branch["session_id"], "translate", retimed.id)
    plan = case.services.generation.create_plan(
        branch["session_id"],
        source_revision_id=original_revision_id,
        settings={
            "_source_artifact_id": original.id,
            "_source_content_hash": original.content_hash,
            "_source_text_signature": original_signatures["text"],
            "_source_timing_signature": original_signatures["timing"],
            "_prepared_for_review": True,
        },
        segments=[{"text": "Translated.", "language": branch["target_language"]}],
    )
    revision_id = plan["active_revision_id"]
    with case.database.immediate_session() as db:
        review_speech_plan(
            db,
            branch["session_id"],
            revision_id=revision_id,
            content_signature=plan_signature(db, revision_id),
        )
    _token_record, headers = _refresh_headers(case)
    body = _refresh_body(
        case,
        branch,
        retimed,
        outputs=["dub_audio", "subtitles"],
    )
    preview_response = _refresh_preview(case, headers, body)
    assert preview_response.status_code == 201, preview_response.get_json()
    operation = preview_response.get_json()
    child = operation["children"][0]
    assert child["preview"]["warnings"] == [TIMING_ONLY_WARNING]
    started = _refresh_execute(case, headers, operation)
    assert started.status_code == 202, started.get_json()

    def synthesize(_text, _settings, **_options):
        from pydub import AudioSegment

        return AudioSegment.silent(duration=20)

    worker = Worker(
        case.services.jobs,
        "refresh-timing-worker",
        case.services.workflow_handlers.handlers(),
    )
    with (
        patch.object(
            case.services.workflow_handlers.tts_providers,
            "synthesize",
            side_effect=synthesize,
        ),
        patch.object(
            case.services.workflow_handlers.tts_providers,
            "synthesis_capabilities",
            return_value=TtsCapabilities(batch_synthesis=False, streaming_batch=False),
        ),
    ):
        while worker.run_once():
            pass
    finished = case.client.get(
        f"/api/v1/translation-project-operations/{operation['id']}",
        headers=headers,
    )
    assert finished.status_code == 200, finished.get_json()
    finished_child = finished.get_json()["children"][0]
    assert finished_child["state"] == "completed", finished_child
    with case.database.session() as db:
        assemblies = list(
            db.scalars(
                select(m.OutputAssembly).where(
                    m.OutputAssembly.session_id == branch["session_id"],
                    m.OutputAssembly.status == "completed",
                )
            )
        )
        assert assemblies
        assembly_artifact = db.get(m.Artifact, assemblies[-1].artifact_id)
        assert assembly_artifact.metadata_json["source_translation_artifact_id"] == retimed.id
        assert assembly_artifact.metadata_json["source_translation_revision"] == 2
        subtitle_exports = list(
            db.scalars(
                select(m.Artifact).where(
                    m.Artifact.session_id == branch["session_id"],
                    m.Artifact.role.like("export_subtitle_%"),
                )
            )
        )
        assert subtitle_exports
        for exported in subtitle_exports:
            assert exported.metadata_json["source_translation_artifact_id"] == retimed.id
            assert exported.metadata_json["source_translation_revision"] == 2


def test_zero_generation_refresh_exports_its_new_assembly_and_stales_superseded(case, monkeypatch):
    from pandrator.web.jobs.workflow_output_context import publish_output

    branch = case.branches[0]
    _revision_id, translated = reviewed_plan(case, branch, reviewed=True)
    with case.database.session() as db:
        record = db.get(m.SessionRecord, branch["session_id"])
        session_dir = case.services.paths.sessions / record.storage_key
    session_dir.mkdir(parents=True, exist_ok=True)
    video_path = session_dir / "video.mp4"
    video_path.write_bytes(b"fake source video")
    video_artifact = case.services.artifacts.register(
        video_path,
        kind="mp4",
        role="upload",
        session_id=branch["session_id"],
        metadata={"original_filename": "video.mp4"},
    )
    asset = case.services.source_library.ensure_for_artifact(
        video_artifact.id, display_name="video.mp4", kind="mp4"
    )
    case.services.source_library.attach(branch["session_id"], asset.id, role="media")
    monkeypatch.setattr(
        "pandrator.web.exports.soundtrack_export.probe_soundtrack_media",
        lambda *args, **kwargs: {
            "has_video": True,
            "video_duration": 100.0,
            "duration": 100.0,
            "fps": 25.0,
        },
    )
    monkeypatch.setattr(
        "pandrator.logic.dubbing.audio_sync.media_has_audio_stream",
        lambda *args, **kwargs: True,
    )
    _token_record, headers = _refresh_headers(case)
    first_preview = _refresh_preview(
        case, headers, _refresh_body(case, branch, translated, outputs=["dub_audio"])
    )
    assert first_preview.status_code == 201, first_preview.get_json()
    first = first_preview.get_json()
    assert _refresh_execute(case, headers, first).status_code == 202

    def synthesize(_text, _settings, **_options):
        from pydub import AudioSegment

        return AudioSegment.silent(duration=20)

    worker = Worker(
        case.services.jobs,
        "zero-generation-refresh-worker",
        case.services.workflow_handlers.handlers(),
    )
    with (
        patch.object(
            case.services.workflow_handlers.tts_providers,
            "synthesize",
            side_effect=synthesize,
        ),
        patch.object(
            case.services.workflow_handlers.tts_providers,
            "synthesis_capabilities",
            return_value=TtsCapabilities(batch_synthesis=False, streaming_batch=False),
        ),
    ):
        while worker.run_once():
            pass
    with case.database.session() as db:
        run_assemblies = list(
            db.scalars(
                select(m.OutputAssembly).where(
                    m.OutputAssembly.session_id == branch["session_id"],
                    m.OutputAssembly.generation_run_id.is_not(None),
                    m.OutputAssembly.status == "completed",
                )
            )
        )
        assert run_assemblies
        run_assembly = run_assemblies[-1]
        run_assembly_id = run_assembly.id
        plan_revision_id = run_assembly.settings_json["plan_revision_id"]
        superseded = m.OutputAssembly(
            session_id=branch["session_id"],
            generation_run_id=None,
            status="completed",
            settings_json={"plan_revision_id": plan_revision_id},
        )
        db.add(superseded)
        db.flush()
        superseded_id = superseded.id

    second_preview = _refresh_preview(
        case, headers, _refresh_body(case, branch, translated, outputs=["dub_video"])
    )
    assert second_preview.status_code == 201, second_preview.get_json()
    second = second_preview.get_json()
    assert second["children"][0]["preview"]["blocks_to_generate"] == 0
    assert second["children"][0]["preview"]["required_confirmations"] == []
    assert _refresh_execute(case, headers, second, accepted=[]).status_code == 202

    captured: dict = {}

    def fake_video_export(
        context,
        inputs,
        selection,
        *,
        output_dir,
        export_name,
        progress,
        cancel_event,
        **kwargs,
    ):
        captured["audio"] = selection.dubbing_audio.id if selection.dubbing_audio else None
        lineage = kwargs.get("source_translation_lineage") or {}
        output_dir.mkdir(parents=True, exist_ok=True)
        destination = output_dir / f"{export_name}.mp4"
        destination.write_bytes(b"fake video export")
        progress(0.9, "Fake video ready")
        return publish_output(
            context,
            destination,
            kind="export",
            role="export",
            session_id=inputs.session_id,
            parent_ids=[selection.dubbing_audio.id] if selection.dubbing_audio else [],
            settings=inputs.settings,
            metadata={
                "audio_mode": selection.audio_mode,
                "source_translation_artifact_id": lineage.get("artifact_id"),
                "source_translation_revision": lineage.get("revision"),
            },
        )

    with patch(
        "pandrator.web.exports.workflow_export.render_video_export",
        side_effect=fake_video_export,
    ):
        while worker.run_once():
            pass
    finished = case.client.get(
        f"/api/v1/translation-project-operations/{second['id']}",
        headers=headers,
    )
    assert finished.status_code == 200, finished.get_json()
    assert finished.get_json()["children"][0]["state"] == "completed", finished.get_json()
    with case.database.session() as db:
        assert db.get(m.OutputAssembly, superseded_id).status == "stale"
        assert db.get(m.OutputAssembly, run_assembly_id).status == "completed"
        new_assemblies = list(
            db.scalars(
                select(m.OutputAssembly).where(
                    m.OutputAssembly.session_id == branch["session_id"],
                    m.OutputAssembly.generation_run_id.is_(None),
                    m.OutputAssembly.status == "completed",
                )
            )
        )
        assert new_assemblies
        assert captured["audio"] == new_assemblies[-1].artifact_id
        assert new_assemblies[-1].artifact_id != run_assembly.artifact_id


def _attach_video_media(case, branch, monkeypatch, *, duration=100.0):
    with case.database.session() as db:
        record = db.get(m.SessionRecord, branch["session_id"])
        session_dir = case.services.paths.sessions / record.storage_key
    session_dir.mkdir(parents=True, exist_ok=True)
    video_path = session_dir / "video.mp4"
    video_path.write_bytes(b"fake source video")
    video_artifact = case.services.artifacts.register(
        video_path,
        kind="mp4",
        role="upload",
        session_id=branch["session_id"],
        metadata={"original_filename": "video.mp4"},
    )
    asset = case.services.source_library.ensure_for_artifact(
        video_artifact.id, display_name="video.mp4", kind="mp4"
    )
    case.services.source_library.attach(branch["session_id"], asset.id, role="media")
    monkeypatch.setattr(
        "pandrator.web.exports.soundtrack_export.probe_soundtrack_media",
        lambda *args, **kwargs: {
            "has_video": True,
            "video_duration": duration,
            "duration": duration,
            "fps": 25.0,
        },
    )


def test_refresh_video_tail_projection_includes_assembly_pauses(case, monkeypatch):
    branch = case.branches[0]
    _voiceover_branch(case, branch)
    translated = artifact(case, branch)
    plan = case.services.generation.create_plan(
        branch["session_id"],
        source_revision_id=None,
        settings={
            "_source_artifact_id": translated.id,
            "_source_content_hash": translated.content_hash,
            "_prepared_for_review": True,
        },
        segments=[
            {"text": "One.", "language": "de", "silence_after_ms": 1000},
            {"text": "Two.", "language": "de", "silence_after_ms": 0},
        ],
    )
    revision_id = plan["active_revision_id"]
    with case.database.session() as db:
        segments = list(
            db.scalars(
                select(m.GenerationSegment)
                .where(m.GenerationSegment.plan_revision_id == revision_id)
                .order_by(m.GenerationSegment.ordinal)
            )
        )
        segment_ids = [segment.id for segment in segments]
        take_metadata = [
            _reusable_take_metadata(case, db, branch, segment, duration_ms=500)
            for segment in segments
        ]
        record = db.get(m.SessionRecord, branch["session_id"])
        session_dir = case.services.paths.sessions / record.storage_key
    session_dir.mkdir(parents=True, exist_ok=True)
    take_artifacts = []
    for index, metadata in enumerate(take_metadata):
        path = session_dir / f"take-{index}.wav"
        path.write_bytes(b"RIFF fake wav")
        take_artifacts.append(
            case.services.artifacts.register(
                path,
                kind="audio",
                role="generation_take",
                session_id=branch["session_id"],
                metadata=metadata,
            )
        )
    with case.database.immediate_session() as db:
        for segment_id, take_artifact in zip(segment_ids, take_artifacts, strict=True):
            plan_blocks.block_by_id(db, segment_id).status = "completed"
            db.add(
                m.AudioTake(
                    generation_segment_id=segment_id,
                    artifact_id=take_artifact.id,
                    kind="tts",
                    status="completed",
                    duration_ms=500,
                    is_active=True,
                    revision=1,
                )
            )
        review_speech_plan(
            db,
            branch["session_id"],
            revision_id=revision_id,
            content_signature=plan_signature(db, revision_id),
        )
    _attach_video_media(case, branch, monkeypatch, duration=1.5)
    _token_record, headers = _refresh_headers(case)
    refused = _refresh_preview(
        case,
        headers,
        _refresh_body(case, branch, translated, outputs=["dub_video"]),
    )
    assert refused.status_code == 409, refused.get_json()
    error = refused.get_json()["error"]
    assert error["code"] == "video_tail_decision_required"
    assert error["details"]["overrun_ms"] == 500


def test_refresh_video_export_rechecks_actual_assembled_duration(case, monkeypatch):
    branch = case.branches[0]
    _revision_id, translated = reviewed_plan(case, branch, reviewed=True)
    _attach_video_media(case, branch, monkeypatch, duration=1.0)
    monkeypatch.setattr(
        "pandrator.logic.dubbing.audio_sync.media_has_audio_stream",
        lambda *args, **kwargs: True,
    )
    _token_record, headers = _refresh_headers(case)
    preview_response = _refresh_preview(
        case,
        headers,
        _refresh_body(case, branch, translated, outputs=["dub_video"]),
    )
    assert preview_response.status_code == 201, preview_response.get_json()
    operation = preview_response.get_json()
    assert _refresh_execute(case, headers, operation).status_code == 202

    def synthesize(_text, _settings, **_options):
        from pydub import AudioSegment

        return AudioSegment.silent(duration=2000)

    rendered = []

    def unexpected_render(*args, **kwargs):
        from pandrator.web.exports.soundtrack_export import VideoTailExtensionRequired

        rendered.append(True)
        raise VideoTailExtensionRequired("unhandled tail decision")

    worker = Worker(
        case.services.jobs,
        "refresh-actual-tail-worker",
        case.services.workflow_handlers.handlers(),
    )
    with (
        patch.object(
            case.services.workflow_handlers.tts_providers,
            "synthesize",
            side_effect=synthesize,
        ),
        patch.object(
            case.services.workflow_handlers.tts_providers,
            "synthesis_capabilities",
            return_value=TtsCapabilities(batch_synthesis=False, streaming_batch=False),
        ),
        patch(
            "pandrator.web.exports.workflow_export.render_video_export",
            side_effect=unexpected_render,
        ),
    ):
        while worker.run_once():
            pass
    assert rendered == []
    finished = case.client.get(
        f"/api/v1/translation-project-operations/{operation['id']}",
        headers=headers,
    )
    assert finished.status_code == 200, finished.get_json()
    child = finished.get_json()["children"][0]
    assert child["state"] == "failed", child
    assert child["error"]["code"] == "video_tail_decision_required"
    assert "video_tail_extension_policy" in child["error"]["message"]


def test_refresh_preview_discloses_provider_from_selection_snapshot(case, monkeypatch):
    branch = case.branches[0]
    _revision_id, translated = reviewed_plan(case, branch, reviewed=True)
    _token_record, headers = _refresh_headers(case)
    original_preview_selection = case.services.generation.preview_selection
    changed: list[bool] = []

    def preview_then_change(*args, **kwargs):
        result = original_preview_selection(*args, **kwargs)
        if not changed:
            set_settings(
                case,
                branch["session_id"],
                "tts",
                {"model": "changed-after-selection"},
            )
            changed.append(True)
        return result

    monkeypatch.setattr(case.services.generation, "preview_selection", preview_then_change)
    response = _refresh_preview(
        case,
        headers,
        _refresh_body(case, branch, translated, outputs=["dub_audio"]),
    )
    assert response.status_code == 201, response.get_json()
    assert changed == [True]
    child = response.get_json()["children"][0]
    tts = next(item for item in child["preview"]["selected_providers"] if item["section"] == "tts")
    assert tts["model"] == "gemini-2.5-flash-tts"
    assert any(key.startswith("service:tts:") for key in child["preview"]["resource_locks"])


def test_refresh_video_tail_projection_ignores_silence_the_assembler_trims(case, monkeypatch):
    branch = case.branches[0]
    _voiceover_branch(case, branch)
    translated, source_revision_id, signatures = _timed_translation(
        case, branch, name="trimmed.srt", cues=[(0, 5000, "Translated line.")]
    )
    with case.database.session() as db:
        source_segment = db.scalar(
            select(m.Segment)
            .where(m.Segment.revision_id == source_revision_id)
            .order_by(m.Segment.ordinal)
        )
        assert source_segment is not None
        source_segment_id = source_segment.id
    plan = case.services.generation.create_plan(
        branch["session_id"],
        source_revision_id=source_revision_id,
        settings={
            "_source_artifact_id": translated.id,
            "_source_content_hash": translated.content_hash,
            "_source_text_signature": signatures["text"],
            "_source_timing_signature": signatures["timing"],
            "_prepared_for_review": True,
        },
        segments=[
            {
                "text": "Translated line.",
                "language": branch["target_language"],
                "node_kind": "subtitle_cue",
                "source_segment_ids": [source_segment_id],
            }
        ],
    )
    revision_id = plan["active_revision_id"]
    with case.database.session() as db:
        segment = db.scalar(
            select(m.GenerationSegment).where(m.GenerationSegment.plan_revision_id == revision_id)
        )
        assert segment is not None
        segment_id = segment.id
        record = db.get(m.SessionRecord, branch["session_id"])
        session_dir = case.services.paths.sessions / record.storage_key
        take_metadata = _reusable_take_metadata(case, db, branch, segment, duration_ms=10000)
    session_dir.mkdir(parents=True, exist_ok=True)
    take_path = session_dir / "long-take.wav"
    take_path.write_bytes(b"RIFF fake wav")
    take_artifact = case.services.artifacts.register(
        take_path,
        kind="audio",
        role="generation_take",
        session_id=branch["session_id"],
        metadata=take_metadata,
    )
    with case.database.immediate_session() as db:
        plan_blocks.block_by_id(db, segment_id).status = "completed"
        db.add(
            m.AudioTake(
                generation_segment_id=segment_id,
                artifact_id=take_artifact.id,
                kind="tts",
                status="completed",
                duration_ms=10000,
                is_active=True,
                revision=1,
            )
        )
        review_speech_plan(
            db,
            branch["session_id"],
            revision_id=revision_id,
            content_signature=plan_signature(db, revision_id),
        )
    _attach_video_media(case, branch, monkeypatch, duration=6.0)
    _token_record, headers = _refresh_headers(case)
    allowed = _refresh_preview(
        case,
        headers,
        _refresh_body(case, branch, translated, outputs=["dub_video"]),
    )
    assert allowed.status_code == 201, allowed.get_json()
    set_settings(
        case,
        branch["session_id"],
        "audio",
        {"synchronization_trim_silence": False},
    )
    refused = _refresh_preview(
        case,
        headers,
        _refresh_body(case, branch, translated, outputs=["dub_video"]),
    )
    assert refused.status_code == 409, refused.get_json()
    assert refused.get_json()["error"]["code"] == "video_tail_decision_required"


def test_refresh_video_tail_reuses_cached_duration_only_for_current_takes(case, monkeypatch):
    from pandrator.web.exports.output_assembly import OUTPUT_ASSEMBLY_ALGORITHM_VERSION

    branch = case.branches[0]
    _voiceover_branch(case, branch)
    translated = artifact(case, branch)
    plan = case.services.generation.create_plan(
        branch["session_id"],
        source_revision_id=None,
        settings={
            "_source_artifact_id": translated.id,
            "_source_content_hash": translated.content_hash,
            "_prepared_for_review": True,
        },
        segments=[{"text": "Translated.", "language": branch["target_language"]}],
    )
    revision_id = plan["active_revision_id"]
    with case.database.session() as db:
        segment = db.scalar(
            select(m.GenerationSegment).where(m.GenerationSegment.plan_revision_id == revision_id)
        )
        assert segment is not None
        segment_id = segment.id
        segment_revision = segment.revision
        record = db.get(m.SessionRecord, branch["session_id"])
        session_dir = case.services.paths.sessions / record.storage_key
        audio_settings = case.services.workspace_settings.get_in_session(
            db, branch["session_id"], "audio"
        )["effective"]
        long_metadata = _reusable_take_metadata(case, db, branch, segment, duration_ms=10000)
        short_metadata = _reusable_take_metadata(case, db, branch, segment, duration_ms=2000)
    session_dir.mkdir(parents=True, exist_ok=True)
    long_path = session_dir / "long.wav"
    long_path.write_bytes(b"RIFF long take")
    short_path = session_dir / "short.wav"
    short_path.write_bytes(b"RIFF short take")
    long_artifact = case.services.artifacts.register(
        long_path,
        kind="audio",
        role="generation_take",
        session_id=branch["session_id"],
        metadata=long_metadata,
    )
    short_artifact = case.services.artifacts.register(
        short_path,
        kind="audio",
        role="generation_take",
        session_id=branch["session_id"],
        metadata=short_metadata,
    )
    assembly_path = session_dir / "assembly.wav"
    assembly_path.write_bytes(b"RIFF assembly")
    assembly_artifact = case.services.artifacts.register(
        assembly_path,
        kind="audio",
        role="assembled_audio",
        session_id=branch["session_id"],
    )
    with case.database.immediate_session() as db:
        plan_blocks.block_by_id(db, segment_id).status = "completed"
        run = m.GenerationRun(
            session_id=branch["session_id"],
            plan_revision_id=revision_id,
            sequence_number=1,
            operation="generate",
            status="completed",
        )
        db.add(run)
        db.flush()
        long_take = m.AudioTake(
            generation_segment_id=segment_id,
            generation_run_id=run.id,
            artifact_id=long_artifact.id,
            kind="tts",
            status="completed",
            duration_ms=10000,
            is_active=True,
            revision=1,
        )
        short_take = m.AudioTake(
            generation_segment_id=segment_id,
            generation_run_id=run.id,
            artifact_id=short_artifact.id,
            kind="tts",
            status="completed",
            duration_ms=2000,
            is_active=False,
            revision=1,
        )
        db.add_all([long_take, short_take])
        db.flush()
        db.add(
            m.OutputAssembly(
                session_id=branch["session_id"],
                generation_run_id=run.id,
                artifact_id=assembly_artifact.id,
                status="completed",
                settings_json={
                    "plan_revision_id": revision_id,
                    "duration_ms": 10000,
                    "resolved": {
                        "audio": audio_settings,
                        "output": {},
                        "assembly_algorithm": OUTPUT_ASSEMBLY_ALGORITHM_VERSION,
                    },
                    "takes": [
                        {
                            "segment_id": segment_id,
                            "take_id": long_take.id,
                            "artifact_id": long_artifact.id,
                            "duration_ms": 10000,
                        }
                    ],
                },
            )
        )
        db.flush()
        long_take_id = long_take.id
        short_take_id = short_take.id
        run_id = run.id
        review_speech_plan(
            db,
            branch["session_id"],
            revision_id=revision_id,
            content_signature=plan_signature(db, revision_id),
        )
    _attach_video_media(case, branch, monkeypatch, duration=6.0)
    _token_record, headers = _refresh_headers(case)
    before = _refresh_preview(
        case,
        headers,
        _refresh_body(case, branch, translated, outputs=["dub_video"]),
    )
    assert before.status_code == 409, before.get_json()
    assert before.get_json()["error"]["code"] == "video_tail_decision_required"
    with case.database.immediate_session() as db:
        case.services.generation.select_take_in_session(
            db, segment_id, short_take_id, segment_revision
        )
    with case.database.session() as db:
        assembly_row = db.scalar(
            select(m.OutputAssembly).where(m.OutputAssembly.generation_run_id == run_id)
        )
        assert assembly_row is not None and assembly_row.status == "completed"
        assert long_take_id != short_take_id
    after = _refresh_preview(
        case,
        headers,
        _refresh_body(case, branch, translated, outputs=["dub_video"]),
    )
    assert after.status_code == 201, after.get_json()


def test_storage_deferred_refresh_resumes_from_completed_inline_generation(case, monkeypatch):
    from pandrator.web.db.storage_admission import StoragePressure
    from pandrator.web.exports import workflow_output_assembly

    branch = case.branches[0]
    _revision_id, translated = reviewed_plan(case, branch, reviewed=True)
    _token_record, headers = _refresh_headers(case)
    preview_response = _refresh_preview(
        case,
        headers,
        _refresh_body(case, branch, translated, outputs=["dub_audio"]),
    )
    assert preview_response.status_code == 201, preview_response.get_json()
    operation = preview_response.get_json()
    started = _refresh_execute(case, headers, operation)
    assert started.status_code == 202, started.get_json()
    refresh_job = next(job for job in jobs(case) if job.kind == "outputs.refresh")

    original_reserve = workflow_output_assembly.reserve_output_space
    pressure = []

    def reserve_then_wait(*args, **kwargs):
        if not pressure:
            pressure.append(True)
            raise StoragePressure(
                label="assembly",
                estimated_bytes=100,
                free_bytes=0,
                reserved_bytes=0,
                headroom_bytes=0,
            )
        return original_reserve(*args, **kwargs)

    synthesized = []

    def synthesize(_text, _settings, **_options):
        from pydub import AudioSegment

        synthesized.append(True)
        return AudioSegment.silent(duration=20)

    worker = Worker(
        case.services.jobs,
        "storage-refresh-worker",
        case.services.workflow_handlers.handlers(),
    )
    with (
        patch.object(
            workflow_output_assembly, "reserve_output_space", side_effect=reserve_then_wait
        ),
        patch.object(
            case.services.workflow_handlers.tts_providers,
            "synthesize",
            side_effect=synthesize,
        ),
        patch.object(
            case.services.workflow_handlers.tts_providers,
            "synthesis_capabilities",
            return_value=TtsCapabilities(batch_synthesis=False, streaming_batch=False),
        ),
    ):
        assert worker.run_once()
        deferred = case.services.jobs.get(refresh_job.id)
        assert deferred.status == "queued"
        assert deferred.error_code == "storage_pressure"
        assert len(synthesized) == 1
        with case.database.session() as db:
            run = db.scalar(select(m.GenerationRun).where(m.GenerationRun.job_id == refresh_job.id))
            assert run is not None and run.status == "completed"
            assert (deferred.result_json or {}).get("refresh_generation_run_id") == run.id
        with case.database.immediate_session() as db:
            row = db.get(m.Job, refresh_job.id)
            row.available_at = m.utcnow() - timedelta(seconds=1)
        assert worker.run_once()
    finished = case.client.get(
        f"/api/v1/translation-project-operations/{operation['id']}",
        headers=headers,
    )
    assert finished.status_code == 200, finished.get_json()
    child = finished.get_json()["children"][0]
    assert child["state"] == "completed", child
    assert len(synthesized) == 1
    with case.database.session() as db:
        runs = list(
            db.scalars(select(m.GenerationRun).where(m.GenerationRun.job_id == refresh_job.id))
        )
        assert len(runs) == 1
        assemblies = list(
            db.scalars(
                select(m.OutputAssembly).where(
                    m.OutputAssembly.session_id == branch["session_id"],
                    m.OutputAssembly.job_id == refresh_job.id,
                )
            )
        )
        assert len(assemblies) == 1
        assert assemblies[0].status == "completed"
    assert case.services.jobs.get(refresh_job.id).status == "succeeded"


def test_refresh_dub_video_requires_a_video_target(case, monkeypatch):
    branch = case.branches[0]
    _revision_id, translated = reviewed_plan(case, branch, reviewed=True)
    with case.database.session() as db:
        record = db.get(m.SessionRecord, branch["session_id"])
        session_dir = case.services.paths.sessions / record.storage_key
    session_dir.mkdir(parents=True, exist_ok=True)
    audio_target = session_dir / "target.wav"
    audio_target.write_bytes(b"RIFF target audio")
    target_artifact = case.services.artifacts.register(
        audio_target,
        kind="audio",
        role="upload",
        session_id=branch["session_id"],
        metadata={"original_filename": "target.wav"},
    )
    asset = case.services.source_library.ensure_for_artifact(
        target_artifact.id, display_name="target.wav", kind="wav"
    )
    case.services.source_library.attach(branch["session_id"], asset.id, role="media")
    _token_record, headers = _refresh_headers(case)
    refused = _refresh_preview(
        case,
        headers,
        _refresh_body(case, branch, translated, outputs=["dub_video"]),
    )
    assert refused.status_code == 409, refused.get_json()
    error = refused.get_json()["error"]
    assert error["code"] == "video_target_required"
    assert "video" in error["message"].lower()


def test_refresh_dub_video_rejects_standalone_audio_as_video_output(case, monkeypatch):
    from pandrator.web.jobs.workflow_output_context import publish_output

    branch = case.branches[0]
    _revision_id, translated = reviewed_plan(case, branch, reviewed=True)
    _attach_video_media(case, branch, monkeypatch, duration=100.0)
    monkeypatch.setattr(
        "pandrator.logic.dubbing.audio_sync.media_has_audio_stream",
        lambda *args, **kwargs: True,
    )
    _token_record, headers = _refresh_headers(case)
    preview_response = _refresh_preview(
        case,
        headers,
        _refresh_body(case, branch, translated, outputs=["dub_video"]),
    )
    assert preview_response.status_code == 201, preview_response.get_json()
    operation = preview_response.get_json()
    assert _refresh_execute(case, headers, operation).status_code == 202

    def synthesize(_text, _settings, **_options):
        from pydub import AudioSegment

        return AudioSegment.silent(duration=20)

    def fake_audio_export(
        context,
        inputs,
        selection,
        *,
        output_dir,
        export_name,
        progress,
        cancel_event,
        **kwargs,
    ):
        lineage = kwargs.get("source_translation_lineage") or {}
        output_dir.mkdir(parents=True, exist_ok=True)
        destination = output_dir / f"{export_name}.wav"
        destination.write_bytes(b"standalone audio")
        progress(0.9, "Fake audio ready")
        return publish_output(
            context,
            destination,
            kind="audio",
            role="export_assembled_audio",
            session_id=inputs.session_id,
            parent_ids=[selection.dubbing_audio.id] if selection.dubbing_audio else [],
            settings=inputs.settings,
            metadata={
                "source_translation_artifact_id": lineage.get("artifact_id"),
                "source_translation_revision": lineage.get("revision"),
            },
        )

    worker = Worker(
        case.services.jobs,
        "refresh-video-output-worker",
        case.services.workflow_handlers.handlers(),
    )
    with (
        patch.object(
            case.services.workflow_handlers.tts_providers,
            "synthesize",
            side_effect=synthesize,
        ),
        patch.object(
            case.services.workflow_handlers.tts_providers,
            "synthesis_capabilities",
            return_value=TtsCapabilities(batch_synthesis=False, streaming_batch=False),
        ),
        patch(
            "pandrator.web.exports.workflow_export.render_video_export",
            side_effect=fake_audio_export,
        ),
    ):
        while worker.run_once():
            pass
    finished = case.client.get(
        f"/api/v1/translation-project-operations/{operation['id']}",
        headers=headers,
    )
    assert finished.status_code == 200, finished.get_json()
    child = finished.get_json()["children"][0]
    assert child["state"] == "failed", child
    assert child["error"] is not None
    assert "no video artifact" in child["error"]["message"]


def _attach_media_file(case, branch, *, filename, kind="mp4", content=b"fake media"):
    with case.database.session() as db:
        record = db.get(m.SessionRecord, branch["session_id"])
        session_dir = case.services.paths.sessions / record.storage_key
    session_dir.mkdir(parents=True, exist_ok=True)
    path = session_dir / filename
    path.write_bytes(content)
    artifact = case.services.artifacts.register(
        path,
        kind=kind,
        role="upload",
        session_id=branch["session_id"],
        metadata={"original_filename": filename},
    )
    asset = case.services.source_library.ensure_for_artifact(
        artifact.id, display_name=filename, kind=kind
    )
    case.services.source_library.attach(branch["session_id"], asset.id, role="media")
    return artifact


def test_refresh_dub_video_probes_both_media_stream_cases_before_synthesis(case, monkeypatch):
    from pandrator.web.exports import soundtrack_export
    from pandrator.web.jobs.workflow_output_context import publish_output

    branch = case.branches[0]
    _revision_id, translated = reviewed_plan(case, branch, reviewed=True)
    _attach_media_file(case, branch, filename="audio-only.mp4")
    streams = {"audio-only.mp4": False, "video.mp4": True}

    def probe(path, **_kwargs):
        name = Path(path).name
        has_video = streams.get(name, False)
        return {
            "has_video": has_video,
            "video_duration": 10.0 if has_video else None,
            "duration": 10.0,
            "fps": 25.0 if has_video else None,
        }

    monkeypatch.setattr(soundtrack_export, "probe_soundtrack_media", probe)
    _token_record, headers = _refresh_headers(case)
    refused = _refresh_preview(
        case,
        headers,
        _refresh_body(case, branch, translated, outputs=["dub_video"]),
    )
    assert refused.status_code == 409, refused.get_json()
    assert refused.get_json()["error"]["code"] == "video_target_required"
    assert "video" in refused.get_json()["error"]["message"].lower()

    video_artifact = _attach_media_file(case, branch, filename="video.mp4")
    allowed = _refresh_preview(
        case,
        headers,
        _refresh_body(case, branch, translated, outputs=["dub_video"]),
    )
    assert allowed.status_code == 201, allowed.get_json()
    operation = allowed.get_json()
    assert _refresh_execute(case, headers, operation).status_code == 202
    refresh_job = next(job for job in jobs(case) if job.kind == "outputs.refresh")
    assert refresh_job.payload_json["video_target"] == {
        "artifact_id": video_artifact.id,
        "content_hash": video_artifact.content_hash,
    }
    streams["video.mp4"] = False

    synthesized: list[str] = []

    def synthesize(_text, _settings, **_options):
        from pydub import AudioSegment

        synthesized.append("speech")
        return AudioSegment.silent(duration=20)

    def fake_video_export(
        context,
        inputs,
        selection,
        *,
        output_dir,
        export_name,
        progress,
        cancel_event,
        **kwargs,
    ):
        synthesized.append("render")
        output_dir.mkdir(parents=True, exist_ok=True)
        destination = output_dir / f"{export_name}.mp4"
        destination.write_bytes(b"fake video export")
        lineage = kwargs.get("source_translation_lineage") or {}
        progress(0.9, "Fake video ready")
        return publish_output(
            context,
            destination,
            kind="export",
            role="export",
            session_id=inputs.session_id,
            parent_ids=[selection.dubbing_audio.id] if selection.dubbing_audio else [],
            settings=inputs.settings,
            metadata={
                "audio_mode": selection.audio_mode,
                "source_translation_artifact_id": lineage.get("artifact_id"),
                "source_translation_revision": lineage.get("revision"),
            },
        )

    worker = Worker(
        case.services.jobs,
        "refresh-media-probe-worker",
        case.services.workflow_handlers.handlers(),
    )
    with (
        patch.object(
            case.services.workflow_handlers.tts_providers,
            "synthesize",
            side_effect=synthesize,
        ),
        patch.object(
            case.services.workflow_handlers.tts_providers,
            "synthesis_capabilities",
            return_value=TtsCapabilities(batch_synthesis=False, streaming_batch=False),
        ),
        patch(
            "pandrator.web.exports.workflow_export.render_video_export",
            side_effect=fake_video_export,
        ),
    ):
        while worker.run_once():
            pass
    assert synthesized == []
    with case.database.session() as db:
        failed = db.get(m.Job, refresh_job.id)
        assert failed.status == "failed"
        assert failed.error_code == "video_target_required"
        assert "video" in (failed.error_message or "").lower()


def test_refresh_video_tail_waits_for_a_scheduled_replacement_duration(case, monkeypatch):
    branch = case.branches[0]
    revision_id, translated = reviewed_plan(case, branch, reviewed=True)
    with case.database.session() as db:
        segment = db.scalar(
            select(m.GenerationSegment).where(m.GenerationSegment.plan_revision_id == revision_id)
        )
        assert segment is not None
        segment_id = segment.id
        record = db.get(m.SessionRecord, branch["session_id"])
        session_dir = case.services.paths.sessions / record.storage_key
        take_metadata = _reusable_take_metadata(case, db, branch, segment, duration_ms=10_000)
    session_dir.mkdir(parents=True, exist_ok=True)
    take_path = session_dir / "stale-replacement.wav"
    take_path.write_bytes(b"RIFF stale replacement take")
    take_artifact = case.services.artifacts.register(
        take_path,
        kind="audio",
        role="generation_take",
        session_id=branch["session_id"],
        metadata=take_metadata,
    )
    with case.database.immediate_session() as db:
        plan_blocks.block_by_id(db, segment_id).status = "completed"
        db.add(
            m.AudioTake(
                generation_segment_id=segment_id,
                artifact_id=take_artifact.id,
                kind="tts",
                status="completed",
                duration_ms=10_000,
                is_active=True,
                revision=1,
            )
        )
        review_speech_plan(
            db,
            branch["session_id"],
            revision_id=revision_id,
            content_signature=plan_signature(db, revision_id),
        )
    _attach_video_media(case, branch, monkeypatch, duration=6.0)
    _token_record, headers = _refresh_headers(case)
    body = _refresh_body(case, branch, translated, outputs=["dub_video"])
    refused = _refresh_preview(case, headers, body)
    assert refused.status_code == 409, refused.get_json()
    assert refused.get_json()["error"]["code"] == "video_tail_decision_required"
    set_settings(case, branch["session_id"], "tts", {"speed": 1.1})
    allowed = _refresh_preview(case, headers, body)
    assert allowed.status_code == 201, allowed.get_json()
    assert allowed.get_json()["children"][0]["preview"]["blocks_to_generate"] == 1


def test_refresh_video_tail_projection_batches_take_and_artifact_reads(case):
    from sqlalchemy import event

    from pandrator.web.languages.translation_refresh import _projected_assembly_duration_ms

    branch = case.branches[0]
    _voiceover_branch(case, branch)
    translated = artifact(case, branch)
    plan = case.services.generation.create_plan(
        branch["session_id"],
        source_revision_id=None,
        settings={
            "_source_artifact_id": translated.id,
            "_source_content_hash": translated.content_hash,
            "_prepared_for_review": True,
        },
        segments=[
            {
                "text": f"Line {index}.",
                "language": branch["target_language"],
                "silence_after_ms": 0,
            }
            for index in range(5)
        ],
    )
    revision_id = plan["active_revision_id"]
    with case.database.session() as db:
        segment_ids = [
            segment.id
            for segment in db.scalars(
                select(m.GenerationSegment)
                .where(m.GenerationSegment.plan_revision_id == revision_id)
                .order_by(m.GenerationSegment.ordinal)
            )
        ]
        record = db.get(m.SessionRecord, branch["session_id"])
        session_dir = case.services.paths.sessions / record.storage_key
        snapshot, _settings_hash = case.services.workspace_settings.resolve_in_session(
            db, branch["session_id"]
        )
    session_dir.mkdir(parents=True, exist_ok=True)
    artifact_ids = []
    for index in range(5):
        path = session_dir / f"batch-take-{index}.wav"
        path.write_bytes(b"RIFF batch take")
        artifact_ids.append(
            case.services.artifacts.register(
                path,
                kind="audio",
                role="generation_take",
                session_id=branch["session_id"],
                metadata={"duration_ms": 1_000},
            ).id
        )
    with case.database.immediate_session() as db:
        for segment_id, artifact_id in zip(segment_ids, artifact_ids, strict=True):
            plan_blocks.block_by_id(db, segment_id).status = "completed"
            db.add(
                m.AudioTake(
                    generation_segment_id=segment_id,
                    artifact_id=artifact_id,
                    kind="tts",
                    status="completed",
                    duration_ms=1_000,
                    is_active=True,
                    revision=1,
                )
            )
    counts = {"takes": 0, "artifacts": 0}

    def count_tables(_connection, _cursor, statement, _parameters, _context, _executemany):
        lowered = statement.lower()
        if "from audio_takes" in lowered:
            counts["takes"] += 1
        elif "from artifacts" in lowered:
            counts["artifacts"] += 1

    event.listen(case.database.engine, "before_cursor_execute", count_tables)
    try:
        with case.database.snapshot_session() as db:
            duration = _projected_assembly_duration_ms(
                db,
                branch["session_id"],
                revision_id,
                audio_settings=dict(snapshot.get("audio") or {}),
                tts_settings=dict(snapshot.get("tts") or {}),
            )
    finally:
        event.remove(case.database.engine, "before_cursor_execute", count_tables)
    assert duration == 5_000
    assert counts == {"takes": 1, "artifacts": 1}


def test_refresh_worker_reports_structured_hold_error_after_claim(case, monkeypatch):
    from pandrator.web.jobs.review_holds import create_hold

    branch = case.branches[0]
    _revision_id, translated = reviewed_plan(case, branch, reviewed=True)
    _token_record, headers = _refresh_headers(case)
    preview_response = _refresh_preview(
        case,
        headers,
        _refresh_body(case, branch, translated, outputs=["subtitles"]),
    )
    assert preview_response.status_code == 201, preview_response.get_json()
    operation = preview_response.get_json()
    assert _refresh_execute(case, headers, operation).status_code == 202
    refresh_job = next(job for job in jobs(case) if job.kind == "outputs.refresh")
    original_claim = case.services.jobs.claim
    claimed: list[str] = []

    def claim_then_hold(*args, **kwargs):
        job = original_claim(*args, **kwargs)
        if job is not None and job.id == refresh_job.id and not claimed:
            with case.database.immediate_session() as db:
                create_hold(
                    db,
                    branch["id"],
                    holder="iarf-network",
                    ref="subtitle.track-9:de",
                    label="Late worker hold",
                    expires_at=None,
                    attribution={
                        "actor": {
                            "user_id": case.principal.user_id,
                            "via": "token",
                            "token_id": None,
                        },
                        "on_behalf_of": None,
                        "note": "",
                    },
                    request_key="late-worker-hold-key",
                )
            claimed.append(job.id)
        return job

    monkeypatch.setattr(case.services.jobs, "claim", claim_then_hold)
    worker = Worker(
        case.services.jobs,
        "refresh-hold-after-claim-worker",
        case.services.workflow_handlers.handlers(),
    )
    assert worker.run_once()
    assert claimed == [refresh_job.id]
    with case.database.session() as db:
        failed = db.get(m.Job, refresh_job.id)
        assert failed.error_code == "review_hold_active"
        assert failed.result_json["holds"][0]["label"] == "Late worker hold"
    while worker.run_once():
        pass
    finished = case.client.get(
        f"/api/v1/translation-project-operations/{operation['id']}",
        headers=headers,
    )
    assert finished.status_code == 200, finished.get_json()
    child = finished.get_json()["children"][0]
    assert child["state"] == "failed", child
    assert child["error"]["code"] == "review_hold_active"
    assert child["error"]["details"]["holds"][0]["label"] == "Late worker hold"
    assert child["holds"][0]["label"] == "Late worker hold"


def test_refresh_resume_rejects_settings_changed_after_completed_generation(case, monkeypatch):
    from pandrator.web.db.storage_admission import StoragePressure
    from pandrator.web.exports import workflow_output_assembly
    from pandrator.web.jobs.workflow_output_context import publish_output

    branch = case.branches[0]
    _revision_id, translated = reviewed_plan(case, branch, reviewed=True)
    _attach_video_media(case, branch, monkeypatch, duration=100.0)
    _token_record, headers = _refresh_headers(case)
    preview_response = _refresh_preview(
        case,
        headers,
        _refresh_body(case, branch, translated, outputs=["dub_video"]),
    )
    assert preview_response.status_code == 201, preview_response.get_json()
    operation = preview_response.get_json()
    assert _refresh_execute(case, headers, operation).status_code == 202
    refresh_job = next(job for job in jobs(case) if job.kind == "outputs.refresh")
    original_reserve = workflow_output_assembly.reserve_output_space
    pressure: list[bool] = []

    def reserve_then_wait(*args, **kwargs):
        if not pressure:
            pressure.append(True)
            raise StoragePressure(
                label="assembly",
                estimated_bytes=100,
                free_bytes=0,
                reserved_bytes=0,
                headroom_bytes=0,
            )
        return original_reserve(*args, **kwargs)

    synthesized: list[str] = []
    rendered: list[str] = []

    def synthesize(_text, _settings, **_options):
        from pydub import AudioSegment

        synthesized.append("speech")
        return AudioSegment.silent(duration=20)

    def fake_video_export(
        context,
        inputs,
        selection,
        *,
        output_dir,
        export_name,
        progress,
        cancel_event,
        **kwargs,
    ):
        rendered.append("video")
        output_dir.mkdir(parents=True, exist_ok=True)
        destination = output_dir / f"{export_name}.mp4"
        destination.write_bytes(b"fake video export")
        lineage = kwargs.get("source_translation_lineage") or {}
        progress(0.9, "Fake video ready")
        return publish_output(
            context,
            destination,
            kind="export",
            role="export",
            session_id=inputs.session_id,
            parent_ids=[selection.dubbing_audio.id] if selection.dubbing_audio else [],
            settings=inputs.settings,
            metadata={
                "audio_mode": selection.audio_mode,
                "source_translation_artifact_id": lineage.get("artifact_id"),
                "source_translation_revision": lineage.get("revision"),
            },
        )

    worker = Worker(
        case.services.jobs,
        "refresh-settings-drift-worker",
        case.services.workflow_handlers.handlers(),
    )
    with (
        patch.object(
            workflow_output_assembly,
            "reserve_output_space",
            side_effect=reserve_then_wait,
        ),
        patch.object(
            case.services.workflow_handlers.tts_providers,
            "synthesize",
            side_effect=synthesize,
        ),
        patch.object(
            case.services.workflow_handlers.tts_providers,
            "synthesis_capabilities",
            return_value=TtsCapabilities(batch_synthesis=False, streaming_batch=False),
        ),
    ):
        assert worker.run_once()
        deferred = case.services.jobs.get(refresh_job.id)
        assert deferred.status == "queued", deferred.error_message
        assert deferred.error_code == "storage_pressure"
        assert synthesized == ["speech"]
    set_settings(
        case,
        branch["session_id"],
        "output",
        {"video_tail_extension_policy": "extend"},
    )
    with case.database.immediate_session() as db:
        row = db.get(m.Job, refresh_job.id)
        row.available_at = m.utcnow() - timedelta(seconds=1)
    with (
        patch.object(
            case.services.workflow_handlers.tts_providers,
            "synthesize",
            side_effect=synthesize,
        ),
        patch.object(
            case.services.workflow_handlers.tts_providers,
            "synthesis_capabilities",
            return_value=TtsCapabilities(batch_synthesis=False, streaming_batch=False),
        ),
        patch(
            "pandrator.web.exports.workflow_export.render_video_export",
            side_effect=fake_video_export,
        ),
    ):
        while worker.run_once():
            pass
    assert rendered == []
    assert synthesized == ["speech"]
    finished = case.client.get(
        f"/api/v1/translation-project-operations/{operation['id']}",
        headers=headers,
    )
    assert finished.status_code == 200, finished.get_json()
    child = finished.get_json()["children"][0]
    assert child["state"] == "failed", child
    assert "settings" in (child["error"]["message"] or "").lower()


@pytest.mark.parametrize("pressure_call", [1, 2])
def test_refresh_resume_reuses_published_video_and_retries_subtitles(
    case, monkeypatch, pressure_call
):
    from pandrator.web.db.storage_admission import StoragePressure
    from pandrator.web.exports import workflow_export
    from pandrator.web.jobs.output_storage import reserve_output_space
    from pandrator.web.jobs.workflow_output_context import publish_output

    branch = case.branches[0]
    _revision_id, translated = reviewed_plan(case, branch, reviewed=True)
    _attach_video_media(case, branch, monkeypatch, duration=100.0)
    _token_record, headers = _refresh_headers(case)
    preview_response = _refresh_preview(
        case,
        headers,
        _refresh_body(case, branch, translated, outputs=["dub_video", "subtitles"]),
    )
    assert preview_response.status_code == 201, preview_response.get_json()
    operation = preview_response.get_json()
    assert _refresh_execute(case, headers, operation).status_code == 202
    refresh_job = next(job for job in jobs(case) if job.kind == "outputs.refresh")
    caption_calls: list[int] = []
    pressure: list[bool] = []

    def reserve_then_wait(
        context, destination, estimated_bytes, *, label="output", preserve_existing=False
    ):
        if label == "captions":
            caption_calls.append(1)
            if len(caption_calls) == pressure_call and not pressure:
                pressure.append(True)
                raise StoragePressure(
                    label="captions",
                    estimated_bytes=estimated_bytes,
                    free_bytes=0,
                    reserved_bytes=0,
                    headroom_bytes=0,
                )
        return reserve_output_space(
            context,
            destination,
            estimated_bytes,
            label=label,
            preserve_existing=preserve_existing,
        )

    rendered: list[str] = []
    synthesized: list[str] = []

    def synthesize(_text, _settings, **_options):
        from pydub import AudioSegment

        synthesized.append("speech")
        return AudioSegment.silent(duration=20)

    def fake_video_export(
        context,
        inputs,
        selection,
        *,
        output_dir,
        export_name,
        progress,
        cancel_event,
        **kwargs,
    ):
        rendered.append("video")
        output_dir.mkdir(parents=True, exist_ok=True)
        destination = output_dir / f"{export_name}.mp4"
        destination.write_bytes(b"fake video export")
        lineage = kwargs.get("source_translation_lineage") or {}
        progress(0.9, "Fake video ready")
        return publish_output(
            context,
            destination,
            kind="export",
            role="export",
            session_id=inputs.session_id,
            parent_ids=[selection.dubbing_audio.id] if selection.dubbing_audio else [],
            settings=inputs.settings,
            metadata={
                "audio_mode": selection.audio_mode,
                "source_translation_artifact_id": lineage.get("artifact_id"),
                "source_translation_revision": lineage.get("revision"),
            },
        )

    worker = Worker(
        case.services.jobs,
        "refresh-export-receipt-worker",
        case.services.workflow_handlers.handlers(),
    )
    with (
        patch.object(workflow_export, "reserve_output_space", side_effect=reserve_then_wait),
        patch.object(
            case.services.workflow_handlers.tts_providers,
            "synthesize",
            side_effect=synthesize,
        ),
        patch.object(
            case.services.workflow_handlers.tts_providers,
            "synthesis_capabilities",
            return_value=TtsCapabilities(batch_synthesis=False, streaming_batch=False),
        ),
        patch(
            "pandrator.web.exports.workflow_export.render_video_export",
            side_effect=fake_video_export,
        ),
    ):
        assert worker.run_once()
        deferred = case.services.jobs.get(refresh_job.id)
        assert deferred.status == "queued"
        assert deferred.error_code == "storage_pressure"
        assert rendered == ([] if pressure_call == 1 else ["video"])
    with case.database.session() as db:
        video_artifacts = list(
            db.scalars(
                select(m.Artifact).where(
                    m.Artifact.session_id == branch["session_id"],
                    m.Artifact.role == "export",
                    m.Artifact.state == "current",
                )
            )
        )
        assert len(video_artifacts) == (0 if pressure_call == 1 else 1)
    with case.database.immediate_session() as db:
        row = db.get(m.Job, refresh_job.id)
        row.available_at = m.utcnow() - timedelta(seconds=1)
    with (
        patch.object(workflow_export, "reserve_output_space", side_effect=reserve_then_wait),
        patch.object(
            case.services.workflow_handlers.tts_providers,
            "synthesize",
            side_effect=synthesize,
        ),
        patch.object(
            case.services.workflow_handlers.tts_providers,
            "synthesis_capabilities",
            return_value=TtsCapabilities(batch_synthesis=False, streaming_batch=False),
        ),
        patch(
            "pandrator.web.exports.workflow_export.render_video_export",
            side_effect=fake_video_export,
        ),
    ):
        while worker.run_once():
            pass
    assert rendered == ["video"]
    assert synthesized == ["speech"]
    finished = case.client.get(
        f"/api/v1/translation-project-operations/{operation['id']}",
        headers=headers,
    )
    assert finished.status_code == 200, finished.get_json()
    child = finished.get_json()["children"][0]
    assert child["state"] == "completed", child
    with case.database.session() as db:
        video_artifacts = list(
            db.scalars(
                select(m.Artifact).where(
                    m.Artifact.session_id == branch["session_id"],
                    m.Artifact.role == "export",
                    m.Artifact.state == "current",
                )
            )
        )
        subtitle_artifacts = list(
            db.scalars(
                select(m.Artifact).where(
                    m.Artifact.session_id == branch["session_id"],
                    m.Artifact.role.like("export_subtitle_%"),
                    m.Artifact.state == "current",
                )
            )
        )
        assert len(video_artifacts) == 1
        assert len(subtitle_artifacts) == 1


def test_inline_staging_requires_the_live_parent_lease(case):
    from pandrator.web.db.job_execution import current_job_lease

    branch = case.branches[0]
    revision_id, _translated = reviewed_plan(case, branch, reviewed=True)
    queue = case.services.jobs
    parent = queue.enqueue(
        "outputs.refresh",
        {
            "session_id": branch["session_id"],
            "override_hold_ids": [],
            "override_note": "",
        },
        session_id=branch["session_id"],
    )
    claimed = queue.claim("inline-parent-worker")
    assert claimed is not None and claimed.id == parent.id
    owner_id = claimed.lease_owner
    generation = claimed.lease_generation
    generation_service = case.services.generation
    prepared = generation_service.prepare_start(
        branch["session_id"],
        speech_plan_revision_id=revision_id,
        stale_only=True,
    )
    prepared_assembly = assemblies_of(generation_service).prepare(branch["session_id"])
    token = current_job_lease.set(
        {
            "job_id": parent.id,
            "owner_id": owner_id,
            "lease_generation": generation,
        }
    )
    try:
        with execution_actor_scope(None):
            with case.database.immediate_session() as db:
                row = db.get(m.Job, parent.id)
                row.status = "failed"
                row.error_code = "parent_failed"
                row.error_message = "The parent refresh failed."
                row.lease_owner = None
                row.lease_expires_at = None
            with pytest.raises(RevisionConflict):
                with case.database.immediate_session() as db:
                    generation_service.start_in_session(
                        db,
                        branch["session_id"],
                        prepared=prepared,
                        existing_job_id=parent.id,
                    )
            with pytest.raises(RevisionConflict):
                with case.database.immediate_session() as db:
                    assemblies_of(generation_service).create_in_session(
                        db,
                        branch["session_id"],
                        prepared=prepared_assembly,
                        existing_job_id=parent.id,
                    )
            with case.database.immediate_session() as db:
                row = db.get(m.Job, parent.id)
                row.status = "running"
                row.lease_owner = "another-worker"
                row.lease_expires_at = m.utcnow() + timedelta(minutes=5)
            with pytest.raises(RevisionConflict):
                with case.database.immediate_session() as db:
                    generation_service.start_in_session(
                        db,
                        branch["session_id"],
                        prepared=prepared,
                        existing_job_id=parent.id,
                    )
            with case.database.immediate_session() as db:
                row = db.get(m.Job, parent.id)
                row.lease_owner = owner_id
                row.lease_generation = generation + 1
            with pytest.raises(RevisionConflict):
                with case.database.immediate_session() as db:
                    generation_service.start_in_session(
                        db,
                        branch["session_id"],
                        prepared=prepared,
                        existing_job_id=parent.id,
                    )
    finally:
        current_job_lease.reset(token)
        generation_service.cleanup_prepared_start(prepared)
    with case.database.session() as db:
        assert (
            db.scalar(
                select(func.count())
                .select_from(m.GenerationRun)
                .where(m.GenerationRun.job_id == parent.id)
            )
            == 0
        )
        assert (
            db.scalar(
                select(func.count())
                .select_from(m.OutputAssembly)
                .where(m.OutputAssembly.job_id == parent.id)
            )
            == 0
        )


def _receipt_stamp_setup(case):
    branch = case.branches[0]
    _revision_id, translated = reviewed_plan(case, branch, reviewed=True)
    with case.database.session() as db:
        record = db.get(m.SessionRecord, branch["session_id"])
    directory = case.services.paths.sessions / record.storage_key
    path = case.services.artifacts.next_available_path(directory / "published.srt")
    path.write_text("1\n00:00:00,000 --> 00:00:01,000\nDone.\n", encoding="utf-8")
    published = case.services.artifacts.register(
        path,
        kind="export",
        role="export",
        session_id=branch["session_id"],
        metadata={"source_translation_artifact_id": translated.id},
    )
    queue = case.services.jobs
    job = queue.enqueue(
        "outputs.refresh",
        {"session_id": branch["session_id"]},
        session_id=branch["session_id"],
    )
    claimed = queue.claim("receipt-worker")
    assert claimed is not None and claimed.id == job.id
    return SimpleNamespace(
        branch=branch,
        translated=translated,
        published=published,
        job=job,
        claimed=claimed,
        handler=SimpleNamespace(database=case.database),
    )


def test_refresh_execute_probes_video_target_before_writer_transaction(case, monkeypatch):
    from pandrator.web.exports import soundtrack_export

    branch = case.branches[0]
    _revision_id, translated = reviewed_plan(case, branch, reviewed=True)
    _attach_media_file(case, branch, filename="video.mp4")
    writer_free: list[bool] = []
    executing = {"active": False}

    def probe(path, **_kwargs):
        if executing["active"]:
            connection = sqlite3.connect(case.database.path, timeout=0)
            try:
                connection.execute("BEGIN IMMEDIATE")
                writer_free.append(True)
                connection.execute("ROLLBACK")
            except sqlite3.OperationalError:
                writer_free.append(False)
            finally:
                connection.close()
            _attach_media_file(case, branch, filename="video2.mp4", content=b"other media")
        return {
            "has_video": True,
            "video_duration": 100.0,
            "duration": 100.0,
            "fps": 25.0,
        }

    monkeypatch.setattr(soundtrack_export, "probe_soundtrack_media", probe)
    _token_record, headers = _refresh_headers(case)
    preview = _refresh_preview(
        case,
        headers,
        _refresh_body(case, branch, translated, outputs=["dub_video"]),
    )
    assert preview.status_code == 201, preview.get_json()
    executing["active"] = True
    executed = _refresh_execute(case, headers, preview.get_json())
    assert executed.status_code == 202, executed.get_json()
    assert writer_free and all(writer_free), writer_free
    child = executed.get_json()["children"][0]
    assert child["state"] == "blocked", child
    assert "video" in child["reason"].lower(), child


def _edit_global_output_audio_mode(case, session_id, mode):
    from pandrator.web.ownership.settings_identity import settings_workspace_id

    with case.database.immediate_session() as db:
        workspace_id = settings_workspace_id(db, session_id=session_id)
        row = db.get(m.WorkspaceSetting, (workspace_id, "defaults.output"))
        if row is None:
            db.add(
                m.WorkspaceSetting(
                    workspace_id=workspace_id,
                    key="defaults.output",
                    value_json={"audio_mode": mode},
                    revision=1,
                )
            )
        else:
            row.value_json = {**(row.value_json or {}), "audio_mode": mode}
            row.revision += 1
            row.updated_at = m.utcnow()


def test_refresh_preview_captures_settings_from_one_snapshot(case, monkeypatch):
    from pandrator.web.languages.translation_refresh import refresh_settings_fingerprint
    from pandrator.web.settings.workspace_settings import WorkspaceSettingsService

    branch = case.branches[0]
    _revision_id, translated = reviewed_plan(case, branch, reviewed=True)
    _edit_global_output_audio_mode(case, branch["session_id"], "dubbing_only")
    with case.database.snapshot_session() as db:
        expected_fingerprint = refresh_settings_fingerprint(
            case.services.workspace_settings, db, branch["session_id"]
        )
    original_resolve = WorkspaceSettingsService.resolve_in_session
    edited: list[bool] = []

    def resolve_then_edit(self, session, session_id, *args, **kwargs):
        result = original_resolve(self, session, session_id, *args, **kwargs)
        if session_id == branch["session_id"]:
            edited.append(True)
            # The branch guard resolves settings first; the capture's own
            # resolve is the second one, and the edit lands right after it.
            if len(edited) == 2:
                _edit_global_output_audio_mode(case, session_id, "mixed")
        return result

    monkeypatch.setattr(WorkspaceSettingsService, "resolve_in_session", resolve_then_edit)
    _token_record, headers = _refresh_headers(case)
    preview = _refresh_preview(case, headers, _refresh_body(case, branch, translated))
    assert preview.status_code == 201, preview.get_json()
    assert len(edited) >= 2
    operation = preview.get_json()
    assert operation["children"][0]["preview"]["audio_mode"] == "dubbing_only"
    with case.database.session() as db:
        stored = db.get(m.TranslationProjectOperation, operation["id"])
        capture = stored.preview_json["captures"][branch["id"]]["refresh"]
        assert capture["settings_fingerprint"] == expected_fingerprint


def test_refresh_export_receipt_requires_live_lease(case):
    from pandrator.web.db.job_execution import current_job_lease
    from pandrator.web.languages.translation_refresh import _stamp_refresh_export_outputs

    setup = _receipt_stamp_setup(case)
    token = current_job_lease.set(
        {
            "job_id": setup.job.id,
            "owner_id": setup.claimed.lease_owner,
            "lease_generation": setup.claimed.lease_generation,
        }
    )
    call = {
        "job_id": setup.job.id,
        "kind": "subtitles",
        "artifact_ids": [setup.published.id],
        "branch_id": setup.branch["id"],
        "translation_id": setup.translated.id,
        "translation_revision": None,
        "operation_id": "operation-1",
        "session_id": setup.branch["session_id"],
    }
    try:
        with case.database.immediate_session() as db:
            row = db.get(m.Job, setup.job.id)
            row.lease_generation += 1
        with pytest.raises(RevisionConflict):
            _stamp_refresh_export_outputs(setup.handler, **call)
        with case.database.session() as db:
            artifact_row = db.get(m.Artifact, setup.published.id)
            assert "operation_id" not in (artifact_row.metadata_json or {})
            job_row = db.get(m.Job, setup.job.id)
            assert "refresh_export_receipts" not in (job_row.result_json or {})
        with case.database.immediate_session() as db:
            row = db.get(m.Job, setup.job.id)
            row.lease_generation -= 1
        assert _stamp_refresh_export_outputs(setup.handler, **call) == [setup.published.id]
        with case.database.session() as db:
            artifact_row = db.get(m.Artifact, setup.published.id)
            assert artifact_row.metadata_json["operation_id"] == "operation-1"
            job_row = db.get(m.Job, setup.job.id)
            assert job_row.result_json["refresh_export_receipts"] == {
                "subtitles": [setup.published.id]
            }
    finally:
        current_job_lease.reset(token)


def test_refresh_export_receipt_requires_current_artifact(case):
    from pandrator.web.db.job_execution import current_job_lease
    from pandrator.web.languages.translation_refresh import _stamp_refresh_export_outputs

    setup = _receipt_stamp_setup(case)
    token = current_job_lease.set(
        {
            "job_id": setup.job.id,
            "owner_id": setup.claimed.lease_owner,
            "lease_generation": setup.claimed.lease_generation,
        }
    )
    try:
        with case.database.immediate_session() as db:
            row = db.get(m.Artifact, setup.published.id)
            row.state = "deleted"
        with pytest.raises(RevisionConflict):
            _stamp_refresh_export_outputs(
                setup.handler,
                job_id=setup.job.id,
                kind="subtitles",
                artifact_ids=[setup.published.id],
                branch_id=setup.branch["id"],
                translation_id=setup.translated.id,
                translation_revision=None,
                operation_id="operation-1",
                session_id=setup.branch["session_id"],
            )
        with case.database.session() as db:
            artifact_row = db.get(m.Artifact, setup.published.id)
            assert "operation_id" not in (artifact_row.metadata_json or {})
            job_row = db.get(m.Job, setup.job.id)
            assert "refresh_export_receipts" not in (job_row.result_json or {})
    finally:
        current_job_lease.reset(token)


def _refresh_worker(case, name):
    return Worker(
        case.services.jobs,
        name,
        case.services.workflow_handlers.handlers(),
    )


def _silent_speech(calls):
    def synthesize(_text, _settings, **_options):
        from pydub import AudioSegment

        calls.append("speech")
        return AudioSegment.silent(duration=20)

    return synthesize


def test_refresh_assembly_uses_validated_settings_snapshot(case, monkeypatch):
    from pandrator.web.exports.output_assembly import OutputAssemblyService

    branch = case.branches[0]
    _revision_id, translated = reviewed_plan(case, branch, reviewed=True)
    _token_record, headers = _refresh_headers(case)
    preview = _refresh_preview(
        case,
        headers,
        _refresh_body(case, branch, translated, outputs=["dub_audio"]),
    )
    assert preview.status_code == 201, preview.get_json()
    assert _refresh_execute(case, headers, preview.get_json()).status_code == 202
    refresh_job = next(job for job in jobs(case) if job.kind == "outputs.refresh")
    original_prepare = OutputAssemblyService.prepare
    edited: list[bool] = []

    def edit_then_prepare(self, *args, **kwargs):
        if not edited:
            edited.append(True)
            set_settings(
                case,
                branch["session_id"],
                "output",
                {"language": "de"},
            )
        return original_prepare(self, *args, **kwargs)

    monkeypatch.setattr(OutputAssemblyService, "prepare", edit_then_prepare)
    synthesized: list[str] = []
    worker = _refresh_worker(case, "refresh-assembly-snapshot-worker")
    with (
        patch.object(
            case.services.workflow_handlers.tts_providers,
            "synthesize",
            side_effect=_silent_speech(synthesized),
        ),
        patch.object(
            case.services.workflow_handlers.tts_providers,
            "synthesis_capabilities",
            return_value=TtsCapabilities(batch_synthesis=False, streaming_batch=False),
        ),
    ):
        while worker.run_once():
            pass
    assert edited == [True]
    assert synthesized == ["speech"]
    assert (
        case.services.workspace_settings.get(branch["session_id"], "output")["effective"][
            "language"
        ]
        == "de"
    )
    with case.database.session() as db:
        job_row = db.get(m.Job, refresh_job.id)
        assert job_row.status == "succeeded", job_row.error_message
        assembly = db.scalar(
            select(m.OutputAssembly)
            .where(m.OutputAssembly.job_id == refresh_job.id)
            .order_by(m.OutputAssembly.created_at.desc())
        )
        assert assembly is not None
        assert assembly.settings_json["resolved"]["output"]["language"] == "ja"


def test_refresh_export_uses_validated_settings_snapshot(case, monkeypatch):
    from pandrator.web.jobs.workflow_output_context import publish_output
    from pandrator.web.workflow.workflows import WorkflowService

    branch = case.branches[0]
    _revision_id, translated = reviewed_plan(case, branch, reviewed=True)
    _attach_video_media(case, branch, monkeypatch, duration=100.0)
    _token_record, headers = _refresh_headers(case)
    preview = _refresh_preview(
        case,
        headers,
        _refresh_body(case, branch, translated, outputs=["dub_video"]),
    )
    assert preview.status_code == 201, preview.get_json()
    assert _refresh_execute(case, headers, preview.get_json()).status_code == 202
    refresh_job = next(job for job in jobs(case) if job.kind == "outputs.refresh")
    original_resolve = WorkflowService.resolve_stage
    edited: list[bool] = []
    resolved_payloads: list[dict] = []

    def edit_then_resolve(self, *args, **kwargs):
        if not edited:
            edited.append(True)
            set_settings(
                case,
                branch["session_id"],
                "output",
                {"language": "de"},
            )
            # A subtitle limit set on the session after the refresh captured
            # its settings is neither used nor reported as the export's source.
            set_settings(
                case,
                branch["session_id"],
                "subtitles",
                {"max_cps": 15.0},
            )
        resolved = original_resolve(self, *args, **kwargs)
        resolved_payloads.append(dict(resolved.payload))
        return resolved

    monkeypatch.setattr(WorkflowService, "resolve_stage", edit_then_resolve)
    synthesized: list[str] = []
    captured_settings: list[dict] = []

    def fake_video_export(
        context,
        inputs,
        selection,
        *,
        output_dir,
        export_name,
        progress,
        cancel_event,
        **kwargs,
    ):
        captured_settings.append(dict(inputs.settings))
        output_dir.mkdir(parents=True, exist_ok=True)
        destination = output_dir / f"{export_name}.mp4"
        destination.write_bytes(b"fake video export")
        lineage = kwargs.get("source_translation_lineage") or {}
        progress(0.9, "Fake video ready")
        return publish_output(
            context,
            destination,
            kind="export",
            role="export",
            session_id=inputs.session_id,
            parent_ids=[selection.dubbing_audio.id] if selection.dubbing_audio else [],
            settings=inputs.settings,
            metadata={
                "audio_mode": selection.audio_mode,
                "source_translation_artifact_id": lineage.get("artifact_id"),
                "source_translation_revision": lineage.get("revision"),
            },
        )

    worker = _refresh_worker(case, "refresh-export-snapshot-worker")
    with (
        patch.object(
            case.services.workflow_handlers.tts_providers,
            "synthesize",
            side_effect=_silent_speech(synthesized),
        ),
        patch.object(
            case.services.workflow_handlers.tts_providers,
            "synthesis_capabilities",
            return_value=TtsCapabilities(batch_synthesis=False, streaming_batch=False),
        ),
        patch(
            "pandrator.web.exports.workflow_export.render_video_export",
            side_effect=fake_video_export,
        ),
    ):
        while worker.run_once():
            pass
    assert edited == [True]
    assert synthesized == ["speech"]
    assert captured_settings
    assert captured_settings[0].get("language") == "ja"
    assert captured_settings[0].get("subtitle_max_cps") != 15.0
    assert resolved_payloads
    max_cps = resolved_payloads[0]["subtitle_settings_provenance"]["fields"]["max_cps"]
    assert max_cps["origin"] != "session_override"
    assert max_cps["supplied"] != 15.0
    with case.database.session() as db:
        job_row = db.get(m.Job, refresh_job.id)
        assert job_row.status == "succeeded", job_row.error_message


def test_stage_snapshot_merges_overrides_like_live_resolution():
    from pandrator.web.settings.settings_policy import stable_hash
    from pandrator.web.workflow.workflow_resolution import stage_settings_from_snapshot

    snapshot = {
        "output": {"format": "mp3", "bitrate": "192k"},
        "source_cleaning": {"phase_max_iterations": {"first": 2, "second": 3}},
    }
    resolved, settings_hash = stage_settings_from_snapshot(
        snapshot,
        ["output", "source_cleaning"],
        {
            "output": {"format": "wav"},
            "source_cleaning": {"phase_max_iterations": {"second": 5}},
        },
    )
    assert resolved == {
        "output": {"format": "wav", "bitrate": "192k"},
        "source_cleaning": {"phase_max_iterations": {"first": 2, "second": 5}},
    }
    assert settings_hash == stable_hash(resolved)
    assert snapshot["source_cleaning"]["phase_max_iterations"]["second"] == 3


def test_generate_preview_counts_missing_blocks_and_all_mode_rebuilds(case):
    from pandrator.web.cast import plan_blocks

    branch = case.branches[0]
    revision_id, _translated = reviewed_plan(case, branch, reviewed=True)
    with case.database.session() as db:
        segment = db.scalar(
            select(m.GenerationSegment).where(m.GenerationSegment.plan_revision_id == revision_id)
        )
        assert segment is not None
        segment_id = segment.id
        record = db.get(m.SessionRecord, branch["session_id"])
        session_dir = case.services.paths.sessions / record.storage_key
        take_metadata = _reusable_take_metadata(case, db, branch, segment, duration_ms=5_000)
    session_dir.mkdir(parents=True, exist_ok=True)
    take_path = session_dir / "existing-take.wav"
    take_path.write_bytes(b"RIFF existing take")
    take_artifact = case.services.artifacts.register(
        take_path,
        kind="audio",
        role="generation_take",
        session_id=branch["session_id"],
        metadata=take_metadata,
    )
    with case.database.immediate_session() as db:
        plan_blocks.block_by_id(db, segment_id).status = "completed"
        db.add(
            m.AudioTake(
                generation_segment_id=segment_id,
                artifact_id=take_artifact.id,
                kind="tts",
                status="completed",
                duration_ms=5_000,
                is_active=True,
                revision=1,
            )
        )

    with patch.object(
        case.services.generation, "prepare_start", side_effect=AssertionError("No provider call")
    ):
        finished = preview(case, "generate", branches=[branch], key="generate-finished")
        assert finished["eligible_count"] == 0
        assert finished["children"][0]["state"] == "existing"
        assert finished["children"][0]["preview"]["blocks_total"] == 1
        assert finished["children"][0]["preview"]["blocks_to_generate"] == 0
        assert (
            execute(case, finished, key="generate-finished-execute")["children"][0]["state"]
            == "existing"
        )
    assert jobs(case) == []

    all_again = preview(case, "generate", branches=[branch], mode="all", key="generate-all")
    assert all_again["eligible_count"] == 1
    assert all_again["children"][0]["preview"]["mode"] == "all"
    assert all_again["children"][0]["preview"]["blocks_to_generate"] == 1
    assert all_again["children"][0]["preview"]["blocks_total"] == 1

    # Trying a failed run again keeps "everything", and with it the finished recording.
    started = execute(case, all_again, key="generate-all-execute")
    with case.database.immediate_session() as db:
        child = started["children"][0]
        db.get(m.Job, child["job_id"]).status = "failed"
        db.get(m.GenerationRun, child["generation_run_id"]).status = "failed"
    again = case.operations.retry_preview(
        all_again["id"],
        principal=case.principal,
        target_identity=case.target,
        expected_project_revision=case.project["revision"],
        idempotency_key="generate-all-retry",
    )
    assert again["children"][0]["preview"]["mode"] == "all"
    assert again["children"][0]["preview"]["blocks_to_generate"] == 1


def test_a_recording_removed_after_the_look_is_noticed_at_the_start(case):
    branch = case.branches[0]
    revision_id, _translation = reviewed_plan(case, branch, reviewed=True)
    finished = preview(case, "generate", branches=[branch], key="removed-later")
    with case.database.immediate_session() as db:
        row = db.get(m.TranslationProjectOperation, finished["id"])
        children = [dict(child) for child in row.children_json]
        children[0].update(state="existing", eligible=False)
        row.children_json = children
    with patch.object(
        case.services.generation,
        "preview_selection",
        return_value={"generate_count": 1, "total_count": 1, "selection_hash": "later"},
    ) as looked:
        result = execute(case, finished, key="removed-later-execute")
    looked.assert_called_once_with(
        branch["session_id"], speech_plan_revision_id=revision_id, stale_only=True
    )
    assert result["children"][0]["state"] == "blocked"
    assert "Look again" in result["children"][0]["reason"]
    assert jobs(case) == []


def test_preview_storage_keeps_hashes_once_and_refuses_old_previews(case):
    branch = case.branches[0]
    reviewed_plan(case, branch, reviewed=True)
    operation = preview(case, "generate", branches=[branch], key="compact-preview")
    child = operation["children"][0]
    assert child["preview"]["blocks_to_generate"] == 1
    with case.database.session() as db:
        row = db.get(m.TranslationProjectOperation, operation["id"])
        stored = row.preview_json
        assert stored["capture_version"] == 2
        assert "children" not in stored
        assert all("preview" not in item for item in row.children_json)
        capture = stored["captures"][branch["id"]]
        assert "prepared" not in capture
        assert "generation_guard" in capture
        assert "snapshot_guard" in capture["generation_guard"]
        assert len(json.dumps(stored).encode("utf-8")) < 20_000
        # Simulate an operation preview stored before the compact contract.
        row.preview_json = {**stored, "capture_version": 1}
    from pandrator.web.languages.project_operations import ProjectOperationError

    with pytest.raises(ProjectOperationError, match="Make a new preview"):
        execute(case, operation, key="compact-preview-execute")

    with case.database.immediate_session() as db:
        row = db.get(m.TranslationProjectOperation, operation["id"])
        row.expires_at = m.utcnow() - timedelta(seconds=1)
    preview(case, "generate", branches=[branch], key="compact-preview-next")
    with case.database.session() as db:
        assert db.get(m.TranslationProjectOperation, operation["id"]) is None


@pytest.mark.parametrize("section", ["tts", "stt"])
def test_stage_snapshot_refuses_provider_overrides(section):
    from pandrator.web.workflow.workflow_resolution import stage_settings_from_snapshot

    with pytest.raises(ValueError, match="provider"):
        stage_settings_from_snapshot(
            {section: {"provider": "a"}}, [section], {section: {"provider": "b"}}
        )


def test_refreshing_only_subtitles_makes_no_speech_and_no_assembly(case):
    branch = case.branches[0]
    _revision_id, translated = reviewed_plan(case, branch, reviewed=True)
    _token_record, headers = _refresh_headers(case)
    looked = _refresh_preview(
        case, headers, _refresh_body(case, branch, translated, outputs=["subtitles"])
    )
    assert looked.status_code == 201, looked.get_json()
    operation = looked.get_json()
    shown = operation["children"][0]["preview"]
    assert (shown["blocks_total"], shown["blocks_to_generate"]) == (1, 0)
    assert shown["estimate"] is None
    # No text leaves the computer, so there is nothing to agree to.
    assert shown["external_services"] == [] and shown["required_confirmations"] == []
    assert _refresh_execute(case, headers, operation, accepted=[]).status_code == 202
    (job,) = jobs(case)
    assert job.resource_keys_json == [f"session:{branch['session_id']}"]
    with patch.object(
        case.services.workflow_handlers.tts_providers,
        "synthesize",
        side_effect=AssertionError("Nobody asked for speech"),
    ):
        worker = _refresh_worker(case, "subtitles-only-worker")
        while worker.run_once():
            pass
    finished = case.client.get(
        f"/api/v1/translation-project-operations/{operation['id']}", headers=headers
    ).get_json()
    child = finished["children"][0]
    assert child["state"] == "completed", child
    assert [item["kind"] for item in child["result"]["outputs"]] == ["subtitles"]
    with case.database.session() as db:
        sid = branch["session_id"]
        for model in (m.GenerationRun, m.OutputAssembly):
            assert not list(db.scalars(select(model).where(model.session_id == sid)))


def test_a_translation_that_moved_names_the_new_one_and_the_way_on(case):
    branch = case.branches[0]
    _revision_id, translated = reviewed_plan(case, branch, reviewed=True)
    _token_record, headers = _refresh_headers(case)
    looked = _refresh_preview(
        case, headers, _refresh_body(case, branch, translated, outputs=["dub_audio"])
    )
    operation = looked.get_json()
    edited = artifact(case, branch)
    started = _refresh_execute(case, headers, operation)
    assert started.status_code == 202, started.get_json()
    child = started.get_json()["children"][0]
    assert child["state"] == "blocked"
    assert child["error"]["code"] == "translation_moved"
    assert child["error"]["details"]["selected_translation"]["artifact_id"] == edited.id
    assert "new preview" in child["reason"]

    refused = case.client.post(
        f"/api/v1/translation-project-operations/{operation['id']}/retry-preview",
        json={"expected_project_revision": case.project["revision"]},
        headers={**headers, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert refused.status_code == 409
    error = refused.get_json()["error"]
    assert error["code"] == "translation_moved"
    assert error["details"]["selected_translation"]["artifact_id"] == edited.id
    assert "new preview" in error["message"]


def _time_passes(case, operation_id, *, minutes):
    """Everything of one operation happened this much earlier."""
    back = timedelta(minutes=minutes)
    with case.database.immediate_session() as db:
        row = db.get(m.TranslationProjectOperation, operation_id)
        row.created_at, row.updated_at, row.expires_at = (
            row.created_at - back,
            row.updated_at - back,
            row.expires_at - back,
        )
        for plan in db.scalars(select(m.WorkflowExecutionPlan)):
            plan.expires_at -= back


@pytest.mark.parametrize("action", ["translate", "refresh_outputs"])
def test_a_start_accepted_in_time_reaches_every_language(case, monkeypatch, action):
    branches = case.branches[:2]
    _token_record, headers = _refresh_headers(case)
    body = {
        "selected_branch_ids": [branch["id"] for branch in branches],
        "expected_project_revision": case.project["revision"],
        "action": action,
    }
    if action == "refresh_outputs":
        body["outputs"] = ["dub_audio"]
        body["expected_translation_artifact_ids"] = {
            branch["id"]: reviewed_plan(case, branch)[1].id for branch in branches
        }
    operation = _refresh_preview(case, headers, body).get_json()
    original = TranslationProjectOperationService._link_child

    def slowly(self, operation_id, *arguments):
        original(self, operation_id, *arguments)
        _time_passes(case, operation_id, minutes=31)

    monkeypatch.setattr(TranslationProjectOperationService, "_link_child", slowly)
    started = _refresh_execute(case, headers, operation)
    assert started.status_code == 202, started.get_json()
    children = started.get_json()["children"]
    assert [child["state"] for child in children] == ["queued", "queued"], children


def test_languages_a_stopped_server_never_reached_are_shown_as_not_started(case, monkeypatch):
    _token_record, headers = _refresh_headers(case)
    body = {
        "selected_branch_ids": [branch["id"] for branch in case.branches],
        "expected_project_revision": case.project["revision"],
        "action": "translate",
    }
    operation = _refresh_preview(case, headers, body).get_json()
    original = TranslationProjectOperationService._start_child

    def stops_at_the_second(self, operation_id, child, *arguments):
        if child["branch_id"] != case.branches[0]["id"]:
            raise RuntimeError("the server stops")
        return original(self, operation_id, child, *arguments)

    with monkeypatch.context() as stopping:
        stopping.setattr(TranslationProjectOperationService, "_start_child", stops_at_the_second)
        with pytest.raises(RuntimeError, match="the server stops"):
            _refresh_execute(case, headers, operation)

    def read():
        return case.client.get(
            f"/api/v1/translation-project-operations/{operation['id']}", headers=headers
        ).get_json()

    # Until the preview runs out the same start can be sent again and go on.
    assert [child["state"] for child in read()["children"]] == ["queued", "pending", "pending"]
    # Just after it, a start accepted at the last moment may still be at work.
    _time_passes(case, operation["id"], minutes=0)
    with case.database.immediate_session() as db:
        row = db.get(m.TranslationProjectOperation, operation["id"])
        row.expires_at = m.utcnow() - timedelta(seconds=5)
    assert [child["state"] for child in read()["children"]] == ["queued", "pending", "pending"]
    _time_passes(case, operation["id"], minutes=31)
    (job,) = jobs(case)
    case.services.jobs.request_cancel(job.id)
    shown = read()
    assert [child["state"] for child in shown["children"]] == ["canceled", "blocked", "blocked"]
    assert shown["status"] == "failed"
    assert "did not get to this language" in shown["children"][1]["reason"]
    again = case.client.post(
        f"/api/v1/translation-project-operations/{operation['id']}/retry-preview",
        json={"expected_project_revision": case.project["revision"]},
        headers={**headers, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert again.status_code == 201, again.get_json()
    assert again.get_json()["eligible_count"] == 3


def test_listing_subtitles_reads_no_recordings(case):
    from sqlalchemy import event

    branch = case.branches[0]
    _revision_id, translated = reviewed_plan(case, branch, reviewed=True)
    _token_record, headers = _refresh_headers(case)
    operation = _refresh_preview(
        case, headers, _refresh_body(case, branch, translated, outputs=["dub_audio", "subtitles"])
    ).get_json()
    assert _refresh_execute(case, headers, operation).status_code == 202
    worker = _refresh_worker(case, "outputs-worker")
    with (
        patch.object(
            case.services.workflow_handlers.tts_providers,
            "synthesize",
            side_effect=_silent_speech([]),
        ),
        patch.object(
            case.services.workflow_handlers.tts_providers,
            "synthesis_capabilities",
            return_value=TtsCapabilities(batch_synthesis=False, streaming_batch=False),
        ),
    ):
        while worker.run_once():
            pass
    read_roles: list[str] = []

    def note(target, _context):
        read_roles.append(target.role)

    event.listen(m.Artifact, "load", note)
    try:
        for kind, others in (
            ("subtitles", {"assembled_audio", "generation_take", "correction"}),
            ("dub_audio", {"export_subtitle_translation", "correction"}),
        ):
            read_roles.clear()
            answer = case.client.get(
                f"/api/v1/translation-branches/{branch['id']}/outputs?kind={kind}", headers=headers
            )
            assert len(answer.get_json()["items"]) == 1, answer.get_json()
            assert not others & set(read_roles), (kind, read_roles)
    finally:
        event.remove(m.Artifact, "load", note)


@pytest.mark.parametrize(
    "failure, status, code",
    [
        (
            OSError(28, "No space left on device", "/home/somebody/data"),
            507,
            "insufficient_storage",
        ),
        (OSError(36, "File name too long", "/home/somebody/data"), 500, "storage_error"),
        (FileNotFoundError(2, "No such file", "/home/somebody/data"), 409, "checkpoint_missing"),
        ("integrity", 409, "revision_conflict"),
    ],
)
def test_adding_a_language_names_what_went_wrong(case, monkeypatch, failure, status, code):
    from sqlalchemy.exc import IntegrityError

    from pandrator.web.sessions.fork_file_preparation import _PreparedForkFiles

    if failure == "integrity":
        failure = IntegrityError(
            "INSERT INTO sessions VALUES (?)", ("secret",), Exception("UNIQUE")
        )

    def fails(_self):
        raise failure

    monkeypatch.setattr(_PreparedForkFiles, "materialize", fails)
    answer = case.client.post(
        f"/api/v1/translation-projects/{case.project['id']}/branches",
        json={
            "expected_revision": case.project["revision"],
            "targets": [{"target_language": "fr"}],
        },
        headers={**case.headers, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert answer.status_code == status, answer.get_json()
    error = answer.get_json()["error"]
    assert error["code"] == code
    for told in ("/home/somebody", "INSERT", "secret", "Errno"):
        assert told not in error["message"]


def test_a_refreshed_dub_video_names_the_translation_it_was_made_from(case, tmp_path):
    """Through the real renderer: only the speech is a stand-in."""
    import subprocess

    branch = case.branches[0]
    _revision_id, translated = reviewed_plan(case, branch, reviewed=True)
    _give_translation_revision(case, translated)
    film = tmp_path / "film.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=black:s=64x64:r=25:d=2"]
        + ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-t", "2"]
        + ["-pix_fmt", "yuv420p", str(film)],
        check=True,
        capture_output=True,
        timeout=120,
    )
    _attach_media_file(case, branch, filename="film.mp4", content=film.read_bytes())
    _token_record, headers = _refresh_headers(case)
    looked = _refresh_preview(
        case, headers, _refresh_body(case, branch, translated, outputs=["dub_video"])
    )
    assert looked.status_code == 201, looked.get_json()
    operation = looked.get_json()
    assert _refresh_execute(case, headers, operation).status_code == 202
    worker = _refresh_worker(case, "real-render-worker")
    with (
        patch.object(
            case.services.workflow_handlers.tts_providers,
            "synthesize",
            side_effect=_silent_speech([]),
        ),
        patch.object(
            case.services.workflow_handlers.tts_providers,
            "synthesis_capabilities",
            return_value=TtsCapabilities(batch_synthesis=False, streaming_batch=False),
        ),
    ):
        while worker.run_once():
            pass
    (job,) = [item for item in jobs(case) if item.kind == "outputs.refresh"]
    assert job.status == "succeeded", job.error_message
    answer = case.client.get(
        f"/api/v1/translation-branches/{branch['id']}/outputs?kind=dub_video", headers=headers
    )
    (video,) = answer.get_json()["items"]
    assert video["size_bytes"] > 0
    assert video["source_translation_artifact_id"] == translated.id
    assert video["source_translation_revision"] == 1
    assert video["operation_id"] == operation["id"]


def _listed(case, headers, query=""):
    return case.client.get(
        f"/api/v1/translation-projects/{case.project['id']}/operations{query}", headers=headers
    )


def test_operations_are_found_again_without_what_they_captured(case):
    _token_record, headers = _refresh_headers(case)
    body = {
        "selected_branch_ids": [branch["id"] for branch in case.branches],
        "expected_project_revision": case.project["revision"],
        "action": "translate",
    }
    assert _listed(case, headers).get_json() == {"items": []}
    begun = _refresh_preview(case, headers, body).get_json()
    assert _refresh_execute(case, headers, begun).status_code == 202
    ran_out = _refresh_preview(case, headers, {**body, "action": "export"}).get_json()
    with case.database.immediate_session() as db:
        db.get(m.TranslationProjectOperation, ran_out["id"]).expires_at = m.utcnow()
    waiting = _refresh_preview(
        case, headers, {**body, "selected_branch_ids": [case.branches[0]["id"]]}
    ).get_json()

    listed = _listed(case, headers)
    assert listed.status_code == 200, listed.get_json()
    newest, running = listed.get_json()["items"]
    assert (newest["id"], newest["status"]) == (waiting["id"], "preview")
    assert running == {
        "id": begun["id"],
        "action": "translate",
        "status": "running",
        "created_at": running["created_at"],
        "expires_at": begun["expires_at"],
        "finished_at": None,
        "eligible_count": 3,
        "skipped_count": 0,
        "existing_count": 0,
        "completed_count": 0,
        "failed_count": 0,
    }

    # Done with one language, and the others are stopped.
    good = artifact(case, case.branches[0])
    finish_job(
        case,
        next(job.id for job in jobs(case) if job.session_id == case.branches[0]["session_id"]),
        {"artifact_id": good.id},
    )
    for job in jobs(case):
        if job.status == "queued":
            case.services.jobs.request_cancel(job.id)
    (_newest, ended) = _listed(case, headers).get_json()["items"]
    single = case.client.get(
        f"/api/v1/translation-project-operations/{begun['id']}", headers=headers
    ).get_json()
    assert ended["status"] == single["status"] == "partial"
    assert ended["completed_count"] == 1
    with case.database.session() as db:
        last = max(job.finished_at for job in db.scalars(select(m.Job)))
    assert ended["finished_at"][:19] == last.isoformat()[:19]
    assert [item["id"] for item in _listed(case, headers, "?limit=1").get_json()["items"]] == [
        waiting["id"]
    ]
    for wrong in ("0", "101", "many"):
        refused = _listed(case, headers, f"?limit={wrong}")
        assert refused.status_code == 422, refused.get_json()
