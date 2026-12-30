"""Batched delivery publication keeps the full proof without one lock per file."""

from __future__ import annotations

import threading

import pytest
from sqlalchemy import select, update

from pandrator.web.artifacts.artifacts import sha256_file
from pandrator.web.db.models import Artifact
from pandrator.web.exports.delivery_publication import (
    DeliveryFileSpec,
    publish_delivery_batch,
)
from pandrator.web.settings.settings_policy import RevisionConflict
from tests.test_delivery_publication import publication_case as publication_case  # noqa: F401
from tests.test_delivery_runtime import runtime_case as runtime_case  # noqa: F401
from tests.test_delivery_runtime import scoped
from tests.test_generation_execution_policy import case as case  # noqa: F401
from tests.test_generation_execution_policy import template as template  # noqa: F401


def _specs(paths, session_id: str, count: int) -> list[DeliveryFileSpec]:
    staging = paths.temporary / "batch-staging"
    staging.mkdir(parents=True, exist_ok=True)
    destination_dir = paths.artifacts / "batch-exports"
    destination_dir.mkdir(parents=True, exist_ok=True)
    specs: list[DeliveryFileSpec] = []
    for index in range(count):
        rendered = staging / f"file-{index:04d}.txt"
        rendered.write_bytes(f"batch payload {index}".encode())
        specs.append(
            DeliveryFileSpec(
                rendered,
                destination_dir / f"file-{index:04d}.txt",
                session_id=session_id,
                role="export",
                kind="export",
                metadata={"index": index},
            )
        )
    return specs


def test_batch_publication_proves_once_per_batch(publication_case):
    case = publication_case
    specs = _specs(case.paths, case.session_id, 90)
    calls: list[int] = []

    def guard(_session):
        calls.append(1)

    published: list[Artifact] = []
    for offset in range(0, len(specs), 30):
        published.extend(
            publish_delivery_batch(
                case.database,
                case.paths,
                case.artifacts,
                specs[offset : offset + 30],
                before_io=lambda: None,
                authorization_guard=guard,
                cancel_event=threading.Event(),
            )
        )
    assert len(calls) == 3
    assert len(published) == 90
    assert [item.metadata_json["index"] for item in published] == list(range(90))
    with case.database.session() as session:
        rows = session.scalars(
            select(Artifact).where(
                Artifact.role == "export", Artifact.session_id == case.session_id
            )
        ).all()
    assert len(rows) == 90
    for artifact in rows:
        path = case.paths.managed_path(artifact.relative_path)
        assert path.is_file() and sha256_file(path) == artifact.content_hash


def test_batch_failure_cleans_every_moved_file(publication_case, monkeypatch):
    case = publication_case
    specs = _specs(case.paths, case.session_id, 4)
    destinations = [spec.requested_destination for spec in specs]
    original = case.artifacts.register_in_session
    calls = 0

    def fail_on_third(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 3:
            raise RuntimeError("synthetic registration failure")
        return original(*args, **kwargs)

    monkeypatch.setattr(case.artifacts, "register_in_session", fail_on_third)
    with pytest.raises(RuntimeError, match="registration failure"):
        publish_delivery_batch(
            case.database,
            case.paths,
            case.artifacts,
            specs,
            before_io=lambda: None,
            authorization_guard=lambda _session: None,
            cancel_event=threading.Event(),
        )
    assert [path.exists() for path in destinations] == [False, False, False, False]
    with case.database.session() as session:
        assert not session.scalars(
            select(Artifact.id).where(
                Artifact.role == "export", Artifact.session_id == case.session_id
            )
        ).all()


def test_batch_cancel_between_batches_leaves_no_half_registered_file(publication_case):
    case = publication_case
    specs = _specs(case.paths, case.session_id, 60)
    event = threading.Event()
    published: list[Artifact] = []
    try:
        for offset in range(0, len(specs), 30):
            if event.is_set():
                raise InterruptedError("Delivery publication was canceled.")
            published.extend(
                publish_delivery_batch(
                    case.database,
                    case.paths,
                    case.artifacts,
                    specs[offset : offset + 30],
                    before_io=lambda: None,
                    authorization_guard=lambda _session: None,
                    cancel_event=event,
                )
            )
            event.set()
    except InterruptedError:
        pass
    assert len(published) == 30
    assert [spec.requested_destination.exists() for spec in specs[30:]] == [False] * 30


def test_runtime_batch_refuses_replaced_input(runtime_case):
    from pandrator.web.exports.delivery_runtime import DeliveryRuntime

    f = runtime_case
    with scoped(f) as context:
        runtime = context._publish_output.__self__
        assert isinstance(runtime, DeliveryRuntime)
        with f.f.database.snapshot_session() as session:
            runtime.authorize_input(session, f.artifact.id)
        with f.f.database.session() as session:
            session.execute(
                update(Artifact).where(Artifact.id == f.artifact.id).values(content_hash="0" * 64)
            )
        specs = _specs(f.paths, f.f.a.id, 2)
        for spec in specs:
            spec.rendered = runtime._stage / spec.rendered.name
            spec.requested_destination = runtime._stage / spec.requested_destination.name
            spec.rendered.write_text("batch payload", encoding="utf-8")
        with pytest.raises(RevisionConflict):
            runtime.publish_batch(
                [
                    (
                        spec.rendered,
                        {
                            "requested_destination": spec.requested_destination,
                            "session_id": spec.session_id,
                            "role": spec.role,
                            "kind": spec.kind,
                            "parent_ids": None,
                            "settings": None,
                            "metadata": None,
                        },
                    )
                    for spec in specs
                ]
            )
