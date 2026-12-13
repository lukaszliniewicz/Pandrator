"""Branch passages S1-S4, revision attribution and export lineage (TR-62a).

HTTP tests call the routes exactly as design section 7 writes them, with a
personal token holding exactly ``app.read``, ``app.write`` and ``app.run``.
"""

from __future__ import annotations

import hashlib
import threading
import uuid
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace
from typing import cast

import pytest
from sqlalchemy import select

from pandrator.web import models as m
from pandrator.web.accounts.execution_actor import actor_from_principal, execution_actor_scope
from pandrator.web.artifact_selection import choose_artifact
from pandrator.web.accounts.resource_grant_models import (
    ApiTokenProjectGrant,
    ApiTokenWorkspaceGrant,
)
from pandrator.web.api import create_app
from pandrator.web.application_services import ApplicationServices
from pandrator.web.auth import BootstrapTokenStore, Principal
from pandrator.web.jobs import JobQueue
from pandrator.web.logical_passages import source_passages
from pandrator.web.project_export_bundles import ProjectExportBundleService
from pandrator.web.project_operations import TranslationProjectOperationService
from pandrator.web.translation_projects import create_branches_in_session, create_project_in_session
from pandrator.web.workflow_handlers import WorkflowHandlers
from pandrator.web.workflows import WorkflowService
from tests.web_test_support import prepare_web_test_data_root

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
def case(tmp_path):
    prepare_web_test_data_root(tmp_path)
    bootstrap = BootstrapTokenStore()
    token = bootstrap.issue()
    app = create_app(
        data_root=tmp_path, testing=True, bootstrap_tokens=bootstrap,
        public_origin="https://pandrator.example",
    )
    services = cast(ApplicationServices, app.extensions["pandrator"]["services"])
    client = app.test_client()
    csrf_response = client.post("/api/v1/auth/bootstrap", json={"token": token})
    assert csrf_response.status_code == 200, csrf_response.get_json()
    csrf = csrf_response.get_json()["csrf_token"]
    with client.session_transaction() as browser_state:
        resolved = services.auth.browser_sessions.resolve(browser_state["auth_session"])
    assert resolved is not None
    target = services.identity.snapshot(
        observed_origin="https://pandrator.example/"
    ).model_dump(mode="json")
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
        services.workflow_handlers._store_srt_document(
            source.id, checkpoint, "correction", language="en"
        )
        with services.database.immediate_session() as db:
            project = create_project_in_session(
                db, source.id, checkpoint.id, "Languages", source.revision,
                paths=services.paths,
            )["project"]
        with services.database.immediate_session() as db:
            project = create_branches_in_session(
                db, project["id"], project["revision"],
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
            branch_dir = services.paths.sessions / db.get(
                m.SessionRecord, branch["session_id"]
            ).storage_key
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
        services.workflow_handlers._store_srt_document(
            branch["session_id"], translation, "translation", language="de",
            parent_artifact=branch_checkpoint, logical_passages=logical,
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
                for grant in db.scalars(select(model).where(
                    model.token_id == outsider_record.id
                )).all():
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
    services.database.dispose()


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
        json=body, headers=merged,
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
    assert isinstance(selected["composition_hash"], str) and selected["composition_hash"]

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
    assert isinstance(head["composition_hash"], str) and head["composition_hash"]
    assert head["created_at"].endswith("+00:00")
    assert head["attribution"] is None
    assert (document["total"], document["offset"], document["limit"]) == (3, 0, 200)

    rows = document["passages"]
    assert [r["id"] for r in rows] == case.english_ids
    assert [r["ordinal"] for r in rows] == [0, 1, 2]
    for row, (start, end, english), german in zip(
        rows, SOURCE_CUES, TRANSLATION_CUES, strict=True
    ):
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
        export_path, kind="srt", role="export_subtitle_translation",
        session_id=case.branch_session_id, parent_ids=[case.initial_artifact_id],
    )

    target = case.english_ids[1]
    body = _body(
        case, before,
        [(target, TRANSLATION_CUES[1], "Eine bessere zweite Quellenzeile.",
          {"review_state": "uncertain", "review_note": "Name unsicher"})],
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


def test_s3_model_and_bare_token_writes_are_not_reviewed(case):
    head = _head(case)
    pid = case.english_ids[0]
    body = _body(case, head, [(pid, TRANSLATION_CUES[0], "Hallo aus dem Modell.", {})],
                 on_behalf_of=MODEL, note="")
    response = _post(case, body, key=str(uuid.uuid4()))
    assert response.status_code == 201, response.get_json()
    revision = _revision_of(case, response.get_json()["head"]["artifact_id"])
    assert revision is not None and revision.reviewed is False
    assert revision.attribution_json["on_behalf_of"]["written_as"] == "model"
    assert revision.attribution_json["actor"]["via"] == "token"

    head = _head(case)
    body = _body(case, head, [(pid, "Hallo aus dem Modell.", "Hallo ohne Namen.", {})],
                 on_behalf_of=None, note="")
    response = _post(case, body, key=str(uuid.uuid4()))
    assert response.status_code == 201, response.get_json()
    revision = _revision_of(case, response.get_json()["head"]["artifact_id"])
    assert revision is not None and revision.reviewed is False
    assert revision.attribution_json["on_behalf_of"] is None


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
    first = _post(case, _body(case, head1, [
        (p_two, TRANSLATION_CUES[1], "Zweite Zeile, neu gefasst.", {}),
    ]), key=str(uuid.uuid4()))
    assert first.status_code == 201, first.get_json()
    head2 = first.get_json()["head"]

    stale_changes = [
        (p_one, TRANSLATION_CUES[0], "Hallo, neu gefasst.", {}),
        (p_two, TRANSLATION_CUES[1], "Zweite Zeile, mein Entwurf.", {}),
    ]
    refused = _post(case, _body(case, head1, stale_changes, rebase="none"),
                    key=str(uuid.uuid4()))
    assert refused.status_code == 409, refused.get_json()
    error = refused.get_json()["error"]
    assert error["code"] == "head_moved"
    assert error["details"]["head"]["artifact_id"] == head2["artifact_id"]
    assert error["details"]["conflicts"] == [{
        "id": p_two,
        "reason": "changed",
        "current_text": "Zweite Zeile, neu gefasst.",
        "current_sha256": _sha("Zweite Zeile, neu gefasst."),
    }]
    assert _head(case)["artifact_id"] == head2["artifact_id"]

    rebased = _post(case, _body(case, head1, stale_changes, rebase="passages"),
                    key=str(uuid.uuid4()))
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
    first = _post(case, _body(case, head1, [
        (p_two, TRANSLATION_CUES[1], "Zweite Zeile, schon da.", {}),
    ]), key=str(uuid.uuid4()))
    assert first.status_code == 201, first.get_json()
    equal = _post(case, _body(case, head1, [
        (p_two, TRANSLATION_CUES[1], "Zweite Zeile, schon da.", {}),
    ], rebase="passages"), key=str(uuid.uuid4()))
    assert equal.status_code == 201, equal.get_json()
    assert equal.get_json()["applied"] == [p_two]
    assert equal.get_json()["conflicts"] == []

    # Delete the third passage with the canonical passage save, then try to
    # write it from the stale head: it is gone, and nothing can apply.
    head3 = _head(case)
    column = case.services.subtitle_review.review(
        case.branch_session_id, [head3["artifact_id"]]
    )["columns"][0]
    assert column["revision"] == head3["revision"]
    values = [
        {
            "id": row["id"], "text": row["text"], "speaker": row.get("speaker") or "",
            "start_ms": row["start_ms"], "end_ms": row["end_ms"],
            "starts_new_turn": False, "review_state": row.get("review_state") or "clear",
            "review_note": row.get("review_note") or "",
            "deleted": row["id"] == p_three,
        }
        for row in column["logical_passages"]
    ]
    with execution_actor_scope(actor_from_principal(case.principal)):
        case.services.subtitle_review.save_passage_review(
            case.branch_session_id, "translation", head3["revision"], values,
            source_artifact_id=head3["artifact_id"],
            expected_source_hash=head3["content_hash"],
            expected_composition_hash=column["composition_hash"],
        )
    head4 = _head(case)
    assert p_three not in [r["id"] for r in _passages(case)["passages"]]

    gone = _post(case, _body(case, head1, [
        (p_three, TRANSLATION_CUES[2], "Dritte Zeile, Entwurf.", {}),
    ], rebase="passages"), key=str(uuid.uuid4()))
    assert gone.status_code == 409, gone.get_json()
    error = gone.get_json()["error"]
    assert error["code"] == "head_moved"
    assert error["details"]["conflicts"] == [{
        "id": p_three, "reason": "gone", "current_text": None, "current_sha256": None,
    }]
    assert _head(case)["artifact_id"] == head4["artifact_id"]
    assert p_one in case.english_ids  # fixture sanity for readers


def test_s3_unknown_empty_and_too_long_are_passage_invalid(case):
    head = _head(case)
    pid = case.english_ids[0]
    body = _body(case, head, [
        ("no-such-passage", "anything", "Text.", {}),
        (pid, TRANSLATION_CUES[0], "   ", {}),
        (case.english_ids[1], TRANSLATION_CUES[1], "x" * 20_001, {}),
    ])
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
    assert dry.status_code == 201, dry.get_json()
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
    assert _get(case, f"/api/v1/translation-branches/{case.branch_id}/passages",
                headers=case.read_headers).status_code == 200
    head = _head(case)
    pid = case.english_ids[0]
    refused = _post(
        case, _body(case, head, [(pid, TRANSLATION_CUES[0], "Kein Schreibrecht.", {})]),
        key=str(uuid.uuid4()), headers=case.read_headers,
    )
    assert refused.status_code == 403, refused.get_json()

    for path in (
        f"/api/v1/translation-projects/{case.project['id']}",
        f"/api/v1/translation-branches/{case.branch_id}/passages",
        f"/api/v1/translation-branches/{case.branch_id}/revisions",
    ):
        response = _get(case, path, headers=case.outsider_headers)
        assert response.status_code == 404, (path, response.get_json())
    refused_write = _post(
        case, _body(case, head, [(pid, TRANSLATION_CUES[0], "Fremd.", {})]),
        key=str(uuid.uuid4()), headers=case.outsider_headers,
    )
    assert refused_write.status_code == 404, refused_write.get_json()

    assert case.api.get(
        f"/api/v1/translation-branches/{case.branch_id}/passages"
    ).status_code == 401


def test_browser_save_and_token_cue_save_attribution(case):
    head = _head(case)
    column = case.services.subtitle_review.review(
        case.branch_session_id, [head["artifact_id"]]
    )["columns"][0]
    pid = case.english_ids[2]
    passages = [
        {
            "id": row["id"],
            "text": "Die dritte Zeile, vom Browser korrigiert." if row["id"] == pid else row["text"],
            "speaker": row.get("speaker") or "",
            "start_ms": row["start_ms"], "end_ms": row["end_ms"],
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
        "id", "turn_id", "source_passage_ids", "starts_new_turn", "origin_segment_id",
        "split_boundary_id", "start_ms", "end_ms", "text", "speaker", "review_state",
        "review_note", "evidence_ids", "uncertain_source_cue_ids",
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
    assert revision is not None and revision.reviewed is False
    assert revision.attribution_json["actor"]["via"] == "token"
    assert revision.attribution_json["actor"]["token_id"] == case.token_record.id


def test_subtitle_export_artifact_records_translation_lineage(case):
    queue = JobQueue(case.database)
    job = WorkflowService(case.database, queue).run_stage(
        case.branch_session_id, "export",
        {"export_mode": "subtitles", "subtitle_selection": "translation"},
    )
    payload = deepcopy(queue.get(job.id).payload_json)
    # The worker export entry proves a job lease when an actor is bound;
    # the direct handler call runs unbound, as in the export unit tests.
    handlers = WorkflowHandlers(case.database, case.services.paths)
    with execution_actor_scope(None):
        result = handlers.export(payload, lambda *_: None, threading.Event())
    assert result["artifact_ids"]
    with case.database.session() as db:
        candidates = [
            db.get(m.Artifact, artifact_id) for artifact_id in result["artifact_ids"]
        ]
        subtitle_exports = [
            artifact for artifact in candidates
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
    confirmations = sorted({
        item
        for child in operation["children"]
        for item in child.get("preview", {}).get("required_confirmations", [])
    })
    started = case.operations.execute(
        operation["id"], operation["preview_digest"], confirmations,
        principal=case.principal, target_identity=case.target,
        idempotency_key="lineage-execute-1",
    )
    child = started["children"][0]
    with case.database.session() as db:
        record = db.get(m.SessionRecord, case.branch_session_id)
    export_path = (
        case.services.paths.sessions / record.storage_key / "manifest-export.srt"
    )
    export_path.write_text(
        "1\n00:00:00,000 --> 00:00:02,000\nHallo von der Quelle.\n\n"
        "2\n00:00:03,000 --> 00:00:05,000\nEine zweite Quellenzeile.\n\n"
        "3\n00:00:06,000 --> 00:00:08,000\nDie dritte Quellenzeile.\n",
        encoding="utf-8",
    )
    exported = case.services.artifacts.register(
        export_path, kind="srt", role="export_subtitle_translation",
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
        child["job_id"], "lineage-test-worker",
        {"artifact_ids": [exported.id]}, lease_generation=1,
    )

    response = case.client.get(
        f"/api/v1/translation-project-operations/{operation['id']}/exports/manifest"
    )
    assert response.status_code == 200, response.get_json()
    languages = response.get_json()["manifest"]["languages"]
    assert languages[0]["artifacts"][0]["artifact_id"] == exported.id
    assert (
        languages[0]["artifacts"][0]["source_translation_artifact_id"]
        == case.initial_artifact_id
    )
    assert languages[0]["artifacts"][0]["source_translation_revision"] == 1
