"""HTTP acceptance for the review-link defects fixed by TR-62c."""

from __future__ import annotations

import io
import json
import subprocess
from copy import deepcopy
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from pandrator.web.access.contracts import AccessContext
from pandrator.web.accounts.execution_actor import actor_from_principal, execution_actor_scope
from pandrator.web.db.models import (
    Artifact,
    ArtifactEdge,
    Document,
    DocumentRevision,
    SessionSource,
    SourceAsset,
    utcnow,
)
from pandrator.web.jobs.jobs import Worker
from pandrator.web.public_links.models import ProjectLink, ProjectLinkSubmission
from pandrator.web.public_links.public_link_http import cookie_name
from tests.test_account_authentication_integration import case as case  # noqa: F401
from tests.test_account_authentication_integration import current_browser_principal
from tests.web_test_support import save_passage_review


def _srt() -> str:
    return (
        "1\n00:00:00,000 --> 00:00:02,000\nPierwsza kwestia.\n\n"
        "2\n00:00:03,000 --> 00:00:05,000\nDruga kwestia.\n"
    )


def _post(case, route, *, headers=None, **kwargs):
    return case.client.post(route, headers={"X-CSRF-Token": case.csrf, **(headers or {})}, **kwargs)


def _current_translation(case):
    with case.database.snapshot_session() as session:
        document = session.scalar(
            select(Document).where(
                Document.session_id == case.target_id, Document.stage == "translation"
            )
        )
        assert document is not None and document.active_revision_id is not None
        revision = session.get(DocumentRevision, document.active_revision_id)
        assert revision is not None
        artifacts = list(
            session.scalars(
                select(Artifact).where(
                    Artifact.session_id == case.target_id,
                    Artifact.role == "translation",
                    Artifact.state == "current",
                )
            ).all()
        )
        head = next(
            artifact
            for artifact in artifacts
            if (artifact.metadata_json or {}).get("revision_id") == revision.id
        )
        return head.id, head.content_hash, revision.revision_number


def owner_save(case, text: str):
    head_id, head_hash, revision = _current_translation(case)
    column = case.services.subtitle_review.review(case.target_id, [head_id])["columns"][0]
    values = [
        {
            "id": row["id"],
            "text": text if index == 0 else row["text"],
            "speaker": row.get("speaker") or "",
            "start_ms": row["start_ms"],
            "end_ms": row["end_ms"],
            "starts_new_turn": False,
            "review_state": row.get("review_state") or "clear",
            "review_note": row.get("review_note") or "",
            "deleted": False,
        }
        for index, row in enumerate(column["logical_passages"])
    ]
    with execution_actor_scope(case.owner_actor):
        return save_passage_review(
            case.services.subtitle_review,
            case.target_id,
            "translation",
            revision,
            values,
            source_artifact_id=head_id,
            expected_source_hash=head_hash,
            expected_composition_hash=column["composition_hash"],
        )


@pytest.fixture
def review_link(case):
    # Capture unhandled exceptions as HTTP 500 responses so a race regression
    # is observed on the wire rather than propagated into the test process.
    case.app.config["PROPAGATE_EXCEPTIONS"] = False
    services = case.app.extensions["pandrator"]["services"]
    source = services.sessions.create("Source", workflow_kind="subtitles")
    target = services.sessions.create(
        "Review",
        workflow_kind="subtitles",
        target_language="pl",
        project_id=source.project_id,
    )
    target_dir = services.paths.sessions / target.storage_key
    target_dir.mkdir(parents=True, exist_ok=True)
    translation_path = target_dir / "translation.srt"
    translation_path.write_text(_srt(), encoding="utf-8")
    artifact = services.artifacts.register(
        translation_path, kind="srt", role="translation", session_id=target.id
    )
    services.workflow_handlers.subtitles.store_srt_document(target.id, artifact, "translation")
    principal = current_browser_principal(case)
    owner_actor = actor_from_principal(principal)
    assert owner_actor is not None
    configured = case.client.put(
        "/api/v1/admin/public-sharing",
        json={"enabled": True, "public_origin": "http://localhost", "expected_revision": 0},
        headers={"X-CSRF-Token": case.csrf},
    )
    assert configured.status_code == 200, configured.get_json()
    created_response = _post(
        case,
        f"/api/v1/projects/{target.project_id}/links",
        json={
            "label": "Polish reviewer",
            "mode": "review_translation",
            "expires_in_days": 7,
            "target_artifact_id": artifact.id,
            "request_key": str(uuid4()),
        },
    )
    assert created_response.status_code == 200, created_response.get_json()
    created = created_response.get_json()
    link_id = created["link"]["id"]
    secret = parse_qs(urlsplit(created["url"]).fragment)["token"][0]
    guest_client = case.app.test_client()
    redeemed = guest_client.post(
        f"/api/v1/public-links/{link_id}/redeem",
        json={"token": secret},
        headers={"Origin": "http://localhost"},
    )
    assert redeemed.status_code == 200, redeemed.get_json()
    guest_csrf = redeemed.get_json()["csrf_token"]
    assert guest_client.get_cookie(cookie_name(link_id), path="/api/v1") is not None
    guest_headers = {
        "X-Pandrator-Project-Link": link_id,
        "X-CSRF-Token": guest_csrf,
    }
    return SimpleNamespace(
        app=case.app,
        client=case.client,
        database=case.database,
        csrf=case.csrf,
        services=services,
        target_id=target.id,
        project_id=target.project_id,
        artifact_id=artifact.id,
        artifact_hash=artifact.content_hash,
        link_id=link_id,
        secret=secret,
        owner_actor=owner_actor,
        owner_context=AccessContext(owner_actor),
        reviews=case.app.extensions["pandrator_public_reviews"],
        guest_client=guest_client,
        guest_headers=guest_headers,
    )


def _preview(link, offset=0, limit=50):
    return link.guest_client.get(
        f"/api/v1/public-links/{link.link_id}/review?offset={offset}&limit={limit}",
        headers=link.guest_headers,
    )


def _submit(
    link, key, text="Poprawiona kwestia.", *, reviewer="Reviewer", client=None, headers=None
):
    preview = _preview(link).get_json()
    body = {
        "expected_source_hash": preview["target_hash"],
        "changes": [{"segment_id": preview["items"][0]["id"], "text": text}],
        "reviewer_label": reviewer,
    }
    return (client or link.guest_client).post(
        f"/api/v1/public-links/{link.link_id}/submissions",
        json=body,
        headers={
            **(headers or link.guest_headers),
            "X-Pandrator-Project-Link": link.link_id,
            "Idempotency-Key": key,
        },
    )


def test_defect_5_visitor_reads_only_their_own_latest_submission_and_rejection_note(
    review_link,
):
    link = review_link
    key = str(uuid4())
    submitted = _submit(link, key)
    assert submitted.status_code == 200, submitted.get_json()
    submission_id = submitted.get_json()["submission_id"]

    own = link.guest_client.get(
        f"/api/v1/public-links/{link.link_id}/submissions",
        headers=link.guest_headers,
    )
    assert own.status_code == 200, own.get_json()
    items = own.get_json()["items"]
    assert [item["submission_id"] for item in items] == [submission_id]
    assert items[0]["status"] == "pending" and items[0]["rejection_note"] is None

    detail = link.guest_client.get(
        f"/api/v1/public-links/{link.link_id}/submissions/{submission_id}",
        headers=link.guest_headers,
    )
    assert detail.status_code == 200, detail.get_json()
    assert detail.get_json()["submission"]["status"] == "pending"
    assert detail.get_json()["changes"][0]["after"] == "Poprawiona kwestia."
    assert detail.get_json()["total"] == 1

    rejected = _post(
        link,
        f"/api/v1/link-submissions/{submission_id}/reject",
        json={"expected_revision": 1, "note": "  Please use the glossary.  "},
        headers={"Idempotency-Key": str(uuid4())},
    )
    assert rejected.status_code == 200, rejected.get_json()
    assert rejected.get_json()["status"] == "rejected"
    assert rejected.get_json()["rejection_note"] == "Please use the glossary."

    detail = link.guest_client.get(
        f"/api/v1/public-links/{link.link_id}/submissions/{submission_id}",
        headers=link.guest_headers,
    )
    assert detail.status_code == 200, detail.get_json()
    assert detail.get_json()["submission"]["status"] == "rejected"
    assert detail.get_json()["submission"]["rejection_note"] == "Please use the glossary."

    other_client = link.app.test_client()
    redeemed = other_client.post(
        f"/api/v1/public-links/{link.link_id}/redeem",
        json={"token": link.secret},
        headers={"Origin": "http://localhost"},
    )
    assert redeemed.status_code == 200, redeemed.get_json()
    other_headers = {
        "X-Pandrator-Project-Link": link.link_id,
        "X-CSRF-Token": redeemed.get_json()["csrf_token"],
    }
    assert (
        other_client.get(
            f"/api/v1/public-links/{link.link_id}/submissions", headers=other_headers
        ).get_json()["items"]
        == []
    )
    assert (
        other_client.get(
            f"/api/v1/public-links/{link.link_id}/submissions/{submission_id}",
            headers=other_headers,
        ).status_code
        == 404
    )


def test_defect_6_preview_reports_when_target_is_no_longer_head_and_submission_stays_allowed(
    review_link,
):
    link = review_link
    preview = _preview(link)
    assert preview.status_code == 200, preview.get_json()
    assert preview.get_json()["target_is_head"] is True
    assert preview.get_json()["head_revision"] == 1

    owner_save(link, "Nowa wersja kwestii.")
    stale = _preview(link)
    assert stale.status_code == 200, stale.get_json()
    assert stale.get_json()["target_is_head"] is False
    assert stale.get_json()["head_revision"] == 2
    assert stale.get_json()["items"][0]["text"] == "Pierwsza kwestia."
    saved = _submit(link, str(uuid4()))
    assert saved.status_code == 200, saved.get_json()
    assert saved.get_json()["status"] == "pending"


def test_defect_7_reject_accepts_optional_trimmed_note_and_old_callers_work(review_link):
    link = review_link
    first = _submit(link, str(uuid4()))
    assert first.status_code == 200, first.get_json()
    rejected = _post(
        link,
        f"/api/v1/link-submissions/{first.get_json()['submission_id']}/reject",
        json={"expected_revision": 1, "note": "  Needs a second look  "},
        headers={"Idempotency-Key": str(uuid4())},
    )
    assert rejected.status_code == 200, rejected.get_json()
    assert rejected.get_json()["rejection_note"] == "Needs a second look"
    with link.database.snapshot_session() as session:
        row = session.get(ProjectLinkSubmission, first.get_json()["submission_id"])
        assert row is not None and row.rejection_note == "Needs a second look"

    second = _submit(link, str(uuid4()), text="Druga poprawka.")
    assert second.status_code == 200, second.get_json()
    rejected_without = _post(
        link,
        f"/api/v1/link-submissions/{second.get_json()['submission_id']}/reject",
        json={"expected_revision": 1},
        headers={"Idempotency-Key": str(uuid4())},
    )
    assert rejected_without.status_code == 200, rejected_without.get_json()
    assert rejected_without.get_json()["rejection_note"] is None

    third = _submit(link, str(uuid4()), text="Trzecia poprawka.")
    assert third.status_code == 200, third.get_json()
    too_long = _post(
        link,
        f"/api/v1/link-submissions/{third.get_json()['submission_id']}/reject",
        json={"expected_revision": 1, "note": "x" * 2001},
        headers={"Idempotency-Key": str(uuid4())},
    )
    assert too_long.status_code == 422


def test_defect_8_concurrent_acceptance_race_is_409_and_leaves_no_partial_state(
    review_link, monkeypatch
):
    link = review_link
    saved = _submit(link, str(uuid4()))
    assert saved.status_code == 200, saved.get_json()
    submission_id = saved.get_json()["submission_id"]
    before_artifacts = _count_rows(link, Artifact)
    before_revisions = _count_rows(link, DocumentRevision)
    preview = _preview(link).get_json()

    original = link.services.subtitle_review.prepare_passage_review
    fired = {"value": False}

    def racing_prepare(*args, **kwargs):
        if not fired["value"]:
            fired["value"] = True
            owner_save(link, "Równoległa zmiana.")
        return original(*args, **kwargs)

    monkeypatch.setattr(link.services.subtitle_review, "prepare_passage_review", racing_prepare)
    response = _post(
        link,
        f"/api/v1/link-submissions/{submission_id}/accept",
        json={
            "expected_revision": 1,
            "expected_source_hash": preview["target_hash"],
            "expected_document_revision": preview["document_revision"],
            "expected_selected_artifact_id": preview["target_artifact_id"],
        },
        headers={"Idempotency-Key": str(uuid4())},
    )
    assert fired["value"] is True
    assert response.status_code == 409, response.get_json()
    error = response.get_json()["error"]
    assert error["code"] == "submission_state_changed"
    assert set(error) == {"code", "message", "details", "request_id"}
    assert _count_rows(link, Artifact) == before_artifacts + 1  # owner_save's revision
    assert _count_rows(link, DocumentRevision) == before_revisions + 1
    with link.database.snapshot_session() as session:
        row = session.get(ProjectLinkSubmission, submission_id)
        assert row is not None and row.status == "pending" and row.revision == 1


def _count_rows(link, model):
    with link.database.snapshot_session() as session:
        return session.scalar(select(func.count()).select_from(model)) or 0


def test_defect_10_accept_and_reject_replay_and_conflict_by_idempotency_key(review_link):
    link = review_link
    saved = _submit(link, str(uuid4()))
    submission_id = saved.get_json()["submission_id"]
    preview = _preview(link).get_json()
    body = {
        "expected_revision": 1,
        "expected_source_hash": preview["target_hash"],
        "expected_document_revision": preview["document_revision"],
        "expected_selected_artifact_id": preview["target_artifact_id"],
    }
    key = str(uuid4())
    accepted = _post(
        link,
        f"/api/v1/link-submissions/{submission_id}/accept",
        json=body,
        headers={"Idempotency-Key": key},
    )
    assert accepted.status_code == 200, accepted.get_json()
    replay = _post(
        link,
        f"/api/v1/link-submissions/{submission_id}/accept",
        json=body,
        headers={"Idempotency-Key": key},
    )
    assert replay.status_code == 200, replay.get_json()
    assert replay.get_json() == accepted.get_json()
    changed = deepcopy(body)
    changed["expected_document_revision"] = 2
    conflict = _post(
        link,
        f"/api/v1/link-submissions/{submission_id}/accept",
        json=changed,
        headers={"Idempotency-Key": key},
    )
    assert conflict.status_code == 409, conflict.get_json()
    assert conflict.get_json()["error"]["code"] == "idempotency_key_conflict"

    second = _submit(link, str(uuid4()), text="Druga poprawka.")
    second_id = second.get_json()["submission_id"]
    reject_key = str(uuid4())
    rejected = _post(
        link,
        f"/api/v1/link-submissions/{second_id}/reject",
        json={"expected_revision": 1, "note": "First note"},
        headers={"Idempotency-Key": reject_key},
    )
    assert rejected.status_code == 200, rejected.get_json()
    reject_replay = _post(
        link,
        f"/api/v1/link-submissions/{second_id}/reject",
        json={"expected_revision": 1, "note": "First note"},
        headers={"Idempotency-Key": reject_key},
    )
    assert reject_replay.status_code == 200, reject_replay.get_json()
    assert reject_replay.get_json() == rejected.get_json()
    reject_conflict = _post(
        link,
        f"/api/v1/link-submissions/{second_id}/reject",
        json={"expected_revision": 1, "note": "Another note"},
        headers={"Idempotency-Key": reject_key},
    )
    assert reject_conflict.status_code == 409, reject_conflict.get_json()
    assert reject_conflict.get_json()["error"]["code"] == "idempotency_key_conflict"


def test_offset_is_bounded_for_visitor_submission_list_and_detail(review_link):
    link = review_link
    saved = _submit(link, str(uuid4()))
    assert saved.status_code == 200, saved.get_json()
    submission_id = saved.get_json()["submission_id"]
    too_large = str(2**63)
    for path in (
        f"/api/v1/public-links/{link.link_id}/submissions?offset={too_large}&limit=25",
        f"/api/v1/public-links/{link.link_id}/submissions/{submission_id}"
        f"?offset={too_large}&limit=50",
    ):
        response = link.guest_client.get(path, headers=link.guest_headers)
        assert response.status_code == 422, response.get_json()
        assert response.get_json()["error"]["code"] == "validation_error"
    largest = str(2**63 - 1)
    listed = link.guest_client.get(
        f"/api/v1/public-links/{link.link_id}/submissions?offset={largest}&limit=25",
        headers=link.guest_headers,
    )
    assert listed.status_code == 200, listed.get_json()
    assert listed.get_json()["items"] == []
    detail = link.guest_client.get(
        f"/api/v1/public-links/{link.link_id}/submissions/{submission_id}"
        f"?offset={largest}&limit=50",
        headers=link.guest_headers,
    )
    assert detail.status_code == 200, detail.get_json()
    assert detail.get_json()["changes"] == []


def test_first_decision_and_replay_return_the_same_canonical_redacted_payload(review_link):
    link = review_link
    preview = _preview(link).get_json()
    saved = _submit(
        link,
        str(uuid4()),
        reviewer="Reviewer api_key=accept-secret",
    )
    assert saved.status_code == 200, saved.get_json()
    submission_id = saved.get_json()["submission_id"]
    body = {
        "expected_revision": 1,
        "expected_source_hash": preview["target_hash"],
        "expected_document_revision": preview["document_revision"],
        "expected_selected_artifact_id": preview["target_artifact_id"],
    }
    key = str(uuid4())
    accepted = _post(
        link,
        f"/api/v1/link-submissions/{submission_id}/accept",
        json=body,
        headers={"Idempotency-Key": key},
    )
    assert accepted.status_code == 200, accepted.get_json()
    accept_replay = _post(
        link,
        f"/api/v1/link-submissions/{submission_id}/accept",
        json=body,
        headers={"Idempotency-Key": key},
    )
    assert accept_replay.status_code == 200, accept_replay.get_json()
    assert accepted.get_json() == accept_replay.get_json()
    assert accepted.get_json()["reviewer_label"] == "Reviewer api_key=[REDACTED]"
    with link.database.snapshot_session() as session:
        row = session.get(ProjectLinkSubmission, submission_id)
        assert row is not None
        assert row.reviewer_label == "Reviewer api_key=accept-secret"

    second = _submit(link, str(uuid4()), text="Druga poprawka.")
    second_id = second.get_json()["submission_id"]
    reject_key = str(uuid4())
    note = "See api_key=reject-secret before translating."
    rejected = _post(
        link,
        f"/api/v1/link-submissions/{second_id}/reject",
        json={"expected_revision": 1, "note": note},
        headers={"Idempotency-Key": reject_key},
    )
    assert rejected.status_code == 200, rejected.get_json()
    reject_replay = _post(
        link,
        f"/api/v1/link-submissions/{second_id}/reject",
        json={"expected_revision": 1, "note": note},
        headers={"Idempotency-Key": reject_key},
    )
    assert reject_replay.status_code == 200, reject_replay.get_json()
    assert rejected.get_json() == reject_replay.get_json()
    assert rejected.get_json()["rejection_note"] == ("See api_key=[REDACTED] before translating.")
    with link.database.snapshot_session() as session:
        row = session.get(ProjectLinkSubmission, second_id)
        assert row is not None and row.rejection_note == note
    detail = link.guest_client.get(
        f"/api/v1/public-links/{link.link_id}/submissions/{second_id}",
        headers=link.guest_headers,
    )
    assert detail.status_code == 200, detail.get_json()
    assert detail.get_json()["submission"]["rejection_note"] == note


def test_accept_preparation_failure_recovers_completed_idempotent_replay(review_link, monkeypatch):
    link = review_link
    saved = _submit(link, str(uuid4()))
    submission_id = saved.get_json()["submission_id"]
    preview = _preview(link).get_json()
    body = {
        "expected_revision": 1,
        "expected_source_hash": preview["target_hash"],
        "expected_document_revision": preview["document_revision"],
        "expected_selected_artifact_id": preview["target_artifact_id"],
    }
    key = str(uuid4())
    original = link.services.subtitle_review.prepare_passage_review
    fired = {"value": False}

    def completing_prepare(*args, **kwargs):
        if not fired["value"]:
            fired["value"] = True
            first = link.reviews.accept(
                link.owner_context,
                submission_id,
                expected_revision=1,
                expected_source_hash=preview["target_hash"],
                expected_document_revision=preview["document_revision"],
                expected_selected_artifact_id=preview["target_artifact_id"],
                idempotency_key=key,
            )
            assert first["status"] == "accepted"
            raise RuntimeError("Subtitle revision changed from 1 to 2.")
        return original(*args, **kwargs)

    monkeypatch.setattr(link.services.subtitle_review, "prepare_passage_review", completing_prepare)
    recovered = _post(
        link,
        f"/api/v1/link-submissions/{submission_id}/accept",
        json=body,
        headers={"Idempotency-Key": key},
    )
    assert fired["value"] is True
    assert recovered.status_code == 200, recovered.get_json()
    assert recovered.get_json()["status"] == "accepted"
    with link.database.snapshot_session() as session:
        row = session.get(ProjectLinkSubmission, submission_id)
        assert row is not None and row.status == "accepted" and row.revision == 2


def test_accept_recovery_preserves_idempotency_key_conflict(review_link, monkeypatch):
    link = review_link
    first = _submit(link, str(uuid4()))
    second = _submit(link, str(uuid4()), text="Druga poprawka.")
    assert first.status_code == 200 and second.status_code == 200
    first_id = first.get_json()["submission_id"]
    second_id = second.get_json()["submission_id"]
    preview = _preview(link).get_json()
    body = {
        "expected_revision": 1,
        "expected_source_hash": preview["target_hash"],
        "expected_document_revision": preview["document_revision"],
        "expected_selected_artifact_id": preview["target_artifact_id"],
    }
    key = str(uuid4())
    original = link.services.subtitle_review.prepare_passage_review
    fired = {"value": False}

    def conflicting_prepare(*args, **kwargs):
        if not fired["value"]:
            fired["value"] = True
            accepted = link.reviews.accept(
                link.owner_context,
                first_id,
                expected_revision=1,
                expected_source_hash=preview["target_hash"],
                expected_document_revision=preview["document_revision"],
                expected_selected_artifact_id=preview["target_artifact_id"],
                idempotency_key=key,
            )
            assert accepted["status"] == "accepted"
            raise RuntimeError("Subtitle revision changed from 1 to 2.")
        return original(*args, **kwargs)

    monkeypatch.setattr(
        link.services.subtitle_review, "prepare_passage_review", conflicting_prepare
    )
    conflict = _post(
        link,
        f"/api/v1/link-submissions/{second_id}/accept",
        json=body,
        headers={"Idempotency-Key": key},
    )
    assert fired["value"] is True
    assert conflict.status_code == 409, conflict.get_json()
    assert conflict.get_json()["error"]["code"] == "idempotency_key_conflict"
    with link.database.snapshot_session() as session:
        first_row = session.get(ProjectLinkSubmission, first_id)
        second_row = session.get(ProjectLinkSubmission, second_id)
        assert first_row is not None and first_row.status == "accepted"
        assert second_row is not None and second_row.status == "pending"


def test_defect_11_submission_idempotency_replays_after_renewed_access(review_link):
    link = review_link
    key = str(uuid4())
    first = _submit(link, key)
    assert first.status_code == 200, first.get_json()
    submission_id = first.get_json()["submission_id"]

    renewed = link.app.test_client()
    redeemed = renewed.post(
        f"/api/v1/public-links/{link.link_id}/redeem",
        json={"token": link.secret},
        headers={"Origin": "http://localhost"},
    )
    assert redeemed.status_code == 200, redeemed.get_json()
    headers = {
        "X-Pandrator-Project-Link": link.link_id,
        "X-CSRF-Token": redeemed.get_json()["csrf_token"],
    }
    preview = _preview(link).get_json()
    retried = renewed.post(
        f"/api/v1/public-links/{link.link_id}/submissions",
        json={
            "expected_source_hash": preview["target_hash"],
            "changes": [{"segment_id": preview["items"][0]["id"], "text": "Poprawiona kwestia."}],
            "reviewer_label": "Reviewer",
        },
        headers={**headers, "Idempotency-Key": key},
    )
    assert retried.status_code == 200, retried.get_json()
    assert retried.get_json()["submission_id"] == submission_id
    with link.database.snapshot_session() as session:
        count = session.scalar(
            select(func.count(ProjectLinkSubmission.id)).where(
                ProjectLinkSubmission.link_id == link.link_id
            )
        )
        assert count == 1


ORIGINAL = (
    "1\n00:00:00,000 --> 00:00:02,000\nThe first\nsentence.\n\n"
    "2\n00:00:03,000 --> 00:00:04,000\nThe second one\n\n"
    "3\n00:00:04,000 --> 00:00:05,000\nhas two captions.\n"
)


@pytest.fixture(scope="module")
def film(tmp_path_factory):
    """A file that no browser plays as it is."""
    path = tmp_path_factory.mktemp("film") / "film.mkv"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=s=96x64:r=25:d=1"]
        + ["-c:v", "ffv1", "-metadata", "title=private title", str(path)],
        check=True,
        capture_output=True,
        timeout=60,
    )
    return path.read_bytes()


@pytest.fixture
def translated(case, film):
    """A film with its original captions and a translation of them, made as the program does."""
    services = case.app.extensions["pandrator"]["services"]
    configured = case.client.put(
        "/api/v1/admin/public-sharing",
        json={"enabled": True, "public_origin": "http://localhost", "expected_revision": 0},
        headers={"X-CSRF-Token": case.csrf},
    )
    assert configured.status_code == 200, configured.get_json()

    def project(name, *, video=True, project_id=None):
        record = services.sessions.create(
            name,
            workflow_kind="voiceover",
            source_language="en",
            target_language="pl",
            project_id=project_id,
        )
        folder = services.paths.sessions / record.storage_key
        folder.mkdir(parents=True, exist_ok=True)
        if video:
            upload(record.id, "film.mkv", film)
        path = folder / f"captions-{uuid4().hex}.srt"
        path.write_text(ORIGINAL, encoding="utf-8")
        original = services.artifacts.register(
            path, kind="srt", role="transcription", session_id=record.id
        )
        services.workflow_handlers.subtitles.store_srt_document(
            record.id, original, "transcription", language="en"
        )
        saved = _post(
            case,
            f"/api/v1/sessions/{record.id}/subtitles/translation/review",
            json={
                "expected_revision": 0,
                "translation_of_artifact_id": original.id,
                "segments": [
                    # It stays a little into the next caption, as translations do.
                    {"start_ms": 0, "end_ms": 3100, "text": "Pierwsze zdanie."},
                    {"start_ms": 3100, "end_ms": 5000, "text": "Drugie ma dwa napisy."},
                    {"start_ms": 8000, "end_ms": 9000, "text": "Tego nikt nie mówi."},
                ],
            },
            headers={"Idempotency-Key": str(uuid4())},
        )
        assert saved.status_code in (200, 201), saved.get_json()
        return SimpleNamespace(
            id=record.id,
            project_id=record.project_id,
            original_id=original.id,
            translation_id=saved.get_json()["artifact_id"],
        )

    def upload(session_id, name, content):
        answer = _post(
            case,
            "/api/v1/uploads",
            data={"session_id": session_id, "file": (io.BytesIO(content), name)},
        )
        assert answer.status_code == 201, answer.get_json()
        return answer.get_json()

    def create(target, **options):
        return _post(
            case,
            f"/api/v1/projects/{target.project_id}/links",
            json={
                "label": "Polish reviewer",
                "mode": "review_translation",
                "target_artifact_id": target.translation_id,
                "request_key": str(uuid4()),
                **options,
            },
        )

    def visit(target, **options):
        made = create(target, **options)
        assert made.status_code == 200, made.get_json()
        link = made.get_json()["link"]
        client = case.app.test_client()
        redeemed = client.post(
            f"/api/v1/public-links/{link['id']}/redeem",
            json={"token": parse_qs(urlsplit(made.get_json()["url"]).fragment)["token"][0]},
            headers={"Origin": "http://localhost"},
        )
        assert redeemed.status_code == 200, redeemed.get_json()

        def get(path):
            separator = "&" if "?" in path else "?"
            return client.get(f"/api/v1{path}{separator}project_link_id={link['id']}")

        return SimpleNamespace(
            link=link, get=get, review=lambda: get(f"/public-links/{link['id']}/review")
        )

    def videos(session_id):
        with case.database.session() as session:
            return list(
                session.scalars(
                    select(Artifact.id)
                    .where(Artifact.session_id == session_id, Artifact.role == "upload")
                    .order_by(Artifact.created_at)
                )
            )

    return SimpleNamespace(
        case=case,
        services=services,
        project=project,
        upload=upload,
        create=create,
        visit=visit,
        videos=videos,
        film=film,
    )


def test_a_link_shows_the_original_and_the_video_only_where_it_was_made_to(translated):
    target = translated.project("Film")
    (video,) = translated.videos(target.id)

    plain = translated.visit(target)
    shown = plain.review().get_json()
    assert (shown["original"], shown["video_allowed"], shown["video"]) == (None, False, None)
    assert {item["original"] for item in shown["items"]} == {None}
    assert "sentence" not in json.dumps(shown)
    assert plain.get(f"/artifacts/{video}/content").status_code == 403

    both = translated.visit(target, show_original=True, allow_video=True)
    shown = both.review().get_json()
    assert shown["original"] == "shown"
    assert [item["original"] for item in shown["items"]] == [
        "The first sentence.",
        "The second one has two captions.",
        None,
    ]
    assert shown["video_allowed"] is True
    assert shown["video"]["content_url"] == f"/api/v1/artifacts/{video}/content"
    assert both.get(f"/artifacts/{video}/content").status_code == 200

    # A copy made for browsers takes its place.
    asked = _post(translated.case, f"/api/v1/artifacts/{video}/video-preview")
    assert asked.status_code == 202, asked.get_json()
    handlers = translated.services.workflow_handlers.handlers()
    assert Worker(translated.services.jobs, "copy-worker", handlers).run_once()
    shown = both.review().get_json()
    copy = shown["video"]["content_url"].split("/")[4]
    assert copy != video and shown["video"]["mime_type"] == "video/mp4"
    played = both.get(f"/artifacts/{copy}/content")
    assert played.status_code == 200 and played.data[4:8] == b"ftyp"
    assert plain.get(f"/artifacts/{copy}/content").status_code == 403

    # Nothing else of the file, and no other file.
    for path in (
        f"/artifacts/{target.original_id}/content",
        f"/artifacts/{target.translation_id}/content",
        f"/artifacts/{video}/context",
        f"/artifacts/{video}/video-preview",
        f"/artifacts/{video}/audio-preview",
        f"/artifacts/{video}/waveform",
        f"/artifacts?session_id={target.id}",
        f"/sessions/{target.id}",
    ):
        assert both.get(path).status_code == 403, path


def _make_copy(translated, video):
    asked = _post(translated.case, f"/api/v1/artifacts/{video}/video-preview")
    assert asked.status_code == 202, asked.get_json()
    handlers = translated.services.workflow_handlers.handlers()
    assert Worker(translated.services.jobs, "copy-worker", handlers).run_once()


def _played(shown):
    return shown["video"]["content_url"].split("/")[4]


def test_a_recording_of_another_project_plays_as_its_copy(translated):
    library = translated.project("Where the film is")
    (video,) = translated.videos(library.id)
    target = translated.project("Borrows the film", video=False)
    with translated.case.database.session() as session:
        asset = session.scalar(select(SourceAsset.id).where(SourceAsset.artifact_id == video))
    translated.services.source_library.attach(target.id, asset, role="media")
    visitor = translated.visit(target, show_original=True, allow_video=True)
    assert _played(visitor.review().get_json()) == video

    _make_copy(translated, video)
    copy = _played(visitor.review().get_json())
    assert copy != video
    assert visitor.get(f"/artifacts/{copy}/content").status_code == 200

    # Neither the other project's files nor a copy of a recording it did not lend.
    translated.upload(library.id, "private.mkv", translated.film + b"private")
    (private,) = [item for item in translated.videos(library.id) if item != video]
    _make_copy(translated, private)
    with translated.case.database.session() as session:
        private_copy = session.scalar(
            select(ArtifactEdge.child_artifact_id).where(ArtifactEdge.parent_artifact_id == private)
        )
    for artifact_id in (private, private_copy, library.original_id, library.translation_id):
        assert visitor.get(f"/artifacts/{artifact_id}/content").status_code == 403

    # Once the recording is not lent any more, neither is its copy.
    with translated.case.database.immediate_session() as session:
        for row in session.scalars(
            select(SessionSource).where(SessionSource.session_id == target.id)
        ):
            row.is_current = False
    assert visitor.review().get_json()["video"] is None
    assert visitor.get(f"/artifacts/{copy}/content").status_code in (403, 404)


def test_a_copy_whose_file_is_gone_leaves_the_recording_to_play(translated):
    target = translated.project("Film")
    (video,) = translated.videos(target.id)
    visitor = translated.visit(target, allow_video=True)
    _make_copy(translated, video)
    copy = _played(visitor.review().get_json())

    def delete_file(artifact_id):
        with translated.case.database.session() as session:
            path = session.get(Artifact, artifact_id).relative_path
        translated.services.paths.managed_path(path).unlink()

    delete_file(copy)
    assert _played(visitor.review().get_json()) == video
    delete_file(video)
    assert visitor.review().get_json()["video"] is None


def test_a_link_opens_no_file_of_another_language_or_project(translated):
    target = translated.project("Polish")
    language = translated.project("Another language", project_id=target.project_id)
    stranger = translated.project("Another project")
    visitor = translated.visit(target, show_original=True, allow_video=True)
    assert visitor.review().get_json()["video"] is not None
    for other in (language, stranger):
        (video,) = translated.videos(other.id)
        assert visitor.get(f"/artifacts/{video}/content").status_code == 403
        for artifact_id in (other.original_id, other.translation_id):
            assert visitor.get(f"/artifacts/{artifact_id}/content").status_code == 403


def test_a_language_plays_the_video_that_its_languages_share(translated):
    case = translated.case
    source = translated.project("Film")
    keyed = lambda: {"Idempotency-Key": str(uuid4())}  # noqa: E731
    made = _post(
        case,
        f"/api/v1/sessions/{source.id}/translation-project",
        json={
            "name": "Film",
            "checkpoint_artifact_id": source.original_id,
            "expected_revision": translated.services.sessions.get(source.id).revision,
        },
        headers=keyed(),
    ).get_json()["project"]
    added = _post(
        case,
        f"/api/v1/translation-projects/{made['id']}/branches",
        json={
            "expected_revision": made["revision"],
            "targets": [{"target_language": "de"}, {"target_language": "fr"}],
        },
        headers=keyed(),
    )
    assert added.status_code == 200, added.get_json()
    german, french = (row["session_id"] for row in added.get_json()["project"]["branches"])
    with case.database.session() as session:
        (original,) = session.scalars(
            select(Artifact.id).where(
                Artifact.session_id == german, Artifact.role == "transcription"
            )
        )
    saved = _post(
        case,
        f"/api/v1/sessions/{german}/subtitles/translation/review",
        json={
            "expected_revision": 0,
            "translation_of_artifact_id": original,
            "segments": [{"start_ms": 0, "end_ms": 2000, "text": "Der erste Satz."}],
        },
        headers=keyed(),
    ).get_json()
    visitor = translated.visit(
        SimpleNamespace(
            project_id=translated.services.sessions.get(german).project_id,
            translation_id=saved["artifact_id"],
        ),
        show_original=True,
        allow_video=True,
    )
    shown = visitor.review().get_json()
    assert shown["items"][0]["original"] == "The first sentence."
    assert visitor.get(shown["video"]["content_url"].removeprefix("/api/v1")).status_code == 200
    with case.database.session() as session:
        others = session.scalars(
            select(Artifact.id).where(Artifact.session_id.in_([source.id, french]))
        ).all()
    playable = shown["video"]["content_url"].split("/")[4]
    for artifact_id in others:
        expected = 200 if artifact_id == playable else 403
        assert visitor.get(f"/artifacts/{artifact_id}/content").status_code == expected


def test_a_cut_recording_shows_its_own_captions_as_the_original(translated):
    """They have other times than the transcription that the cut was made from."""
    target = translated.project("Cut film")
    services = translated.services
    folder = services.paths.sessions / services.sessions.get(target.id).storage_key

    def captions(role, text, parent_id):
        path = folder / f"{role}-cut.srt"
        path.write_text(f"1\n00:00:00,000 --> 00:00:02,000\n{text}\n", encoding="utf-8")
        artifact = services.artifacts.register(
            path, kind="srt", role=role, session_id=target.id, parent_ids=[parent_id]
        )
        services.workflow_handlers.subtitles.store_srt_document(target.id, artifact, role)
        return artifact.id

    cut = captions("media_edit_subtitles", "What is left.", target.original_id)
    target.translation_id = captions("translation", "Co zostało.", cut)
    shown = translated.visit(target, show_original=True).review().get_json()
    assert [item["original"] for item in shown["items"]] == ["What is left."]


def test_a_link_keeps_to_the_original_and_the_video_of_the_day_it_was_made(translated, film):
    target = translated.project("Film")
    (video,) = translated.videos(target.id)
    visitor = translated.visit(target, show_original=True, allow_video=True)
    before = visitor.review().get_json()

    review = translated.services.subtitle_review.review(target.id, [target.original_id])
    reworded = [
        {**{key: cue[key] for key in ("start_ms", "end_ms")}, "text": "Said differently."}
        for cue in review["columns"][0]["segments"]
    ]
    saved = _post(
        translated.case,
        f"/api/v1/sessions/{target.id}/subtitles/transcription/review",
        json={"expected_revision": 1, "segments": reworded},
        headers={"Idempotency-Key": str(uuid4())},
    )
    assert saved.status_code in (200, 201), saved.get_json()
    translated.upload(target.id, "film.mkv", film + b"another cut")
    added = [item for item in translated.videos(target.id) if item != video]
    assert len(added) == 1

    after = visitor.review().get_json()
    assert after["items"] == before["items"]
    assert after["video"] == before["video"]
    assert visitor.get(f"/artifacts/{video}/content").status_code == 200
    assert visitor.get(f"/artifacts/{added[0]}/content").status_code == 403

    # What is gone is not replaced, and the answer says that it is gone.
    with translated.case.database.immediate_session() as session:
        for artifact_id in (video, target.original_id):
            session.get(Artifact, artifact_id).state = "deleted"
    gone = visitor.review().get_json()
    assert (gone["original"], gone["video_allowed"], gone["video"]) == ("unavailable", True, None)
    assert {item["original"] for item in gone["items"]} == {None}
    assert visitor.get(f"/artifacts/{video}/content").status_code in (403, 404)


@pytest.mark.parametrize("ended", ["withdrawn", "expired", "in the trash", "sharing off"])
def test_nothing_opens_through_a_link_that_has_ended(translated, ended):
    target = translated.project("Film")
    (video,) = translated.videos(target.id)
    visitor = translated.visit(target, show_original=True, allow_video=True)
    assert visitor.get(f"/artifacts/{video}/content").status_code == 200
    if ended == "withdrawn":
        answer = _post(
            translated.case,
            f"/api/v1/project-links/{visitor.link['id']}/revoke",
            json={"expected_revision": visitor.link["revision"]},
        )
        assert answer.status_code == 200, answer.get_json()
    elif ended == "expired":
        with translated.case.database.immediate_session() as session:
            session.get(ProjectLink, visitor.link["id"]).expires_at = utcnow()
    elif ended == "in the trash":
        revision = translated.services.sessions.get(target.id).revision
        answer = translated.case.client.delete(
            f"/api/v1/sessions/{target.id}",
            headers={"X-CSRF-Token": translated.case.csrf, "If-Match": f'"{revision}"'},
        )
        assert answer.status_code in (200, 202, 204), answer.get_json()
    else:
        answer = translated.case.client.put(
            "/api/v1/admin/public-sharing",
            json={"enabled": False, "public_origin": None, "expected_revision": 1},
            headers={"X-CSRF-Token": translated.case.csrf},
        )
        assert answer.status_code == 200, answer.get_json()
    for answer in (visitor.review(), visitor.get(f"/artifacts/{video}/content")):
        assert answer.status_code in (401, 403), (ended, answer.status_code)
        assert answer.data[:4] != b"\x1aE\xdf\xa3"


def test_a_link_is_not_made_with_what_the_project_does_not_have(translated):
    silent = translated.project("Captions only", video=False)
    refused = translated.create(silent, allow_video=True)
    assert refused.status_code == 400
    error = refused.get_json()["error"]
    assert error["code"] == "project_has_no_video"
    assert "Untick “Let them play the video”" in error["message"]
    assert translated.create(silent, show_original=True).status_code == 200
    # A translation whose captions are gone can still be reviewed by itself.
    with translated.case.database.immediate_session() as session:
        session.get(Artifact, silent.original_id).state = "deleted"
    refused = translated.create(silent, show_original=True)
    assert "Untick “Show the original text”" in refused.get_json()["error"]["message"]
    assert translated.create(silent).status_code == 200
    manage = translated.create(
        silent, mode="manage_project", target_artifact_id=None, allow_video=True
    )
    assert manage.status_code == 422
    with translated.case.database.session() as session:
        assert session.scalar(select(func.count(ProjectLink.id))) == 2


def test_the_same_request_again_has_to_ask_for_the_same_permissions(translated):
    target = translated.project("Film")
    key = str(uuid4())
    assert translated.create(target, request_key=key).status_code == 200
    again = translated.create(target, request_key=key)
    assert again.get_json()["already_created"] is True
    other = translated.create(target, request_key=key, allow_video=True)
    assert (other.status_code, other.get_json()["error"]["code"]) == (409, "request_key_conflict")
