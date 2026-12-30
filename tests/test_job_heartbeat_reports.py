"""What of a job's reports reaches the queue when several workers report at once."""

from __future__ import annotations

from types import SimpleNamespace

from pandrator.web.jobs import job_heartbeat
from pandrator.web.jobs.job_heartbeat import JobHeartbeat


def test_a_late_report_of_a_slower_worker_does_not_take_the_progress_back(monkeypatch) -> None:
    # All in one interval, however long the computer pauses between them.
    monkeypatch.setattr(job_heartbeat, "time", SimpleNamespace(monotonic=lambda: 100.0))
    stored: list[tuple[float | None, str | None]] = []

    def heartbeat(*_args, progress=None, detail=None, **_more) -> bool:
        if detail is not None:
            stored.append((progress, detail))
        return True

    beat = JobHeartbeat(
        SimpleNamespace(heartbeat=heartbeat, should_cancel=lambda *_a, **_k: False),
        "worker",
        "job",
        1,
        resource_keys=(),
        lease_seconds=60,
        safety_seconds=5,
        every_seconds=20,
        after_renewal=lambda: None,
        on_error=lambda *_a: None,
    )
    beat.progress(0.2, "Block 2")
    # These wait for the next write.
    beat.progress(0.9, "Block 9")
    beat.progress(0.1, "Block 1")
    beat.finish()

    assert stored == [(0.2, "Block 2"), (0.9, "Block 9")]
