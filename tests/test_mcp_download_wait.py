"""A large download answers in time and goes on until it is collected."""

from __future__ import annotations

import os
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from pandrator_mcp.clients.application import ApplicationClient
from pandrator_mcp.errors import PandratorMcpError
from pandrator_mcp.network_policy import TargetMode
from pandrator_mcp.schemas.e2e import DownloadArtifactInput
from pandrator_mcp.targets import TargetProfile
from pandrator_mcp.tools import e2e
from pandrator_mcp.tools.downloads import Transfers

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
        partial = destination.with_name(f".{destination.name}.part")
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
    assert DownloadArtifactInput(artifact_id="a").wait_seconds == 25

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
    for number in range(4):
        assert _download(runtime, filename=f"{number}.mp4")["state"] == "downloading"
    with pytest.raises(PandratorMcpError) as busy:
        _download(runtime, filename="fifth.mp4")
    assert busy.value.code == "rate_limited"
    with pytest.raises(PandratorMcpError) as taken:
        _download(runtime, artifact_id="artifact-2", filename="0.mp4")
    assert taken.value.code == "state_conflict"
    application.release.set()
    assert _download(runtime, filename="0.mp4", wait_seconds=10)["state"] == "completed"


def _finish_uncollected(runtime, application):
    assert _download(runtime)["state"] == "downloading"
    application.release.set()
    (transfer,) = e2e._transfers._by_destination.values()
    transfer.thread.join(30)
    return Path(transfer.destination)


def test_a_file_changed_before_its_completion_is_collected_is_refused(setup):
    runtime, application = setup
    path = _finish_uncollected(runtime, application)
    path.write_bytes(b"other content")
    with pytest.raises(PandratorMcpError) as changed:
        _download(runtime, wait_seconds=10)
    assert changed.value.code == "revision_conflict"


def test_a_touched_file_with_the_same_content_is_still_completed(setup):
    runtime, application = setup
    path = _finish_uncollected(runtime, application)
    os.utime(path, ns=(1, 1))
    done = _download(runtime, wait_seconds=10)
    assert (done["state"], done["reused"]) == ("completed", True)
