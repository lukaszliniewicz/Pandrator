"""Before the Manager ends Pandrator, recordings are paused, and go on afterwards."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from pandrator.web.accounts.installation_mode import INSTALLATION_POLICY_KEY
from pandrator.web.db import models as m
from pandrator.web.jobs.job_hold import new_jobs_held
from tests.test_generation_workspace_execution import (
    case as case,  # noqa: F401
)
from tests.test_generation_workspace_execution import (
    design as design,  # noqa: F401
)
from tests.test_generation_workspace_execution import (
    generation_case as generation_case,  # noqa: F401
)
from tests.test_generation_workspace_execution import (
    no_network as no_network,  # noqa: F401
)
from tests.test_shared_tts_preview import fake_post

URL = "/api/v1/running-work"
THREE_PASSAGES = pytest.mark.parametrize(
    "generation_case",
    [{"texts": ["The first passage.", "The second passage.", "The third passage."]}],
    indirect=True,
)


@pytest.fixture
def manager(generation_case, monkeypatch, tmp_path):  # noqa: F811
    credential = tmp_path / "manager-credential"
    credential.write_text("only-for-this-test", encoding="utf-8")
    monkeypatch.setenv("PANDRATOR_MANAGER_CREDENTIAL", str(credential))
    client = generation_case.f.case.app.test_client()

    def ask(path="", body=None, *, secret="only-for-this-test"):
        headers = {"Authorization": f"Bearer {secret}"}
        if path:
            return client.post(URL + path, json=body or {}, headers=headers)
        return client.get(URL, headers=headers)

    return ask


def run_of(g):
    with g.f.case.database.snapshot_session() as session:
        run = session.get_one(m.GenerationRun, g.marker["generation_run_id"])
        return run.status, run.job_id


def pausing_in_the_first_passage(g, monkeypatch, manager, *, goes_on):
    answers = []

    def pause():
        if not answers:
            answers.append(manager("/pause", {"hold_seconds": 60, "goes_on": goes_on}).get_json())

    calls = fake_post(monkeypatch, after_send=pause)
    assert g.worker.run_once()
    return calls, answers[0]["items"]


@THREE_PASSAGES
def test_a_recording_pauses_before_the_end_and_goes_on_after_the_restart(
    generation_case,  # noqa: F811
    monkeypatch,
    manager,
):
    g = generation_case
    calls, items = pausing_in_the_first_passage(g, monkeypatch, manager, goes_on=True)

    # Whoever runs the computer does not see the names of other people's projects.
    assert [(item["label"], item["project"], item["pauses"]) for item in items] == [
        ("Narration", None, True)
    ]
    status, first_job = run_of(g)
    assert status == "paused" and len(calls) == 1
    assert g.f.services.jobs.get(first_job).status == "succeeded"
    assert manager().get_json()["items"] == []

    # Nothing else begins before Pandrator ends.
    waiting = g.f.services.jobs.enqueue("maintenance.nothing", {})
    assert not g.worker.run_once()
    assert g.f.services.jobs.get(waiting.id).status == "queued"

    g.f.services.jobs.request_cancel(waiting.id)
    g.f.services.running_work.go_on(after_start=True)
    status, second_job = run_of(g)
    assert status == "queued" and second_job != first_job
    with g.f.case.database.snapshot_session() as session:
        assert session.get_one(m.JobActorRecord, second_job).user_id == g.f.users.alice_id
    assert g.worker.run_once()
    assert run_of(g)[0] == "completed"
    # The first passage was kept: it was spoken, and paid for, once.
    assert len(calls) == 3


@THREE_PASSAGES
def test_after_a_stop_the_recording_waits_for_the_person(
    generation_case,  # noqa: F811
    monkeypatch,
    manager,
):
    g = generation_case
    pausing_in_the_first_passage(g, monkeypatch, manager, goes_on=False)

    g.f.services.running_work.go_on(after_start=True)

    assert run_of(g)[0] == "paused"
    with g.f.case.database.snapshot_session() as session:
        assert not new_jobs_held(session)
    # The person goes on with it as with any paused recording.
    g.f.services.generation.resume(g.marker["generation_run_id"])
    assert run_of(g)[0] == "queued"


@THREE_PASSAGES
def test_the_manager_can_change_its_mind(
    generation_case,  # noqa: F811
    monkeypatch,
    manager,
):
    g = generation_case
    pausing_in_the_first_passage(g, monkeypatch, manager, goes_on=False)

    assert manager("/continue").status_code == 200

    assert run_of(g)[0] == "queued"


@THREE_PASSAGES
def test_a_recording_need_not_pause_if_pandrator_was_not_ended(
    generation_case,  # noqa: F811
    monkeypatch,
    manager,
):
    g = generation_case
    monkeypatch.setattr("pandrator.web.jobs.jobs.worker_is_alive", lambda *_a, **_k: True)
    asked = []

    def change_the_mind():
        if not asked:
            asked.append(manager("/pause", {"hold_seconds": 60, "goes_on": False}))
            assert run_of(g)[0] == "pausing"
            asked.append(manager("/continue"))
            assert run_of(g)[0] == "running"

    calls = fake_post(monkeypatch, after_send=change_the_mind)
    assert g.worker.run_once()
    assert run_of(g)[0] == "completed" and len(calls) == 3


@THREE_PASSAGES
@pytest.mark.parametrize("goes_on", [True, False])
def test_a_recording_that_was_ended_while_it_paused_can_go_on(
    generation_case,  # noqa: F811
    manager,
    goes_on,
):
    g = generation_case
    jobs = g.f.services.jobs
    # The passage took longer than the Manager waits, and the worker was ended.
    claimed = jobs.claim("a-worker-that-is-gone")
    assert claimed.id == g.marker["job_id"]
    manager("/pause", {"hold_seconds": 60, "goes_on": goes_on})
    assert run_of(g)[0] == "pausing"

    jobs.reconcile()
    # Its reservation still stands: it was alive a moment ago.
    assert run_of(g)[0] == "pausing"
    g.f.services.running_work.go_on(after_start=True)
    assert run_of(g)[0] == ("queued" if goes_on else "paused")
    assert jobs.get(claimed.id).status == "failed"


def test_a_hold_ends_by_itself(generation_case, manager):  # noqa: F811
    g = generation_case
    with g.f.case.database.immediate_session() as session:
        for job in session.scalars(select(m.Job).where(m.Job.status == "queued")):
            job.status = "canceled"
    manager("/pause", {"hold_seconds": 60, "goes_on": True})
    with g.f.case.database.immediate_session() as session:
        assert new_jobs_held(session)
        setting = session.get_one(m.AppSetting, "jobs.hold")
        setting.value_json = {"until": (m.utcnow() - timedelta(seconds=1)).isoformat()}
        session.flush()
        assert not new_jobs_held(session)


def test_a_person_who_works_alone_sees_the_project_and_its_progress(
    generation_case,  # noqa: F811
    manager,
):
    g = generation_case
    with g.f.case.database.immediate_session() as session:
        mode = session.get_one(m.AppSetting, INSTALLATION_POLICY_KEY)
        mode.value_json = {"schema_version": 1, "mode": "solo"}
        job = session.get_one(m.Job, g.marker["job_id"])
        job.status, job.kind, job.progress = "running", "export.create", 0.4
        session.get_one(m.GenerationRun, g.marker["generation_run_id"]).status = "completed"
    (item,) = manager().get_json()["items"]
    assert item == {
        "kind": "export.create",
        "label": "Export",
        "project": "Shared narration execution",
        "progress": 0.4,
        "pauses": False,
        "note": None,
    }
    with g.f.case.database.immediate_session() as session:
        session.get_one(m.Job, g.marker["job_id"]).kind = "dubbing.translate"
    (item,) = manager().get_json()["items"]
    assert (item["label"], item["note"]) == ("Translation", "what is finished is kept")


def test_only_the_manager_may_ask(generation_case, manager):  # noqa: F811
    assert manager(secret="another").status_code == 401
    assert manager("/pause", {"hold_seconds": 60, "goes_on": True}, secret="x").status_code == 401
    assert generation_case.f.users.owner.get(URL).status_code == 401
