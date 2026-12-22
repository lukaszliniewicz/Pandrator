"""Compact language navigation stays bounded and preserves pinned identities."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import event
from sqlalchemy.orm import Session

from pandrator.web import models as m
from pandrator.web.api import create_app
from pandrator.web.auth import BootstrapTokenStore
from pandrator.web.openapi import build_openapi_document
from pandrator.web.projects.identity import create_session_project
from pandrator.web.translation_project_routes import translation_project_paths
from pandrator.web.translation_project_summary import get_compact_project
from pandrator.web.translation_projects import get_project
from tests.web_test_support import prepare_web_test_data_root


def _session_project(db, session_id):
    record = db.get(m.SessionRecord, session_id)
    assert record is not None and record.project_id is not None
    project = db.get(m.Project, record.project_id)
    assert project is not None
    return project


@pytest.fixture
def summary_case(tmp_path):
    prepare_web_test_data_root(tmp_path)
    tokens = BootstrapTokenStore()
    app = create_app(data_root=tmp_path, testing=True, bootstrap_tokens=tokens)
    client = app.test_client()
    client.post("/api/v1/auth/bootstrap", json={"token": tokens.issue()})
    services = app.extensions["pandrator"]["services"]
    source = services.sessions.create(
        "Compact source",
        workflow_kind="subtitles",
        source_language="en",
        included_stages=["correct", "export"],
    )
    with services.database.session() as db:
        source_project = _session_project(db, source.id)
        checkpoint = m.Artifact(
            workspace_id=source_project.workspace_id,
            project_id=source_project.id,
            session_id=source.id,
            kind="srt",
            role="correction",
            content_hash="source-hash",
            relative_path="source-correction.srt",
            metadata_json={"language": "en"},
        )
        db.add(checkpoint)
        db.flush()
        project = m.TranslationProject(
            project_root_id=source_project.id,
            name="Compact project",
            source_session_id=source.id,
            checkpoint_artifact_id=checkpoint.id,
            source_content_hash=checkpoint.content_hash,
            source_language="en",
        )
        db.add(project)
        db.flush()
        project_id, checkpoint_id = project.id, checkpoint.id
    yield services, client, source.id, project_id, checkpoint_id
    services.database.dispose()


def add_branches(case, count, *, start=0):
    services, _, _, project_id, _ = case
    result = []
    with services.database.session() as db:
        translation_project = db.get(m.TranslationProject, project_id)
        assert translation_project is not None
        root_project = db.get(m.Project, translation_project.project_root_id)
        assert root_project is not None
        for index in range(start, start + count):
            record = m.SessionRecord(
                name=f"Language {index}",
                workflow_kind="voiceover",
                source_language="en",
                target_language=f"xx-{index}",
            )
            create_session_project(db, record, project_id=root_project.id)
            checkpoint = m.Artifact(
                workspace_id=root_project.workspace_id,
                project_id=root_project.id,
                session_id=record.id,
                kind="srt",
                role="correction",
                content_hash="source-hash",
                relative_path=f"{record.id}/correction.srt",
                metadata_json={"language": "en"},
            )
            db.add(checkpoint)
            db.flush()
            branch = m.TranslationProjectBranch(
                project_id=project_id,
                session_id=record.id,
                target_language=record.target_language,
                source_checkpoint_artifact_id=checkpoint.id,
                source_content_hash="source-hash",
            )
            db.add(branch)
            db.flush()
            result.append(
                {"id": branch.id, "session_id": record.id, "checkpoint_id": checkpoint.id}
            )
    return result


def test_complete_branch_summary_matches_full_basic_projection(summary_case):
    services, client, _, project_id, _ = summary_case
    branches = add_branches(summary_case, 5)
    with services.database.session() as db:
        for index, state in ((1, "current"), (2, "stale")):
            branch_project = _session_project(db, branches[index]["session_id"])
            db.add(
                m.Artifact(
                    workspace_id=branch_project.workspace_id,
                    project_id=branch_project.id,
                    session_id=branches[index]["session_id"],
                    role="translation",
                    kind="srt",
                    relative_path=f"translation-{index}.srt",
                    state=state,
                )
            )
        job_project = _session_project(db, branches[3]["session_id"])
        db.add(
            m.Job(
                workspace_id=job_project.workspace_id,
                project_id=job_project.id,
                kind="dubbing.translate",
                session_id=branches[3]["session_id"],
                status="queued",
            )
        )
        doc = m.Document(session_id=branches[4]["session_id"], stage="correction")
        db.add(doc)
        db.flush()
        revision = m.DocumentRevision(
            document_id=doc.id, revision_number=1, content_hash="source-hash"
        )
        db.add(revision)
        db.flush()
        db.add(
            m.DispatchRun(
                session_id=branches[4]["session_id"],
                kind="translation",
                output_role="translation",
                source_artifact_id=branches[4]["checkpoint_id"],
                source_revision_id=revision.id,
                source_content_hash="source-hash",
                input_hash="input-hash",
                status="running",
            )
        )
    response = client.get(f"/api/v1/translation-projects/{project_id}?view=compact")
    assert response.status_code == 200, response.get_json()
    project = response.get_json()["project"]
    with services.database.session() as db:
        full = get_project(db, project_id)["project"]
    assert project["branches"] == full["branches"]
    assert {row["translation_status"] for row in project["branches"]} == {
        "ready",
        "completed",
        "stale",
        "running",
    }
    assert project["checkpoint_role"] == "correction"
    assert project["source_status"]["validation_scope"] == "metadata"
    assert not project["source_status"]["source_changed"]


def test_source_and_branch_session_reads_return_same_project_without_enrichment(summary_case):
    services, client, source_id, project_id, checkpoint_id = summary_case
    branches = add_branches(summary_case, 2)
    with services.database.session() as db:
        db.add(
            m.SessionSetting(
                session_id=source_id,
                section="multilingual_setup",
                value_json={"target_languages": ["xx-0", "xx-1"]},
            )
        )
    with (
        patch(
            "pandrator.web.translation_project_routes.enrich_project_payload",
            side_effect=AssertionError,
        ),
        patch("pandrator.web.translation_projects._branch_payload", side_effect=AssertionError),
        patch("pandrator.web.translation_projects.sha256_file", side_effect=AssertionError),
    ):
        source = client.get(f"/api/v1/sessions/{source_id}/translation-project?view=compact")
        branch = client.get(
            f"/api/v1/sessions/{branches[0]['session_id']}/translation-project?view=compact"
        )
        direct = client.get(f"/api/v1/translation-projects/{project_id}?view=compact")
    assert source.status_code == branch.status_code == direct.status_code == 200
    assert (
        source.get_json()["project"] == branch.get_json()["project"] == direct.get_json()["project"]
    )
    assert source.get_json()["correction_checkpoint_artifact_id"] == checkpoint_id
    assert source.get_json()["source_checkpoint_artifact_id"] == checkpoint_id
    assert branch.get_json()["correction_checkpoint_artifact_id"] is None
    assert source.get_json()["setup_state"] == "active"
    assert branch.get_json()["setup_state"] == "none"
    assert set(source.get_json()) == {
        "project",
        "setup",
        "setup_state",
        "setup_blocked_reason",
        "correction_checkpoint_artifact_id",
        "source_checkpoint_artifact_id",
    }


@pytest.mark.parametrize("suffix", ["", "?view=full"])
def test_default_and_explicit_full_keep_enrichment(summary_case, suffix):
    _, client, source_id, project_id, _ = summary_case
    with patch(
        "pandrator.web.translation_project_routes.enrich_project_payload",
        side_effect=lambda _services, payload, **_options: {**payload, "full_marker": True},
    ) as enrich:
        direct = client.get(f"/api/v1/translation-projects/{project_id}{suffix}")
        session = client.get(f"/api/v1/sessions/{source_id}/translation-project{suffix}")
    assert direct.status_code == session.status_code == 200
    assert direct.get_json()["full_marker"] and session.get_json()["full_marker"]
    assert enrich.call_count == 2


@pytest.mark.parametrize("view", ["bogus", "", "Compact"])
def test_invalid_view_is_rejected(summary_case, view):
    _, client, source_id, project_id, _ = summary_case
    assert client.get(f"/api/v1/translation-projects/{project_id}?view={view}").status_code == 422
    assert (
        client.get(f"/api/v1/sessions/{source_id}/translation-project?view={view}").status_code
        == 422
    )


def _count_reads(services, project_id):
    statements = []

    def record(_connection, _cursor, statement, _parameters, _context, _executemany):
        statements.append(statement)

    event.listen(services.database.engine, "before_cursor_execute", record)
    try:
        with services.database.session() as db:
            get_compact_project(db, project_id)
    finally:
        event.remove(services.database.engine, "before_cursor_execute", record)
    return len(statements)


def test_query_count_is_constant_for_one_and_twenty_branches(summary_case):
    services, _, _, project_id, _ = summary_case
    add_branches(summary_case, 1)
    one = _count_reads(services, project_id)
    add_branches(summary_case, 19, start=1)
    twenty = _count_reads(services, project_id)
    assert one == twenty
    assert one <= 12


def test_historical_payloads_and_generation_runs_are_not_hydrated(summary_case):
    services, client, _, project_id, _ = summary_case
    branch = add_branches(summary_case, 1)[0]
    large = {"history_payload": "x" * 10_000}
    with services.database.session() as db:
        branch_project = _session_project(db, branch["session_id"])
        plan = m.GenerationPlan(session_id=branch["session_id"])
        db.add(plan)
        db.flush()
        revision = m.GenerationPlanRevision(
            plan_id=plan.id, revision_number=1, content_hash="plan-hash", settings_json=large
        )
        db.add(revision)
        db.flush()
        for index in range(40):
            db.add(
                m.Job(
                    workspace_id=branch_project.workspace_id,
                    project_id=branch_project.id,
                    session_id=branch["session_id"],
                    kind="dubbing.translate",
                    status="completed",
                    payload_json=large,
                )
            )
            db.add(
                m.Artifact(
                    workspace_id=branch_project.workspace_id,
                    project_id=branch_project.id,
                    session_id=branch["session_id"],
                    kind="srt",
                    role="translation",
                    state="stale",
                    relative_path=f"history-{index}.srt",
                    metadata_json=large,
                )
            )
            db.add(
                m.GenerationRun(
                    session_id=branch["session_id"],
                    plan_revision_id=revision.id,
                    sequence_number=index + 1,
                    status="completed",
                )
            )
    hydrated = []

    def record(_session, instance):
        hydrated.append(type(instance))

    event.listen(Session, "loaded_as_persistent", record)
    try:
        response = client.get(f"/api/v1/translation-projects/{project_id}?view=compact")
    finally:
        event.remove(Session, "loaded_as_persistent", record)
    assert response.status_code == 200, response.get_json()
    assert not set(hydrated) & {
        m.Artifact,
        m.Job,
        m.GenerationRun,
        m.DispatchRun,
        m.DocumentRevision,
        m.GenerationPlan,
        m.GenerationPlanRevision,
    }
    assert "history_payload" not in response.get_data(as_text=True)
    assert response.get_json()["project"]["branches"][0]["translation_status"] == "stale"


def test_source_status_detects_new_selection_without_file_hashing(summary_case):
    services, client, source_id, project_id, _ = summary_case
    with services.database.session() as db:
        source_project = _session_project(db, source_id)
        newer = m.Artifact(
            workspace_id=source_project.workspace_id,
            project_id=source_project.id,
            session_id=source_id,
            kind="srt",
            role="correction",
            state="current",
            content_hash="new-hash",
            relative_path="new-source.srt",
        )
        db.add(newer)
        db.flush()
        db.add(
            m.SessionStageSelection(session_id=source_id, stage_key="correct", artifact_id=newer.id)
        )
        newer_id = newer.id
    payload = client.get(f"/api/v1/translation-projects/{project_id}?view=compact").get_json()[
        "project"
    ]
    assert payload["source_status"]["source_changed"]
    assert payload["source_status"]["current_source"]["artifact_id"] == newer_id


def test_new_correction_changes_transcription_pinned_source(summary_case):
    services, client, source_id, project_id, checkpoint_id = summary_case
    with services.database.session() as db:
        db.get(m.Artifact, checkpoint_id).role = "transcription"
    baseline = client.get(f"/api/v1/translation-projects/{project_id}?view=compact").get_json()[
        "project"
    ]
    assert baseline["checkpoint_role"] == "transcription"
    assert not baseline["source_status"]["source_changed"]
    with services.database.session() as db:
        source_project = _session_project(db, source_id)
        correction = m.Artifact(
            workspace_id=source_project.workspace_id,
            project_id=source_project.id,
            session_id=source_id,
            kind="srt",
            role="correction",
            content_hash="corrected-hash",
            relative_path="corrected-source.srt",
        )
        db.add(correction)
        db.flush()
        correction_id = correction.id
    changed = client.get(f"/api/v1/translation-projects/{project_id}?view=compact").get_json()[
        "project"
    ]
    assert changed["source_status"]["source_changed"]
    assert changed["source_status"]["current_checkpoint"]["artifact_id"] == correction_id
    assert changed["source_status"]["current_checkpoint"]["role"] == "correction"


def test_compact_enforces_branch_count_cap(summary_case):
    _, client, _, project_id, _ = summary_case
    add_branches(summary_case, 101)
    assert client.get(f"/api/v1/translation-projects/{project_id}?view=compact").status_code == 409


def test_branch_payload_reports_selected_translation(summary_case):
    services, _, _, project_id, _ = summary_case
    branches = add_branches(summary_case, 2)
    selected_branch, plain_branch = branches
    selected_id = plain_current_id = None
    with services.database.session() as db:
        for branch, prefix in ((selected_branch, "selected"), (plain_branch, "plain")):
            branch_project = _session_project(db, branch["session_id"])
            older = m.Artifact(
                workspace_id=branch_project.workspace_id,
                project_id=branch_project.id,
                session_id=branch["session_id"],
                role="translation",
                kind="srt",
                relative_path=f"{prefix}-older.srt",
                state="stale",
                created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
            )
            newer = m.Artifact(
                workspace_id=branch_project.workspace_id,
                project_id=branch_project.id,
                session_id=branch["session_id"],
                role="translation",
                kind="srt",
                relative_path=f"{prefix}-newer.srt",
                state="current",
                created_at=datetime(2026, 1, 2, tzinfo=timezone.utc),
            )
            db.add_all([older, newer])
            db.flush()
            if prefix == "selected":
                selected_id = older.id
                db.add(
                    m.SessionStageSelection(
                        session_id=branch["session_id"],
                        stage_key="translate",
                        artifact_id=older.id,
                    )
                )
            else:
                plain_current_id = newer.id
    with services.database.session() as db:
        full = {
            row["session_id"]: row
            for row in get_project(db, project_id)["project"]["branches"]
        }
        compact = {
            row["session_id"]: row
            for row in get_compact_project(db, project_id)["project"]["branches"]
        }
    assert full[selected_branch["session_id"]]["translation_artifact_id"] == selected_id
    assert compact[selected_branch["session_id"]]["translation_artifact_id"] == selected_id
    assert full[plain_branch["session_id"]]["translation_artifact_id"] == plain_current_id
    assert compact[plain_branch["session_id"]]["translation_artifact_id"] == plain_current_id


def test_branch_payload_falls_back_when_selected_translation_is_deleted(summary_case):
    services, _, _, project_id, _ = summary_case
    branch = add_branches(summary_case, 1)[0]
    with services.database.session() as db:
        branch_project = _session_project(db, branch["session_id"])
        deleted = m.Artifact(
            workspace_id=branch_project.workspace_id,
            project_id=branch_project.id,
            session_id=branch["session_id"],
            role="translation",
            kind="srt",
            relative_path="deleted-selected.srt",
            state="deleted",
            created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        )
        current = m.Artifact(
            workspace_id=branch_project.workspace_id,
            project_id=branch_project.id,
            session_id=branch["session_id"],
            role="translation",
            kind="srt",
            relative_path="current-after-delete.srt",
            state="current",
            created_at=datetime(2026, 1, 2, tzinfo=timezone.utc),
        )
        db.add_all([deleted, current])
        db.flush()
        db.add(
            m.SessionStageSelection(
                session_id=branch["session_id"],
                stage_key="translate",
                artifact_id=deleted.id,
            )
        )
        current_id = current.id
    with services.database.session() as db:
        full = get_project(db, project_id)["project"]["branches"][0]
        compact = get_compact_project(db, project_id)["project"]["branches"][0]
    assert full["translation_artifact_id"] == current_id
    assert compact["translation_artifact_id"] == current_id


def test_batched_translation_identity_matches_full_projection(summary_case):
    services, _, _, project_id, _ = summary_case
    branches = add_branches(summary_case, 4)
    artifact_ids = []
    revision_ids = []
    with services.database.session() as db:
        for index, branch in enumerate(branches):
            branch_project = _session_project(db, branch["session_id"])
            document = m.Document(session_id=branch["session_id"], stage="translate")
            db.add(document)
            db.flush()
            revision = m.DocumentRevision(
                document_id=document.id,
                revision_number=index + 2,
                content_hash=f"revision-content-{index}",
                settings_hash=(
                    f"revision-settings-{index}" if index % 2 == 0 else None
                ),
            )
            db.add(revision)
            db.flush()
            metadata = {"revision_id": revision.id}
            if index == 1:
                metadata["composition_hash"] = "stored-composition"
            artifact = m.Artifact(
                workspace_id=branch_project.workspace_id,
                project_id=branch_project.id,
                session_id=branch["session_id"],
                role="translation",
                kind="srt",
                state="stale" if index == 2 else "current",
                relative_path=f"translation-batch-{index}.srt",
                content_hash=f"translation-hash-{index}",
                metadata_json=metadata,
                created_at=datetime(2026, 1, 2 + index, tzinfo=timezone.utc),
            )
            db.add(artifact)
            db.flush()
            artifact_ids.append(artifact.id)
            revision_ids.append(revision.id)
            if index == 2:
                db.add(
                    m.SessionStageSelection(
                        session_id=branch["session_id"],
                        stage_key="translate",
                        artifact_id=artifact.id,
                    )
                )
    with services.database.session() as db:
        compact = get_compact_project(db, project_id)["project"]
        full = get_project(db, project_id)["project"]
    assert compact["branches"] == full["branches"]
    by_branch = {
        row["session_id"]: row["selected_translation"]
        for row in compact["branches"]
    }
    assert by_branch[branches[0]["session_id"]] == {
        "artifact_id": artifact_ids[0],
        "revision_id": revision_ids[0],
        "revision": 2,
        "content_hash": "translation-hash-0",
        "composition_hash": "revision-settings-0",
    }
    assert by_branch[branches[1]["session_id"]] == {
        "artifact_id": artifact_ids[1],
        "revision_id": revision_ids[1],
        "revision": 3,
        "content_hash": "translation-hash-1",
        "composition_hash": "stored-composition",
    }
    assert by_branch[branches[2]["session_id"]] == {
        "artifact_id": artifact_ids[2],
        "revision_id": revision_ids[2],
        "revision": 4,
        "content_hash": "translation-hash-2",
        "composition_hash": "revision-settings-2",
    }
    assert by_branch[branches[3]["session_id"]] == {
        "artifact_id": artifact_ids[3],
        "revision_id": revision_ids[3],
        "revision": 5,
        "content_hash": "translation-hash-3",
        "composition_hash": None,
    }


def test_openapi_documents_compact_get_views_only():
    paths = translation_project_paths()
    for path in (
        "/api/v1/sessions/{sessionId}/translation-project",
        "/api/v1/translation-projects/{projectId}",
    ):
        assert paths[path]["get"]["parameters"][0]["schema"] == {
            "type": "string",
            "enum": ["full", "compact"],
            "default": "full",
        }
    assert (
        paths["/api/v1/sessions/{sessionId}/translation-project"]["post"]["parameters"][0]["name"]
        == "Idempotency-Key"
    )


def _reference(schema: str) -> dict:
    return {"$ref": f"#/components/schemas/{schema}"}


def _response_schema(operation: dict, status: str) -> dict:
    return operation["responses"][status]["content"]["application/json"]["schema"]


def test_openapi_declares_branch_passage_response_shapes():
    document = build_openapi_document()
    paths = document["paths"]
    passages = paths["/api/v1/translation-branches/{branchId}/passages"]
    revisions = paths["/api/v1/translation-branches/{branchId}/revisions"]
    assert _response_schema(passages["get"], "200") == _reference(
        "BranchPassagesResponse"
    )
    write = passages["post"]
    for status in ("200", "201"):
        assert _response_schema(write, status) == _reference(
            "BranchPassagesWriteResponse"
        )
    assert _response_schema(write, "422") == {
        "anyOf": [
            _reference("BranchPassageInvalidError"),
            _reference("BranchPassageValidationError"),
        ]
    }
    assert _response_schema(write, "409") == {
        "anyOf": [
            _reference("BranchHeadMovedError"),
            _reference("BranchIdempotencyConflictError"),
            _reference("BranchRevisionConflictError"),
        ]
    }
    assert _response_schema(revisions["get"], "200") == _reference(
        "BranchRevisionsResponse"
    )

    passage_parameters = {
        item["name"]: item for item in passages["get"]["parameters"]
    }
    assert "view" not in passage_parameters
    assert {"offset", "limit", "artifact_id"} <= set(passage_parameters)
    assert passage_parameters["artifact_id"]["in"] == "query"
    assert passage_parameters["artifact_id"]["required"] is False
    assert "head" in passage_parameters["artifact_id"]["description"]
    revision_parameters = {
        item["name"] for item in revisions["get"]["parameters"]
    }
    assert revision_parameters == {"offset", "limit", "branchId"}
    scopes = {
        tuple(entry["nativeOAuth"])
        for entry in write["security"]
        if "nativeOAuth" in entry
    }
    assert scopes == {("app.read", "app.write")}

    schemas = document["components"]["schemas"]
    assert schemas["BranchPassagesResponse"]["required"] == [
        "branch_id",
        "session_id",
        "project_id",
        "source_language",
        "target_language",
        "head",
        "source",
        "media",
        "total",
        "offset",
        "limit",
        "passages",
    ]
    assert schemas["BranchPassage"]["required"] == [
        "id",
        "ordinal",
        "start_ms",
        "end_ms",
        "text",
        "text_sha256",
        "source_text",
        "source_sha256",
        "speaker",
        "review_state",
        "review_note",
    ]
    assert schemas["BranchPassagesWriteResponse"]["required"] == [
        "head",
        "applied",
        "conflicts",
        "rebased_from",
    ]
    assert schemas["BranchRevisionItem"]["required"] == [
        "artifact_id",
        "revision",
        "created_at",
        "selected",
        "attribution",
    ]
    checked_in = json.loads(
        (Path(__file__).resolve().parents[1] / "openapi.json").read_text(
            encoding="utf-8"
        )
    )
    for path in (
        "/api/v1/translation-branches/{branchId}/passages",
        "/api/v1/translation-branches/{branchId}/revisions",
    ):
        assert checked_in["paths"][path] == paths[path]


def test_compact_hold_summary_is_bounded_and_full_history_stays_on_holds(summary_case):
    from pandrator.web.review_holds import create_hold, record_hold_override

    services, _, _, project_id, _ = summary_case
    branch = add_branches(summary_case, 1)[0]
    attribution = {
        "actor": {"user_id": "user-1", "via": "token", "token_id": "token-1"},
        "on_behalf_of": None,
        "note": "",
    }
    with services.database.immediate_session() as db:
        hold = create_hold(
            db,
            branch["id"],
            holder="iarf-network",
            ref="subtitle.track-9:de",
            label="Gudrun's review",
            expires_at=None,
            attribution=attribution,
            request_key="summary-hold-key",
        )
        record_hold_override(
            db,
            hold,
            operation_id="operation-1",
            note="Override note",
            attribution={**attribution, "note": "Override note"},
        )
        hold_id = hold.id
    with services.database.session() as db:
        compact_branch = next(
            row
            for row in get_compact_project(db, project_id)["project"]["branches"]
            if row["id"] == branch["id"]
        )
        full_branch = next(
            row
            for row in get_project(db, project_id)["project"]["branches"]
            if row["id"] == branch["id"]
        )
    assert len(compact_branch["holds"]) == 1
    compact_hold = compact_branch["holds"][0]
    assert compact_hold == {
        "id": hold_id,
        "revision": 2,
        "holder": "iarf-network",
        "ref": "subtitle.track-9:de",
        "label": "Gudrun's review",
        "created_at": compact_hold["created_at"],
        "expires_at": None,
        "override_count": 1,
    }
    assert compact_hold["created_at"].endswith("+00:00")
    assert full_branch["holds"][0]["overrides"][0]["operation_id"] == "operation-1"
