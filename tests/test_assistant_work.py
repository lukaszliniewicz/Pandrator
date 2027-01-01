"""Which runs of assistants are open in a project, and when one counts as left over."""

from datetime import timedelta

from pandrator.web.db import models as m
from pandrator.web.dispatch.assistant_work import KINDS
from pandrator.web.languages.project_readiness import enrich_project_payload
from pandrator.web.languages.translation_projects import get_project
from tests.test_translation_project_operations import case as case  # noqa: F401
from tests.test_translation_project_operations import create_dispatch, preview

# name: (run status, lease from now, age of the last sign of life, working, idle)
_STATES = {
    "ready": ("ready", None, timedelta(0), False, False),
    "claimed": ("running", timedelta(minutes=10), timedelta(days=3), True, False),
    "lease_over": ("running", timedelta(hours=-1), timedelta(hours=1), False, False),
    "two_days": ("running", timedelta(days=-2), timedelta(days=2), False, True),
    "final": ("completed", None, timedelta(days=2), None, None),
}


def _rows(db, case):
    """One run of each kind in each state, in the first language's project."""
    session_id = case.branches[0]["session_id"]
    source = db.get(m.Artifact, case.branches[0]["source_checkpoint_artifact_id"])
    document = m.Document(session_id=session_id, stage="correction")
    plan = m.MediaEditPlan(session_id=session_id)
    db.add_all([document, plan])
    db.flush()
    revision = m.DocumentRevision(document_id=document.id, revision_number=1, content_hash="h")
    media = m.MediaEditPlanRevision(
        plan_id=plan.id,
        revision_number=1,
        source_media_artifact_id=source.id,
        editorial_transcript_artifact_id=source.id,
        duration_ms=1000,
        content_hash="h",
    )
    db.add_all([revision, media])
    db.flush()
    common = {
        "subtitles": {
            "kind": "correction",
            "output_role": "correction",
            "source_artifact_id": source.id,
            "source_revision_id": revision.id,
            "source_content_hash": "h",
            "input_hash": "h",
        },
        "source_cleaning": {
            "source_artifact_id": source.id,
            "source_content_hash": "h",
            "source_format": "pdf",
            "input_hash": "h",
        },
        "speech_optimization": {
            "source_artifact_id": source.id,
            "source_content_hash": "h",
            "source_format": "txt",
            "input_hash": "h",
        },
        "media_edit": {
            "source_revision_id": media.id,
            "source_revision_number": 1,
            "source_content_hash": "h",
            "input_hash": "h",
        },
    }
    now = m.utcnow()
    for index, kind in enumerate(KINDS):
        for place, (name, (status, lease, age, _w, _i)) in enumerate(_STATES.items()):
            run = kind.run(
                id=f"{kind.name}-{name}",
                session_id=session_id,
                status=status,
                batch_count=2,
                completed_batch_count=1,
                created_at=now - timedelta(days=5, minutes=index * 10 + place),
                updated_at=now - age,
                **common[kind.name],
            )
            db.add(run)
            db.flush()
            batch = kind.batch(
                dispatch_run_id=run.id,
                ordinal=0,
                input_hash="h",
                status="leased" if lease is not None else "ready",
                lease_expires_at=now + lease if lease is not None else None,
                updated_at=now - age,
                **({"phase": "text"} if kind.name == "source_cleaning" else {}),
            )
            db.add(batch)
    return session_id


def _work(case, session_id):
    return case.client.get(f"/api/v1/sessions/{session_id}/assistant-work")


def test_open_runs_of_each_kind_are_listed(case):
    with case.database.immediate_session() as db:
        session_id = _rows(db, case)
    response = _work(case, session_id)
    assert response.status_code == 200, response.get_json()
    items = response.get_json()["items"]
    found = {item["id"]: item for item in items}
    assert [item["created_at"] for item in items] == sorted(
        (item["created_at"] for item in items), reverse=True
    )
    expected = {f"{kind.name}-{name}" for kind in KINDS for name in _STATES if name != "final"}
    assert set(found) == expected
    for kind in KINDS:
        for name, (status, _lease, _age, working, idle) in _STATES.items():
            if name == "final":
                continue
            item = found[f"{kind.name}-{name}"]
            assert (item["working"], item["idle"]) == (working, idle), (kind.name, name)
            assert item["kind"] == kind.name
            assert item["task"] == ("correction" if kind.name == "subtitles" else kind.name)
            assert (item["status"], item["completed"], item["total"]) == (status, 1, 2)
            assert item["can_end"] is True


def test_preparation_with_a_live_job_is_not_idle_and_writing_cannot_be_ended(case):
    with case.database.immediate_session() as db:
        session_id = _rows(db, case)
        job = m.Job(
            workspace_id=db.get_one(
                m.Project, db.get_one(m.SessionRecord, session_id).project_id
            ).workspace_id,
            project_id=db.get_one(m.SessionRecord, session_id).project_id,
            session_id=session_id,
            kind="source.clean",
            status="queued",
        )
        db.add(job)
        db.flush()
        run = db.get(m.SourceCleaningDispatchRun, "source_cleaning-two_days")
        run.status, run.job_id, run.updated_at = "preparing", job.id, run.updated_at
        db.get(m.DispatchRun, "subtitles-ready").status = "finalizing"
    found = {item["id"]: item for item in _work(case, session_id).get_json()["items"]}
    assert found["source_cleaning-two_days"]["idle"] is False
    assert found["subtitles-ready"]["can_end"] is False


def test_an_unknown_project_is_not_listed(case):
    assert _work(case, "0" * 32).status_code == 404


def _set_age(case, run_id, age):
    with case.database.immediate_session() as db:
        then = m.utcnow() - age
        run = db.get(m.DispatchRun, run_id)
        run.updated_at = then
        for batch in db.query(m.DispatchBatch).filter_by(dispatch_run_id=run_id):
            batch.updated_at = then
            if batch.lease_expires_at is not None:
                batch.lease_expires_at = then + timedelta(minutes=15)


def _language(case):
    """The first language as the list, the compact page and its own page have it."""
    project_id = case.project["id"]
    with case.database.snapshot_session() as db:
        plain = get_project(db, project_id)
    full = enrich_project_payload(case.services, plain)["project"]["branches"][0]
    compact = case.client.get(f"/api/v1/translation-projects/{project_id}").get_json()
    return plain["project"]["branches"][0], full, compact["project"]["branches"][0]


def test_a_language_is_not_running_for_a_run_that_was_left_over(case):
    branch = case.branches[0]
    before = _language(case)
    run = create_dispatch(case, branch)
    with case.database.immediate_session() as db:
        case.services.dispatch.claim_in_session(
            db, run_id=run["id"], claim_key="left-over-claim", lease_seconds=600
        )
    plain, full, compact = _language(case)
    for payload in (plain, compact):
        assert payload["translation_status"] == "running"
        assert payload["active_translation_run_id"] == run["id"]
        assert payload["idle_dispatch_run_id"] is None
    translation = full["readiness"]["translation"]
    assert (translation["status"], translation["active_dispatch_run_id"]) == ("running", run["id"])

    _set_age(case, run["id"], timedelta(days=2))
    plain, full, compact = _language(case)
    for payload, earlier in ((plain, before[0]), (compact, before[2])):
        assert payload["translation_status"] == earlier["translation_status"]
        assert payload["active_translation_run_id"] is None
        assert payload["idle_dispatch_run_id"] == run["id"]
    translation = full["readiness"]["translation"]
    assert translation["status"] == before[1]["readiness"]["translation"]["status"]
    assert translation["active_dispatch_run_id"] is None
    assert translation["idle_dispatch_run_id"] == run["id"]

    # The project can still go on with it.
    offered = preview(case, branches=[branch])
    assert offered["children"][0]["dispatch_run_id"] == run["id"]
    with case.database.immediate_session() as db:
        claimed = case.services.dispatch.claim_in_session(
            db, run_id=run["id"], claim_key="taken-up-again", lease_seconds=600
        )
    assert claimed["run_id"] == run["id"]
    assert _language(case)[0]["translation_status"] == "running"

    _set_age(case, run["id"], timedelta(days=2))
    ended = case.client.post(
        f"/api/v1/dispatch-runs/{run['id']}/terminate",
        json={"expected_status": "running", "action": "cancelled", "reason": "Left over"},
        headers={**case.headers, "Idempotency-Key": "end-left-over-run"},
    )
    assert ended.status_code == 200, ended.get_json()
    plain = _language(case)[0]
    assert plain["idle_dispatch_run_id"] is None
    offered = preview(case, branches=[branch], key="preview-after-ending")
    assert offered["eligible_count"] == 1
    assert (
        "dispatch_run_id" not in offered["children"][0]
        or not offered["children"][0]["dispatch_run_id"]
    )
