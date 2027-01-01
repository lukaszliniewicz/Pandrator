"""Every route that names a project's resource, called by each kind of account.

One team project holds a real row for every kind of identifier a route can
take. A route with an identifier that nobody has classified fails the first
test; the others call each route over HTTP with real logins.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from flask import jsonify, request
from flask.testing import FlaskClient
from sqlalchemy import func, select

from pandrator.logic.dubbing.repair_markers import EARLY_REPAIR_REASON
from pandrator.web.access.contracts import ProjectAction
from pandrator.web.access.route_resources import (
    ITEM_RULES,
    SESSION_PREFIX,
    is_project_route,
    route_action,
)
from pandrator.web.accounts.auth import BootstrapTokenStore
from pandrator.web.accounts.auth_contracts import ALL_SCOPES
from pandrator.web.accounts.auth_models import BrowserAuthSession, UserCredential
from pandrator.web.accounts.commands import AccountActor
from pandrator.web.accounts.credential_resources import CredentialResources
from pandrator.web.accounts.models import WorkspaceMembership
from pandrator.web.api import create_app
from pandrator.web.db import models as m
from pandrator.web.http_lifecycle import ApiGuards
from pandrator.web.projects.models import Project, ProjectMembership
from pandrator.web.public_links.public_link_http import _SESSION_RULES
from pandrator.web.sounds.sound_project_models import ProjectSoundCue, ProjectSoundPlan
from tests.test_collaboration_authentication import PASSWORD, new_account
from tests.web_test_support import prepare_web_test_data_root

PREFIX = "/api/v1"
SRT = "1\n00:00:00,500 --> 00:00:02,000\nSECRET first.\n\n2\n00:00:02,500 --> 00:00:04,000\nSECRET second.\n"


@dataclass
class Person:
    client: FlaskClient
    headers: dict[str, str]

    def call(
        self, method: str, url: str, *, body: Any = None, headers: dict[str, str] | None = None
    ):
        sent = {
            "Idempotency-Key": f"route-access-{uuid4()}",
            "If-Match": '"1"',
            **(headers or {}),
            **self.headers,
        }
        content = {} if method == "GET" else {"json": {} if body is None else body}
        response = self.client.open(url, method=method, headers=sent, **content)
        response.close()
        return response


@dataclass
class World:
    app: Any
    services: Any
    database: Any
    ids: dict[str, str] = field(default_factory=dict)
    by_rule: dict[str, dict[str, str]] = field(default_factory=dict)
    people: dict[str, Person] = field(default_factory=dict)
    accounts: dict[str, Any] = field(default_factory=dict)

    def url(self, rule: str, *, unknown: bool = False) -> str:
        """The address of the owner's row for each identifier in a rule, or of none."""
        named = dict(self.ids)
        for prefix in sorted(self.by_rule, key=len):
            if rule.startswith(PREFIX + prefix):
                named |= self.by_rule[prefix]
        if unknown:
            named |= {name: str(uuid4()) for name in named if name.endswith("_id")}
        return re.sub(r"<(?:[^:<>]+:)?([^<>]+)>", lambda found: named[found[1]], rule)


def _login(app, name: str) -> Person:
    client = app.test_client()
    response = client.post("/api/v1/auth/login", json={"login_name": name, "password": PASSWORD})
    assert response.status_code == 200, response.get_json()
    return Person(client, {"X-CSRF-Token": response.get_json()["csrf_token"]})


def _token(world: World, name: str, grants: CredentialResources, scopes=ALL_SCOPES) -> Person:
    user_id = world.accounts[name].user_id
    with world.database.snapshot_session() as session:
        revision = session.scalar(
            select(UserCredential.auth_revision).where(UserCredential.user_id == user_id)
        )
    _record, raw = world.app.extensions["pandrator"]["auth"].create_api_token(
        "Route access",
        scopes=scopes,
        user_id=user_id,
        auth_revision=revision,
        resource_grants=grants,
    )
    return Person(world.app.test_client(), {"Authorization": f"Bearer {raw}"})


def _guest(world: World) -> Person:
    """The holder of a management link to the project."""
    owner = world.people["owner"]
    shared = owner.call(
        "PUT",
        "/api/v1/admin/public-sharing",
        body={"enabled": True, "public_origin": "http://localhost", "expected_revision": 0},
    )
    assert shared.status_code == 200, shared.get_json()
    created = owner.call(
        "POST",
        f"/api/v1/projects/{world.ids['project_id']}/links",
        body={"label": "Guest", "mode": "manage_project", "request_key": str(uuid4())},
    )
    assert created.status_code == 200, created.get_json()
    link = created.get_json()
    client = world.app.test_client()
    redeemed = client.post(
        f"/api/v1/public-links/{link['link']['id']}/redeem",
        json={"token": parse_qs(urlsplit(link["url"]).fragment)["token"][0]},
        headers={"Origin": "http://localhost"},
    )
    assert redeemed.status_code == 200, redeemed.get_json()
    world.ids["link_id"] = link["link"]["id"]
    return Person(
        client,
        {
            "X-Pandrator-Project-Link": link["link"]["id"],
            "X-CSRF-Token": redeemed.get_json()["csrf_token"],
        },
    )


def _project(world: World, person: Person, name: str, workspace_id: str | None, kind="voiceover"):
    created = person.call(
        "POST",
        "/api/v1/sessions",
        body={
            "name": name,
            "workflow_kind": kind,
            "source_language": "en",
            **({"workspace_id": workspace_id} if workspace_id else {}),
        },
    )
    assert created.status_code == 201, created.get_json()
    return world.services.sessions.get(created.get_json()["id"])


def _rows(world: World, record, subject: str) -> tuple[dict[str, str], dict[str, dict[str, str]]]:
    """A real row for every kind of identifier, all in the project of ``record``."""
    services, now = world.services, m.utcnow()
    folder = services.paths.sessions / record.storage_key
    folder.mkdir(parents=True, exist_ok=True)

    def file(name: str, content: bytes, kind: str, role: str, parents=()):
        (folder / name).write_bytes(content)
        return services.artifacts.register(
            folder / name,
            kind=kind,
            role=role,
            session_id=record.id,
            parent_ids=list(parents),
            metadata={"original_filename": name},
        )

    media = file("talk.mp4", b"not a real video", "video", "source")
    srt = file("talk.srt", SRT.encode(), "srt", "transcription", [media.id])
    text = file("talk.txt", b"SECRET text of the project.", "text", "clean_text")
    services.workflow_handlers.subtitles.store_srt_document(record.id, srt, "transcription")
    speech = services.generation.create_plan(
        record.id,
        source_revision_id=None,
        settings={},
        segments=[{"text": "SECRET sentence of the project."}],
    )
    revision_id = speech["active_revision_id"]
    with world.database.immediate_session() as session:
        session.expire_on_commit = False
        words = session.scalars(
            select(m.Document).where(m.Document.session_id == record.id)
        ).first()
        workspace_id = session.get_one(Project, record.project_id).workspace_id

        def add(row):
            session.add(row)
            session.flush()
            return row.id

        asset = add(
            m.SourceAsset(
                workspace_id=workspace_id,
                artifact_id=media.id,
                display_name="talk.mp4",
                kind="video",
            )
        )
        attachment = add(
            m.SessionSource(session_id=record.id, source_asset_id=asset, is_current=True)
        )
        segment = session.scalar(
            select(m.GenerationSegment.id).where(
                m.GenerationSegment.plan_revision_id == revision_id
            )
        )
        run = add(
            m.GenerationRun(session_id=record.id, plan_revision_id=revision_id, status="completed")
        )
        take = add(m.AudioTake(generation_segment_id=segment, generation_run_id=run))
        plan_id = session.get_one(m.GenerationPlanRevision, revision_id).plan_id
        add(
            m.GenerationPlanRevision(
                plan_id=plan_id,
                revision_number=2,
                content_hash="repair",
                parent_revision_id=revision_id,
                operation_json={"reason": EARLY_REPAIR_REASON, "source_generation_run_id": run},
            )
        )
        job = add(
            m.Job(
                kind="noop",
                payload_json={},
                session_id=record.id,
                project_id=record.project_id,
                workspace_id=workspace_id,
                status="succeeded",
            )
        )
        operation_job = add(
            m.Job(
                kind="generation.run",
                payload_json={},
                session_id=record.id,
                project_id=record.project_id,
                workspace_id=workspace_id,
                status="succeeded",
            )
        )
        agent_run = add(m.AgentRun(session_id=record.id, source_artifact_id=text.id))
        knowledge = add(m.KnowledgeLedger(session_id=record.id, kind="glossary"))
        evidence = add(
            m.SubtitleEvidence(
                session_id=record.id,
                source_artifact_id=srt.id,
                source_revision_id=words.active_revision_id,
                cue_id=1,
                start_ms=500,
                end_ms=2000,
                clip_start_ms=0,
                clip_end_ms=2500,
                reason="unclear",
            )
        )
        workflow = add(
            m.WorkflowExecutionPlan(
                session_id=record.id,
                principal_subject=subject,
                target_instance_id="this",
                plan_digest="d" * 64,
                plan_json={},
                state_fingerprint="f" * 64,
                expires_at=now + timedelta(hours=1),
            )
        )
        performance = add(
            m.PerformancePlan(
                session_id=record.id, plan_revision_id=revision_id, base_signature="signature"
            )
        )
        performance_batch = add(m.PerformanceBatch(performance_plan_id=performance, ordinal=0))
        upload = add(
            m.UploadSessionRecord(
                workspace_id=workspace_id,
                project_id=record.project_id,
                session_id=record.id,
                filename="more.txt",
                size_bytes=4,
                chunk_size=4,
                chunk_count=1,
                temporary_relative_path="temporary/upload",
                expires_at=now + timedelta(hours=1),
            )
        )
        edit = add(m.MediaEditPlan(session_id=record.id))
        cuts = add(
            m.MediaEditPlanRevision(
                plan_id=edit,
                revision_number=1,
                source_media_artifact_id=media.id,
                editorial_transcript_artifact_id=srt.id,
                duration_ms=5000,
                content_hash="cuts",
                keep_ranges_json=[{"id": "keep-000001", "start_ms": 0, "end_ms": 5000}],
            )
        )
        session.get_one(m.MediaEditPlan, edit).active_revision_id = cuts
        runs = {}
        source = {
            "source_artifact_id": srt.id,
            "source_content_hash": "c" * 64,
            "input_hash": "i" * 64,
        }
        revision = {"source_revision_id": words.active_revision_id}
        for path, run_model, batch_model, values, extra in (
            (
                "dispatch",
                m.DispatchRun,
                m.DispatchBatch,
                {**source, **revision, "kind": "correction", "output_role": "correction"},
                {},
            ),
            (
                "media-edit-dispatch",
                m.MediaEditDispatchRun,
                m.MediaEditDispatchBatch,
                {
                    "source_revision_id": cuts,
                    "source_revision_number": 1,
                    "source_content_hash": "c" * 64,
                    "input_hash": "i" * 64,
                },
                {},
            ),
            (
                "speech-optimization-dispatch",
                m.SpeechOptimizationDispatchRun,
                m.SpeechOptimizationDispatchBatch,
                {**source, "source_format": "srt"},
                {},
            ),
            (
                "source-cleaning-dispatch",
                m.SourceCleaningDispatchRun,
                m.SourceCleaningDispatchBatch,
                {**source, "source_format": "text"},
                {"phase": "clean"},
            ),
        ):
            dispatched = add(run_model(session_id=record.id, **values))
            runs[f"/{path}-runs/"] = {"run_id": dispatched}
            runs[f"/{path}-batches/"] = {
                "batch_id": add(
                    batch_model(dispatch_run_id=dispatched, ordinal=0, input_hash="i" * 64, **extra)
                )
            }
        sound = add(
            m.Artifact(
                workspace_id=workspace_id,
                kind="audio",
                role="sound.original",
                relative_path=f"{record.id}.wav",
                content_hash="sound",
            )
        )
        variant = add(
            m.SoundVariant(
                workspace_id=workspace_id,
                artifact_id=sound,
                state="ready",
                provenance_json={"display_name": "Bell"},
                duration_seconds=0.25,
            )
        )
        sounds = add(
            ProjectSoundPlan(session_id=record.id, revision=1, speech_plan_revision_id=revision_id)
        )
        cue = m.new_id()
        add(
            ProjectSoundCue(
                logical_id=cue,
                plan_id=sounds,
                variant_id=variant,
                included=True,
                placement_status="ready",
                anchor_json={"kind": "session"},
                playback_json={"mode": "overlay", "offset_ms": 0},
            )
        )
        language = add(
            m.SessionRecord(
                project_id=record.project_id,
                name="Polish",
                target_language="pl",
                workflow_kind="subtitles",
            )
        )
        translation = add(
            m.TranslationProject(
                project_root_id=record.project_id,
                name="Languages",
                source_session_id=record.id,
                checkpoint_artifact_id=srt.id,
                source_content_hash="c" * 64,
                source_language="en",
            )
        )
        branch = add(
            m.TranslationProjectBranch(
                project_id=translation,
                session_id=language,
                target_language="pl",
                source_checkpoint_artifact_id=srt.id,
                source_content_hash="c" * 64,
            )
        )
        hold = add(
            m.TranslationBranchHold(
                branch_id=branch,
                holder="reviewer",
                ref="review",
                label="Review",
                request_key="k" * 64,
            )
        )
        operation = add(
            m.TranslationProjectOperation(
                project_id=translation,
                principal_subject=subject,
                target_instance_id=services.identity.instance_id,
                action="export",
                preview_json={"export_kind": "srt", "project_revision": 1},
                preview_digest="a" * 64,
                expires_at=now + timedelta(minutes=30),
            )
        )
        word_revision = words.active_revision_id
    return {
        "session_id": record.id,
        "project_id": record.project_id,
        "artifact_id": srt.id,
        "attachment_id": attachment,
        "run_id": run,
        "segment_id": segment,
        "take_id": take,
        "revision_id": revision_id,
        "evidence_id": evidence,
        "plan_id": performance,
        "batch_id": performance_batch,
        "cue_id": cue,
        "job_id": job,
        "upload_id": upload,
        "ledger_id": knowledge,
        "branch_id": branch,
        "hold_id": hold,
        "operation_id": operation,
        "index": "0",
        "stage": "transcription",
        "stage_key": "transcribe",
        "section": "text",
        "kind": "glossary",
    }, {
        **runs,
        "/generation-operations/": {"operation_id": operation_job},
        "/agent-runs/": {"run_id": agent_run},
        "/workflow-plans/": {"plan_id": workflow},
        "/document-revisions/": {"revision_id": word_revision},
        "/translation-projects/": {"project_id": translation},
        "/sessions/<session_id>/generation-plan/repair-batches/": {"batch_id": run},
    }


def build_world(root) -> World:
    prepare_web_test_data_root(root)
    bootstrap = BootstrapTokenStore()
    launch = bootstrap.issue()
    app = create_app(
        data_root=root, testing=True, bootstrap_tokens=bootstrap, background_maintenance=False
    )
    app.config["PROPAGATE_EXCEPTIONS"] = False
    extension = app.extensions["pandrator"]
    world = World(app, extension["services"], extension["database"])
    first = app.test_client()
    started = first.post("/api/v1/auth/bootstrap", json={"token": launch})
    assert started.status_code == 200, started.get_json()
    auth = extension["auth"]
    initial = auth.initial_account()
    accounts = SimpleNamespace(
        database=world.database,
        actor=AccountActor(initial.user_id, initial.auth_revision, ALL_SCOPES),
    )
    world.accounts = {
        name: new_account(accounts, name) for name in ("member", "viewer", "former", "stranger")
    }
    auth.initialize_owner(PASSWORD)
    together = first.post(
        "/api/v1/admin/installation/collaboration",
        json={"expected_revision": 0},
        headers={"X-CSRF-Token": started.get_json()["csrf_token"]},
    )
    assert together.status_code == 200, together.get_json()
    world.accounts["owner"] = auth.initial_account()
    for name in ("owner", "member", "viewer", "former", "stranger"):
        world.people[name] = _login(app, name)
    owner = world.people["owner"]
    team = owner.call("POST", "/api/v1/workspaces", body={"name": "Team"})
    assert team.status_code in {200, 201}, team.get_json()
    workspace_id = team.get_json()["id"]
    with world.database.immediate_session() as session:
        session.add(
            WorkspaceMembership(
                workspace_id=workspace_id, user_id=world.accounts["member"].user_id, role="member"
            )
        )
    record = _project(world, owner, "SECRET project", workspace_id)
    with world.database.immediate_session() as session:
        session.add(
            ProjectMembership(
                project_id=record.project_id,
                user_id=world.accounts["viewer"].user_id,
                role="viewer",
            )
        )
    # A former viewer really had the project once and lost it again.
    for action, method in (("", "PUT"), ("/revoke", "POST")):
        viewers = f"/api/v1/projects/{record.project_id}/viewers"
        changed = owner.call(
            method,
            f"{viewers}/{world.accounts['former'].user_id}{action}",
            body={"expected_revision": owner.call("GET", viewers).get_json()["revision"]},
        )
        assert changed.status_code == 200, changed.get_json()
    with world.database.snapshot_session() as session:
        subject = owner_subject(session, world.accounts["owner"].user_id)
    world.ids, world.by_rule = _rows(world, record, subject)
    world.ids["user_id"] = world.accounts["viewer"].user_id
    world.ids["workspace_id"] = workspace_id
    world.people["guest"] = _guest(world)
    elsewhere = _project(world, owner, "Another workspace", None)
    with world.database.snapshot_session() as session:
        other_workspace = session.get_one(Project, elsewhere.project_id).workspace_id
    world.people["limited"] = _token(
        world, "owner", CredentialResources(workspace_ids=frozenset({other_workspace}))
    )
    world.people["automation"] = _token(
        world,
        "member",
        CredentialResources(workspace_ids=frozenset({workspace_id})),
        frozenset({"app.read", "app.write", "app.run", "app.cancel"}),
    )
    return world


def owner_subject(session, user_id: str) -> str:
    return session.scalars(
        select(BrowserAuthSession.subject)
        .where(BrowserAuthSession.user_id == user_id)
        .order_by(BrowserAuthSession.created_at.desc())
    ).first()


@pytest.fixture(scope="module")
def world(tmp_path_factory: pytest.TempPathFactory) -> Iterator[World]:
    made = build_world(tmp_path_factory.mktemp("access"))
    try:
        yield made
    finally:
        made.database.dispose()


# Routes with an identifier in the address that is not a project's, and what they
# ask instead. A new route belongs here only with a reason of its own.
NOT_ABOUT_A_PROJECT = {
    "/admin/": "only administrators",
    "/auth/": "the caller's own tokens and clients",
    "/credentials/": "provider keys of a workspace",
    "/defaults/": "the defaults of the program",
    "/library-copies/": "only administrators",
    "/link-submissions/": "only those who manage the link's project, checked with the submission",
    "/manager/": "only administrators",
    "/project-copies/": "only the account that asked for the copy",
    "/project-folders/": "folders of a workspace",
    "/project-links/": "only those who manage the link's project, checked with the link",
    "/pronunciations/": "words of a workspace",
    "/providers/": "providers of a workspace",
    "/public-links/": "the link itself is the credential",
    "/purge-inspections/": "a job, only for those who may delete its project",
    "/requests/": "the caller's own requests",
    "/services/": "speech services of the installation",
    "/settings/": "settings of the installation",
    "/sounds/": "sounds of a workspace",
    "/sources/": "the source library of a workspace",
    "/transcriptions/": "private to the account that made them",
    "/voice-collections/": "voices of a workspace",
    "/voices/": "voices of a workspace",
    "/workspace-invitations/": "the invited account",
    "/workspaces/": "a workspace, not a project",
}
# Reading that only those who manage the project may do.
FOR_MANAGERS = {
    "GET /projects/<project_id>/link-submissions",
    "GET /projects/<project_id>/links",
    "GET /projects/<project_id>/viewers",
    "GET /projects/<project_id>/viewers/users",
    "GET /sessions/<session_id>/purge-preview",
    "POST /sessions/<session_id>/purge-inspections",
}


# Reading that finds nothing here, or answers only the account that began the work.
NOT_FOR_THE_VIEWER = {
    "GET /sessions/<session_id>/sources/<artifact_id>/left-out",
    "GET /translation-branches/<branch_id>/passages",
    "GET /translation-project-operations/<operation_id>",
    "GET /workflow-plans/<plan_id>",
}
# A handler with its own check of the job, made after it has read the body.
BODIES = {PREFIX + "/jobs/<job_id>/video-tail-decision": {"action": "stop"}}


def project_routes(app) -> list[tuple[str, str]]:
    return sorted(
        (rule.rule, method)
        for rule in app.url_map.iter_rules()
        if is_project_route(rule.rule)
        for method in rule.methods - {"HEAD", "OPTIONS"}
    )


def test_every_route_with_an_identifier_says_whose_it_is(world: World) -> None:
    rules = {rule.rule for rule in world.app.url_map.iter_rules() if rule.arguments}
    unknown = [
        rule
        for rule in sorted(rules)
        if rule.startswith(PREFIX + "/")
        and not is_project_route(rule)
        and not rule.removeprefix(PREFIX).startswith(tuple(NOT_ABOUT_A_PROJECT))
    ]
    assert unknown == [], "Add the route to ITEM_RULES, or here with a reason."
    assert {PREFIX + rule for rule in ITEM_RULES} <= rules


def _contents(world: World) -> dict[str, int]:
    """How many rows each table has, apart from the records of the requests themselves."""
    kept = {"audit_actors", "audit_events", "api_idempotency", "browser_auth_sessions"}
    with world.database.snapshot_session() as session:
        return {
            table.name: session.scalar(select(func.count()).select_from(table))
            for table in m.Base.metadata.tables.values()
            if table.name not in kept
        }


@pytest.mark.parametrize("who", ["stranger", "former", "limited"])
def test_a_project_does_not_exist_for_those_outside_it(world: World, who: str) -> None:
    before = _contents(world)
    person, wrong = world.people[who], {}
    for rule, method in project_routes(world.app):
        hidden, missing = (
            person.call(method, world.url(rule, unknown=unknown), body=BODIES.get(rule))
            for unknown in (False, True)
        )
        if hidden.status_code != 404 or _answer(hidden) != _answer(missing):
            wrong[f"{method} {rule}"] = (hidden.status_code, _answer(hidden), _answer(missing))
    assert wrong == {}
    assert _contents(world) == before


def test_only_those_who_see_a_session_hear_that_its_identifier_is_no_project(world: World) -> None:
    url = f"{PREFIX}/translation-projects/{world.ids['session_id']}"
    unknown = f"{PREFIX}/translation-projects/{uuid4()}"
    stranger, viewer = world.people["stranger"], world.people["viewer"]
    assert _answer(stranger.call("GET", url)) == _answer(stranger.call("GET", unknown))
    assert "is a session id" in _answer(viewer.call("GET", url))[2]


def _answer(response) -> tuple[int, str, str]:
    error = (response.get_json(silent=True) or {}).get("error", {})
    return response.status_code, error.get("code"), error.get("message")


@pytest.fixture
def asked(monkeypatch: pytest.MonkeyPatch) -> dict[tuple[str, str], ProjectAction]:
    """What each request was about to do to the project."""
    seen: dict[tuple[str, str], ProjectAction] = {}
    check = ApiGuards._resource_access

    def recorded(self, principal, arguments, scopes):
        rule = request.url_rule.rule
        seen[rule, request.method] = route_action(rule, scopes)
        return check(self, principal, arguments, scopes)

    monkeypatch.setattr(ApiGuards, "_resource_access", recorded)
    return seen


def test_a_viewer_can_look_and_nothing_else(world: World, asked) -> None:
    before = _contents(world)
    wrong = {}
    for rule, method in project_routes(world.app):
        name = f"{method} {rule.removeprefix(PREFIX)}"
        status = (
            world.people["viewer"].call(method, world.url(rule), body=BODIES.get(rule)).status_code
        )
        if asked[rule, method] is not ProjectAction.READ:
            # What a job, an upload or a file refuses may also be hidden.
            fits = status == 403 or (status == 404 and re.search("/(jobs|work|uploads)/", rule))
        elif name in FOR_MANAGERS:
            fits = status == 403
        else:
            answered = status < 500 and status not in {401, 403, 404}
            fits = answered or (name in NOT_FOR_THE_VIEWER and status == 404)
        if not fits:
            wrong[name] = (asked[rule, method].value, status)
    assert wrong == {}
    assert _contents(world) == before


def test_nobody_reaches_another_project_through_their_own(world: World) -> None:
    """The stranger's own session, with the identifiers of the other project behind it."""
    own = _project(world, world.people["stranger"], "Own project", None)
    before = _contents(world)
    named = set(world.ids) - {"session_id", "index", "stage", "stage_key", "section", "kind"}
    reached = {}
    for rule, method in project_routes(world.app):
        if rule.startswith(SESSION_PREFIX + "/") and named & set(re.findall(r"<([^<>]+)>", rule)):
            url = world.url(rule).replace(world.ids["session_id"], own.id)
            status = world.people["stranger"].call(method, url).status_code
            if status < 400:
                reached[f"{method} {rule}"] = status
    assert reached == {}
    assert _contents(world) == before


@pytest.mark.parametrize("who", ["owner", "member", "automation", "guest"])
def test_those_who_work_on_the_project_are_let_through(
    world: World, who: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    check = ApiGuards._resource_access

    def checked_only(self, principal, arguments, scopes):
        # The handler is not reached, so the project stays as it is for the next request.
        return check(self, principal, arguments, scopes) or (jsonify(passed=True), 299)

    monkeypatch.setattr(ApiGuards, "_resource_access", checked_only)
    refused = {}
    for rule, method in project_routes(world.app):
        if who == "guest" and not _open_to_links(rule, method):
            continue
        response = world.people[who].call(method, world.url(rule))
        if response.status_code != 299:
            refused[f"{method} {rule}"] = (response.status_code, response.get_json(silent=True))
    assert refused == {}


def _open_to_links(rule: str, method: str) -> bool:
    if (rule, method) == (SESSION_PREFIX, "DELETE"):
        return False  # The project itself: the link would end with it.
    if rule.startswith(SESSION_PREFIX):
        return method in _SESSION_RULES.get(rule.removeprefix(SESSION_PREFIX), ())
    return method in ITEM_RULES[rule.removeprefix(PREFIX)][1]


class Shared:
    """A project of the team that the viewer may look at, for work with real requests."""

    def __init__(self, world: World, kind: str) -> None:
        self.world = world
        # Several tests of one file share this world, and a project's name is used once.
        name = f"SECRET {kind} {m.new_id()}"
        record = _project(world, world.people["owner"], name, world.ids["workspace_id"], kind)
        self.id, self.base = record.id, f"{PREFIX}/sessions/{record.id}"
        self.folder = world.services.paths.sessions / record.storage_key
        self.folder.mkdir(parents=True, exist_ok=True)
        with world.database.immediate_session() as session:
            session.add(
                ProjectMembership(
                    project_id=record.project_id,
                    user_id=world.accounts["viewer"].user_id,
                    role="viewer",
                )
            )

    def file(self, name: str, content: str, kind: str, role: str, parents=()):
        (self.folder / name).write_text(content, encoding="utf-8")
        return self.world.services.artifacts.register(
            self.folder / name,
            kind=kind,
            role=role,
            session_id=self.id,
            parent_ids=list(parents),
            metadata={"original_filename": name},
        )

    def read(self, url: str, body: Any = None) -> Any:
        method = "GET" if body is None else "POST"
        assert self.world.people["stranger"].call(method, url, body=body).status_code == 404
        assert self.world.people["viewer"].call(method, url, body=body).status_code == 200
        return self._member(method, url, body, {})

    def work(self, method: str, url: str, body: Any, **headers: str) -> Any:
        """A complete request: nothing for a stranger or a viewer, done for a member."""
        for who, status in (("stranger", 404), ("viewer", 403)):
            response = self.world.people[who].call(method, url, body=body, headers=headers)
            assert response.status_code == status, (who, response.get_json())
        return self._member(method, url, body, headers)

    def _member(self, method: str, url: str, body: Any, headers: dict[str, str]) -> Any:
        response = self.world.people["member"].call(method, url, body=body, headers=headers)
        assert response.status_code < 300, response.get_json()
        return response.get_json()


def test_only_members_cut_a_recording(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    project = Shared(world, "media_edit")
    media = project.file("talk.mp4", "not a real video", "video", "source")
    project.file("talk.srt", SRT, "srt", "transcription", [media.id])
    with world.database.immediate_session() as session:
        asset = m.SourceAsset(
            workspace_id=world.ids["workspace_id"],
            artifact_id=media.id,
            display_name="talk.mp4",
            kind="video",
        )
        session.add(asset)
        session.flush()
        session.add(
            m.SessionSource(
                session_id=project.id, source_asset_id=asset.id, role="primary", is_current=True
            )
        )
    monkeypatch.setattr(world.services.media_edit, "duration_probe", lambda _path: 5000)
    project.work("POST", project.base + "/media-edit/prepare", {})
    revision = project.read(project.base + "/media-edit")["plan"]["revision"]
    project.work(
        "PUT",
        project.base + "/media-edit",
        {
            "reviewed": True,
            "keep_ranges": [{"id": "keep-000001", "start_ms": 0, "end_ms": 4500}],
        },
        **{"If-Match": f'"{revision}"'},
    )
    revision = project.read(project.base + "/media-edit")["plan"]["revision"]
    run = project.work(
        "POST",
        project.base + "/media-edit-dispatch-runs",
        {"revision": revision, "instructions": "Cut the noise."},
    )
    project.read(project.base + "/media-edit-dispatch-runs")
    claimed = project.work("POST", f"{PREFIX}/media-edit-dispatch-runs/{run['id']}/claim", {})
    cue = claimed["batch"]["valid_cue_ids"][-1]
    project.work(
        "POST",
        f"{PREFIX}/media-edit-dispatch-batches/{claimed['batch_id']}/submit",
        {
            "lease_token": claimed["lease_token"],
            "result": {
                "kind": "media_edit",
                "cuts": [{"start_cue_id": cue, "end_cue_id": cue, "reason": "Noise"}],
            },
        },
    )


def test_only_members_direct_the_speech(world: World) -> None:
    project = Shared(world, "audiobook")
    revision = world.services.generation.create_plan(
        project.id,
        source_revision_id=None,
        settings={},
        segments=[{"text": "SECRET sentence of the project."}],
    )["active_revision_id"]
    plans = project.base + "/performance-plans"
    plan = (
        plans
        + "/"
        + project.work(
            "POST",
            plans,
            {"expected_plan_revision_id": revision, "annotation_format": "xml", "mode": "passive"},
        )["id"]
    )
    claimed = project.work("POST", plan + "/claim", {})
    item = claimed["batch"]["items"][0]
    project.work(
        "POST",
        f"{plan}/batches/{claimed['batch_id']}/submit",
        {
            "lease_token": claimed["lease_token"],
            "items": [{"segment_id": item["segment_id"], "speech_xml": item["speech_xml"]}],
        },
    )
    project.work(
        "POST",
        plan + "/adopt",
        {"expected_version": project.read(plan)["version"], "accept_unanalysed": True},
    )

    with world.database.snapshot_session() as session:
        segment = session.scalars(
            select(m.GenerationSegment).where(m.GenerationSegment.plan_revision_id == revision)
        ).one()
        selection = {
            "revision_id": revision,
            "segment_id": segment.id,
            "expected_segment_revision": segment.revision,
            "start": 0,
            "end": 6,
            "speaker": "narrator",
        }
    preview = project.read(project.base + "/speech-plan/selection-preview", selection)
    project.work(
        "POST",
        project.base + "/speech-plan/selection",
        {**selection, "expected_preview_revision": preview["preview_revision"]},
    )


def test_only_members_branch_off_choose_inputs_and_take_batches(world: World) -> None:
    project = Shared(world, "voiceover")
    text = project.file("talk.srt", SRT, "srt", "transcription")
    world.services.workflow_handlers.subtitles.store_srt_document(project.id, text, "transcription")
    corrected = project.file(
        "corrected.srt", SRT.replace("SECRET", "Secret"), "srt", "correction", [text.id]
    )
    world.services.workflow_handlers.subtitles.store_srt_document(
        project.id, corrected, "correction"
    )
    project.work("POST", project.base + "/forks", {"checkpoint_artifact_id": corrected.id})
    inputs = project.read(project.base + "/workflow-inputs")
    with world.database.snapshot_session() as session:
        chosen = session.get(m.SessionStageSelection, (project.id, "transcribe"))
        selected = chosen.revision if chosen is not None else 0
    project.work(
        "PUT",
        project.base + "/workflow-inputs",
        {
            "consumer": "generation",
            "role": "source",
            "artifact_id": text.id,
            "expected_outcome_revision": inputs["outcome_revision"],
            "expected_selection_revision": selected,
        },
    )
    for path, end in (("dispatch", True), ("speech-optimization-dispatch", False)):
        body = {"source_artifact_id": text.id, **({"kind": "correction"} if end else {})}
        run = project.work("POST", f"{project.base}/{path}-runs", body)
        assert project.read(f"{project.base}/{path}-runs")["items"]
        project.read(f"{PREFIX}/{path}-runs/{run['id']}")
        claimed = project.work("POST", f"{PREFIX}/{path}-runs/{run['id']}/claim", {})
        project.work(
            "POST",
            f"{PREFIX}/{path}-batches/{claimed['batch_id']}/release",
            {"lease_token": claimed["lease_token"]},
        )
        if end:
            project.work(
                "POST",
                f"{PREFIX}/{path}-runs/{run['id']}/terminate",
                {"expected_status": "running", "action": "cancelled", "reason": "Not needed"},
            )


def test_checking_the_files_does_not_say_where_they_are(world: World) -> None:
    project = Shared(world, "subtitles")
    project.file("talk.srt", SRT, "srt", "transcription")
    (project.folder / "talk.srt").unlink()
    found = project.work("POST", project.base + "/reindex", {})
    assert [report["status"] for report in found["reports"]] == ["missing"]
    assert str(world.services.paths.root) not in str(found)


def test_timing_subtitles_needs_the_right_to_start_work(world: World) -> None:
    editor = _token(
        world,
        "member",
        CredentialResources(workspace_ids=frozenset({world.ids["workspace_id"]})),
        frozenset({"app.read", "app.write"}),
    )
    response = editor.call(
        "POST",
        world.url(SESSION_PREFIX + "/sources/align-subtitles"),
        body={"expected_revision": 1},
    )
    assert response.status_code == 403
    assert response.get_json()["error"]["details"] == {"required_scopes": ["app.run"]}


def test_who_may_end_an_assistants_work(world: World) -> None:
    project = Shared(world, "voiceover")
    text = project.file("talk.srt", SRT, "srt", "transcription")
    world.services.workflow_handlers.subtitles.store_srt_document(project.id, text, "transcription")
    project.work(
        "POST",
        project.base + "/dispatch-runs",
        {"source_artifact_id": text.id, "kind": "correction"},
    )
    url = project.base + "/assistant-work"
    for who, may_end in (("owner", True), ("member", True), ("viewer", False)):
        answer = world.people[who].call("GET", url)
        assert answer.status_code == 200, (who, answer.get_json())
        assert [item["can_end"] for item in answer.get_json()["items"]] == [may_end], who
    assert world.people["stranger"].call("GET", url).status_code == 404
    # A link reaches its own project only, and may end what is there.
    assert world.people["guest"].call("GET", url).status_code >= 400
    own = world.people["guest"].call(
        "GET", f"{PREFIX}/sessions/{world.ids['session_id']}/assistant-work"
    )
    assert own.status_code == 200, own.get_json()
    assert own.get_json()["items"]
    assert all(
        item["can_end"] for item in own.get_json()["items"] if item["status"] != "finalizing"
    )
