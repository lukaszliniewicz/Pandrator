"""Replacing a source hashes outside the writer and checks the file again inside."""

from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from pandrator.web.db.models import SessionRecord, SourceAsset
from pandrator.web.sources import source_management
from pandrator.web.sources.source_management import (
    change_source_in_session,
    prepare_source_change,
    preview_source_change,
)
from tests.test_account_authentication_integration import case as case  # noqa: F401
from tests.test_source_library_workspace_http import library as library  # noqa: F401
from tests.test_source_workspace_lifecycle import Sources
from tests.test_source_workspace_lifecycle import sources as sources  # noqa: F401


def _services(sources: Sources) -> SimpleNamespace:
    return SimpleNamespace(
        database=sources.database,
        paths=sources.paths,
        sessions=sources.sessions,
        source_library=sources.library,
    )


def test_slow_hash_lets_another_write_commit(sources: Sources, monkeypatch) -> None:
    target = sources.record("Target")
    incoming = sources.artifact("replacement.txt")
    asset = sources.library.ensure_for_artifact(incoming.id)
    services = _services(sources)
    release = threading.Event()
    hashing = threading.Event()
    original = source_management.sha256_file

    def slow_hash(path):
        hashing.set()
        assert release.wait(10), "The writer test did not release the hash."
        return original(path)

    monkeypatch.setattr(source_management, "sha256_file", slow_hash)
    outcome: dict[str, object] = {}

    def prepare():
        try:
            outcome["prepared"] = prepare_source_change(
                services, target.id, "changeSessionSource", asset.id, "primary"
            )
        except BaseException as error:
            outcome["error"] = error

    worker = threading.Thread(target=prepare, daemon=True)
    worker.start()
    assert hashing.wait(10)
    finished = threading.Event()
    saved: list[str] = []

    def write():
        try:
            with services.database.immediate_session() as session:
                session.get_one(SessionRecord, target.id).name = "Changed meanwhile"
            saved.append("committed")
        finally:
            finished.set()

    neighbour = threading.Thread(target=write, daemon=True)
    neighbour.start()
    assert finished.wait(10), "A second write was blocked behind the source hash."
    release.set()
    worker.join(timeout=10)
    assert saved == ["committed"]
    assert "error" not in outcome
    assert outcome["prepared"].asset_id == asset.id


def test_file_changed_between_check_and_transaction_is_refused(sources: Sources) -> None:
    target = sources.record("Target")
    incoming = sources.artifact("replacement.txt")
    asset = sources.library.ensure_for_artifact(incoming.id)
    services = _services(sources)
    with services.database.session() as session:
        impact = preview_source_change(session, target.id, "primary", asset.id)
    prepared = prepare_source_change(
        services, target.id, "changeSessionSource", asset.id, "primary"
    )
    assert prepared.witness is not None
    sources.paths.managed_path(incoming.relative_path).write_bytes(b"changed replacement bytes")
    with services.database.immediate_session() as session:
        with pytest.raises(ValueError, match="bytes changed"):
            change_source_in_session(
                services,
                session,
                target.id,
                role="primary",
                new_source_asset_id=asset.id,
                expected_revision=impact["session_revision"],
                impact_token=impact["impact_token"],
                prepared_source=prepared,
            )
    with services.database.session() as session:
        assert session.get_one(SessionRecord, target.id).revision == target.revision


def test_a_source_renamed_after_the_check_is_checked_again(sources: Sources) -> None:
    target = sources.record("Target")
    incoming = sources.artifact("replacement.txt")
    asset = sources.library.ensure_for_artifact(incoming.id)
    services = _services(sources)
    prepared = prepare_source_change(
        services, target.id, "changeSessionSource", asset.id, "primary"
    )
    assert prepared is not None
    with services.database.immediate_session() as session:
        session.get_one(SourceAsset, asset.id).display_name = "replacement.mp4"
        session.get_one(SourceAsset, asset.id).kind = "mp4"
    with services.database.session() as session:
        impact = preview_source_change(session, target.id, "primary", asset.id)
    with services.database.immediate_session() as session:
        with pytest.raises(ValueError, match="not readable media"):
            change_source_in_session(
                services,
                session,
                target.id,
                role="primary",
                new_source_asset_id=asset.id,
                expected_revision=impact["session_revision"],
                impact_token=impact["impact_token"],
                prepared_source=prepared,
            )


def test_file_changed_during_hash_is_noticed(sources: Sources, monkeypatch) -> None:
    target = sources.record("Target")
    incoming = sources.artifact("replacement.txt")
    asset = sources.library.ensure_for_artifact(incoming.id)
    services = _services(sources)
    path = sources.paths.managed_path(incoming.relative_path)
    original = source_management.sha256_file
    called = 0

    def changing_hash(value):
        nonlocal called
        called += 1
        if called == 1:
            path.write_bytes(b"changed while hashing")
        return original(value)

    monkeypatch.setattr(source_management, "sha256_file", changing_hash)
    assert (
        prepare_source_change(services, target.id, "changeSessionSource", asset.id, "primary")
        is None
    )
    assert called == 1


def test_foreign_source_is_not_hashed_before_access_check(library, monkeypatch) -> None:  # noqa: F811
    from tests.test_evidence_access_routes import body, headers
    from tests.test_purge_workspace_http import project

    f, u = library, library.u
    record = project(u.alice, u.ah, u.workspace_id)
    client, csrf = u.alice, u.ah
    root = f"/api/v1/sessions/{record['id']}/sources"

    def forbidden(*_args, **_kwargs):
        pytest.fail("A foreign source was hashed before access was checked")

    values = {"role": "primary", "new_source_asset_id": f.private.id}
    preview = body(client.post(root + "/change-preview", json={"role": "primary"}, headers=csrf))
    payload = {
        **values,
        "expected_revision": preview["session_revision"],
        "impact_token": preview["impact_token"],
    }
    monkeypatch.setattr(source_management, "sha256_file", forbidden)
    response = client.post(
        root + "/change", json=payload, headers=headers(csrf, "foreign-source-no-hash")
    )
    assert response.status_code in (403, 404), response.get_json()


def test_preparation_refusal_uses_transaction_error_handling(library, monkeypatch) -> None:  # noqa: F811
    from tests.test_evidence_access_routes import body, headers
    from tests.test_purge_workspace_http import project

    f, u = library, library.u
    record = project(u.alice, u.ah, u.workspace_id)
    client, csrf = u.alice, u.ah
    root = f"/api/v1/sessions/{record['id']}/sources"
    values = {"role": "primary", "new_source_asset_id": f.shared.id}
    preview = body(client.post(root + "/change-preview", json=values, headers=csrf))
    payload = {
        **values,
        "expected_revision": preview["session_revision"],
        "impact_token": preview["impact_token"],
    }

    def refuse_hash(_path):
        raise ValueError(
            "The replacement source is missing or its bytes changed. Upload it again before resetting."
        )

    monkeypatch.setattr(source_management, "sha256_file", refuse_hash)
    response = client.post(root + "/change", json=payload, headers=headers(csrf, "prepare-refused"))
    assert response.status_code == 422, response.get_json()
    assert "Upload it again" in response.get_data(as_text=True)


def test_idempotent_replay_survives_source_loss(library) -> None:  # noqa: F811
    from pandrator.web.db import models as m
    from tests.test_evidence_access_routes import body, headers
    from tests.test_purge_workspace_http import project

    f, u = library, library.u
    record = project(u.alice, u.ah, u.workspace_id)
    client, csrf = u.alice, u.ah
    root = f"/api/v1/sessions/{record['id']}/sources"
    values = {"role": "primary", "new_source_asset_id": f.shared.id}
    preview = body(client.post(root + "/change-preview", json=values, headers=csrf))
    payload = {
        **values,
        "expected_revision": preview["session_revision"],
        "impact_token": preview["impact_token"],
    }
    request_headers = headers(csrf, "source-replay-after-loss")
    first = client.post(root + "/change", json=payload, headers=request_headers)
    assert first.status_code == 200, first.get_json()
    with f.case.database.immediate_session() as session:
        session.get_one(m.SourceAsset, f.shared.id).state = "archived"
    replay = client.post(root + "/change", json=payload, headers=request_headers)
    assert replay.status_code == 200, replay.get_json()
    assert replay.headers.get("Idempotency-Replayed") == "true"
