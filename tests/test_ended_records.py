"""What ended long ago goes; what somebody still uses stays."""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import select

from pandrator.web.accounts.auth_models import BrowserAuthSession, PasswordResetGrant
from pandrator.web.accounts.ended_access import forget_ended_access
from pandrator.web.accounts.models import User
from pandrator.web.artifacts.working_files import remove_unused_working_files
from pandrator.web.db.models import (
    ApiToken,
    Artifact,
    ResearchCacheEntry,
    TranslationProject,
    TranslationProjectOperation,
    WorkflowExecutionPlan,
    utcnow,
)
from pandrator.web.workflow.old_plans import forget_old_plans
from tests.test_project_space import library as library  # noqa: F401


def ago(days):
    return utcnow() - timedelta(days=days)


def test_a_sign_in_that_is_still_open_stays(library):  # noqa: F811
    with library.database.session() as session:
        user = session.scalars(select(User)).first()

        def sign_in(name, *, expires, revoked=None):
            session.add(
                BrowserAuthSession(
                    user_id=user.id,
                    auth_revision=1,
                    subject="owner",
                    principal_kind="browser",
                    token_hash=name,
                    idle_expires_at=expires,
                    expires_at=expires,
                    revoked_at=revoked,
                )
            )

        sign_in("open", expires=ago(-10))
        sign_in("ended last week", expires=ago(7))
        sign_in("ended long ago", expires=ago(31))
        sign_in("signed out long ago", expires=ago(-10), revoked=ago(31))
        session.add(
            PasswordResetGrant(
                user_id=user.id,
                created_by_user_id=user.id,
                auth_revision=1,
                token_hash="old",
                expires_at=ago(40),
            )
        )
        for name, expires, revoked in (
            ("for ever", None, None),
            ("revoked", None, ago(31)),
            ("ended", ago(31), None),
        ):
            session.add(
                ApiToken(
                    label=name,
                    token_hash=name,
                    token_prefix=name,
                    expires_at=expires,
                    revoked_at=revoked,
                )
            )

    assert forget_ended_access(library.database) == 5
    with library.database.session() as session:
        assert set(session.scalars(select(BrowserAuthSession.token_hash))) == {
            "open",
            "ended last week",
        }
        assert session.scalars(select(PasswordResetGrant)).all() == []
        assert session.scalars(select(ApiToken.label)).all() == ["for ever"]


def test_old_plans_go_unless_the_work_on_a_project_names_them(library):  # noqa: F811
    checkpoint = library.file("subtitles.source", kind="srt")
    with library.database.session() as session:

        def plan(name, *, expired, consumed=False):
            session.add(
                WorkflowExecutionPlan(
                    id=name,
                    session_id=library.film.id,
                    principal_subject="owner",
                    target_instance_id="",
                    plan_digest="",
                    plan_json={"steps": []},
                    state_fingerprint="",
                    expires_at=ago(expired),
                    consumed_at=ago(expired) if consumed else None,
                )
            )

        plan("open", expired=-0.01)
        plan("confirmed last week", expired=7, consumed=True)
        plan("never confirmed", expired=2)
        plan("confirmed long ago", expired=31, consumed=True)
        plan("export of a language", expired=31, consumed=True)
        project = TranslationProject(
            project_root_id=library.film.project_id,
            name="Film",
            source_session_id=library.film.id,
            checkpoint_artifact_id=checkpoint.id,
            source_content_hash="",
            source_language="en",
        )
        session.add(project)
        session.flush()
        session.add(
            TranslationProjectOperation(
                project_id=project.id,
                principal_subject="owner",
                target_instance_id="",
                action="export",
                preview_digest="",
                expires_at=ago(31),
                preview_json={
                    "captures": {"pl": {"plan": {"plan_id": "export of a language"}}, "de": {}}
                },
            )
        )
        for name, expires in (("fresh", ago(-1)), ("stale", ago(0.01))):
            session.add(
                ResearchCacheEntry(
                    cache_key=name,
                    workspace_id=checkpoint.workspace_id,
                    provider="search",
                    operation="search",
                    expires_at=expires,
                )
            )

    assert forget_old_plans(library.database, 30) == 2
    with library.database.session() as session:
        assert set(session.scalars(select(WorkflowExecutionPlan.id))) == {
            "open",
            "confirmed last week",
            "export of a language",
        }
        assert session.scalars(select(ResearchCacheEntry.cache_key)).all() == ["fresh"]


def test_what_was_made_for_one_look_goes_after_a_day(library):  # noqa: F811
    source = library.file("source_audio", days=40)
    whole = library.file("waveform_peaks", days=40, parents=[source.id])
    fresh = library.file("waveform_peaks_window", parents=[source.id])
    old = [
        library.file(role, days=2, parents=[source.id])
        for role in ("waveform_peaks_window", "mix_preview")
    ]
    remove_unused_working_files(library.database, library.paths, 30)
    with library.database.session() as session:
        left = set(session.scalars(select(Artifact.id)))
    assert left == {source.id, whole.id, fresh.id}
    assert not any(library.paths.managed_path(file.relative_path).exists() for file in old)
