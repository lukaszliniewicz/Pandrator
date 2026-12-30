"""Native artifact review admission and cached file HTTP contracts."""

from __future__ import annotations

import errno
import hashlib
import json
import logging
import mimetypes
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from io import TextIOWrapper
from pathlib import Path
from types import TracebackType
from typing import Any

import ebooklib.utils
import pytest
from flask.testing import FlaskClient
from sqlalchemy import event, select, update
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Session
from werkzeug.test import TestResponse

from pandrator.web.accounts.auth import BootstrapTokenStore
from pandrator.web.api import create_app
from pandrator.web.artifacts import artifact_routes
from pandrator.web.artifacts.artifacts import ArtifactService
from pandrator.web.db.database import Database
from pandrator.web.db.models import Artifact, ArtifactEdge, Job
from tests.web_test_support import prepare_web_test_data_root

CONTENT = b"0123456789 fixture content\n"
PEAKS = b'{"points":[0.5],"channels":1}'
SOURCE_ROWS = [
    {"source_text": "Original zero", "text": "Old zero", "stable": "row-zero"},
    {"source_text": "Original one", "text": "Old one", "stable": "row-one"},
]
SOURCE_METADATA = {"packet": "review", "stable": ["keep"]}


@dataclass
class Harness:
    client: FlaskClient
    database: Database
    artifacts: ArtifactService
    directory: Path
    session_id: str
    csrf: str


@pytest.fixture
def harness() -> Iterator[Harness]:
    with tempfile.TemporaryDirectory(prefix="pandrator-artifact-http-") as temporary:
        paths = prepare_web_test_data_root(temporary)
        bootstrap = BootstrapTokenStore()
        app = create_app(data_root=temporary, testing=True, bootstrap_tokens=bootstrap)
        services = app.extensions["pandrator"]
        database: Database = services["database"]
        try:
            client = app.test_client()
            with client.post(
                "/api/v1/auth/bootstrap", json={"token": bootstrap.issue()}
            ) as response:
                assert response.status_code == 200
                csrf = response.get_json()["csrf_token"]
            session = services["sessions"].create("Artifact HTTP fixture")
            directory = paths.sessions / session.storage_key
            directory.mkdir(parents=True, exist_ok=True)
            yield Harness(client, database, services["artifacts"], directory, session.id, csrf)
        finally:
            database.dispose()


def row_inventory(harness: Harness) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    with harness.database.session() as session:
        artifacts = [
            dict(row)
            for row in session.execute(select(Artifact.__table__).order_by(Artifact.id)).mappings()
        ]
        edges = [
            dict(row)
            for row in session.execute(
                select(ArtifactEdge.__table__).order_by(
                    ArtifactEdge.parent_artifact_id, ArtifactEdge.child_artifact_id
                )
            ).mappings()
        ]
    return artifacts, edges


def test_summary_filters_artifacts_before_limit_and_keeps_diagnostics(harness: Harness):
    source = harness.directory / "reviewed.srt"
    source.write_text("1\n00:00:00,000 --> 00:00:01,000\nText.\n")
    selected = harness.artifacts.register(
        source,
        kind="srt",
        role="correction",
        session_id=harness.session_id,
        metadata={
            "language": "en",
            "subtitle_diagnostics": {"final": {"cue_count": 1}},
            "logical_passages": {"large": "x" * 9_000_000},
        },
    )
    later = harness.directory / "later.txt"
    later.write_text("Later unrelated artifact")
    harness.artifacts.register(later, kind="txt", role="unrelated", session_id=harness.session_id)
    response = harness.client.get(
        "/api/v1/artifacts",
        query_string={
            "session_id": harness.session_id,
            "role": "correction",
            "kind": "srt",
            "view": "summary",
            "limit": 1,
        },
    )
    assert response.status_code == 200
    assert len(response.data) < 2000
    item = response.get_json()["items"][0]
    assert item["id"] == selected.id
    assert item["content_hash"] == selected.content_hash
    assert item["metadata_json"] == {
        "language": "en",
        "subtitle_diagnostics": {"final": {"cue_count": 1}},
    }
    assert "relative_path" not in item


def test_workflow_summary_drops_large_artifact_bodies_before_http_encoding(
    harness: Harness, monkeypatch
):
    workflows = harness.client.application.extensions["pandrator"]["workflows"]
    full = {
        "session_id": harness.session_id,
        "revision": 3,
        "sources": [],
        "stages": [
            {
                "key": "translate",
                "status": "completed",
                "selected_artifact_id": "a",
                "selection_revision": 5,
                "artifact": {
                    "id": "a",
                    "content_hash": "h",
                    "metadata_json": {"logical_passages": "x" * 9_000_000},
                },
                "artifacts": [{"id": "a", "version": 3, "metadata_json": {"large": "x" * 1000}}],
            }
        ],
    }
    monkeypatch.setattr(workflows, "snapshot", lambda session_id, **_kwargs: full)
    response = harness.client.get(f"/api/v1/sessions/{harness.session_id}/workflow?view=summary")
    assert response.status_code == 200
    assert len(response.data) < 2000
    stage = response.get_json()["stages"][0]
    assert stage["selected_artifact_id"] == "a"
    assert stage["selection_revision"] == 5
    assert stage["artifact"] == {"id": "a", "content_hash": "h"}
    assert len(full["stages"][0]["artifact"]["metadata_json"]["logical_passages"]) == 9_000_000
    assert (
        harness.client.get(f"/api/v1/sessions/{harness.session_id}/workflow?view=bogus").status_code
        == 422
    )


def file_inventory(directory: Path) -> dict[str, bytes]:
    return {
        path.relative_to(directory).as_posix(): path.read_bytes()
        for path in directory.rglob("*")
        if path.is_file()
    }


def assert_no_jobs(harness: Harness) -> None:
    with harness.database.session() as session:
        assert list(session.scalars(select(Job)).all()) == []


@pytest.mark.parametrize("case", ("duplicate", "whitespace", "valid", "missing", "empty"))
def test_review_admission_preserves_source_and_native_registration(
    harness: Harness, case: str
) -> None:
    source_path = harness.directory / "optimized.json"
    source_path.write_text(json.dumps(SOURCE_ROWS), encoding="utf-8")
    source = harness.artifacts.register(
        source_path,
        kind="json",
        role="tts_optimized",
        session_id=harness.session_id,
        metadata=SOURCE_METADATA,
    )
    items = {
        "duplicate": [
            {"index": 0, "text": "First zero"},
            {"index": 1, "text": "Reviewed one"},
            {"index": 0, "text": "Second zero"},
        ],
        "whitespace": [{"index": 0, "text": " \t "}, {"index": 1, "text": "Reviewed one"}],
        "valid": [
            {"index": 1, "text": "  Reviewed one  "},
            {"index": 0, "text": "  Reviewed zero  "},
        ],
        "missing": [{"index": 0, "text": "Reviewed zero"}],
        "empty": [{"index": 0, "text": ""}, {"index": 1, "text": "Reviewed one"}],
    }[case]
    source_bytes = source_path.read_bytes()
    before_rows = row_inventory(harness)
    before_files = file_inventory(harness.directory)
    with harness.client.post(
        f"/api/v1/artifacts/{source.id}/optimization-review",
        json={"items": items},
        headers={"X-CSRF-Token": harness.csrf},
    ) as response:
        assert isinstance(response, TestResponse)
        after_rows = row_inventory(harness)
        after_files = file_inventory(harness.directory)
        print(
            "REVIEW_NATIVE_STATE:"
            + json.dumps(
                {
                    "case": case,
                    "status": response.status_code,
                    "source_unchanged": source_path.read_bytes() == source_bytes,
                    "rows_unchanged": after_rows == before_rows,
                    "files_unchanged": after_files == before_files,
                    "artifact_count": len(after_rows[0]),
                    "edge_count": len(after_rows[1]),
                    "files": sorted(after_files),
                }
            )
        )
        assert source_path.read_bytes() == source_bytes
        if case != "valid":
            assert response.status_code == 422
            assert response.get_json()["error"]["code"] == "validation_error"
            assert after_rows == before_rows
            assert after_files == before_files
            return
        assert response.status_code == 201
        result = response.get_json()
        reviewed, reviewed_path = harness.artifacts.resolve(result["id"])
        assert reviewed.id != source.id
        assert reviewed.session_id == harness.session_id
        assert reviewed.kind == "json" and reviewed.role == "tts_optimized"
        assert reviewed.metadata_json == {
            **SOURCE_METADATA,
            "reviewed": True,
            "reviewed_from": source.id,
        }
        assert json.loads(reviewed_path.read_bytes()) == [
            {
                "source_text": "Original zero",
                "text": "Reviewed zero",
                "stable": "row-zero",
                "processed_sentence": "Reviewed zero",
                "tts_optimized_sentence": "Reviewed zero",
                "optimization_reviewed": True,
            },
            {
                "source_text": "Original one",
                "text": "Reviewed one",
                "stable": "row-one",
                "processed_sentence": "Reviewed one",
                "tts_optimized_sentence": "Reviewed one",
                "optimization_reviewed": True,
            },
        ]
        assert len(after_rows[0]) == len(before_rows[0]) + 1
        assert after_rows[1] == [
            {
                "parent_artifact_id": source.id,
                "child_artifact_id": reviewed.id,
                "relation": "derived_from",
            }
        ]
        assert len(after_files) == len(before_files) + 1


def content_fixture(harness: Harness) -> tuple[Artifact, Path]:
    path = harness.directory / "content.txt"
    path.write_bytes(CONTENT)
    artifact = harness.artifacts.register(
        path, kind="text", role="extracted_text", session_id=harness.session_id
    )
    return artifact, path


def test_an_audiobook_file_is_audio_without_the_type_tables_of_the_system() -> None:
    # What the server and the worker see on a system that brings no table.
    program = (
        "import mimetypes; mimetypes.init([]); "
        "import pandrator.web.artifacts.artifacts; "
        "print([mimetypes.guess_type('book' + end)[0] for end in ('.m4b', '.m4a', '.opus', '.flac', '.webp')])"
    )
    result = subprocess.run(
        [sys.executable, "-c", program], capture_output=True, text=True, check=True
    )
    assert (
        result.stdout.strip()
        == "['audio/mp4', 'audio/mp4', 'audio/ogg', 'audio/flac', 'image/webp']"
    )


def test_an_m4b_export_is_stored_listed_and_served_as_audio(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The first EPUB that EbookLib reads makes Python's table of types anew.
    monkeypatch.setattr(mimetypes, "_db", mimetypes.MimeTypes())
    monkeypatch.setattr(ebooklib.utils, "mimetype_initialised", False)
    ebooklib.utils.guess_type("chapter.xhtml")
    path = harness.directory / "book.m4b"
    path.write_bytes(CONTENT)
    export = harness.artifacts.register(
        path, kind="m4b", role="export", session_id=harness.session_id
    )
    assert export.mime_type == "audio/mp4"
    for stored in ("audio/mp4", None):  # Versions before 0.21.1 stored no type.
        with harness.database.immediate_session() as session:
            session.execute(
                update(Artifact).where(Artifact.id == export.id).values(mime_type=stored)
            )
        with harness.client.get(f"/api/v1/artifacts/{export.id}/content") as response:
            assert response.status_code == 200
            assert response.mimetype == "audio/mp4"


@pytest.mark.parametrize("route", ("content", "waveform"))
@pytest.mark.parametrize("hash_kind", ("normal", "none", "empty"))
def test_cached_file_body_etag_and_conditional_native_http(
    harness: Harness, route: str, hash_kind: str
) -> None:
    source, _path = content_fixture(harness)
    served = source
    body = CONTENT
    mime_type = "text/plain"
    url = f"/api/v1/artifacts/{source.id}/content"
    if route == "waveform":
        path = harness.directory / "peaks.json"
        path.write_bytes(PEAKS)
        served = harness.artifacts.register(
            path,
            kind="json",
            role="waveform_peaks",
            session_id=harness.session_id,
            parent_ids=[source.id],
            metadata={"max_points": 128, "start_ms": 0, "timeline": 2},
        )
        body = PEAKS
        mime_type = "application/json"
        url = f"/api/v1/artifacts/{source.id}/waveform?points=128"
    normal_hash = hashlib.sha256(body).hexdigest()
    assert served.content_hash == normal_hash
    expected_etag: str | None = f'"{normal_hash}"'
    if hash_kind != "normal":
        # Characterize legacy nullable/empty ORM values, not producer admission.
        with harness.database.session() as session:
            record = session.get(Artifact, served.id)
            assert record is not None
            record.content_hash = None if hash_kind == "none" else ""
        expected_etag = None if hash_kind == "none" else '""'
    assert_no_jobs(harness)
    with harness.client.get(url) as response:
        assert isinstance(response, TestResponse)
        assert response.status_code == 200
        assert response.data == body
        assert response.mimetype == mime_type
        assert response.headers.get("ETag") == expected_etag
    with harness.client.get(
        url, headers={"If-None-Match": expected_etag or '"fixture-nohash"'}
    ) as response:
        assert response.status_code == (304 if hash_kind == "normal" else 200)
        assert response.data == (b"" if hash_kind == "normal" else body)
        assert response.headers.get("ETag") == expected_etag
    assert_no_jobs(harness)


def test_normal_content_range_uses_native_file_response(harness: Harness) -> None:
    source, _path = content_fixture(harness)
    with harness.client.get(
        f"/api/v1/artifacts/{source.id}/content", headers={"Range": "bytes=0-3"}
    ) as response:
        assert response.status_code == 206
        assert response.data == b"0123"
        assert response.headers["Content-Range"] == f"bytes 0-3/{len(CONTENT)}"
        assert response.headers["ETag"] == f'"{hashlib.sha256(CONTENT).hexdigest()}"'


def test_normal_content_head_has_length_without_file_body(harness: Harness) -> None:
    source, _path = content_fixture(harness)
    with harness.client.head(f"/api/v1/artifacts/{source.id}/content") as response:
        assert response.status_code == 200
        assert response.data == b""
        assert response.content_length == len(CONTENT)
        assert response.headers["ETag"] == f'"{hashlib.sha256(CONTENT).hexdigest()}"'


@pytest.mark.parametrize("missing", ("file", "artifact"))
def test_content_missing_file_and_unknown_artifact_controls(harness: Harness, missing: str) -> None:
    artifact_id = "unknown-fixture-artifact"
    if missing == "file":
        source, path = content_fixture(harness)
        artifact_id = source.id
        path.unlink()
    with harness.client.get(f"/api/v1/artifacts/{artifact_id}/content") as response:
        assert response.status_code == (410 if missing == "file" else 404)
        assert response.get_json()["error"]["code"] == (
            "artifact_missing" if missing == "file" else "not_found"
        )


@dataclass
class PartialReviewWriter:
    handle: TextIOWrapper
    failure: OSError
    events: list[dict[str, Any]]

    def __enter__(self) -> PartialReviewWriter:
        return self

    def __exit__(
        self,
        _error_type: type[BaseException] | None,
        _error: BaseException | None,
        _traceback: TracebackType | None,
    ) -> None:
        self.handle.close()

    def write(self, value: str) -> int:
        self.handle.write(value[:12])
        self.handle.flush()
        self.events.append({"boundary": "partial_write", "partial": value[:12]})
        raise self.failure


@pytest.mark.parametrize(
    "case",
    (
        "partial_write",
        "prepare",
        "registration_flush",
        "connection_commit",
        "after_commit",
        "collision",
        "inspection_failure",
        "unlink_failure",
        "normal",
    ),
)
def test_review_file_ownership_at_native_registration_failure_boundaries(
    harness: Harness,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    case: str,
) -> None:
    source_path = harness.directory / "optimized.json"
    source_path.write_text(json.dumps(SOURCE_ROWS), encoding="utf-8")
    source = harness.artifacts.register(
        source_path,
        kind="json",
        role="tts_optimized",
        session_id=harness.session_id,
        metadata=SOURCE_METADATA,
    )
    fixed_destination = harness.directory / "tts-optimized-reviewed-fixed-fixture-id.json"
    if case == "collision":
        fixed_destination.write_bytes(b"preexisting file owned by another operation")
    before_rows = row_inventory(harness)
    before_files = file_inventory(harness.directory)
    source_bytes = source_path.read_bytes()
    events: list[dict[str, Any]] = []
    listeners: list[tuple[Any, str, Any]] = []
    fault = (
        OSError(f"fixture {case} failure")
        if case in {"partial_write", "prepare", "inspection_failure", "unlink_failure"}
        else RuntimeError(f"fixture {case} failure")
    )
    secondary_message = f"fixture cleanup {case} failure"
    real_open = Path.open
    real_unlink = Path.unlink
    real_prepare = harness.artifacts.prepare_registration
    real_register = harness.artifacts.register_in_session
    real_session = harness.database.session
    real_immediate = harness.database.immediate_session
    preparation_failed = False

    def is_destination(path: Path) -> bool:
        return path.parent == harness.directory and path.name.startswith("tts-optimized-reviewed-")

    def open_destination(path: Path, *args: Any, **kwargs: Any) -> Any:
        handle = real_open(path, *args, **kwargs)
        mode = args[0] if args else kwargs.get("mode", "r")
        if is_destination(path) and mode in {"w", "x"}:
            assert isinstance(fault, OSError)
            assert isinstance(handle, TextIOWrapper)
            return PartialReviewWriter(handle, fault, events)
        return handle

    def prepare_destination(path: Path, *args: Any, **kwargs: Any) -> Any:
        nonlocal preparation_failed
        if is_destination(path):
            events.append({"boundary": "prepare", "file_exists": path.is_file()})
            preparation_failed = True
            raise fault
        return real_prepare(path, *args, **kwargs)

    def register_destination(session: Session, path: Path, *args: Any, **kwargs: Any) -> Artifact:
        artifact = real_register(session, path, *args, **kwargs)
        if not is_destination(path):
            return artifact
        assert isinstance(session, Session)
        session.flush()
        ids = list(session.scalars(select(Artifact.id)).all())
        edge = session.get(ArtifactEdge, (source.id, artifact.id))
        assert source.id in ids and artifact.id in ids and len(ids) == 2
        assert edge is not None
        events.append(
            {
                "boundary": "native_flush",
                "artifact_count": len(ids),
                "parent": edge.parent_artifact_id,
                "child": edge.child_artifact_id,
                "in_transaction": session.in_transaction(),
            }
        )
        if case == "registration_flush":
            raise fault
        if case == "connection_commit":
            native_connection = session.connection()

            def reject_commit(connection: Connection) -> None:
                assert connection is native_connection
                events.append({"boundary": "native_connection_commit", "same_connection": True})
                raise fault

            event.listen(native_connection, "commit", reject_commit, once=True)
            listeners.append((native_connection, "commit", reject_commit))
        return artifact

    @contextmanager
    def fail_after_publication(**kwargs: Any) -> Iterator[Session]:
        # Inject after the immediate transaction's actual connection commit.
        with real_immediate(**kwargs) as session:
            yield session
        events.append({"boundary": "native_after_commit", "same_session": True})
        raise fault

    def cleanup_session() -> Any:
        if preparation_failed:
            events.append({"boundary": "cleanup_inspection"})
            raise RuntimeError(secondary_message)
        return real_session()

    def unlink_destination(path: Path, *args: Any, **kwargs: Any) -> None:
        if is_destination(path):
            events.append({"boundary": "cleanup_unlink"})
            raise PermissionError(secondary_message)
        real_unlink(path, *args, **kwargs)

    raised: Exception | None = None
    status: int | None = None
    result: dict[str, Any] | None = None
    caplog.set_level(logging.WARNING)
    try:
        with monkeypatch.context() as seams:
            if case == "partial_write":
                seams.setattr(Path, "open", open_destination)
            if case in {"prepare", "inspection_failure", "unlink_failure"}:
                seams.setattr(harness.artifacts, "prepare_registration", prepare_destination)
            if case in {"registration_flush", "connection_commit", "after_commit"}:
                seams.setattr(harness.artifacts, "register_in_session", register_destination)
            if case == "after_commit":
                seams.setattr(harness.database, "immediate_session", fail_after_publication)
            if case == "collision":
                seams.setattr(artifact_routes, "new_id", lambda: "fixed-fixture-id")
            if case == "inspection_failure":
                seams.setattr(harness.database, "session", cleanup_session)
            if case == "unlink_failure":
                seams.setattr(Path, "unlink", unlink_destination)
            try:
                with harness.client.post(
                    f"/api/v1/artifacts/{source.id}/optimization-review",
                    json={
                        "items": [
                            {"index": 0, "text": "Reviewed zero"},
                            {"index": 1, "text": "Reviewed one"},
                        ]
                    },
                    headers={"X-CSRF-Token": harness.csrf},
                ) as response:
                    status = response.status_code
                    result = response.get_json()
            except Exception as error:
                raised = error
    finally:
        for target, name, callback in listeners:
            if event.contains(target, name, callback):
                event.remove(target, name, callback)
    # All seams are restored before the independent fresh-session inspection.
    after_rows = row_inventory(harness)
    after_files = file_inventory(harness.directory)
    added_files = set(after_files) - set(before_files)
    original_source = before_rows[0][0]
    persisted_source = next(row for row in after_rows[0] if row["id"] == source.id)
    print(
        "REVIEW_FAILURE_NATIVE_STATE:"
        + json.dumps(
            {
                "case": case,
                "status": status,
                "exception": type(raised).__name__ if raised is not None else None,
                "message": str(raised) if raised is not None else None,
                "source_unchanged": source_path.read_bytes() == source_bytes,
                "rows_unchanged": after_rows == before_rows,
                "added_files": sorted(added_files),
                "artifact_count": len(after_rows[0]),
                "edge_count": len(after_rows[1]),
                "events": events,
                "secondary_logged": secondary_message in caplog.text,
                "source_field_changes": {
                    key: {"before": str(value), "after": str(persisted_source[key])}
                    for key, value in original_source.items()
                    if value != persisted_source[key]
                },
            }
        )
    )
    assert source_path.read_bytes() == source_bytes
    if case in {"normal", "after_commit"}:
        assert persisted_source["state"] == "stale"
        assert {
            key: value
            for key, value in persisted_source.items()
            if key not in {"state", "updated_at"}
        } == {
            key: value
            for key, value in original_source.items()
            if key not in {"state", "updated_at"}
        }
        if case == "normal":
            assert raised is None and status == 201 and result is not None
        else:
            assert raised is fault
            assert sum(item["boundary"] == "native_after_commit" for item in events) == 1
        assert len(after_rows[0]) == 2 and len(after_rows[1]) == 1 and len(added_files) == 1
        child = next(row for row in after_rows[0] if row["id"] != source.id)
        assert child["metadata_json"] == {
            **SOURCE_METADATA,
            "reviewed": True,
            "reviewed_from": source.id,
        }
        assert child["session_id"] == harness.session_id and child["role"] == "tts_optimized"
        assert after_rows[1] == [
            {
                "parent_artifact_id": source.id,
                "child_artifact_id": child["id"],
                "relation": "derived_from",
            }
        ]
        reviewed_path = harness.directory / next(iter(added_files))
        assert [row["text"] for row in json.loads(reviewed_path.read_bytes())] == [
            "Reviewed zero",
            "Reviewed one",
        ]
        if result is not None:
            assert result["id"] == child["id"]
        return
    assert persisted_source == original_source
    if case == "collision":
        assert isinstance(raised, FileExistsError)
        assert raised.errno == errno.EEXIST and raised.filename == str(fixed_destination)
        assert after_rows == before_rows and after_files == before_files
        return
    assert raised is fault
    assert str(raised) == f"fixture {case} failure"
    assert after_rows == before_rows
    if case in {"inspection_failure", "unlink_failure"}:
        assert len(added_files) == 1
        assert secondary_message in caplog.text
        assert any(record.levelno >= logging.WARNING for record in caplog.records)
    else:
        assert after_files == before_files
    if case == "connection_commit":
        assert sum(item["boundary"] == "native_connection_commit" for item in events) == 1


def test_cover_stays_in_role_cover_listing_and_by_id_with_many_takes(harness: Harness):
    from datetime import datetime, timedelta, timezone

    cover_path = harness.directory / "cover.png"
    cover_path.write_bytes(b"cover image bytes")
    cover = harness.artifacts.register(
        cover_path, kind="image", role="cover", session_id=harness.session_id
    )
    with harness.database.session() as session:
        # Newer than the cover, which so falls out of the first 500.
        base = datetime.now(timezone.utc) + timedelta(minutes=1)
        artifacts = []
        for index in range(501):
            artifacts.append(
                Artifact(
                    workspace_id=cover.workspace_id,
                    project_id=cover.project_id,
                    session_id=harness.session_id,
                    kind="wav",
                    role="generation_take",
                    relative_path=f"takes/{index}.wav",
                    created_at=base + timedelta(seconds=index + 1),
                )
            )
        session.add_all(artifacts)
    response = harness.client.get(
        "/api/v1/artifacts",
        query_string={"session_id": harness.session_id, "role": "cover"},
    )
    assert response.status_code == 200
    assert [item["id"] for item in response.get_json()["items"]] == [cover.id]
    context = harness.client.get(f"/api/v1/artifacts/{cover.id}/context")
    assert context.status_code == 200
    assert context.get_json()["artifact"]["id"] == cover.id
