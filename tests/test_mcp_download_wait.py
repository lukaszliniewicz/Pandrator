"""A large download answers in time and goes on until it is collected."""

from __future__ import annotations

import os
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from pandrator_mcp.clients.application import ApplicationClient, partial_download
from pandrator_mcp.errors import PandratorMcpError
from pandrator_mcp.network_policy import TargetMode
from pandrator_mcp.schemas.e2e import DownloadArtifactInput, ImportLocalSourceInput
from pandrator_mcp.targets import LocalSourceRoot, TargetProfile
from pandrator_mcp.tools import e2e
from pandrator_mcp.tools.downloads import Transfers
from pandrator_mcp.tools.e2e import import_local_source

CONTENT = b"data"


class _Application:
    """Writes half the file, then waits to be released."""

    def __init__(self) -> None:
        self.release = threading.Event()
        self.started = 0
        self.error: Exception | None = None

    def artifact_context(self, artifact_id):
        return {
            "artifact": {
                "state": "current",
                "size_bytes": len(CONTENT),
                "content_hash": None,
                "relative_path": f"artifacts/{artifact_id}.mp4",
                "metadata_json": {},
            }
        }

    _sha256_path = staticmethod(ApplicationClient._sha256_path)

    def download_artifact(self, artifact_id, destination, **kwargs):
        self.started += 1
        if destination.is_file():
            # The client's own check of a file that is already there.
            return ApplicationClient._download_claimed(self, artifact_id, destination, **kwargs)
        partial = partial_download(destination, artifact_id)
        partial.write_bytes(CONTENT[:2])
        assert self.release.wait(120)
        if self.error is not None:
            error, self.error = self.error, None
            raise error
        partial.write_bytes(CONTENT)
        partial.replace(destination)
        return {"path": str(destination), "size_bytes": len(CONTENT), "reused": False}


@pytest.fixture
def setup(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(e2e, "_transfers", Transfers())
    application = _Application()
    profile = TargetProfile(
        name="local",
        mode=TargetMode.LOCAL_MANAGED,
        workspace=str(tmp_path),
        local_output_root=str(tmp_path / "out"),
    )
    runtime = SimpleNamespace(
        profile=profile,
        current_profile=lambda: profile,
        require_application=lambda: application,
    )
    yield runtime, application
    application.release.set()


def _download(runtime, artifact_id="artifact-1", filename="film.mp4", wait_seconds=0):
    return e2e.download_artifact(
        runtime,
        DownloadArtifactInput(
            artifact_id=artifact_id, filename=filename, wait_seconds=wait_seconds
        ),
    )


def test_a_running_download_reports_progress_and_the_next_call_joins_it(setup):
    runtime, application = setup
    assert DownloadArtifactInput(artifact_id="a").wait_seconds == 45

    first = _download(runtime, wait_seconds=1)
    assert first["state"] == "downloading"
    assert (first["bytes_written"], first["total_bytes"]) == (2, 4)
    assert "same arguments" in first["next_step"]

    application.release.set()
    done = _download(runtime, wait_seconds=10)
    assert done["state"] == "completed"
    assert done["size_bytes"] == 4
    assert Path(done["path"]).read_bytes() == CONTENT
    assert application.started == 1


def test_a_failure_is_told_to_the_next_call_and_then_forgotten(setup):
    runtime, application = setup
    application.error = PandratorMcpError("application_unavailable", "Interrupted.")
    assert _download(runtime)["state"] == "downloading"
    application.release.set()
    with pytest.raises(PandratorMcpError, match="Interrupted"):
        _download(runtime, wait_seconds=10)
    assert _download(runtime, wait_seconds=10)["state"] == "completed"
    assert application.started == 2


def test_only_four_downloads_run_and_one_file_name_has_one(setup):
    runtime, application = setup
    # Four files: one artifact under four names would share the part that is still arriving.
    for number in range(4):
        begun = _download(runtime, artifact_id=f"artifact-{number}", filename=f"{number}.mp4")
        assert begun["state"] == "downloading"
    with pytest.raises(PandratorMcpError) as busy:
        _download(runtime, artifact_id="artifact-5", filename="fifth.mp4")
    assert busy.value.code == "rate_limited"
    with pytest.raises(PandratorMcpError) as taken:
        _download(runtime, artifact_id="artifact-2", filename="0.mp4")
    assert taken.value.code == "state_conflict"
    application.release.set()
    done = _download(runtime, artifact_id="artifact-0", filename="0.mp4", wait_seconds=10)
    assert done["state"] == "completed"


def _finish_uncollected(runtime, application):
    assert _download(runtime)["state"] == "downloading"
    application.release.set()
    (transfer,) = e2e._transfers._by_destination.values()
    transfer.thread.join(30)
    return Path(transfer.result["path"])


def test_a_name_that_another_file_has_is_left_to_it(setup):
    runtime, application = setup
    path = _finish_uncollected(runtime, application)
    path.write_bytes(b"other content")
    done = _download(runtime, wait_seconds=10)
    assert done["state"] == "completed"
    assert Path(done["path"]).name == "film (artifact).mp4"
    assert Path(done["path"]).read_bytes() == CONTENT
    assert path.read_bytes() == b"other content"
    # Asked for once more, it is the same second file and no third.
    assert _download(runtime, wait_seconds=10)["reused"] is True
    assert len(list(path.parent.iterdir())) == 2


def test_a_touched_file_with_the_same_content_is_still_completed(setup):
    runtime, application = setup
    path = _finish_uncollected(runtime, application)
    os.utime(path, ns=(1, 1))
    done = _download(runtime, wait_seconds=10)
    assert (done["state"], done["reused"]) == ("completed", True)


class _Uploads(_Application):
    def __init__(self) -> None:
        super().__init__()
        self.sent: list[int] = []
        self.sources: list[dict[str, object]] = []

    def list_sources(self, **_workspace):
        return {"items": self.sources}

    def initialize_upload(self, **_file):
        return {
            "id": "upload-1",
            "state": "open",
            "chunk_size": 2,
            "chunk_count": 2,
            "received": list(self.sent),
        }

    def upload_chunk(self, _upload_id, index, _body, *, sha256):
        if index == 1:
            assert self.release.wait(120)
        self.sent.append(index)

    def complete_upload(self, _upload_id, *, size_bytes):
        if self.error is not None:
            error, self.error = self.error, None
            raise error
        return {"artifact_id": "artifact-1", "source_asset_id": "source-1"}

    def attach_existing_source(self, session_id, **_source):
        return {"session_id": session_id}


@pytest.fixture
def upload(setup, tmp_path: Path):
    runtime, _downloads = setup
    application = _Uploads()
    folder = tmp_path / "films"
    folder.mkdir()
    (folder / "film.mp4").write_bytes(CONTENT)
    runtime.profile = runtime.profile.model_copy(
        update={"local_source_roots": [LocalSourceRoot(name="films", path=str(folder))]}
    )
    runtime.current_profile = lambda: runtime.profile
    runtime.require_application = lambda: application

    def send(wait_seconds=0):
        return import_local_source(
            runtime,
            ImportLocalSourceInput(
                session_id="session-1",
                root_name="films",
                relative_path="film.mp4",
                expected_session_revision=1,
                idempotency_key="import:film:1",
                wait_seconds=wait_seconds,
            ),
        )

    yield application, send
    application.release.set()


def test_a_large_import_goes_on_after_the_answer(upload):
    application, send = upload
    first = send(wait_seconds=1)
    assert first.result["state"] == "uploading"
    assert (first.result["bytes_sent"], first.result["total_bytes"]) == (2, 4)
    again = first.next_actions[0]
    assert again.tool == "pandrator_import_local_source"
    assert ImportLocalSourceInput.model_validate(again.arguments).wait_seconds == 1

    application.release.set()
    done = send(wait_seconds=10)
    assert done.result["state"] == "completed"
    assert done.result["attachment"] == {"session_id": "session-1"}
    assert application.sent == [0, 1]


def test_an_import_says_from_the_start_how_it_stands(upload, monkeypatch):
    application, send = upload
    monkeypatch.setattr(e2e, "_send_local_source", lambda *_: application.release.wait(120) and {})
    assert send().result == {
        "schema_version": "1",
        "relative_path": "film.mp4",
        "state": "reading",
    }


def test_an_interrupted_import_sends_only_what_is_missing(upload):
    application, send = upload
    application.release.set()
    application.error = PandratorMcpError("application_unavailable", "Interrupted.")
    with pytest.raises(PandratorMcpError, match="Interrupted"):
        send(wait_seconds=10)
    assert send(wait_seconds=10).result["state"] == "completed"
    assert application.sent == [0, 1]
