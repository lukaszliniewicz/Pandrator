"""Branch passages S1-S4, revision attribution and export lineage (TR-62a).

HTTP tests call the routes exactly as design section 7 writes them, with a
personal token holding exactly ``app.read``, ``app.write`` and ``app.run``.
"""

from __future__ import annotations

import hashlib
import threading
import uuid
import wave
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace
from typing import cast
from unittest.mock import patch

import pytest
from sqlalchemy import delete, select

from pandrator.web.access.contracts import AccessDenied
from pandrator.web.accounts.auth import BootstrapTokenStore, Principal
from pandrator.web.accounts.execution_actor import actor_from_principal, execution_actor_scope
from pandrator.web.accounts.resource_grant_models import (
    ApiTokenProjectGrant,
    ApiTokenWorkspaceGrant,
)
from pandrator.web.api import create_app
from pandrator.web.application_services import ApplicationServices
from pandrator.web.artifacts.artifact_selection import choose_artifact
from pandrator.web.db import models as m
from pandrator.web.jobs.jobs import JobQueue, Worker
from pandrator.web.languages.project_export_bundles import ProjectExportBundleService
from pandrator.web.languages.project_operations import TranslationProjectOperationService
from pandrator.web.languages.translation_project_routes import BranchRevisionConflictError
from pandrator.web.languages.translation_projects import (
    create_branches_in_session,
    create_project_in_session,
)
from pandrator.web.plans.speech_plan_context import plan_signature
from pandrator.web.plans.speech_plan_workspace import review_speech_plan
from pandrator.web.providers.tts_providers import TtsCapabilities
from pandrator.web.subtitles.logical_passages import source_passages
from pandrator.web.workflow.workflows import WorkflowService
from tests.web_test_support import prepare_web_test_data_root, save_passage_review

SOURCE_CUES = (
    (0, 2000, "Hello from the source."),
    (3000, 5000, "A second source line."),
    (6000, 8000, "The third source line."),
)
TRANSLATION_CUES = (
    "Hallo von der Quelle.",
    "Eine zweite Quellenzeile.",
    "Die dritte Quellenzeile.",
)
PERSON = {
    "system": "iarf-network",
    "subject": "wp-user:123",
    "name": "Gudrun",
    "written_as": "person",
    "accepted_by": {"subject": "wp-user:9", "name": "Editor"},
    "worker": None,
}
MODEL = {
    "system": "iarf-network",
    "subject": "agent:reviewer-1",
    "name": "Reviewer model",
    "written_as": "model",
    "accepted_by": None,
    "worker": "worker-7",
}


def _srt(cues) -> str:
    def stamp(ms: int) -> str:
        hours, ms = divmod(ms, 3_600_000)
        minutes, ms = divmod(ms, 60_000)
        seconds, millis = divmod(ms, 1000)
        return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"

    return "".join(
        f"{i}\n{stamp(start)} --> {stamp(end)}\n{text}\n\n"
        for i, (start, end, text) in enumerate(cues, start=1)
    )


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@pytest.fixture
def case(tmp_path, request):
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
    # Registered before any assertion below, so a broken setup still closes
    # the application services rather than leaking their threads and registry.
    request.addfinalizer(services.close)
    client = app.test_client()
    csrf_response = client.post("/api/v1/auth/bootstrap", json={"token": token})
    assert csrf_response.status_code == 200, csrf_response.get_json()
    csrf = csrf_response.get_json()["csrf_token"]
    with client.session_transaction() as browser_state:
        resolved = services.auth.browser_sessions.resolve(browser_state["auth_session"])
    assert resolved is not None
    target = services.identity.snapshot(observed_origin="https://pandrator.example/").model_dump(
        mode="json"
    )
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
    with execution_actor_scope(actor_from_principal(principal)):
        source = services.sessions.create(
            "EN source",
            workflow_kind="subtitles",
            source_language="en",
            included_stages=["correct", "translate", "export"],
        )
        source_dir = services.paths.sessions / source.storage_key
        source_dir.mkdir(parents=True, exist_ok=True)
        checkpoint_path = source_dir / "corrected.srt"
        checkpoint_path.write_text(_srt(SOURCE_CUES), encoding="utf-8")
        checkpoint = services.artifacts.register(
            checkpoint_path,
            kind="srt",
            role="correction",
            session_id=source.id,
            metadata={"language": "en"},
        )
        services.workflow_handlers.subtitles.store_srt_document(
            source.id, checkpoint, "correction", language="en"
        )
        with services.database.immediate_session() as db:
            project = create_project_in_session(
                db,
                source.id,
                checkpoint.id,
                "Languages",
                source.revision,
                paths=services.paths,
            )["project"]
        with services.database.immediate_session() as db:
            project = create_branches_in_session(
                db,
                project["id"],
                project["revision"],
                [{"target_language": "de"}],
                session_forks=services.session_forks,
                paths=services.paths,
                created_directories=[],
            )["project"]
        branch = project["branches"][0]
        with services.database.session() as db:
            branch_checkpoint = db.get(m.Artifact, branch["source_checkpoint_artifact_id"])
            assert branch_checkpoint is not None
            english = source_passages(db, branch_checkpoint)
            assert [(r["start_ms"], r["end_ms"]) for r in english] == [
                (start, end) for start, end, _ in SOURCE_CUES
            ], english
            english_ids = [r["id"] for r in english]
            branch_dir = (
                services.paths.sessions / db.get(m.SessionRecord, branch["session_id"]).storage_key
            )
        branch_dir.mkdir(parents=True, exist_ok=True)
        translation_path = branch_dir / "translation.srt"
        translation_path.write_text(
            _srt([(s, e, t) for (s, e, _), t in zip(SOURCE_CUES, TRANSLATION_CUES, strict=True)]),
            encoding="utf-8",
        )
        translation = services.artifacts.register(
            translation_path,
            kind="srt",
            role="translation",
            session_id=branch["session_id"],
            parent_ids=[branch["source_checkpoint_artifact_id"]],
            metadata={"language": "de"},
        )
        logical = [
            {
                "id": row["id"],
                "text": text,
                "start_ms": row["start_ms"],
                "end_ms": row["end_ms"],
                "speaker": str(row.get("speaker") or ""),
                "source_passage_ids": [row["id"]],
                "source_cue_ids": list(row.get("source_cue_ids") or []),
            }
            for row, text in zip(english, TRANSLATION_CUES, strict=True)
        ]
        services.workflow_handlers.subtitles.store_srt_document(
            branch["session_id"],
            translation,
            "translation",
            language="de",
            parent_artifact=branch_checkpoint,
            logical_passages=logical,
        )
        with services.database.immediate_session() as db:
            choose_artifact(db, branch["session_id"], "translate", translation.id)
        with services.database.session() as db:
            initial = db.get(m.Artifact, translation.id)
            assert initial is not None
            initial_id = initial.id
            initial_hash = initial.content_hash
            initial_revision_id = (initial.metadata_json or {})["revision_id"]
            root_project_id = db.get(m.TranslationProject, project["id"]).project_root_id
        token_record, raw_token = services.auth.create_api_token(
            "IARF Network test",
            scopes=frozenset({"app.read", "app.write", "app.run"}),
            user_id=principal.user_id,
        )
        _read_record, raw_read_token = services.auth.create_api_token(
            "Read only test",
            scopes=frozenset({"app.read"}),
            user_id=principal.user_id,
        )
        outsider_record, raw_outsider = services.auth.create_api_token(
            "Outsider test",
            scopes=frozenset({"app.read", "app.write", "app.run"}),
            user_id=principal.user_id,
        )
        with services.database.immediate_session() as db:
            for model in (ApiTokenWorkspaceGrant, ApiTokenProjectGrant):
                for grant in db.scalars(
                    select(model).where(model.token_id == outsider_record.id)
                ).all():
                    db.delete(grant)
        api = app.test_client()
        yield SimpleNamespace(
            app=app,
            client=client,
            api=api,
            csrf_headers={"X-CSRF-Token": csrf},
            services=services,
            database=services.database,
            principal=principal,
            target=target,
            project=project,
            branch=branch,
            branch_id=branch["id"],
            branch_session_id=branch["session_id"],
            root_project_id=root_project_id,
            english_ids=english_ids,
            initial_artifact_id=initial_id,
            initial_hash=initial_hash,
            initial_revision_id=initial_revision_id,
            token_record=token_record,
            headers={"Authorization": f"Bearer {raw_token}"},
            read_headers={"Authorization": f"Bearer {raw_read_token}"},
            outsider_headers={"Authorization": f"Bearer {raw_outsider}"},
            operations=TranslationProjectOperationService(services),
            bundles=ProjectExportBundleService(services),
        )


def _revision_of(case, artifact_id):
    with case.database.session() as db:
        artifact = db.get(m.Artifact, artifact_id)
        revision_id = (artifact.metadata_json or {}).get("revision_id")
        revision = db.get(m.DocumentRevision, revision_id) if revision_id else None
        return revision


def _get(case, path, headers=None):
    return case.api.get(path, headers=headers or case.headers)


def _passages(case, **query):
    suffix = "&".join(f"{k}={v}" for k, v in query.items())
    path = f"/api/v1/translation-branches/{case.branch_id}/passages"
    if suffix:
        path += "?" + suffix
    response = _get(case, path)
    assert response.status_code == 200, response.get_json()
    return response.get_json()


def _post(case, body, *, key=None, headers=None):
    merged = dict(headers or case.headers)
    if key is not None:
        merged["Idempotency-Key"] = key
    return case.api.post(
        f"/api/v1/translation-branches/{case.branch_id}/passages",
        json=body,
        headers=merged,
    )


def _body(case, head, changes, *, rebase="none", on_behalf_of=PERSON, note="Checked."):
    return {
        "expected_head_artifact_id": head["artifact_id"],
        "expected_head_revision": head["revision"],
        "passages": [
            {
                "id": pid,
                "expected_text_sha256": _sha(before),
                "text": text,
                **extra,
            }
            for pid, before, text, extra in changes
        ],
        "rebase": rebase,
        "on_behalf_of": deepcopy(on_behalf_of),
        "note": note,
        "dry_run": False,
    }


def _head(case):
    return _passages(case)["head"]


def test_s1_selected_translation_and_s2_shape_english_hashes_paging(case):
    response = _get(case, f"/api/v1/translation-projects/{case.project['id']}")
    assert response.status_code == 200, response.get_json()
    branches = response.get_json()["project"]["branches"]
    assert len(branches) == 1
    selected = branches[0]["selected_translation"]
    assert selected["artifact_id"] == case.initial_artifact_id
    assert selected["revision_id"] == case.initial_revision_id
    assert selected["revision"] == 1
    assert selected["content_hash"] == case.initial_hash
    assert selected["composition_hash"] is None

    document = _passages(case)
    assert document["branch_id"] == case.branch_id
    assert document["session_id"] == case.branch_session_id
    assert document["project_id"] == case.project["id"]
    assert document["source_language"] == "en"
    assert document["target_language"] == "de"
    assert document["source"] == {
        "artifact_id": case.branch["source_checkpoint_artifact_id"],
        "content_hash": case.branch["source_content_hash"],
    }
    assert document["media"] is None
    head = document["head"]
    assert head["artifact_id"] == case.initial_artifact_id
    assert head["revision_id"] == case.initial_revision_id
    assert head["revision"] == 1
    assert head["content_hash"] == case.initial_hash
    assert head["composition_hash"] is None
    assert head["created_at"].endswith("+00:00")
    assert head["attribution"] is None
    assert (document["total"], document["offset"], document["limit"]) == (3, 0, 200)

    rows = document["passages"]
    assert [r["id"] for r in rows] == case.english_ids
    assert [r["ordinal"] for r in rows] == [0, 1, 2]
    for row, (start, end, english), german in zip(rows, SOURCE_CUES, TRANSLATION_CUES, strict=True):
        assert row["start_ms"] == start and row["end_ms"] == end
        assert row["text"] == german
        assert row["text_sha256"] == _sha(german)
        assert row["source_text"] == english
        assert row["source_sha256"] == _sha(english)
        assert row["speaker"] is None
        assert row["review_state"] == "clear"
        assert row["review_note"] == ""

    page = _passages(case, offset=1, limit=1)
    assert (page["total"], page["offset"], page["limit"]) == (3, 1, 1)
    assert [r["ordinal"] for r in page["passages"]] == [1]

    older = _passages(case, artifact_id=case.initial_artifact_id)
    assert older["head"]["artifact_id"] == case.initial_artifact_id


def test_s3_sparse_person_write_attribution_stable_ids_and_selection(case):
    before = _head(case)
    ids_before = [r["id"] for r in _passages(case)["passages"]]
    # A derived export of the old head must go stale when the new head lands.
    with case.database.session() as db:
        record = db.get(m.SessionRecord, case.branch_session_id)
    export_path = case.services.paths.sessions / record.storage_key / "old-export.srt"
    export_path.write_text("1\n00:00:00,000 --> 00:00:01,000\nOld.\n", encoding="utf-8")
    old_export = case.services.artifacts.register(
        export_path,
        kind="srt",
        role="export_subtitle_translation",
        session_id=case.branch_session_id,
        parent_ids=[case.initial_artifact_id],
    )

    target = case.english_ids[1]
    body = _body(
        case,
        before,
        [
            (
                target,
                TRANSLATION_CUES[1],
                "Eine bessere zweite Quellenzeile.",
                {"review_state": "uncertain", "review_note": "Name unsicher"},
            )
        ],
    )
    response = _post(case, body, key=str(uuid.uuid4()))
    assert response.status_code == 201, response.get_json()
    result = response.get_json()
    assert result["applied"] == [target]
    assert result["conflicts"] == []
    assert result["rebased_from"] is None
    head = result["head"]
    assert head["artifact_id"] != before["artifact_id"]
    assert head["revision"] == before["revision"] + 1
    expected_attribution = {
        "actor": {
            "user_id": case.principal.user_id,
            "via": "token",
            "token_id": case.token_record.id,
        },
        "on_behalf_of": PERSON,
        "note": "Checked.",
    }
    assert head["attribution"] == expected_attribution

    revision = _revision_of(case, head["artifact_id"])
    assert revision is not None and revision.reviewed is True
    assert revision.attribution_json == expected_attribution

    document = _passages(case)
    assert [r["id"] for r in document["passages"]] == ids_before
    changed = document["passages"][1]
    assert changed["text"] == "Eine bessere zweite Quellenzeile."
    assert changed["review_state"] == "uncertain"
    assert changed["review_note"] == "Name unsicher"
    assert document["passages"][0]["text"] == TRANSLATION_CUES[0]
    assert document["passages"][2]["text"] == TRANSLATION_CUES[2]
    assert document["passages"][1]["source_text"] == SOURCE_CUES[1][2]

    project = _get(case, f"/api/v1/translation-projects/{case.project['id']}").get_json()
    selected = project["project"]["branches"][0]["selected_translation"]
    assert selected["artifact_id"] == head["artifact_id"]
    assert selected["revision"] == head["revision"]

    with case.database.session() as db:
        assert db.get(m.Artifact, old_export.id).state == "stale"

    revisions = _get(
        case, f"/api/v1/translation-branches/{case.branch_id}/revisions?offset=0&limit=50"
    )
    assert revisions.status_code == 200, revisions.get_json()
    items = revisions.get_json()["items"]
    assert [i["artifact_id"] for i in items] == [head["artifact_id"], before["artifact_id"]]
    assert items[0]["selected"] is True and items[0]["revision"] == head["revision"]
    assert items[0]["attribution"] == expected_attribution
    assert items[0]["created_at"].endswith("+00:00")
    assert items[1]["selected"] is False
    assert items[1]["attribution"] is None


def test_s3_model_write_is_not_reviewed_but_still_deliberate(case):
    head = _head(case)
    pid = case.english_ids[0]
    body = _body(
        case,
        head,
        [(pid, TRANSLATION_CUES[0], "Hallo aus dem Modell.", {})],
        on_behalf_of=MODEL,
        note="",
    )
    response = _post(case, body, key=str(uuid.uuid4()))
    assert response.status_code == 201, response.get_json()
    revision = _revision_of(case, response.get_json()["head"]["artifact_id"])
    assert revision is not None and revision.reviewed is False
    assert revision.attribution_json["on_behalf_of"]["written_as"] == "model"
    assert revision.attribution_json["actor"]["via"] == "token"
    with case.database.session() as db:
        artifact = db.get(m.Artifact, response.get_json()["head"]["artifact_id"])
        assert (artifact.metadata_json or {}).get("saved_review") is True
    # Deliberate work is reused by continuation even when not reviewed.
    assert _translate_freshness(case)["settings_match"] is True


def test_s3_without_on_behalf_of_is_refused(case):
    head = _head(case)
    pid = case.english_ids[0]
    body = _body(
        case,
        head,
        [(pid, TRANSLATION_CUES[0], "Hallo ohne Namen.", {})],
        on_behalf_of=None,
        note="",
    )
    response = _post(case, body, key=str(uuid.uuid4()))
    assert response.status_code == 422, response.get_json()
    assert _head(case)["artifact_id"] == head["artifact_id"]


def test_s3_actor_comes_from_principal_never_the_body(case):
    head = _head(case)
    pid = case.english_ids[0]
    body = _body(case, head, [(pid, TRANSLATION_CUES[0], "Forged.", {})])
    body["actor"] = {"user_id": "someone-else", "via": "browser", "token_id": None}
    response = _post(case, body, key=str(uuid.uuid4()))
    assert response.status_code == 422, response.get_json()
    assert _head(case)["artifact_id"] == head["artifact_id"]


def test_s3_stale_head_none_then_passages_rebase(case):
    p_one, p_two = case.english_ids[0], case.english_ids[1]
    head1 = _head(case)
    first = _post(
        case,
        _body(
            case,
            head1,
            [
                (p_two, TRANSLATION_CUES[1], "Zweite Zeile, neu gefasst.", {}),
            ],
        ),
        key=str(uuid.uuid4()),
    )
    assert first.status_code == 201, first.get_json()
    head2 = first.get_json()["head"]

    stale_changes = [
        (p_one, TRANSLATION_CUES[0], "Hallo, neu gefasst.", {}),
        (p_two, TRANSLATION_CUES[1], "Zweite Zeile, mein Entwurf.", {}),
    ]
    refused = _post(case, _body(case, head1, stale_changes, rebase="none"), key=str(uuid.uuid4()))
    assert refused.status_code == 409, refused.get_json()
    error = refused.get_json()["error"]
    assert error["code"] == "head_moved"
    assert error["details"]["head"]["artifact_id"] == head2["artifact_id"]
    assert error["details"]["conflicts"] == [
        {
            "id": p_two,
            "reason": "changed",
            "current_text": "Zweite Zeile, neu gefasst.",
            "current_sha256": _sha("Zweite Zeile, neu gefasst."),
        }
    ]
    assert _head(case)["artifact_id"] == head2["artifact_id"]

    rebased = _post(
        case, _body(case, head1, stale_changes, rebase="passages"), key=str(uuid.uuid4())
    )
    assert rebased.status_code == 201, rebased.get_json()
    result = rebased.get_json()
    assert result["applied"] == [p_one]
    assert result["rebased_from"] == head1["artifact_id"]
    assert [c["id"] for c in result["conflicts"]] == [p_two]
    rows = {r["id"]: r for r in _passages(case)["passages"]}
    assert rows[p_one]["text"] == "Hallo, neu gefasst."
    assert rows[p_two]["text"] == "Zweite Zeile, neu gefasst."


def test_s3_rebase_gone_and_already_equal(case):
    p_one, p_two, p_three = case.english_ids
    head1 = _head(case)
    # Already equal to the live text counts as applied, even with a stale hash.
    first = _post(
        case,
        _body(
            case,
            head1,
            [
                (p_two, TRANSLATION_CUES[1], "Zweite Zeile, schon da.", {}),
            ],
        ),
        key=str(uuid.uuid4()),
    )
    assert first.status_code == 201, first.get_json()
    equal = _post(
        case,
        _body(
            case,
            head1,
            [
                (p_two, TRANSLATION_CUES[1], "Zweite Zeile, schon da.", {}),
            ],
            rebase="passages",
        ),
        key=str(uuid.uuid4()),
    )
    assert equal.status_code == 201, equal.get_json()
    assert equal.get_json()["applied"] == [p_two]
    assert equal.get_json()["conflicts"] == []

    # Delete the third passage with the canonical passage save, then try to
    # write it from the stale head: it is gone, and nothing can apply.
    head3 = _head(case)
    column = case.services.subtitle_review.review(case.branch_session_id, [head3["artifact_id"]])[
        "columns"
    ][0]
    assert column["revision"] == head3["revision"]
    values = [
        {
            "id": row["id"],
            "text": row["text"],
            "speaker": row.get("speaker") or "",
            "start_ms": row["start_ms"],
            "end_ms": row["end_ms"],
            "starts_new_turn": False,
            "review_state": row.get("review_state") or "clear",
            "review_note": row.get("review_note") or "",
            "deleted": row["id"] == p_three,
        }
        for row in column["logical_passages"]
    ]
    with execution_actor_scope(actor_from_principal(case.principal)):
        save_passage_review(
            case.services.subtitle_review,
            case.branch_session_id,
            "translation",
            head3["revision"],
            values,
            source_artifact_id=head3["artifact_id"],
            expected_source_hash=head3["content_hash"],
            expected_composition_hash=column["composition_hash"],
        )
    head4 = _head(case)
    assert p_three not in [r["id"] for r in _passages(case)["passages"]]

    gone = _post(
        case,
        _body(
            case,
            head1,
            [
                (p_three, TRANSLATION_CUES[2], "Dritte Zeile, Entwurf.", {}),
            ],
            rebase="passages",
        ),
        key=str(uuid.uuid4()),
    )
    assert gone.status_code == 409, gone.get_json()
    error = gone.get_json()["error"]
    assert error["code"] == "head_moved"
    assert error["details"]["conflicts"] == [
        {
            "id": p_three,
            "reason": "gone",
            "current_text": None,
            "current_sha256": None,
        }
    ]
    assert _head(case)["artifact_id"] == head4["artifact_id"]
    assert p_one in case.english_ids  # fixture sanity for readers


def test_s3_unknown_empty_and_too_long_are_passage_invalid(case):
    head = _head(case)
    pid = case.english_ids[0]
    body = _body(
        case,
        head,
        [
            ("no-such-passage", "anything", "Text.", {}),
            (pid, TRANSLATION_CUES[0], "   ", {}),
            (case.english_ids[1], TRANSLATION_CUES[1], "x" * 20_001, {}),
        ],
    )
    response = _post(case, body, key=str(uuid.uuid4()))
    assert response.status_code == 422, response.get_json()
    error = response.get_json()["error"]
    assert error["code"] == "passage_invalid"
    assert error["details"]["passages"] == [
        {"id": "no-such-passage", "reason": "unknown_passage"},
        {"id": pid, "reason": "empty"},
        {"id": case.english_ids[1], "reason": "too_long"},
    ]
    assert _head(case)["artifact_id"] == head["artifact_id"]


def test_s3_dry_run_replay_and_key_conflict(case):
    head = _head(case)
    pid = case.english_ids[0]
    body = _body(case, head, [(pid, TRANSLATION_CUES[0], "Nur ein Entwurf.", {})])
    body["dry_run"] = True
    dry = _post(case, body, key=str(uuid.uuid4()))
    assert dry.status_code == 200, dry.get_json()
    assert dry.get_json()["head"]["artifact_id"] == head["artifact_id"]
    assert dry.get_json()["applied"] == [pid]
    assert _head(case)["artifact_id"] == head["artifact_id"]

    body["dry_run"] = False
    key = str(uuid.uuid4())
    first = _post(case, body, key=key)
    assert first.status_code == 201, first.get_json()
    replay = _post(case, body, key=key)
    assert replay.status_code == 201, replay.get_json()
    assert replay.headers.get("Idempotency-Replayed") == "true"
    assert replay.get_json() == first.get_json()
    assert _head(case)["artifact_id"] == first.get_json()["head"]["artifact_id"]

    changed = deepcopy(body)
    changed["passages"][0]["text"] = "Ein anderer Text."
    conflict = _post(case, changed, key=key)
    assert conflict.status_code == 409, conflict.get_json()
    assert conflict.get_json()["error"]["code"] == "idempotency_key_conflict"


def test_s3_requires_idempotency_key(case):
    head = _head(case)
    pid = case.english_ids[0]
    response = _post(case, _body(case, head, [(pid, TRANSLATION_CUES[0], "Ohne Schlüssel.", {})]))
    assert response.status_code == 400, response.get_json()
    assert response.get_json()["error"]["code"] == "idempotency_key_required"


def test_scopes_and_outsider_token_are_refused(case):
    assert (
        _get(
            case,
            f"/api/v1/translation-branches/{case.branch_id}/passages",
            headers=case.read_headers,
        ).status_code
        == 200
    )
    head = _head(case)
    pid = case.english_ids[0]
    refused = _post(
        case,
        _body(case, head, [(pid, TRANSLATION_CUES[0], "Kein Schreibrecht.", {})]),
        key=str(uuid.uuid4()),
        headers=case.read_headers,
    )
    assert refused.status_code == 403, refused.get_json()

    for path in (
        f"/api/v1/translation-projects/{case.project['id']}",
        f"/api/v1/translation-branches/{case.branch_id}/passages",
        f"/api/v1/translation-branches/{case.branch_id}/revisions",
        f"/api/v1/translation-branches/{case.branch_id}/holds",
        f"/api/v1/translation-branches/{case.branch_id}/outputs?kind=dub_audio",
    ):
        response = _get(case, path, headers=case.outsider_headers)
        assert response.status_code == 404, (path, response.get_json())
    refused_write = _post(
        case,
        _body(case, head, [(pid, TRANSLATION_CUES[0], "Fremd.", {})]),
        key=str(uuid.uuid4()),
        headers=case.outsider_headers,
    )
    assert refused_write.status_code == 404, refused_write.get_json()
    refused_hold = _post_hold(case, _hold_body(case))
    assert refused_hold.status_code == 201
    read_only_hold = case.api.post(
        f"/api/v1/translation-branches/{case.branch_id}/holds",
        json=_hold_body(case),
        headers=case.read_headers,
    )
    assert read_only_hold.status_code == 403, read_only_hold.get_json()
    assert (
        _get(
            case,
            f"/api/v1/translation-branches/{case.branch_id}/outputs?kind=dub_audio",
            headers=case.read_headers,
        ).status_code
        == 200
    )

    assert (
        case.api.get(f"/api/v1/translation-branches/{case.branch_id}/passages").status_code == 401
    )


def test_browser_save_and_token_cue_save_attribution(case):
    head = _head(case)
    column = case.services.subtitle_review.review(case.branch_session_id, [head["artifact_id"]])[
        "columns"
    ][0]
    pid = case.english_ids[2]
    passages = [
        {
            "id": row["id"],
            "text": "Die dritte Zeile, vom Browser korrigiert."
            if row["id"] == pid
            else row["text"],
            "speaker": row.get("speaker") or "",
            "start_ms": row["start_ms"],
            "end_ms": row["end_ms"],
            "starts_new_turn": False,
            "review_state": row.get("review_state") or "clear",
            "review_note": row.get("review_note") or "",
            "deleted": False,
        }
        for row in column["logical_passages"]
    ]
    saved = case.client.post(
        f"/api/v1/sessions/{case.branch_session_id}/subtitles/translation/passage-review",
        json={
            "source_artifact_id": head["artifact_id"],
            "expected_source_hash": head["content_hash"],
            "expected_revision": head["revision"],
            "expected_composition_hash": column["composition_hash"],
            "passages": passages,
        },
        headers={**case.csrf_headers, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert saved.status_code == 201, saved.get_json()
    revision = _revision_of(case, saved.get_json()["artifact_id"])
    assert revision is not None and revision.reviewed is True
    assert revision.attribution_json["actor"]["via"] == "browser"
    assert revision.attribution_json["actor"]["token_id"] is None
    assert revision.attribution_json["actor"]["user_id"] == case.principal.user_id
    assert revision.attribution_json["on_behalf_of"] is None

    catalog = case.client.get(
        f"/api/v1/sessions/{case.branch_session_id}/subtitles/catalog"
    ).get_json()
    item = next(i for i in catalog["items"] if i["artifact_id"] == saved.get_json()["artifact_id"])
    assert item["attribution"]["actor"]["via"] == "browser"

    # A token cue save (the MCP cue patch path) is a token write: not reviewed.
    documents = case.services.subtitle_review.documents(case.branch_session_id)
    stage = documents["stages"]["translation"]
    allowed = (
        "id",
        "turn_id",
        "source_passage_ids",
        "starts_new_turn",
        "origin_segment_id",
        "split_boundary_id",
        "start_ms",
        "end_ms",
        "text",
        "speaker",
        "review_state",
        "review_note",
        "evidence_ids",
        "uncertain_source_cue_ids",
    )
    segments = [
        {key: segment[key] for key in allowed if key in segment}
        for segment in deepcopy(stage["segments"])
    ]
    segments[0]["text"] = "Hallo, per Token korrigiert."
    token_saved = case.api.post(
        f"/api/v1/sessions/{case.branch_session_id}/subtitles/translation/review",
        json={
            "expected_revision": stage["revision"],
            "segments": segments,
        },
        headers={**case.headers, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert token_saved.status_code == 201, token_saved.get_json()
    revision = _revision_of(case, token_saved.get_json()["artifact_id"])
    # A bare token write is its owner's own act: reviewed, and deliberate,
    # so workflow continuation reuses it instead of retranslating over it.
    assert revision is not None and revision.reviewed is True
    assert revision.attribution_json["actor"]["via"] == "token"
    assert revision.attribution_json["actor"]["token_id"] == case.token_record.id
    assert _translate_freshness(case)["settings_match"] is True


def test_subtitle_export_artifact_records_translation_lineage(case):
    queue = JobQueue(case.database)
    job = WorkflowService(case.database, queue).run_stage(
        case.branch_session_id,
        "export",
        {"export_mode": "subtitles", "subtitle_selection": "translation"},
    )
    payload = deepcopy(queue.get(job.id).payload_json)
    # The worker export entry proves a job lease when an actor is bound;
    # the direct handler call runs unbound, as in the export unit tests.
    handlers = case.services.workflow_handlers
    with execution_actor_scope(None):
        result = handlers.export(payload, lambda *_: None, threading.Event())
    assert result["artifact_ids"]
    with case.database.session() as db:
        candidates = [db.get(m.Artifact, artifact_id) for artifact_id in result["artifact_ids"]]
        subtitle_exports = [
            artifact
            for artifact in candidates
            if str(artifact.role).startswith("export") and "subtitle" in str(artifact.role)
        ]
        assert subtitle_exports, f"no subtitle export artifact in {result['artifact_ids']}"
        lineages = [
            (artifact.metadata_json or {}).get("source_translation_artifact_id")
            for artifact in subtitle_exports
        ]
        assert case.initial_artifact_id in lineages
        for artifact in subtitle_exports:
            metadata = artifact.metadata_json or {}
            if metadata.get("source_translation_artifact_id") == case.initial_artifact_id:
                assert metadata["source_translation_revision"] == 1


def test_export_manifest_carries_translation_lineage(case):
    operation = case.operations.preview(
        case.project["id"],
        [case.branch_id],
        expected_project_revision=case.project["revision"],
        action="export",
        export_kind="subtitles",
        principal=case.principal,
        target_identity=case.target,
        idempotency_key="lineage-preview-1",
    )
    confirmations = sorted(
        {
            item
            for child in operation["children"]
            for item in child.get("preview", {}).get("required_confirmations", [])
        }
    )
    started = case.operations.execute(
        operation["id"],
        operation["preview_digest"],
        confirmations,
        principal=case.principal,
        target_identity=case.target,
        idempotency_key="lineage-execute-1",
    )
    child = started["children"][0]
    with case.database.session() as db:
        record = db.get(m.SessionRecord, case.branch_session_id)
    export_path = case.services.paths.sessions / record.storage_key / "manifest-export.srt"
    export_path.write_text(
        "1\n00:00:00,000 --> 00:00:02,000\nHallo von der Quelle.\n\n"
        "2\n00:00:03,000 --> 00:00:05,000\nEine zweite Quellenzeile.\n\n"
        "3\n00:00:06,000 --> 00:00:08,000\nDie dritte Quellenzeile.\n",
        encoding="utf-8",
    )
    exported = case.services.artifacts.register(
        export_path,
        kind="srt",
        role="export_subtitle_translation",
        session_id=case.branch_session_id,
        parent_ids=[case.initial_artifact_id],
        metadata={"language": "de"},
    )
    with case.database.immediate_session() as db:
        job = db.get(m.Job, child["job_id"])
        job.status = "running"
        job.lease_owner = "lineage-test-worker"
        job.lease_generation = 1
        job.lease_expires_at = m.utcnow() + timedelta(minutes=5)
    case.services.jobs.complete(
        child["job_id"],
        "lineage-test-worker",
        {"artifact_ids": [exported.id]},
        lease_generation=1,
    )

    response = case.client.get(
        f"/api/v1/translation-project-operations/{operation['id']}/exports/manifest"
    )
    assert response.status_code == 200, response.get_json()
    languages = response.get_json()["manifest"]["languages"]
    assert languages[0]["artifacts"][0]["artifact_id"] == exported.id
    assert (
        languages[0]["artifacts"][0]["source_translation_artifact_id"] == case.initial_artifact_id
    )
    assert languages[0]["artifacts"][0]["source_translation_revision"] == 1


def _translate_freshness(case):
    from pandrator.web.workflow.workflow_prerequisites import WorkflowPrerequisiteService

    service = WorkflowPrerequisiteService(case.database, case.services.paths)
    entries = service.prerequisite_freshness(case.branch_session_id, "export")
    return next(entry for entry in entries if entry["stage"] == "translate")


def _browser_cue_save(case, transform):
    stage = case.services.subtitle_review.documents(case.branch_session_id)["stages"]["translation"]
    allowed = (
        "id",
        "turn_id",
        "source_passage_ids",
        "starts_new_turn",
        "origin_segment_id",
        "split_boundary_id",
        "start_ms",
        "end_ms",
        "text",
        "speaker",
        "review_state",
        "review_note",
        "evidence_ids",
        "uncertain_source_cue_ids",
    )
    segments = [
        {key: segment[key] for key in allowed if key in segment}
        for segment in deepcopy(stage["segments"])
    ]
    segments = transform(segments)
    head = _head(case)
    response = case.client.post(
        f"/api/v1/sessions/{case.branch_session_id}/subtitles/translation/review",
        json={
            "source_artifact_id": head["artifact_id"],
            "expected_source_hash": head["content_hash"],
            "expected_revision": stage["revision"],
            "segments": segments,
        },
        headers={**case.csrf_headers, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert response.status_code == 201, response.get_json()
    return response


def _dispatch_translation(case, translations):
    """Run one logical dispatch translation on the branch checkpoint."""
    checkpoint_id = case.branch["source_checkpoint_artifact_id"]
    created = case.client.post(
        f"/api/v1/sessions/{case.branch_session_id}/dispatch-runs",
        json={"kind": "translation", "source_artifact_id": checkpoint_id},
        headers=dict(case.csrf_headers),
    )
    assert created.status_code == 201, created.get_json()
    claimed = case.client.post(
        f"/api/v1/dispatch-runs/{created.get_json()['id']}/claim",
        json={},
        headers={**case.csrf_headers, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert claimed.status_code == 200, claimed.get_json()
    claim = claimed.get_json()
    submitted = case.client.post(
        f"/api/v1/dispatch-batches/{claim['batch_id']}/submit",
        json={
            "lease_token": claim["lease_token"],
            "result": {"kind": "translation", "translations": translations},
        },
        headers={**case.csrf_headers, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert submitted.status_code == 200, submitted.get_json()
    return claim


def test_s3_stale_write_after_cue_delete_reports_gone(case):
    # Dispatch output ids are positional (p000001, p000002, ...), the same
    # numbering a cue save renumbers to, so a stale write can land on the
    # wrong passage unless the window is checked.
    _dispatch_translation(
        case,
        [
            {"cue_id": 1, "text": "Hallo von der Quelle."},
            {"cue_id": 2, "text": "Eine zweite Quellenzeile."},
            {"cue_id": 3, "text": "Die dritte Quellenzeile."},
        ],
    )
    rows = _passages(case)["passages"]
    ids = [row["id"] for row in rows]
    assert ids == ["p000001", "p000002", "p000003"]
    head = _head(case)
    made = _post(
        case,
        _body(
            case,
            head,
            [
                (ids[1], rows[1]["text"], "Ja.", {}),
                (ids[2], rows[2]["text"], "Ja.", {}),
            ],
        ),
        key=str(uuid.uuid4()),
    )
    assert made.status_code == 201, made.get_json()
    head_b = made.get_json()["head"]

    _browser_cue_save(case, lambda segments: segments[1:])
    live = _passages(case)["passages"]
    assert [(r["id"], r["start_ms"], r["text"]) for r in live] == [
        ("p000001", 3000, "Ja."),
        ("p000002", 6000, "Ja."),
    ]

    stale = _post(
        case,
        _body(
            case,
            head_b,
            [
                (ids[1], "Ja.", "Nein, das zweite.", {}),
            ],
            rebase="passages",
        ),
        key=str(uuid.uuid4()),
    )
    assert stale.status_code == 409, stale.get_json()
    error = stale.get_json()["error"]
    assert error["code"] == "head_moved"
    assert error["details"]["conflicts"] == [
        {
            "id": ids[1],
            "reason": "gone",
            "current_text": None,
            "current_sha256": None,
        }
    ]
    assert [r["text"] for r in _passages(case)["passages"]] == ["Ja.", "Ja."]


def test_s3_race_between_plan_and_publish_replans_once(case, monkeypatch):
    rows = _passages(case)["passages"]
    ids = [row["id"] for row in rows]
    head1 = _head(case)
    review = case.services.subtitle_review
    original = review.prepare_passage_review
    fired = {"done": False}

    def racing(*args, **kwargs):
        prepared = original(*args, **kwargs)
        if not fired["done"] and not kwargs.get("dry_run"):
            fired["done"] = True
            other = _post(
                case,
                _body(
                    case,
                    head1,
                    [
                        (ids[2], rows[2]["text"], "Andere Zeile.", {}),
                    ],
                ),
                key=str(uuid.uuid4()),
            )
            assert other.status_code == 201, other.get_json()
        return prepared

    monkeypatch.setattr(review, "prepare_passage_review", racing)
    mine = _post(
        case,
        _body(
            case,
            head1,
            [
                (ids[0], rows[0]["text"], "Meine Zeile.", {}),
            ],
            rebase="passages",
        ),
        key=str(uuid.uuid4()),
    )
    assert mine.status_code == 201, mine.get_json()
    result = mine.get_json()
    assert result["applied"] == [ids[0]]
    assert result["rebased_from"] == head1["artifact_id"]
    texts = {r["id"]: r["text"] for r in _passages(case)["passages"]}
    assert texts[ids[0]] == "Meine Zeile."
    assert texts[ids[2]] == "Andere Zeile."


def test_s3_noop_writes_no_revision(case):
    head = _head(case)
    pid = case.english_ids[0]
    response = _post(
        case,
        _body(
            case,
            head,
            [
                (pid, TRANSLATION_CUES[0], TRANSLATION_CUES[0], {}),
            ],
        ),
        key=str(uuid.uuid4()),
    )
    assert response.status_code == 201, response.get_json()
    result = response.get_json()
    assert result["head"]["artifact_id"] == head["artifact_id"]
    assert result["applied"] == [pid]
    assert result["conflicts"] == []
    assert result["rebased_from"] is None
    revisions = _get(case, f"/api/v1/translation-branches/{case.branch_id}/revisions").get_json()[
        "items"
    ]
    assert len(revisions) == 1


def test_selected_older_revision_is_served_and_written(case):
    rows = _passages(case)["passages"]
    ids = [row["id"] for row in rows]
    head1 = _head(case)
    made = _post(
        case,
        _body(
            case,
            head1,
            [
                (ids[1], rows[1]["text"], "Zweite, neue Fassung.", {}),
            ],
        ),
        key=str(uuid.uuid4()),
    )
    assert made.status_code == 201, made.get_json()
    head2 = made.get_json()["head"]
    with execution_actor_scope(actor_from_principal(case.principal)):
        with case.database.immediate_session() as db:
            choose_artifact(db, case.branch_session_id, "translate", head1["artifact_id"])

    document = _passages(case)
    assert document["head"]["artifact_id"] == head1["artifact_id"]
    assert document["passages"][1]["text"] == TRANSLATION_CUES[1]
    project = _get(case, f"/api/v1/translation-projects/{case.project['id']}").get_json()
    assert (
        project["project"]["branches"][0]["selected_translation"]["artifact_id"]
        == head1["artifact_id"]
    )

    refused = _post(
        case,
        _body(
            case,
            head2,
            [
                (ids[0], rows[0]["text"], "Auf der neueren Fassung.", {}),
            ],
        ),
        key=str(uuid.uuid4()),
    )
    assert refused.status_code == 409, refused.get_json()
    assert refused.get_json()["error"]["details"]["head"]["artifact_id"] == head1["artifact_id"]

    written = _post(
        case,
        _body(
            case,
            head1,
            [
                (ids[0], rows[0]["text"], "Auf der gewählten Fassung.", {}),
            ],
        ),
        key=str(uuid.uuid4()),
    )
    assert written.status_code == 201, written.get_json()
    texts = {r["id"]: r["text"] for r in _passages(case)["passages"]}
    assert texts[ids[0]] == "Auf der gewählten Fassung."
    assert texts[ids[1]] == TRANSLATION_CUES[1]


def test_no_selected_translation_s1_s2_s3_agree(case):
    # A source update staled the only translation and no explicit selection
    # remains: S1 names no translation, so S2 and S3 must not serve or write
    # onto the stale artifact as if it were the head.
    head = _head(case)
    pid = case.english_ids[0]
    with case.database.immediate_session() as db:
        selection = db.get(m.SessionStageSelection, (case.branch_session_id, "translate"))
        assert selection is not None
        db.delete(selection)
        artifact = db.get(m.Artifact, case.initial_artifact_id)
        assert artifact is not None
        artifact.state = "stale"
        db.flush()

    project = _get(case, f"/api/v1/translation-projects/{case.project['id']}").get_json()
    branch_payload = project["project"]["branches"][0]
    assert branch_payload["translation_artifact_id"] is None
    assert branch_payload["selected_translation"] is None
    assert branch_payload["translation_status"] == "stale"

    response = _get(case, f"/api/v1/translation-branches/{case.branch_id}/passages")
    assert response.status_code == 404, response.get_json()
    assert response.get_json()["error"]["code"] == "not_found"

    # An explicit older revision is still readable by artifact id.
    explicit = _passages(case, artifact_id=case.initial_artifact_id)
    assert explicit["head"]["artifact_id"] == case.initial_artifact_id

    refused = _post(
        case,
        _body(
            case,
            head,
            [(pid, TRANSLATION_CUES[0], "Auf der veralteten Fassung.", {})],
            rebase="passages",
        ),
        key=str(uuid.uuid4()),
    )
    assert refused.status_code == 409, refused.get_json()
    error = refused.get_json()["error"]
    assert error["code"] == "head_moved"
    assert error["details"]["head"] is None
    assert error["details"]["conflicts"] == [
        {
            "id": pid,
            "reason": "gone",
            "current_text": None,
            "current_sha256": None,
        }
    ]

    revisions = _get(case, f"/api/v1/translation-branches/{case.branch_id}/revisions").get_json()[
        "items"
    ]
    assert len(revisions) == 1
    assert revisions[0]["selected"] is False


def test_s3_noop_replay_after_head_moved_and_key_conflict(case):
    # A no-op is a real answer, not an absent write: it reserves its key like
    # any other write, so a retry replays it and another body is refused.
    head = _head(case)
    pid = case.english_ids[0]
    body = _body(case, head, [(pid, TRANSLATION_CUES[0], TRANSLATION_CUES[0], {})])
    key = str(uuid.uuid4())
    first = _post(case, body, key=key)
    assert first.status_code == 201, first.get_json()
    assert first.get_json()["head"]["artifact_id"] == head["artifact_id"]

    moved = _post(
        case,
        _body(
            case,
            head,
            [
                (pid, TRANSLATION_CUES[0], "Neu geschrieben.", {}),
            ],
        ),
        key=str(uuid.uuid4()),
    )
    assert moved.status_code == 201, moved.get_json()
    head_b = moved.get_json()["head"]
    assert head_b["artifact_id"] != head["artifact_id"]

    replay = _post(case, body, key=key)
    assert replay.status_code == 201, replay.get_json()
    assert replay.headers.get("Idempotency-Replayed") == "true"
    assert replay.get_json() == first.get_json()
    assert _head(case)["artifact_id"] == head_b["artifact_id"]

    changed = deepcopy(body)
    changed["passages"][0]["text"] = "Ein anderer Text."
    conflict = _post(case, changed, key=key)
    assert conflict.status_code == 409, conflict.get_json()
    error = conflict.get_json()["error"]
    assert error["code"] == "idempotency_key_conflict"
    assert _head(case)["artifact_id"] == head_b["artifact_id"]


def test_s3_noop_race_does_not_store_a_stale_head(case, monkeypatch):
    # A no-op plans in the snapshot; if another write lands before its writer
    # opens, the answer must not be stored against the head it replaced.
    head_a = _head(case)
    pid = case.english_ids[0]
    body = _body(case, head_a, [(pid, TRANSLATION_CUES[0], TRANSLATION_CUES[0], {})])
    database = case.services.database
    original = database.immediate_session
    fired = {"done": False}
    head_b: dict = {}

    def racing_immediate_session(*args, **kwargs):
        context = original(*args, **kwargs)
        if not fired["done"]:
            fired["done"] = True
            other = _post(
                case,
                _body(
                    case,
                    head_a,
                    [
                        (pid, TRANSLATION_CUES[0], "Andere Fassung.", {}),
                    ],
                ),
                key=str(uuid.uuid4()),
            )
            assert other.status_code == 201, other.get_json()
            head_b.update(other.get_json()["head"])
        return context

    monkeypatch.setattr(database, "immediate_session", racing_immediate_session)
    key = str(uuid.uuid4())
    response = _post(case, body, key=key)
    assert fired["done"] is True
    assert head_b["artifact_id"] != head_a["artifact_id"]
    assert response.status_code == 409, response.get_json()
    error = response.get_json()["error"]
    assert error["code"] == "head_moved"
    assert error["details"]["head"]["artifact_id"] == head_b["artifact_id"]
    assert response.headers.get("Idempotency-Replayed") != "true"

    # The failed request kept no answer: a retry must not replay head A.
    monkeypatch.setattr(database, "immediate_session", original)
    retry = _post(case, body, key=key)
    assert retry.status_code == 409, retry.get_json()
    assert retry.get_json()["error"]["details"]["head"]["artifact_id"] == head_b["artifact_id"]
    assert retry.headers.get("Idempotency-Replayed") != "true"
    assert _head(case)["artifact_id"] == head_b["artifact_id"]


def test_s3_no_head_answers_head_moved_before_passage_validation(case):
    # A fresh branch has no live head and its expected artifact is gone, so
    # nothing can be validated against it: the caller gets the conflict.
    with case.database.immediate_session() as db:
        selection = db.get(m.SessionStageSelection, (case.branch_session_id, "translate"))
        assert selection is not None
        db.delete(selection)
        artifact = db.get(m.Artifact, case.initial_artifact_id)
        assert artifact is not None
        artifact.state = "deleted"
        db.flush()

    body = _body(
        case,
        {"artifact_id": case.initial_artifact_id, "revision": 1},
        [("no-such-passage", "anything", "Text.", {})],
        rebase="passages",
    )
    response = _post(case, body, key=str(uuid.uuid4()))
    assert response.status_code == 409, response.get_json()
    error = response.get_json()["error"]
    assert error["code"] == "head_moved"
    assert error["details"]["head"] is None
    assert error["details"]["conflicts"] == []


def test_s3_review_field_change_needs_a_matching_hash(case):
    head = _head(case)
    pid = case.english_ids[0]
    noop = _post(
        case,
        _body(
            case,
            head,
            [
                (pid, TRANSLATION_CUES[0], TRANSLATION_CUES[0], {}),
            ],
        ),
        key=str(uuid.uuid4()),
    )
    assert noop.status_code == 201, noop.get_json()

    # Equal text, but a review field changed on a hash the caller never read.
    stale = _body(
        case,
        head,
        [
            (
                pid,
                "Ein anderer früherer Text.",
                TRANSLATION_CUES[0],
                {"review_note": "Neue Notiz"},
            )
        ],
    )
    stale["passages"][0]["expected_text_sha256"] = _sha("Ein anderer früherer Text.")
    refused = _post(case, stale, key=str(uuid.uuid4()))
    assert refused.status_code == 409, refused.get_json()
    assert refused.get_json()["error"]["code"] == "head_moved"
    assert refused.get_json()["error"]["details"]["conflicts"] == [
        {
            "id": pid,
            "reason": "changed",
            "current_text": TRANSLATION_CUES[0],
            "current_sha256": _sha(TRANSLATION_CUES[0]),
        }
    ]
    rows = {r["id"]: r for r in _passages(case)["passages"]}
    assert rows[pid]["review_note"] == ""

    # The same review change with the live hash still applies.
    fresh = _post(
        case,
        _body(
            case,
            head,
            [
                (
                    pid,
                    TRANSLATION_CUES[0],
                    TRANSLATION_CUES[0],
                    {"review_note": "Neue Notiz"},
                )
            ],
        ),
        key=str(uuid.uuid4()),
    )
    assert fresh.status_code == 201, fresh.get_json()
    rows = {r["id"]: r for r in _passages(case)["passages"]}
    assert rows[pid]["review_note"] == "Neue Notiz"


def test_s3_noop_reports_rebased_from(case):
    rows = _passages(case)["passages"]
    ids = [row["id"] for row in rows]
    head1 = _head(case)
    written = _post(
        case,
        _body(
            case,
            head1,
            [
                (ids[1], rows[1]["text"], "Zweite, neue Fassung.", {}),
            ],
        ),
        key=str(uuid.uuid4()),
    )
    assert written.status_code == 201, written.get_json()
    head2 = written.get_json()["head"]

    # Already equal on the new head, based on the old one: a rebased no-op.
    stale = _body(
        case,
        head1,
        [
            (ids[1], rows[1]["text"], "Zweite, neue Fassung.", {}),
        ],
        rebase="passages",
    )
    noop = _post(case, stale, key=str(uuid.uuid4()))
    assert noop.status_code == 201, noop.get_json()
    assert noop.get_json()["head"]["artifact_id"] == head2["artifact_id"]
    assert noop.get_json()["rebased_from"] == head1["artifact_id"]

    planned = deepcopy(stale)
    planned["dry_run"] = True
    dry = _post(case, planned, key=str(uuid.uuid4()))
    assert dry.status_code == 200, dry.get_json()
    assert dry.get_json()["rebased_from"] == head1["artifact_id"]


def test_s3_final_conflict_read_is_authorised(case, monkeypatch):
    head = _head(case)
    body = _body(case, head, [(case.english_ids[0], TRANSLATION_CUES[0], "Neu.", {})])
    import pandrator.web.languages.translation_project_routes as project_routes

    calls = {"n": 0}
    original = project_routes.require_translation_project_access

    def counting(db, context, project_id, action):
        calls["n"] += 1
        # Both attempts authorise once (in their read snapshot) and the final
        # conflict read is the third: revoke access exactly there.
        if calls["n"] >= 3:
            raise AccessDenied()
        return original(db, context, project_id, action)

    monkeypatch.setattr(project_routes, "require_translation_project_access", counting)

    def boom(*args, **kwargs):
        raise RuntimeError("Subtitle source file is missing.")

    monkeypatch.setattr(case.services.subtitle_review, "prepare_passage_review", boom)
    response = _post(case, body, key=str(uuid.uuid4()))
    assert calls["n"] >= 3
    assert response.status_code == 403, response.get_json()
    assert response.get_json()["error"]["code"] == "forbidden"


def test_s3_missing_source_file_is_not_reported_as_head_moved(case, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("Subtitle source file is missing.")

    monkeypatch.setattr(case.services.subtitle_review, "prepare_passage_review", boom)
    head = _head(case)
    body = _body(case, head, [(case.english_ids[0], TRANSLATION_CUES[0], "Neu.", {})])
    response = _post(case, body, key=str(uuid.uuid4()))
    assert response.status_code == 409, response.get_json()
    error = response.get_json()["error"]
    assert error["code"] == "revision_conflict"
    assert "missing" in error["message"]
    # The actual answer fits its published alternative in S3's 409 union.
    BranchRevisionConflictError.model_validate(response.get_json())


def test_s3_selection_change_before_publish_replans(case, monkeypatch):
    rows = _passages(case)["passages"]
    ids = [row["id"] for row in rows]
    head1 = _head(case)
    made = _post(
        case,
        _body(
            case,
            head1,
            [
                (ids[1], rows[1]["text"], "Zweite, neue Fassung.", {}),
            ],
        ),
        key=str(uuid.uuid4()),
    )
    assert made.status_code == 201, made.get_json()
    head2 = made.get_json()["head"]

    review = case.services.subtitle_review
    original = review.prepare_passage_review
    fired = {"done": False}

    def selecting(*args, **kwargs):
        prepared = original(*args, **kwargs)
        if not fired["done"] and not kwargs.get("dry_run"):
            fired["done"] = True
            with execution_actor_scope(actor_from_principal(case.principal)):
                with case.database.immediate_session() as db:
                    choose_artifact(db, case.branch_session_id, "translate", head1["artifact_id"])
        return prepared

    monkeypatch.setattr(review, "prepare_passage_review", selecting)
    response = _post(
        case,
        _body(
            case,
            head2,
            [
                (ids[0], rows[0]["text"], "Auf der neueren Fassung.", {}),
            ],
        ),
        key=str(uuid.uuid4()),
    )
    assert response.status_code == 409, response.get_json()
    error = response.get_json()["error"]
    assert error["code"] == "head_moved"
    assert error["details"]["head"]["artifact_id"] == head1["artifact_id"]
    assert (
        len(
            _get(case, f"/api/v1/translation-branches/{case.branch_id}/revisions").get_json()[
                "items"
            ]
        )
        == 2
    )


def test_s1_composition_hash_is_null_without_a_saved_hash(case):
    with case.database.immediate_session() as db:
        artifact = db.get(m.Artifact, case.initial_artifact_id)
        revision_id = (artifact.metadata_json or {}).get("revision_id")
        revision = db.get(m.DocumentRevision, revision_id)
        assert revision is not None
        revision.settings_hash = None
        metadata = dict(artifact.metadata_json or {})
        metadata.pop("composition_hash", None)
        artifact.metadata_json = metadata
        db.flush()

    project = _get(case, f"/api/v1/translation-projects/{case.project['id']}").get_json()
    selected = project["project"]["branches"][0]["selected_translation"]
    assert selected["artifact_id"] == case.initial_artifact_id
    assert selected["composition_hash"] is None
    assert _passages(case)["head"]["composition_hash"] is None


def test_s3_dry_run_runtime_error_is_not_a_500(case, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("Subtitle document head changed; refresh the review.")

    monkeypatch.setattr(case.services.subtitle_review, "prepare_passage_review", boom)
    head = _head(case)
    pid = case.english_ids[0]
    body = _body(case, head, [(pid, TRANSLATION_CUES[0], "Entwurf.", {})])
    body["dry_run"] = True
    response = _post(case, body, key=str(uuid.uuid4()))
    assert response.status_code == 409, response.get_json()
    # The head never moved, so the original failure is surfaced rather than
    # being reported as a stale head.
    assert response.get_json()["error"]["code"] == "revision_conflict"


def _hold_body(case=None, **overrides):
    body = {
        "holder": "iarf-network",
        "ref": "subtitle.track-9:de",
        "label": "Gudrun's review",
        "expires_at": None,
        "request_key": str(uuid.uuid4()),
    }
    body.update(overrides)
    return body


def _post_hold(case, body):
    return case.api.post(
        f"/api/v1/translation-branches/{case.branch_id}/holds",
        json=body,
        headers=case.headers,
    )


def _release_hold(case, hold_id, body):
    return case.api.post(
        f"/api/v1/translation-branches/{case.branch_id}/holds/{hold_id}/release",
        json=body,
        headers=case.headers,
    )


def test_s5_hold_create_replay_conflict_release_and_s1(case):
    body = _hold_body(case)
    created = _post_hold(case, body)
    assert created.status_code == 201, created.get_json()
    hold = created.get_json()["hold"]
    assert set(hold) == {
        "id",
        "revision",
        "holder",
        "ref",
        "label",
        "created_at",
        "expires_at",
        "released_at",
        "attribution",
        "release_note",
        "release_attribution",
        "overrides",
    }
    assert hold["release_note"] is None
    assert hold["release_attribution"] is None
    assert hold["overrides"] == []
    assert hold["revision"] == 1
    assert hold["holder"] == "iarf-network"
    assert hold["ref"] == "subtitle.track-9:de"
    assert hold["label"] == "Gudrun's review"
    assert hold["created_at"].endswith("+00:00")
    assert hold["expires_at"] is None
    assert hold["released_at"] is None
    expected_attribution = {
        "actor": {
            "user_id": case.principal.user_id,
            "via": "token",
            "token_id": case.token_record.id,
        },
        "on_behalf_of": None,
        "note": "",
    }
    assert hold["attribution"] == expected_attribution

    replay = _post_hold(case, body)
    assert replay.status_code == 201, replay.get_json()
    assert replay.headers.get("Idempotency-Replayed") == "true"
    assert replay.get_json() == created.get_json()

    changed = deepcopy(body)
    changed["label"] = "Another label"
    conflict = _post_hold(case, changed)
    assert conflict.status_code == 409, conflict.get_json()
    assert conflict.get_json()["error"]["code"] == "idempotency_key_conflict"

    project = _get(case, f"/api/v1/translation-projects/{case.project['id']}").get_json()
    branch = next(item for item in project["project"]["branches"] if item["id"] == case.branch_id)
    assert branch["holds"] == [hold]
    listed = _get(case, f"/api/v1/translation-branches/{case.branch_id}/holds")
    assert listed.status_code == 200
    assert listed.get_json() == {"holds": [hold]}

    stale = _release_hold(
        case,
        hold["id"],
        {"expected_revision": hold["revision"] + 1, "note": "Reviewed."},
    )
    assert stale.status_code == 409, stale.get_json()
    assert stale.get_json()["error"]["code"] == "revision_conflict"
    released = _release_hold(
        case,
        hold["id"],
        {"expected_revision": hold["revision"], "note": "Reviewed by the owner."},
    )
    assert released.status_code == 200, released.get_json()
    released_hold = released.get_json()["hold"]
    assert released_hold["revision"] == hold["revision"] + 1
    assert released_hold["released_at"] is not None
    assert released_hold["released_at"].endswith("+00:00")
    assert released_hold["attribution"] == expected_attribution
    assert released_hold["release_note"] == "Reviewed by the owner."
    assert released_hold["release_attribution"] == {
        **expected_attribution,
        "note": "Reviewed by the owner.",
    }
    with case.database.session() as db:
        row = db.get(m.TranslationBranchHold, hold["id"])
        assert row is not None
        assert row.release_note == "Reviewed by the owner."
        assert row.release_attribution_json == {
            **expected_attribution,
            "note": "Reviewed by the owner.",
        }
    project = _get(case, f"/api/v1/translation-projects/{case.project['id']}").get_json()
    branch = next(item for item in project["project"]["branches"] if item["id"] == case.branch_id)
    assert branch["holds"] == []
    assert _get(case, f"/api/v1/translation-branches/{case.branch_id}/holds").get_json() == {
        "holds": []
    }
    second = _release_hold(
        case,
        hold["id"],
        {"expected_revision": released_hold["revision"], "note": "Again."},
    )
    assert second.status_code == 409, second.get_json()


def test_s5_expired_hold_is_not_live_and_does_not_refuse(case):
    past = (m.utcnow() - timedelta(minutes=1)).isoformat()
    created = _post_hold(case, _hold_body(case, expires_at=past))
    assert created.status_code == 201, created.get_json()
    hold = created.get_json()["hold"]
    assert hold["expires_at"] is not None and hold["expires_at"].endswith("+00:00")
    project = _get(case, f"/api/v1/translation-projects/{case.project['id']}").get_json()
    branch = next(item for item in project["project"]["branches"] if item["id"] == case.branch_id)
    assert branch["holds"] == []
    assert _get(case, f"/api/v1/translation-branches/{case.branch_id}/holds").get_json() == {
        "holds": []
    }
    dispatched = case.api.post(
        f"/api/v1/sessions/{case.branch_session_id}/dispatch-runs",
        json={
            "kind": "translation",
            "source_artifact_id": case.branch["source_checkpoint_artifact_id"],
        },
        headers=case.headers,
    )
    assert dispatched.status_code == 201, dispatched.get_json()


def test_s5_hold_replays_from_its_request_key_after_receipt_expiry(case):
    body = _hold_body(case, request_key=str(uuid.uuid4()))
    created = _post_hold(case, body)
    assert created.status_code == 201, created.get_json()
    hold = created.get_json()["hold"]
    with case.database.immediate_session() as db:
        db.execute(
            delete(m.ApiIdempotency).where(
                m.ApiIdempotency.operation_id == "createTranslationBranchHold",
                m.ApiIdempotency.idempotency_key == body["request_key"],
            )
        )
    replay = _post_hold(case, body)
    assert replay.status_code == 201, replay.get_json()
    assert replay.headers.get("Idempotency-Replayed") == "true"
    assert replay.get_json()["hold"]["id"] == hold["id"]
    changed = deepcopy(body)
    changed["label"] = "Changed body"
    conflict = _post_hold(case, changed)
    assert conflict.status_code == 409, conflict.get_json()
    assert conflict.get_json()["error"]["code"] == "idempotency_key_conflict"
    with case.database.session() as db:
        holds = list(
            db.scalars(
                select(m.TranslationBranchHold).where(
                    m.TranslationBranchHold.branch_id == case.branch_id
                )
            )
        )
        assert len(holds) == 1
        assert holds[0].request_key == body["request_key"]


def test_s5_released_and_overridden_holds_are_readable_with_include_all(case):
    from pandrator.web.jobs.review_holds import record_hold_override

    body = _hold_body(case, label="Overridden hold")
    created = _post_hold(case, body)
    assert created.status_code == 201, created.get_json()
    hold = created.get_json()["hold"]
    attribution = {
        "actor": {
            "user_id": case.principal.user_id,
            "via": "token",
            "token_id": case.token_record.id,
        },
        "on_behalf_of": None,
        "note": "Override note",
    }
    with case.database.immediate_session() as db:
        row = db.get(m.TranslationBranchHold, hold["id"])
        record_hold_override(
            db,
            row,
            operation_id="operation-1",
            note="Override note",
            attribution=attribution,
        )
    released = _release_hold(
        case,
        hold["id"],
        {"expected_revision": hold["revision"] + 1, "note": "Release note"},
    )
    assert released.status_code == 200, released.get_json()
    expired = _post_hold(
        case,
        _hold_body(
            case,
            label="Expired hold",
            expires_at=(m.utcnow() - timedelta(minutes=1)).isoformat(),
        ),
    ).get_json()["hold"]

    assert _get(case, f"/api/v1/translation-branches/{case.branch_id}/holds").get_json() == {
        "holds": []
    }
    response = _get(case, f"/api/v1/translation-branches/{case.branch_id}/holds?include=all")
    assert response.status_code == 200, response.get_json()
    by_id = {item["id"]: item for item in response.get_json()["holds"]}
    assert set(by_id) == {hold["id"], expired["id"]}
    released_item = by_id[hold["id"]]
    assert released_item["release_note"] == "Release note"
    assert released_item["release_attribution"] == {
        **attribution,
        "note": "Release note",
    }
    assert released_item["released_at"] is not None
    assert released_item["overrides"] == [
        {
            "operation_id": "operation-1",
            "note": "Override note",
            "attribution": attribution,
            "created_at": released_item["overrides"][0]["created_at"],
        }
    ]
    assert released_item["overrides"][0]["created_at"]
    expired_item = by_id[expired["id"]]
    assert expired_item["release_note"] is None
    assert expired_item["release_attribution"] is None
    assert expired_item["overrides"] == []


def _seed_generation_plan(case):
    plan = case.services.generation.create_plan(
        case.branch_session_id,
        source_revision_id=case.initial_revision_id,
        settings={
            "_source_artifact_id": case.initial_artifact_id,
            "_source_content_hash": case.initial_hash,
            "_prepared_for_review": True,
        },
        segments=[{"text": TRANSLATION_CUES[0], "language": "de"}],
    )
    return plan["active_revision_id"]


def test_s5_hold_refuses_generation_dispatch_and_speech_dispatch_and_allows_subtitle_export(case):
    created = _post_hold(case, _hold_body(case, label="German review 42"))
    assert created.status_code == 201, created.get_json()
    hold = created.get_json()["hold"]

    with case.database.session() as db:
        dispatch_before = db.scalar(select(m.DispatchRun.session_id))
    refused_dispatch = case.api.post(
        f"/api/v1/sessions/{case.branch_session_id}/dispatch-runs",
        json={
            "kind": "translation",
            "source_artifact_id": case.branch["source_checkpoint_artifact_id"],
        },
        headers=case.headers,
    )
    assert refused_dispatch.status_code == 409, refused_dispatch.get_json()
    error = refused_dispatch.get_json()["error"]
    assert error["code"] == "review_hold_active"
    assert error["details"] == {"holds": [hold]}
    assert "German review 42" in error["message"]
    with case.database.session() as db:
        assert db.scalar(select(m.DispatchRun.session_id)) == dispatch_before

    refused_speech = case.api.post(
        f"/api/v1/sessions/{case.branch_session_id}/speech-optimization-dispatch-runs",
        json={},
        headers=case.headers,
    )
    assert refused_speech.status_code == 409, refused_speech.get_json()
    assert refused_speech.get_json()["error"]["code"] == "review_hold_active"
    assert refused_speech.get_json()["error"]["details"] == {"holds": [hold]}

    _seed_generation_plan(case)
    refused_generation = case.api.post(
        f"/api/v1/sessions/{case.branch_session_id}/generation-runs",
        json={"allow_without_speaker_plan": True},
        headers=case.headers,
    )
    assert refused_generation.status_code == 409, refused_generation.get_json()
    assert refused_generation.get_json()["error"]["code"] == "review_hold_active"
    assert refused_generation.get_json()["error"]["details"] == {"holds": [hold]}
    with case.database.session() as db:
        assert (
            db.scalar(
                select(m.GenerationRun.id).where(
                    m.GenerationRun.session_id == case.branch_session_id
                )
            )
            is None
        )

    preview = case.api.post(
        f"/api/v1/translation-projects/{case.project['id']}/operations/preview",
        json={
            "selected_branch_ids": [case.branch_id],
            "expected_project_revision": case.project["revision"],
            "action": "export",
            "export_kind": "subtitles",
        },
        headers={**case.headers, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert preview.status_code == 201, preview.get_json()
    operation = preview.get_json()
    assert operation["eligible_count"] == 1
    started = case.api.post(
        f"/api/v1/translation-project-operations/{operation['id']}/execute",
        json={
            "preview_digest": operation["preview_digest"],
            "accepted_confirmations": [],
        },
        headers={**case.headers, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert started.status_code == 202, started.get_json()
    assert started.get_json()["children"][0]["state"] == "queued"
    with case.database.session() as db:
        jobs = list(
            db.scalars(
                select(m.Job).where(
                    m.Job.session_id == case.branch_session_id,
                    m.Job.kind == "export.create",
                )
            )
        )
        assert len(jobs) == 1
        assert jobs[0].payload_json["settings"]["export_mode"] == "subtitles"


def test_hold_refuses_dispatch_submit_finalize_and_claim_fails_open_job(case):
    from pandrator.web.jobs.review_holds import ReviewHoldActive

    queued_job = case.services.jobs.enqueue("noop", {}, session_id=case.branch_session_id)
    checkpoint_id = case.branch["source_checkpoint_artifact_id"]
    created = case.client.post(
        f"/api/v1/sessions/{case.branch_session_id}/dispatch-runs",
        json={"kind": "translation", "source_artifact_id": checkpoint_id},
        headers=dict(case.csrf_headers),
    )
    assert created.status_code == 201, created.get_json()
    run = created.get_json()
    claimed = case.client.post(
        f"/api/v1/dispatch-runs/{run['id']}/claim",
        json={},
        headers={**case.csrf_headers, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert claimed.status_code == 200, claimed.get_json()
    claim = claimed.get_json()
    cues = claim["batch"]["cues"]
    translations = [
        {"cue_id": cue.get("cue_id", index + 1), "text": cue["text"]}
        for index, cue in enumerate(cues)
    ]
    submit_body = {
        "lease_token": claim["lease_token"],
        "result": {"kind": "translation", "translations": translations},
    }

    hold_response = _post_hold(case, _hold_body(case, label="Run hold"))
    assert hold_response.status_code == 201, hold_response.get_json()
    hold_payload = hold_response.get_json()
    hold = hold_payload["hold"]
    open_work = hold_payload["open_work"]
    assert any(item["id"] == run["id"] for item in open_work["dispatch_runs"])
    assert any(item["id"] == queued_job.id for item in open_work["jobs"])

    claimed_job = case.services.jobs.claim("hold-claim-worker")
    assert claimed_job is None
    with case.database.session() as db:
        failed_job = db.get(m.Job, queued_job.id)
        assert failed_job.status == "failed"
        assert failed_job.error_code == "review_hold_active"
        assert failed_job.result_json == {"holds": [hold]}
        assert "Run hold" in failed_job.error_message

    refused = case.client.post(
        f"/api/v1/dispatch-batches/{claim['batch_id']}/submit",
        json=submit_body,
        headers={**case.csrf_headers, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert refused.status_code == 409, refused.get_json()
    assert refused.get_json()["error"]["code"] == "review_hold_active"
    assert refused.get_json()["error"]["details"] == {"holds": [hold]}
    with case.database.session() as db:
        still_open = db.get(m.DispatchRun, run["id"])
        assert still_open.status not in {"completed", "failed", "canceled"}

    released = _release_hold(
        case,
        hold["id"],
        {"expected_revision": hold["revision"], "note": "Done."},
    )
    assert released.status_code == 200, released.get_json()
    accepted = case.client.post(
        f"/api/v1/dispatch-batches/{claim['batch_id']}/submit",
        json=submit_body,
        headers={**case.csrf_headers, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert accepted.status_code == 200, accepted.get_json()
    assert accepted.get_json()["finalized"] is True

    created_second = case.client.post(
        f"/api/v1/sessions/{case.branch_session_id}/dispatch-runs",
        json={"kind": "translation", "source_artifact_id": checkpoint_id},
        headers=dict(case.csrf_headers),
    )
    assert created_second.status_code == 201, created_second.get_json()
    second = created_second.get_json()
    claimed_second = case.client.post(
        f"/api/v1/dispatch-runs/{second['id']}/claim",
        json={},
        headers={**case.csrf_headers, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert claimed_second.status_code == 200, claimed_second.get_json()
    second_claim = claimed_second.get_json()
    second_cues = second_claim["batch"]["cues"]
    second_result = {
        "kind": "translation",
        "translations": [
            {"cue_id": cue.get("cue_id", index + 1), "text": cue["text"]}
            for index, cue in enumerate(second_cues)
        ],
    }
    with case.database.immediate_session() as db:
        case.services.dispatch.submit_in_session(
            db,
            batch_id=second_claim["batch_id"],
            lease_token=second_claim["lease_token"],
            submission_key=str(uuid.uuid4()),
            result=second_result,
            response_text=None,
        )
    with case.database.session() as db:
        assert db.get(m.DispatchRun, second["id"]).status == "finalizing"
    second_hold_response = _post_hold(case, _hold_body(case, label="Finalize hold"))
    assert second_hold_response.status_code == 201, second_hold_response.get_json()
    second_hold = second_hold_response.get_json()["hold"]
    with pytest.raises(ReviewHoldActive) as caught:
        case.services.dispatch.finalize_pending(second["id"])
    assert caught.value.holds[0]["label"] == "Finalize hold"
    with case.database.session() as db:
        assert db.get(m.DispatchRun, second["id"]).status == "finalizing"
    _release_hold(
        case,
        second_hold["id"],
        {"expected_revision": second_hold["revision"], "note": "Done."},
    )
    finished = case.services.dispatch.finalize_pending(second["id"])
    assert finished[0]["status"] == "completed"
    assert finished[0]["finalized"] is True


def test_hold_previews_skip_generate_translate_and_media_export(case):
    _seed_generation_plan(case)
    hold = _post_hold(case, _hold_body(case, label="Preview hold")).get_json()["hold"]
    for action, export_kind in (
        ("generate", "configured"),
        ("translate", "configured"),
        ("export", "configured"),
    ):
        preview = case.api.post(
            f"/api/v1/translation-projects/{case.project['id']}/operations/preview",
            json={
                "selected_branch_ids": [case.branch_id],
                "expected_project_revision": case.project["revision"],
                "action": action,
                "export_kind": export_kind,
            },
            headers={**case.headers, "Idempotency-Key": str(uuid.uuid4())},
        )
        assert preview.status_code == 201, (action, preview.get_json())
        operation = preview.get_json()
        child = operation["children"][0]
        assert child["state"] == "skipped", (action, child)
        assert child["holds"] == [hold], (action, child)
        assert operation["eligible_count"] == 0
        assert "Preview hold" in child["reason"]


def test_s2_pairs_passages_with_english_from_a_corrected_input(case):
    with case.database.session() as db:
        record = db.get(m.SessionRecord, case.branch_session_id)
        branch_dir = case.services.paths.sessions / record.storage_key
    corrected_path = branch_dir / "corrected-english.srt"
    corrected_cues = (
        (0, 2000, "Hello from the corrected source."),
        (3000, 5000, "A second corrected line."),
        (6000, 8000, "The third corrected line."),
    )
    corrected_path.write_text(_srt(corrected_cues), encoding="utf-8")
    corrected = case.services.artifacts.register(
        corrected_path,
        kind="srt",
        role="correction",
        session_id=case.branch_session_id,
        parent_ids=[case.branch["source_checkpoint_artifact_id"]],
        metadata={"language": "en"},
    )
    case.services.workflow_handlers.subtitles.store_srt_document(
        case.branch_session_id, corrected, "correction", language="en"
    )
    with case.database.session() as db:
        corrected_rows = source_passages(db, db.get(m.Artifact, corrected.id))
        assert [row["text"] for row in corrected_rows] == [text for _, _, text in corrected_cues]
        corrected_ids = [row["id"] for row in corrected_rows]

    translation_path = branch_dir / "corrected-translation.srt"
    new_texts = (
        "Hallo aus der korrigierten Quelle.",
        "Eine neue zweite Zeile.",
        "Die dritte neue Zeile.",
    )
    translation_path.write_text(
        _srt([(s, e, t) for (s, e, _), t in zip(corrected_cues, new_texts, strict=True)]),
        encoding="utf-8",
    )
    translated = case.services.artifacts.register(
        translation_path,
        kind="srt",
        role="translation",
        session_id=case.branch_session_id,
        parent_ids=[corrected.id],
        metadata={
            "language": "de",
            "source_artifact_id": corrected.id,
            "source_revision_id": (corrected.metadata_json or {}).get("revision_id"),
        },
    )
    logical = [
        {
            "id": row["id"],
            "text": text,
            "start_ms": row["start_ms"],
            "end_ms": row["end_ms"],
            "speaker": str(row.get("speaker") or ""),
            "source_passage_ids": [row["id"]],
            "source_cue_ids": list(row.get("source_cue_ids") or []),
        }
        for row, text in zip(corrected_rows, new_texts, strict=True)
    ]
    case.services.workflow_handlers.subtitles.store_srt_document(
        case.branch_session_id,
        translated,
        "translation",
        language="de",
        parent_artifact=corrected,
        logical_passages=logical,
    )
    with execution_actor_scope(actor_from_principal(case.principal)):
        with case.database.immediate_session() as db:
            choose_artifact(db, case.branch_session_id, "translate", translated.id)

    document = _passages(case)
    assert document["head"]["artifact_id"] == translated.id
    assert document["source"] == {
        "artifact_id": corrected.id,
        "content_hash": corrected.content_hash,
    }
    assert [row["source_text"] for row in document["passages"]] == [
        text for _, _, text in corrected_cues
    ]
    assert [row["source_sha256"] for row in document["passages"]] == [
        _sha(text) for _, _, text in corrected_cues
    ]
    assert [row["id"] for row in document["passages"]] == corrected_ids

    # S3 publishes a new head without a top-level source_artifact_id; the
    # English it was translated from stays the corrected input through the
    # parent translation chain.
    edited = _post(
        case,
        _body(
            case,
            document["head"],
            [
                (
                    corrected_ids[1],
                    new_texts[1],
                    "Eine noch bessere zweite Zeile.",
                    {},
                )
            ],
        ),
        key=str(uuid.uuid4()),
    )
    assert edited.status_code == 201, edited.get_json()
    head_after_write = edited.get_json()["head"]
    assert head_after_write["artifact_id"] != translated.id
    after_write = _passages(case)
    assert after_write["source"] == {
        "artifact_id": corrected.id,
        "content_hash": corrected.content_hash,
    }
    assert [row["source_text"] for row in after_write["passages"]] == [
        text for _, _, text in corrected_cues
    ]

    # A passage that cannot be mapped to the corrected input keeps null English.
    with case.database.immediate_session() as db:
        artifact = db.get(m.Artifact, head_after_write["artifact_id"])
        metadata = deepcopy(artifact.metadata_json)
        packet = metadata["logical_passages"]
        packet["items"][0]["source_passage_ids"] = ["missing-passage"]
        packet["items"][0]["start_ms"] = 2500
        packet["items"][0]["end_ms"] = 5500
        artifact.metadata_json = metadata
    unmapped = _passages(case)["passages"][0]
    assert unmapped["source_text"] is None
    assert unmapped["source_sha256"] is None


def test_s2_pairs_passages_with_english_after_a_correction_run(case):
    before_source = _passages(case)["source"]
    created = case.client.post(
        f"/api/v1/sessions/{case.branch_session_id}/dispatch-runs",
        json={"kind": "correction", "source_artifact_id": case.initial_artifact_id},
        headers=dict(case.csrf_headers),
    )
    assert created.status_code == 201, created.get_json()
    claimed = case.client.post(
        f"/api/v1/dispatch-runs/{created.get_json()['id']}/claim",
        json={},
        headers={**case.csrf_headers, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert claimed.status_code == 200, claimed.get_json()
    claim = claimed.get_json()
    cue = claim["batch"]["cues"][0]
    cue_id = cue.get("cue_id", 1)
    submitted = case.client.post(
        f"/api/v1/dispatch-batches/{claim['batch_id']}/submit",
        json={
            "lease_token": claim["lease_token"],
            "result": {
                "kind": "correction",
                "operations": [
                    {
                        "action": "edit",
                        "cue_ids": [cue_id],
                        "texts": [cue["text"] + " korrigiert"],
                    }
                ],
            },
        },
        headers={**case.csrf_headers, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert submitted.status_code == 200, submitted.get_json()
    artifact_id = submitted.get_json()["result_artifact_id"]
    assert artifact_id and artifact_id != case.initial_artifact_id

    document = _passages(case)
    assert document["head"]["artifact_id"] == artifact_id
    assert document["source"] == before_source
    assert document["passages"][0]["source_text"] == SOURCE_CUES[0][2]
    assert document["passages"][0]["source_text"] != TRANSLATION_CUES[0]


def test_s7_branch_outputs_keep_dub_lineage_before_and_after_stamping(case):
    revision_id = _seed_generation_plan(case)
    # Build one old-style dub audio (no stamped lineage) through its assembly
    # provenance, and one new-style dub audio stamped at creation.
    with case.database.session() as db:
        record = db.get(m.SessionRecord, case.branch_session_id)
        session_dir = case.services.paths.sessions / record.storage_key
    old_path = session_dir / "old-assembly.wav"
    old_path.write_bytes(b"old dub audio")
    old_audio = case.services.artifacts.register(
        old_path,
        kind="audio",
        role="assembled_audio",
        session_id=case.branch_session_id,
        parent_ids=[],
        metadata={},
    )
    with case.database.immediate_session() as db:
        assembly = m.OutputAssembly(
            session_id=case.branch_session_id,
            status="completed",
            settings_json={"plan_revision_id": revision_id},
            artifact_id=old_audio.id,
        )
        db.add(assembly)
        db.flush()
        artifact = db.get(m.Artifact, old_audio.id)
        artifact.metadata_json = {
            **(artifact.metadata_json or {}),
            "output_assembly_id": assembly.id,
        }

    new_path = session_dir / "new-assembly.wav"
    new_path.write_bytes(b"new dub audio")
    new_audio = case.services.artifacts.register(
        new_path,
        kind="audio",
        role="assembled_audio",
        session_id=case.branch_session_id,
        parent_ids=[case.initial_artifact_id],
        metadata={
            "source_translation_artifact_id": case.initial_artifact_id,
            "source_translation_revision": 1,
        },
    )
    video_path = session_dir / "dubbed-video.mp4"
    video_path.write_bytes(b"dub video bytes")
    old_video = case.services.artifacts.register(
        video_path,
        kind="export",
        role="export",
        session_id=case.branch_session_id,
        parent_ids=[old_audio.id],
        metadata={"audio_mode": "dubbed"},
    )
    mixed_video_path = session_dir / "mixed-video.mp4"
    mixed_video_path.write_bytes(b"mixed dub video bytes")
    mixed_video = case.services.artifacts.register(
        mixed_video_path,
        kind="export",
        role="export",
        session_id=case.branch_session_id,
        parent_ids=[old_audio.id],
        metadata={"audio_mode": "mixed"},
    )
    source_video_path = session_dir / "source-video.mp4"
    source_video_path.write_bytes(b"source-preserved video bytes")
    case.services.artifacts.register(
        source_video_path,
        kind="export",
        role="export",
        session_id=case.branch_session_id,
        parent_ids=[old_audio.id],
        metadata={"audio_mode": "preserve"},
    )
    missing_mode_path = session_dir / "unknown-mode-video.mp4"
    missing_mode_path.write_bytes(b"unknown mode video bytes")
    case.services.artifacts.register(
        missing_mode_path,
        kind="export",
        role="export",
        session_id=case.branch_session_id,
        parent_ids=[old_audio.id],
        metadata={},
    )
    subtitle_path = session_dir / "exported.srt"
    subtitle_path.write_text("1\n00:00:00,000 --> 00:00:01,000\nHallo.\n", encoding="utf-8")
    subtitle = case.services.artifacts.register(
        subtitle_path,
        kind="srt",
        role="export_subtitle_translation",
        session_id=case.branch_session_id,
        parent_ids=[case.initial_artifact_id],
        metadata={
            "source_translation_artifact_id": case.initial_artifact_id,
            "source_translation_revision": 1,
        },
    )

    audio_response = _get(
        case, f"/api/v1/translation-branches/{case.branch_id}/outputs?kind=dub_audio"
    )
    assert audio_response.status_code == 200, audio_response.get_json()
    audio_items = audio_response.get_json()["items"]
    by_id = {item["artifact_id"]: item for item in audio_items}
    assert set(by_id) == {old_audio.id, new_audio.id}
    for artifact_id in (old_audio.id, new_audio.id):
        item = by_id[artifact_id]
        assert set(item) == {
            "artifact_id",
            "kind",
            "sha256",
            "size_bytes",
            "created_at",
            "source_translation_artifact_id",
            "source_translation_revision",
            "operation_id",
        }
        assert item["kind"] == "dub_audio"
        assert item["source_translation_artifact_id"] == case.initial_artifact_id
        assert item["source_translation_revision"] == 1
        assert item["operation_id"] is None
        assert item["created_at"].endswith("+00:00")
    assert by_id[old_audio.id]["sha256"] == old_audio.content_hash.lower()
    assert by_id[new_audio.id]["size_bytes"] == new_audio.size_bytes

    video_response = _get(
        case, f"/api/v1/translation-branches/{case.branch_id}/outputs?kind=dub_video"
    )
    assert video_response.status_code == 200, video_response.get_json()
    video_items = video_response.get_json()["items"]
    assert {item["artifact_id"] for item in video_items} == {
        old_video.id,
        mixed_video.id,
    }
    old_item = next(item for item in video_items if item["artifact_id"] == old_video.id)
    assert old_item["source_translation_artifact_id"] == case.initial_artifact_id
    assert old_item["source_translation_revision"] == 1
    subtitle_response = _get(
        case, f"/api/v1/translation-branches/{case.branch_id}/outputs?kind=subtitles"
    )
    assert [item["artifact_id"] for item in subtitle_response.get_json()["items"]] == [subtitle.id]
    invalid = _get(case, f"/api/v1/translation-branches/{case.branch_id}/outputs?kind=audio")
    assert invalid.status_code == 422


def _lineage_artifact(
    case,
    db,
    *,
    identifier: str,
    role: str,
    metadata: dict | None = None,
    parents: list[str] | None = None,
):
    original = db.get(m.Artifact, case.initial_artifact_id)
    artifact = m.Artifact(
        id=identifier,
        workspace_id=original.workspace_id,
        project_id=original.project_id,
        session_id=case.branch_session_id,
        kind="audio" if role in {"assembled_audio", "generation_take"} else "srt",
        role=role,
        relative_path=f"lineage/{identifier}.bin",
        content_hash=f"{identifier}".replace("-", "").ljust(64, "0")[:64],
        size_bytes=16,
        state="current",
        metadata_json=metadata or {},
    )
    db.add(artifact)
    db.flush()
    for parent_id in parents or []:
        db.add(m.ArtifactEdge(parent_artifact_id=parent_id, child_artifact_id=identifier))
    db.flush()
    return artifact


def _lineage_translation(case, db, identifier: str, revision_number: int):
    document = m.Document(session_id=case.branch_session_id, stage="translation", language="de")
    db.add(document)
    db.flush()
    revision = m.DocumentRevision(
        document_id=document.id,
        revision_number=revision_number,
        content_hash=identifier.replace("-", "").ljust(64, "0")[:64],
    )
    db.add(revision)
    db.flush()
    document.active_revision_id = revision.id
    return _lineage_artifact(
        case,
        db,
        identifier=identifier,
        role="translation",
        metadata={"language": "de", "revision_id": revision.id},
    )


def _lineage_assembly(case, db, *, identifier: str, translation_id: str, parents: list[str]):
    plan = db.scalar(
        select(m.GenerationPlan).where(m.GenerationPlan.session_id == case.branch_session_id)
    )
    if plan is None:
        plan = m.GenerationPlan(session_id=case.branch_session_id)
        db.add(plan)
        db.flush()
    revision = m.GenerationPlanRevision(
        plan_id=plan.id,
        revision_number=1,
        settings_json={"_source_artifact_id": translation_id},
        content_hash=f"{identifier}-plan".ljust(64, "0")[:64],
    )
    db.add(revision)
    db.flush()
    plan.active_revision_id = revision.id
    assembly = m.OutputAssembly(
        session_id=case.branch_session_id,
        status="completed",
        settings_json={"plan_revision_id": revision.id, "duration_ms": 1000},
    )
    db.add(assembly)
    db.flush()
    artifact = _lineage_artifact(
        case,
        db,
        identifier=identifier,
        role="assembled_audio",
        metadata={"output_assembly_id": assembly.id},
        parents=parents,
    )
    assembly.artifact_id = artifact.id
    db.flush()
    return artifact


def test_s7_assembly_lineage_ignores_the_sixty_four_node_limit_and_first_take(case):
    translation_id = str(uuid.uuid4())
    assembly_id = str(uuid.uuid4())
    take_ids = [str(uuid.uuid4()) for _ in range(70)]
    with case.database.immediate_session() as db:
        translation = _lineage_translation(case, db, translation_id, 2)
        for take_id in take_ids:
            _lineage_artifact(
                case,
                db,
                identifier=take_id,
                role="generation_take",
                metadata={
                    "source_translation_artifact_id": str(uuid.uuid4()),
                    "source_translation_revision": 99,
                },
            )
        _lineage_assembly(
            case,
            db,
            identifier=assembly_id,
            translation_id=translation.id,
            parents=take_ids,
        )

    response = _get(case, f"/api/v1/translation-branches/{case.branch_id}/outputs?kind=dub_audio")
    assert response.status_code == 200, response.get_json()
    items = response.get_json()["items"]
    item = next(row for row in items if row["artifact_id"] == assembly_id)
    assert item["source_translation_artifact_id"] == translation_id
    assert item["source_translation_revision"] == 2


def test_s7_assembly_lineage_uses_the_plan_not_an_inherited_first_take(case):
    old_id = str(uuid.uuid4())
    new_id = str(uuid.uuid4())
    take_id = str(uuid.uuid4())
    assembly_id = str(uuid.uuid4())
    with case.database.immediate_session() as db:
        old = _lineage_translation(case, db, old_id, 1)
        new = _lineage_translation(case, db, new_id, 2)
        _lineage_artifact(
            case,
            db,
            identifier=take_id,
            role="generation_take",
            metadata={
                "source_translation_artifact_id": old.id,
                "source_translation_revision": 1,
            },
        )
        _lineage_assembly(
            case,
            db,
            identifier=assembly_id,
            translation_id=new.id,
            parents=[take_id],
        )

    response = _get(case, f"/api/v1/translation-branches/{case.branch_id}/outputs?kind=dub_audio")
    assert response.status_code == 200, response.get_json()
    item = next(row for row in response.get_json()["items"] if row["artifact_id"] == assembly_id)
    assert item["source_translation_artifact_id"] == new_id
    assert item["source_translation_revision"] == 2


def _prepare_refresh_voiceover(case):
    with case.database.session() as db:
        record = db.get(m.SessionRecord, case.branch_session_id)
        record.workflow_kind = "voiceover"
        record.included_stages_json = ["translate", "generate_audio", "export"]
        outcome = db.get(m.OutcomePlan, case.branch_session_id)
        value = deepcopy(outcome.value_json)
        value["transformations"]["generate_audio"] = True
        value["deliverables"]["voiceover"] = True
        outcome.value_json = value
    settings = case.services.workspace_settings
    current = settings.get(case.branch_session_id, "tts")
    settings.patch(
        case.branch_session_id,
        "tts",
        current["revision"],
        {
            "service": "gemini",
            "model": "gemini-2.5-flash-tts",
            "voice": "Kore",
            "voice_mode_version": 1,
            "casting_enabled": False,
            "performance_enabled": False,
            "language": "de",
        },
    )
    plan = case.services.generation.create_plan(
        case.branch_session_id,
        source_revision_id=case.initial_revision_id,
        settings={
            "_source_artifact_id": case.initial_artifact_id,
            "_source_content_hash": case.initial_hash,
            "_prepared_for_review": True,
        },
        segments=[{"text": TRANSLATION_CUES[0], "language": "de"}],
    )
    revision_id = plan["active_revision_id"]
    with case.database.immediate_session() as db:
        review_speech_plan(
            db,
            case.branch_session_id,
            revision_id=revision_id,
            content_signature=plan_signature(db, revision_id),
        )
    return revision_id


def test_refresh_fails_child_when_s3_write_moves_head_during_tts(case):
    _prepare_refresh_voiceover(case)
    document = _passages(case)
    head = document["head"]
    passage = document["passages"][1]
    s3_body = _body(
        case,
        head,
        [
            (
                passage["id"],
                passage["text"],
                "Während der Sprachsynthese geändert.",
                {},
            )
        ],
    )
    written: dict = {}

    def synthesize(_text, _settings, **_options):
        if not written:
            response = _post(case, s3_body, key=str(uuid.uuid4()))
            assert response.status_code == 201, response.get_json()
            written["head"] = response.get_json()["head"]
        from pydub import AudioSegment

        return AudioSegment.silent(duration=20)

    preview = case.api.post(
        f"/api/v1/translation-projects/{case.project['id']}/operations/preview",
        json={
            "selected_branch_ids": [case.branch_id],
            "expected_project_revision": case.project["revision"],
            "action": "refresh_outputs",
            "expected_translation_artifact_ids": {case.branch_id: case.initial_artifact_id},
            "outputs": ["dub_audio", "subtitles"],
            "override_hold_ids": [],
            "override_note": "",
        },
        headers={**case.headers, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert preview.status_code == 201, preview.get_json()
    operation = preview.get_json()
    accepted_confirmations = sorted(
        {
            value
            for child in operation["children"]
            for value in child.get("preview", {}).get("required_confirmations", [])
        }
    )
    started = case.api.post(
        f"/api/v1/translation-project-operations/{operation['id']}/execute",
        json={
            "preview_digest": operation["preview_digest"],
            "accepted_confirmations": accepted_confirmations,
        },
        headers={**case.headers, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert started.status_code == 202, started.get_json()
    assert started.get_json()["children"][0]["state"] == "queued"

    worker = Worker(
        case.services.jobs,
        "refresh-move-worker",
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

    finished = case.api.get(
        f"/api/v1/translation-project-operations/{operation['id']}",
        headers=case.headers,
    )
    assert finished.status_code == 200, finished.get_json()
    child = finished.get_json()["children"][0]
    assert child["state"] == "failed", child
    assert child["error"]["code"] == "translation_moved"
    assert (
        child["error"]["details"]["selected_translation"]["artifact_id"]
        == written["head"]["artifact_id"]
    )
    with case.database.session() as db:
        exports = list(
            db.scalars(
                select(m.Artifact).where(
                    m.Artifact.session_id == case.branch_session_id,
                    m.Artifact.role.like("export_subtitle_%"),
                )
            )
        )
        assert exports == []


def test_dub_audio_export_stamps_the_translation_lineage(case):
    with case.database.session() as db:
        record = db.get(m.SessionRecord, case.branch_session_id)
        session_dir = case.services.paths.sessions / record.storage_key
    master_path = session_dir / "master.wav"
    # A real one: the finished export goes through the limiter.
    with wave.open(str(master_path), "wb") as recording:
        recording.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
        recording.writeframes(b"\x00\x10" * 24000)
    master = case.services.artifacts.register(
        master_path,
        kind="audio",
        role="soundtrack_master",
        session_id=case.branch_session_id,
        parent_ids=[case.initial_artifact_id],
        metadata={"soundtrack": {"audio_mode": "dubbed"}},
    )
    from pandrator.web.exports.soundtrack_export import export_soundtrack_file

    handler = case.services.workflow_handlers.delivery.context()
    exported = export_soundtrack_file(
        handler,
        session_id=case.branch_session_id,
        master=master,
        destination=session_dir / "dubbed-export.wav",
        settings={"format": "wav", "audio_mode": "dubbed"},
        cancel_event=threading.Event(),
    )
    assert exported.role == "export_dubbed_audio"
    metadata = exported.metadata_json or {}
    assert metadata["source_translation_artifact_id"] == case.initial_artifact_id
    assert metadata["source_translation_revision"] == 1


def test_dispatch_translation_ids_and_english_rules(case):
    checkpoint_id = case.branch["source_checkpoint_artifact_id"]
    created = case.client.post(
        f"/api/v1/sessions/{case.branch_session_id}/dispatch-runs",
        json={"kind": "translation", "source_artifact_id": checkpoint_id},
        headers=dict(case.csrf_headers),
    )
    assert created.status_code == 201, created.get_json()
    run = created.get_json()
    claimed = case.client.post(
        f"/api/v1/dispatch-runs/{run['id']}/claim",
        json={},
        headers={**case.csrf_headers, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert claimed.status_code == 200, claimed.get_json()
    claim = claimed.get_json()
    cues = claim["batch"]["cues"]
    assert len(cues) == 3, cues
    cue_ids = [cue.get("cue_id", index + 1) for index, cue in enumerate(cues)]
    submitted = case.client.post(
        f"/api/v1/dispatch-batches/{claim['batch_id']}/submit",
        json={
            "lease_token": claim["lease_token"],
            "result": {
                "kind": "translation",
                "translations": [
                    {"cue_ids": [cue_ids[0], cue_ids[1]], "text": "Hallo aus beiden Zeilen."},
                    {"cue_id": cue_ids[2], "text": "Die dritte Zeile."},
                ],
            },
        },
        headers={**case.csrf_headers, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert submitted.status_code == 200, submitted.get_json()

    document = _passages(case)
    rows = document["passages"]
    assert [r["text"] for r in rows] == ["Hallo aus beiden Zeilen.", "Die dritte Zeile."]
    # The merge keeps the stored correspondence to both English passages.
    assert rows[0]["source_text"] == f"{SOURCE_CUES[0][2]} {SOURCE_CUES[1][2]}"
    assert rows[0]["source_sha256"] == _sha(rows[0]["source_text"])
    assert rows[1]["source_text"] == SOURCE_CUES[2][2]
    assert [r["id"] for r in rows] == ["p000001", "p000002"]

    # A cue save renumbers and drops the stored English references: the
    # merged passage then has no English, while the 1:1 passage still
    # finds its English by exact window.
    def edit(segments):
        for segment in segments:
            if segment["text"] == "Die dritte Zeile.":
                segment["text"] = "Die dritte Zeile, korrigiert."
        return segments

    _browser_cue_save(case, edit)
    after = _passages(case)["passages"]
    assert len(after) == 2
    assert after[0]["source_text"] is None
    assert after[0]["source_sha256"] is None
    assert after[1]["source_text"] == SOURCE_CUES[2][2]


def test_s5_holds_cap_live_holds_per_branch_at_fifty(case):
    from pandrator.web.jobs.review_holds import create_hold

    attribution = {
        "actor": {
            "user_id": case.principal.user_id,
            "via": "token",
            "token_id": case.token_record.id,
        },
        "on_behalf_of": None,
        "note": "",
    }
    with case.database.immediate_session() as db:
        for index in range(49):
            create_hold(
                db,
                case.branch_id,
                holder="iarf-network",
                ref="subtitle.track-9:de",
                label=f"Hold {index}",
                expires_at=None,
                attribution=attribution,
                request_key=str(uuid.uuid4()),
            )
        create_hold(
            db,
            case.branch_id,
            holder="iarf-network",
            ref="subtitle.track-9:de",
            label="Expired hold",
            expires_at=m.utcnow() - timedelta(minutes=1),
            attribution=attribution,
            request_key=str(uuid.uuid4()),
        )
    fiftieth = _post_hold(case, _hold_body(case, label="Hold 49"))
    assert fiftieth.status_code == 201, fiftieth.get_json()
    refused = _post_hold(case, _hold_body(case, label="Hold 51"))
    assert refused.status_code == 409, refused.get_json()
    assert refused.get_json()["error"]["code"] == "too_many_holds"
    with case.database.session() as db:
        assert (
            len(
                list(
                    db.scalars(
                        select(m.TranslationBranchHold).where(
                            m.TranslationBranchHold.branch_id == case.branch_id
                        )
                    )
                )
            )
            == 51
        )


def test_s5_hold_create_rejects_unrepresentable_expiry(case):
    response = _post_hold(
        case,
        _hold_body(case, expires_at="9999-12-31T23:59:59-01:00"),
    )
    assert response.status_code == 422, response.get_json()
    assert response.get_json()["error"]["code"] == "validation_error"
    past = (m.utcnow() - timedelta(hours=1)).isoformat()
    accepted = _post_hold(case, _hold_body(case, expires_at=past))
    assert accepted.status_code == 201, accepted.get_json()


def test_hold_admission_uses_normalised_export_mode(case):
    from pandrator.web.jobs.review_holds import job_allowed_under_review_hold

    assert job_allowed_under_review_hold(
        "export.create", {"settings": {"export_mode": " subtitles "}}
    )
    assert job_allowed_under_review_hold(
        "export.create", {"export_contract": {"export_mode": "  Subtitles "}}
    )
    assert not job_allowed_under_review_hold(
        "export.create", {"settings": {"export_mode": "media"}}
    )
    assert not job_allowed_under_review_hold("export.create", {"settings": {}})


def test_s5_open_work_reports_cancel_requested_jobs(case):
    queue = case.services.jobs
    cancelling = queue.enqueue("noop", {}, session_id=case.branch_session_id)
    terminal = queue.enqueue("noop", {}, session_id=case.branch_session_id)
    with case.database.immediate_session() as db:
        job = db.get(m.Job, cancelling.id)
        job.status = "running"
        job.lease_owner = "worker"
        job.lease_generation = 1
        job.lease_expires_at = m.utcnow() + timedelta(minutes=5)
        queue.request_cancel_in_session(db, job.id)
        assert db.get(m.Job, cancelling.id).status == "cancel_requested"
        queue.request_cancel_in_session(db, terminal.id)
        assert db.get(m.Job, terminal.id).status == "canceled"
    created = _post_hold(case, _hold_body(case, label="Open work hold"))
    assert created.status_code == 201, created.get_json()
    open_jobs = created.get_json()["open_work"]["jobs"]
    assert {"id": cancelling.id, "kind": "noop", "status": "cancel_requested"} in open_jobs
    assert all(item["id"] != terminal.id for item in open_jobs)


def test_hold_claim_failure_redacts_job_error_and_holds(case):
    import json

    from pandrator.web.jobs.review_holds import create_hold

    secret = "hold-secret-1234"
    queue = case.services.jobs
    job = queue.enqueue("noop", {}, session_id=case.branch_session_id)
    with case.database.immediate_session() as db:
        create_hold(
            db,
            case.branch_id,
            holder="iarf-network",
            ref="subtitle.track-9:de",
            label=f"Review {secret}",
            expires_at=None,
            attribution={
                "actor": {"user_id": case.principal.user_id, "via": "token", "token_id": None},
                "on_behalf_of": None,
                "note": "",
            },
            request_key="secret-hold-key",
        )
    with queue.secret_redactor.scoped_values([secret]):
        assert queue.claim("hold-redaction-worker") is None
    with case.database.session() as db:
        failed = db.get(m.Job, job.id)
        assert failed.status == "failed"
        assert failed.error_code == "review_hold_active"
        assert secret not in (failed.error_message or "")
        assert secret not in json.dumps(failed.result_json)
        assert failed.result_json["holds"][0]["id"]
        assert failed.result_json["holds"][0]["revision"] == 1


def test_hold_claim_failure_reconciles_linked_output_assembly(case):
    from pandrator.web.jobs.review_holds import create_hold

    queue = case.services.jobs
    refresh_job = queue.enqueue(
        "outputs.refresh",
        {
            "session_id": case.branch_session_id,
            "override_hold_ids": [],
            "override_note": "",
        },
        session_id=case.branch_session_id,
    )
    other_job = queue.enqueue("noop", {}, session_id=case.branch_session_id)
    with case.database.immediate_session() as db:
        other = db.get(m.Job, other_job.id)
        other.available_at = m.utcnow() + timedelta(hours=1)
        queued = m.OutputAssembly(
            session_id=case.branch_session_id,
            job_id=refresh_job.id,
            status="queued",
        )
        completed = m.OutputAssembly(
            session_id=case.branch_session_id,
            job_id=refresh_job.id,
            status="completed",
        )
        other_assembly = m.OutputAssembly(
            session_id=case.branch_session_id,
            job_id=other_job.id,
            status="queued",
        )
        db.add_all([queued, completed, other_assembly])
        db.flush()
        queued_id, completed_id, other_id = queued.id, completed.id, other_assembly.id
        create_hold(
            db,
            case.branch_id,
            holder="iarf-network",
            ref="subtitle.track-9:de",
            label="Refresh hold",
            expires_at=None,
            attribution={
                "actor": {"user_id": case.principal.user_id, "via": "token", "token_id": None},
                "on_behalf_of": None,
                "note": "",
            },
            request_key="assembly-hold-key",
        )
    assert queue.claim("hold-assembly-worker") is None
    with case.database.session() as db:
        assert db.get(m.Job, refresh_job.id).error_code == "review_hold_active"
        assert db.get(m.OutputAssembly, queued_id).status == "failed"
        assert db.get(m.OutputAssembly, completed_id).status == "completed"
        assert db.get(m.OutputAssembly, other_id).status == "queued"


def test_hold_claim_failure_reconciles_linked_source_cleaning_preparation(case):
    from pandrator.web.jobs.review_holds import create_hold

    queue = case.services.jobs
    job = queue.enqueue(
        "source.cleaning_dispatch.prepare",
        {"session_id": case.branch_session_id},
        session_id=case.branch_session_id,
        max_attempts=1,
    )
    with case.database.immediate_session() as db:
        run = m.SourceCleaningDispatchRun(
            session_id=case.branch_session_id,
            job_id=job.id,
            source_artifact_id=case.initial_artifact_id,
            source_content_hash=case.initial_hash,
            source_format="epub",
            input_hash="a" * 64,
            status="preparing",
        )
        db.add(run)
        db.flush()
        run_id = run.id
        create_hold(
            db,
            case.branch_id,
            holder="iarf-network",
            ref="subtitle.track-9:de",
            label="Preparation hold",
            expires_at=None,
            attribution={
                "actor": {"user_id": case.principal.user_id, "via": "token", "token_id": None},
                "on_behalf_of": None,
                "note": "",
            },
            request_key="preparation-hold-key",
        )
    assert queue.claim("hold-preparation-worker") is None
    with case.database.session() as db:
        assert db.get(m.Job, job.id).error_code == "review_hold_active"
        stored = db.get(m.SourceCleaningDispatchRun, run_id)
        assert stored.status == "failed"
        assert stored.error_code == "review_hold_active"
        assert "Preparation hold" in (stored.error_message or "")


def test_refresh_rechecks_selected_translation_inside_export_publication(case):
    _prepare_refresh_voiceover(case)
    other_id = str(uuid.uuid4())
    with case.database.immediate_session() as db:
        other = _lineage_translation(case, db, other_id, 2)
    switched: list[bool] = []

    def synthesize(_text, _settings, **_options):
        from pydub import AudioSegment

        return AudioSegment.silent(duration=20)

    preview = case.api.post(
        f"/api/v1/translation-projects/{case.project['id']}/operations/preview",
        json={
            "selected_branch_ids": [case.branch_id],
            "expected_project_revision": case.project["revision"],
            "action": "refresh_outputs",
            "expected_translation_artifact_ids": {case.branch_id: case.initial_artifact_id},
            "outputs": ["subtitles"],
            "override_hold_ids": [],
            "override_note": "",
        },
        headers={**case.headers, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert preview.status_code == 201, preview.get_json()
    operation = preview.get_json()
    accepted = sorted(
        {
            value
            for child in operation["children"]
            for value in child.get("preview", {}).get("required_confirmations", [])
        }
    )
    started = case.api.post(
        f"/api/v1/translation-project-operations/{operation['id']}/execute",
        json={
            "preview_digest": operation["preview_digest"],
            "accepted_confirmations": accepted,
        },
        headers={**case.headers, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert started.status_code == 202, started.get_json()

    from pandrator.web.exports import delivery_publication

    original_publish = delivery_publication.publish_delivery_artifact

    def publish_after_move(*args, **kwargs):
        if not switched:
            with case.database.immediate_session() as db:
                choose_artifact(db, case.branch_session_id, "translate", other.id)
            switched.append(True)
        return original_publish(*args, **kwargs)

    worker = Worker(
        case.services.jobs,
        "refresh-publication-worker",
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
        patch.object(
            delivery_publication,
            "publish_delivery_artifact",
            side_effect=publish_after_move,
        ),
    ):
        while worker.run_once():
            pass
    assert switched == [True]
    finished = case.api.get(
        f"/api/v1/translation-project-operations/{operation['id']}",
        headers=case.headers,
    )
    assert finished.status_code == 200, finished.get_json()
    child = finished.get_json()["children"][0]
    assert child["state"] == "failed", child
    assert child["error"]["code"] == "translation_moved"
    assert child["error"]["details"]["selected_translation"]["artifact_id"] == other.id
    with case.database.session() as db:
        exports = list(
            db.scalars(
                select(m.Artifact).where(
                    m.Artifact.session_id == case.branch_session_id,
                    m.Artifact.role.like("export_subtitle_%"),
                )
            )
        )
        assert exports == []


def test_hold_claim_failure_clears_storage_wait_progress_detail(case):
    from pandrator.web.generation.generation_summary import get_generation_summary
    from pandrator.web.jobs.review_holds import create_hold

    queue = case.services.jobs
    refresh_job = queue.enqueue(
        "outputs.refresh",
        {
            "session_id": case.branch_session_id,
            "override_hold_ids": [],
            "override_note": "",
        },
        session_id=case.branch_session_id,
    )
    storage_detail = "Waiting for 128.0 MiB of output storage."
    with case.database.immediate_session() as db:
        job = db.get(m.Job, refresh_job.id)
        job.error_code = "storage_pressure"
        job.error_message = storage_detail
        job.progress_detail = storage_detail
        job.progress = 0.4
        assembly = m.OutputAssembly(
            session_id=case.branch_session_id,
            job_id=refresh_job.id,
            status="queued",
        )
        db.add(assembly)
        db.flush()
        assembly_id = assembly.id
        create_hold(
            db,
            case.branch_id,
            holder="iarf-network",
            ref="subtitle.track-9:de",
            label="Storage wait hold",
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
            request_key="storage-wait-hold-key",
        )
    assert queue.claim("hold-storage-worker") is None
    with case.database.session() as db:
        failed = db.get(m.Job, refresh_job.id)
        assert failed.status == "failed"
        assert failed.error_code == "review_hold_active"
        assert failed.progress_detail is None
        assert storage_detail not in (failed.error_message or "")
        assert failed.result_json["holds"][0]["label"] == "Storage wait hold"
        event_payload = db.scalar(
            select(m.JobEvent.payload_json)
            .where(
                m.JobEvent.job_id == refresh_job.id,
                m.JobEvent.event_type == "job.failed",
            )
            .order_by(m.JobEvent.id.desc())
        )
        assert event_payload is not None
        assert event_payload.get("detail") != storage_detail
        assembly_row = db.get(m.OutputAssembly, assembly_id)
        assert assembly_row is not None and assembly_row.status == "failed"
    summary = get_generation_summary(case.database, case.branch_session_id)
    assert summary["assembly"] is not None
    assert summary["assembly"]["progress_detail"] is None
