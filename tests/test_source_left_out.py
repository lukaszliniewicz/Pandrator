"""The left-out list, putting passages back, taking a choice back, and access."""

from __future__ import annotations

import io
import threading
from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select

from pandrator.logic.source_cleaning.left_out import LeftOut, read_left_out, write_left_out
from pandrator.web.accounts.auth import BootstrapTokenStore
from pandrator.web.api import create_app
from pandrator.web.db.models import (
    Artifact,
    ArtifactEdge,
    Job,
    SessionSetting,
    SessionStageSelection,
)
from pandrator.web.sources.source_left_out import choice_key, insert_passages
from pandrator.web.workflow.workflow_handlers import WorkflowHandlers


@pytest.fixture
def app_case(tmp_path):
    bootstrap = BootstrapTokenStore()
    app = create_app(data_root=str(tmp_path), testing=True, bootstrap_tokens=bootstrap)
    client = app.test_client()
    token = bootstrap.issue()
    headers = {
        "X-CSRF-Token": client.post("/api/v1/auth/bootstrap", json={"token": token}).get_json()[
            "csrf_token"
        ]
    }
    yield app, client, headers
    app.extensions["pandrator"]["database"].dispose()


def _services(app):
    return SimpleNamespace(**app.extensions["pandrator"])


def _create_and_clean(app, client, headers, text: str, filename: str = "book.txt"):
    response = client.post(
        "/api/v1/sessions",
        json={"name": f"Left-out test {uuid4().hex[:8]}"},
        headers=headers,
    )
    assert response.status_code == 201, response.get_json()
    session_id = response.get_json()["id"]
    uploaded = client.post(
        "/api/v1/uploads",
        data={"session_id": session_id, "file": (io.BytesIO(text.encode("utf-8")), filename)},
        headers=headers,
    )
    assert uploaded.status_code == 201, uploaded.get_json()
    source_id = uploaded.get_json()["artifact_id"]
    services = _services(app)
    result = WorkflowHandlers(services.database, services.paths).clean_source(
        {"session_id": session_id, "source_artifact_id": source_id, "settings": {}},
        lambda *_args: None,
        threading.Event(),
    )
    return session_id, clean_id_or(result), source_id


def clean_id_or(result):
    return result["artifact_id"]


GUTENBERG_TEXT = (
    "*** START OF THE PROJECT GUTENBERG EBOOK A QUIET TOWN ***\n\n"
    "[[Chapter]]Chapter One\n\n"
    "The river ran through the town in those days.\n\n"
    "The baker opened his shop before sunrise every morning.\n\n"
    "*** END OF THE PROJECT GUTENBERG EBOOK A QUIET TOWN ***\n"
)


def test_list_and_put_back_by_id_and_reason(app_case):
    app, client, headers = app_case
    session_id, clean_id, _source_id = _create_and_clean(app, client, headers, GUTENBERG_TEXT)

    # The source card reads these two from the artifact it shows.
    shown = client.get(f"/api/v1/artifacts?session_id={session_id}", headers=headers).get_json()
    metadata = next(item for item in shown["items"] if item["id"] == clean_id)["metadata_json"]
    assert metadata["left_out_counts"] == {"publishing_details": 2}
    assert metadata["left_out_word_share"] > 0

    listed = client.get(
        f"/api/v1/sessions/{session_id}/sources/{clean_id}/left-out", headers=headers
    )
    assert listed.status_code == 200, listed.get_json()
    body = listed.get_json()
    assert body["total"] == 2
    assert body["groups"] == [
        {"reason": "publishing_details", "label": "publishing details", "count": 2}
    ]
    assert body["kept"] == []
    first, last = body["entries"]
    assert "file" not in first and "block_index" not in first
    assert first["first_words"].startswith("*** START")
    assert first["place"] == "before Chapter 1"
    assert first["before_index"] == 0
    assert last["before_index"] is None
    assert last["place"] == "at the end"

    restored = client.post(
        f"/api/v1/sessions/{session_id}/sources/{clean_id}/left-out/restore",
        json={
            "entry_ids": [first["id"]],
            "expected_clean_text_artifact_id": clean_id,
            "expected_content_hash": body["expected_content_hash"],
        },
        headers={**headers, "Idempotency-Key": f"putback-{uuid4().hex}"},
    )
    assert restored.status_code == 200, restored.get_json()
    answer = restored.get_json()
    assert answer["restored"] == [first["id"]]
    assert answer["artifact_id"] != clean_id
    assert answer["left_out_word_share"] is not None

    services = _services(app)
    with services.database.session() as session:
        new_clean = session.get(Artifact, answer["artifact_id"])
        assert new_clean.role == "clean_text"
        assert new_clean.metadata_json["left_out_source_words"] > 0
        parent = session.scalar(
            select(ArtifactEdge.parent_artifact_id).where(
                ArtifactEdge.child_artifact_id == answer["artifact_id"]
            )
        )
        assert parent == clean_id
        selected = session.scalar(
            select(SessionStageSelection.artifact_id).where(
                SessionStageSelection.session_id == session_id,
                SessionStageSelection.stage_key == "clean_source",
            )
        )
        assert selected == answer["artifact_id"]
        left_list = session.scalar(
            select(Artifact).where(
                Artifact.session_id == session_id,
                Artifact.role == "left_out_list",
                Artifact.state == "current",
            )
        )
        entries = read_left_out(services.paths.managed_path(left_list.relative_path))
        setting = session.get(SessionSetting, (session_id, "left_out_choices"))
        choice = setting.value_json["choices"][0]
    assert len(entries) == 1
    assert entries[0].text.startswith("*** END")
    assert choice["key"] == choice_key(first["text"])
    assert len(choice["first_words"]) < 120
    assert len(choice["first_words"]) < 120
    new_text = services.paths.managed_path(new_clean.relative_path).read_text(encoding="utf-8")
    assert new_text.startswith("*** START OF THE PROJECT GUTENBERG EBOOK A QUIET TOWN ***")

    # The next cleaning keeps the passage whose text the person put back.
    again = WorkflowHandlers(services.database, services.paths).clean_source(
        {"session_id": session_id, "source_artifact_id": _source_id, "settings": {}},
        lambda *_args: None,
        threading.Event(),
    )
    again_text = services.paths.managed_path(again["path"]).read_text(encoding="utf-8")
    assert "*** START OF THE PROJECT GUTENBERG EBOOK A QUIET TOWN ***" in again_text
    assert "*** END OF THE PROJECT GUTENBERG EBOOK A QUIET TOWN ***" not in again_text


def test_put_back_a_whole_reason_and_guard_against_two_writers(app_case):
    app, client, headers = app_case
    session_id, clean_id, _source_id = _create_and_clean(app, client, headers, GUTENBERG_TEXT)
    listed = client.get(
        f"/api/v1/sessions/{session_id}/sources/{clean_id}/left-out?limit=1", headers=headers
    ).get_json()
    assert listed["total"] == 2
    assert listed["has_more"] is True
    assert len(listed["entries"]) == 1

    conflict = client.post(
        f"/api/v1/sessions/{session_id}/sources/{clean_id}/left-out/restore",
        json={"reason": "publishing_details", "expected_clean_text_artifact_id": "other"},
        headers={**headers, "Idempotency-Key": f"conflict-{uuid4().hex}"},
    )
    assert conflict.status_code == 409
    assert conflict.get_json()["error"]["code"] == "revision_conflict"

    restored = client.post(
        f"/api/v1/sessions/{session_id}/sources/{clean_id}/left-out/restore",
        json={"reason": "publishing_details"},
        headers={**headers, "Idempotency-Key": f"reason-{uuid4().hex}"},
    )
    assert restored.status_code == 200, restored.get_json()
    assert restored.get_json()["restored_count"] == 2
    assert restored.get_json()["remaining_count"] == 0


def test_a_whole_reason_goes_back_without_the_words_cut_from_kept_passages(app_case):
    app, client, headers = app_case
    session_id, clean_id, _source_id = _create_and_clean(app, client, headers, GUTENBERG_TEXT)
    services = _services(app)
    with services.database.session() as db_session:
        left_list = db_session.scalar(
            select(Artifact)
            .join(ArtifactEdge, ArtifactEdge.child_artifact_id == Artifact.id)
            .where(ArtifactEdge.parent_artifact_id == clean_id, Artifact.role == "left_out_list")
        )
        path = services.artifacts.paths.managed_path(left_list.relative_path)
    first, second = read_left_out(path)
    write_left_out(path, [first, replace(second, part=True)])
    address = f"/api/v1/sessions/{session_id}/sources/{clean_id}/left-out/restore"

    refused = client.post(address, json={"entry_ids": [second.entry_id]}, headers=headers)
    assert refused.status_code == 422, refused.get_json()
    assert "inside a passage" in refused.get_json()["error"]["message"]
    restored = client.post(address, json={"reason": first.reason}, headers=headers)
    assert restored.status_code == 200, restored.get_json()
    assert restored.get_json()["restored"] == [first.entry_id]
    assert restored.get_json()["remaining_count"] == 1
    # Only the loose words are left, and they cannot go back at all.
    address = address.replace(clean_id, restored.get_json()["artifact_id"])
    assert client.post(address, json={"reason": first.reason}, headers=headers).status_code == 422


def test_take_back_uses_the_choice_key_and_leaves_present_text_alone(app_case):
    app, client, headers = app_case
    session_id, clean_id, source_id = _create_and_clean(app, client, headers, GUTENBERG_TEXT)
    listed = client.get(
        f"/api/v1/sessions/{session_id}/sources/{clean_id}/left-out", headers=headers
    ).get_json()
    first_id = listed["entries"][0]["id"]
    restored = client.post(
        f"/api/v1/sessions/{session_id}/sources/{clean_id}/left-out/restore",
        json={"entry_ids": [first_id]},
        headers={**headers, "Idempotency-Key": f"take1-{uuid4().hex}"},
    )
    assert restored.status_code == 200
    new_clean_id = restored.get_json()["artifact_id"]
    new_list = client.get(
        f"/api/v1/sessions/{session_id}/sources/{new_clean_id}/left-out", headers=headers
    ).get_json()
    assert len(new_list["kept"]) == 1
    key = new_list["kept"][0]["key"]
    taken_back = client.post(
        f"/api/v1/sessions/{session_id}/sources/{new_clean_id}/left-out/restore",
        json={"entry_ids": [key], "take_back": True},
        headers={**headers, "Idempotency-Key": f"take2-{uuid4().hex}"},
    )
    assert taken_back.status_code == 200, taken_back.get_json()
    assert taken_back.get_json()["taken_back"] == [key]
    assert "next cleaning" in taken_back.get_json()["message"].lower()
    assert taken_back.get_json()["clean_text_artifact_id"] == new_clean_id
    again = WorkflowHandlers(_services(app).database, _services(app).paths).clean_source(
        {"session_id": session_id, "source_artifact_id": source_id, "settings": {}},
        lambda *_args: None,
        threading.Event(),
    )
    again_text = _services(app).paths.managed_path(again["path"]).read_text(encoding="utf-8")
    assert "*** START OF THE PROJECT GUTENBERG EBOOK A QUIET TOWN ***" not in again_text


def test_indices_shift_when_earlier_passages_are_put_back(app_case):
    app, client, headers = app_case
    session_id, clean_id, _source_id = _create_and_clean(app, client, headers, GUTENBERG_TEXT)
    services = _services(app)
    paragraphs = [
        "Repeated line.",
        "Second paragraph.",
        "Repeated line.",
    ]
    entries = [
        LeftOut(
            "First restored passage.\n\nWith two paragraphs.",
            "publishing_details",
            "before Chapter 1",
            before="Repeated line.",
            before_index=0,
        ),
        LeftOut(
            "Second restored passage.",
            "publishing_details",
            "before Chapter 1",
            before="Repeated line.",
            before_index=2,
        ),
    ]
    with services.database.session() as db_session:
        clean = db_session.get(Artifact, clean_id)
        left_list = db_session.scalar(
            select(Artifact).where(
                Artifact.session_id == session_id,
                Artifact.role == "left_out_list",
                Artifact.state == "current",
            )
        )
        clean_path = services.paths.managed_path(clean.relative_path)
        list_path = services.paths.managed_path(left_list.relative_path)
    clean_path.write_text("\n\n".join(paragraphs), encoding="utf-8")
    write_left_out(list_path, entries)

    first = client.get(
        f"/api/v1/sessions/{session_id}/sources/{clean_id}/left-out", headers=headers
    ).get_json()["entries"][0]
    restored = client.post(
        f"/api/v1/sessions/{session_id}/sources/{clean_id}/left-out/restore",
        json={"entry_ids": [first["id"]]},
        headers={**headers, "Idempotency-Key": f"shift1-{uuid4().hex}"},
    )
    assert restored.status_code == 200, restored.get_json()
    new_clean_id = restored.get_json()["artifact_id"]
    second_list = client.get(
        f"/api/v1/sessions/{session_id}/sources/{new_clean_id}/left-out", headers=headers
    ).get_json()
    assert len(second_list["entries"]) == 1
    assert second_list["entries"][0]["before_index"] == 4
    assert second_list["entries"][0]["before"] == "Repeated line."
    second = client.post(
        f"/api/v1/sessions/{session_id}/sources/{new_clean_id}/left-out/restore",
        json={"entry_ids": [second_list["entries"][0]["id"]]},
        headers={**headers, "Idempotency-Key": f"shift2-{uuid4().hex}"},
    )
    assert second.status_code == 200, second.get_json()
    second_clean_id = second.get_json()["artifact_id"]
    with services.database.session() as db_session:
        new_clean = db_session.get(Artifact, second_clean_id)
    final_text = services.paths.managed_path(new_clean.relative_path).read_text(encoding="utf-8")
    assert final_text.split("\n\n") == [
        "First restored passage.",
        "With two paragraphs.",
        "Repeated line.",
        "Second paragraph.",
        "Second restored passage.",
        "Repeated line.",
    ]


@pytest.mark.parametrize("at_end", [False, True])
def test_every_click_order_keeps_the_list_order(app_case, at_end):
    import itertools

    from pandrator.logic.source_cleaning.left_out import write_left_out

    app, client, headers = app_case
    base_paragraphs = ["One.", "Two.", "Three."]
    entries = [
        LeftOut("A.", "publishing_details", "before Chapter 1", before="Two.", before_index=1),
        LeftOut(
            "B1.\n\nB2.", "publishing_details", "before Chapter 1", before="Two.", before_index=1
        ),
        LeftOut("C.", "publishing_details", "before Chapter 1", before="Two.", before_index=1),
    ]
    if at_end:
        entries = [
            replace(entry, before="", before_index=3, place="at the end") for entry in entries
        ]
    expected = ["One.", "A.", "B1.", "B2.", "C.", "Two.", "Three."]
    if at_end:
        expected = ["One.", "Two.", "Three.", "A.", "B1.", "B2.", "C."]
    for order in itertools.permutations(("A.", "B1.\n\nB2.", "C.")):
        session_id, clean_id, _source_id = _create_and_clean(app, client, headers, GUTENBERG_TEXT)
        services = _services(app)
        with services.database.session() as db_session:
            clean = db_session.get(Artifact, clean_id)
            left_list = db_session.scalar(
                select(Artifact).where(
                    Artifact.session_id == session_id,
                    Artifact.role == "left_out_list",
                    Artifact.state == "current",
                )
            )
            clean_path = services.paths.managed_path(clean.relative_path)
            list_path = services.paths.managed_path(left_list.relative_path)
        clean_path.write_text("\n\n".join(base_paragraphs), encoding="utf-8")
        write_left_out(list_path, entries)
        current_id = clean_id
        for click in order:
            listed = client.get(
                f"/api/v1/sessions/{session_id}/sources/{current_id}/left-out",
                headers=headers,
            ).get_json()
            chosen = next(item["id"] for item in listed["entries"] if item["text"] == click)
            restored = client.post(
                f"/api/v1/sessions/{session_id}/sources/{current_id}/left-out/restore",
                json={"entry_ids": [chosen]},
                headers={**headers, "Idempotency-Key": f"order-{uuid4().hex}"},
            )
            assert restored.status_code == 200, restored.get_json()
            current_id = restored.get_json()["artifact_id"]
        with services.database.session() as db_session:
            final = db_session.get(Artifact, current_id)
        final_text = services.paths.managed_path(final.relative_path).read_text(encoding="utf-8")
        assert final_text.split("\n\n") == expected, order


def test_active_work_refuses_put_back_and_writes_no_files(app_case):
    app, client, headers = app_case
    session_id, clean_id, _source_id = _create_and_clean(app, client, headers, GUTENBERG_TEXT)
    services = _services(app)
    with services.database.immediate_session() as db_session:
        clean_artifact = db_session.get(Artifact, clean_id)
        db_session.add(
            Job(
                session_id=session_id,
                workspace_id=clean_artifact.workspace_id,
                project_id=clean_artifact.project_id,
                kind="generate_audio",
                status="running",
                progress=0.1,
            )
        )
    listed = client.get(
        f"/api/v1/sessions/{session_id}/sources/{clean_id}/left-out", headers=headers
    ).get_json()
    before_files = set(services.paths.uploads.iterdir())
    refused = client.post(
        f"/api/v1/sessions/{session_id}/sources/{clean_id}/left-out/restore",
        json={"entry_ids": [listed["entries"][0]["id"]]},
        headers={**headers, "Idempotency-Key": f"idle-{uuid4().hex}"},
    )
    assert refused.status_code == 409, refused.get_json()
    assert set(services.paths.uploads.iterdir()) == before_files


def test_two_passages_one_paragraph_and_a_lost_anchor():
    before = "The long winter came to the valley at last."
    passages = [
        LeftOut("First preface note.", "note", "before Chapter 1", before=before, before_index=0),
        LeftOut("Second preface note.", "note", "before Chapter 1", before=before, before_index=0),
    ]
    cleaned, placements, shifts = insert_passages(before, passages)
    assert cleaned == "First preface note.\n\nSecond preface note.\n\n" + before
    assert placements == []
    assert shifts == [(0, 1, 0), (1, 1, 1)]

    chapter_text = (
        "[[Chapter]]Chapter One\n\n" + before + "\n\n[[Chapter]]Chapter Two\n\nAnother paragraph."
    )
    orphan = LeftOut(
        "A foreword taken for a legal page.",
        "publishing_details",
        "before Chapter One, page 2",
        before="This paragraph was removed by a later rule.",
        before_index=1,
    )
    restored, placements, _shifts = insert_passages(chapter_text, [orphan])
    assert restored.index(orphan.text) < restored.index("[[Chapter]]Chapter Two")
    assert restored.index(orphan.text) > restored.index(before)
    assert placements[0]["placed_at_end_of_chapter"] is True


def test_duplicate_paragraph_and_shortened_paragraph_use_their_place():
    cleaned = "Repeated line.\n\nRepeated line."
    first = LeftOut(
        "First preface passage.",
        "publishing_details",
        "before Chapter 1",
        before="Repeated line.",
        before_index=0,
    )
    second = LeftOut(
        "Second preface passage.",
        "publishing_details",
        "before Chapter 1",
        before="Repeated line.",
        before_index=1,
    )
    restored, placements, shifts = insert_passages(cleaned, [first, second])
    assert placements == []
    assert set(shifts) == {(0, 1, 0), (1, 1, 1)}
    assert restored == (
        "First preface passage.\n\nRepeated line.\n\nSecond preface passage.\n\nRepeated line."
    )

    shortened = LeftOut(
        "The treaty was signed in the warm spring of that forgotten year.",
        "model_left_out",
        "Chapter 1, page 3",
        before="The treaty was signed in the spring.",
        before_index=0,
        replaces=True,
        word_count=4,
    )
    exchanged, placements, shifts = insert_passages(
        "The treaty was signed in the spring.", [shortened]
    )
    assert placements == []
    assert shifts == []
    assert exchanged == shortened.text


def test_the_mcp_tool_takes_a_list_or_a_reason_without_passage_ids():
    from pandrator_mcp.registrations.source_left_out import register_source_left_out_tools

    tools = []
    server = SimpleNamespace(tool=lambda **_details: lambda function: tools.append(function))

    def call(_function, _runtime, model, values):
        return model.model_validate(values)

    register_source_left_out_tools(server, None, call, read_only=None, write_action=None)
    listed = tools[0]("list", "session", "artifact")
    assert (listed.entry_ids, listed.limit, listed.reason) == ([], 100, None)
    chosen = tools[0](
        "put_back", "session", "artifact", reason="note", idempotency_key="a-key-of-its-own"
    )
    assert (chosen.entry_ids, chosen.reason) == ([], "note")


def test_access_denies_another_workspace_and_allows_a_shared_link(app_case):
    from urllib.parse import parse_qs, urlsplit

    from pandrator.web.access.contracts import AccessContext, ProjectAction
    from pandrator.web.access.current_session_policy import require_current_session_access
    from pandrator.web.accounts.auth_contracts import ALL_SCOPES
    from pandrator.web.accounts.auth_models import UserCredential
    from pandrator.web.accounts.models import User, Workspace
    from pandrator.web.accounts.passwords import hash_password
    from pandrator.web.public_links.public_link_http import cookie_name
    from pandrator.web.public_links.service import PublicLinkService

    app, client, headers = app_case
    session_id, clean_id, _source_id = _create_and_clean(app, client, headers, GUTENBERG_TEXT)
    services = _services(app)
    auth = services.auth
    account = auth.initial_account()

    # A person of another workspace cannot read or change this project's text.
    with services.database.immediate_session() as db_session:
        workspace = Workspace(name="Other workspace", kind="team")
        db_session.add(workspace)
        db_session.flush()
        other = User(display_name="Other")
        db_session.add(other)
        db_session.flush()
        from pandrator.web.accounts.models import WorkspaceMembership

        db_session.add(
            WorkspaceMembership(workspace_id=workspace.id, user_id=other.id, role="owner")
        )
        db_session.add(
            UserCredential(
                user_id=other.id,
                login_name="other-user",
                password_hash=hash_password("A-long-enough-password-2026"),
            )
        )
        other_id = other.id
    _record, other_token = auth.create_api_token(
        "other workspace token",
        scopes=ALL_SCOPES - {"app.admin"},
        subject="owner",
        user_id=other_id,
        auth_revision=1,
    )
    other_headers = {"Authorization": f"Bearer {other_token}"}
    other_client = app.test_client()
    path = f"/api/v1/sessions/{session_id}/sources/{clean_id}/left-out"
    assert other_client.get(path, headers=other_headers).status_code in (401, 404)
    assert other_client.post(
        path + "/restore",
        json={"reason": "publishing_details"},
        headers={**other_headers, "Idempotency-Key": f"other-{uuid4().hex}"},
    ).status_code in (401, 404)

    # A shared-link principal may read the list, and the policy refuses writes.
    links = PublicLinkService(
        services.database,
        auth,
        app.extensions["pandrator"]["audit"],
    )
    from pandrator.web.accounts.execution_actor import UserActor

    issued_admin = auth.browser_sessions.issue(
        account.user_id,
        account.auth_revision,
        subject=f"test:{account.user_id}",
        principal_kind="owner_session",
        scopes=ALL_SCOPES,
    )
    admin = AccessContext(
        UserActor(
            account.user_id,
            account.auth_revision,
            f"test:{account.user_id}",
            "owner_session",
            ALL_SCOPES,
            browser_session_id=issued_admin.record_id,
        )
    )
    with services.database.session() as db_session:
        project_id = db_session.get(
            __import__("pandrator.web.db.models", fromlist=["SessionRecord"]).SessionRecord,
            session_id,
        ).project_id
    links.configure(admin, expected_revision=0, enabled=True, public_origin="https://share.example")
    created = links.create_link(admin, project_id, label="Reviewer", mode="manage_project")
    secret = parse_qs(urlsplit(created["url"]).fragment)["token"][0]
    issued = links.redeem(created["link"]["id"], secret)
    shared = links.session_context(created["link"]["id"], issued.raw_browser_session)
    with services.database.session() as db_session:
        from pandrator.web.accounts.execution_actor import execution_actor_scope

        with execution_actor_scope(shared.actor):
            require_current_session_access(db_session, session_id, ProjectAction.READ)
    linked_client = app.test_client()
    linked_client.set_cookie(cookie_name(created["link"]["id"]), issued.raw_browser_session)
    linked_headers = {"X-Pandrator-Project-Link": created["link"]["id"]}
    resp = linked_client.get(path, headers=linked_headers)
    assert resp.status_code == 200, resp.get_json()
