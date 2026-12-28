"""HTTP acceptance for the review-link defects fixed by TR-62c."""

from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from pandrator.web.access.contracts import AccessContext
from pandrator.web.accounts.execution_actor import actor_from_principal, execution_actor_scope
from pandrator.web.models import Artifact, Document, DocumentRevision
from pandrator.web.public_link_http import cookie_name
from pandrator.web.public_links.models import ProjectLinkSubmission
from tests.test_account_authentication_integration import case as case  # noqa: F401
from tests.test_account_authentication_integration import current_browser_principal
from tests.web_test_support import save_passage_review


def _srt() -> str:
    return (
        "1\n00:00:00,000 --> 00:00:02,000\nPierwsza kwestia.\n\n"
        "2\n00:00:03,000 --> 00:00:05,000\nDruga kwestia.\n"
    )


def _post(case, route, *, headers=None, **kwargs):
    return case.client.post(
        route, headers={"X-CSRF-Token": case.csrf, **(headers or {})}, **kwargs
    )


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
    services.workflow_handlers._store_srt_document(target.id, artifact, "translation")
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


def _submit(link, key, text="Poprawiona kwestia.", *, reviewer="Reviewer", client=None, headers=None):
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
    assert rejected.get_json()["rejection_note"] == (
        "See api_key=[REDACTED] before translating."
    )
    with link.database.snapshot_session() as session:
        row = session.get(ProjectLinkSubmission, second_id)
        assert row is not None and row.rejection_note == note
    detail = link.guest_client.get(
        f"/api/v1/public-links/{link.link_id}/submissions/{second_id}",
        headers=link.guest_headers,
    )
    assert detail.status_code == 200, detail.get_json()
    assert detail.get_json()["submission"]["rejection_note"] == note


def test_accept_preparation_failure_recovers_completed_idempotent_replay(
    review_link, monkeypatch
):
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

    monkeypatch.setattr(
        link.services.subtitle_review, "prepare_passage_review", completing_prepare
    )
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
