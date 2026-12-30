"""What becomes of review links when the text they show is deleted for good."""

from __future__ import annotations

from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from ..accounts.auth_models import BrowserAuthSession
from ..db.model_base import utcnow
from .models import ProjectLink, ProjectLinkSession, ProjectLinkSubmission


def revoke_link_sessions(session: Session, link_ids: list[str]) -> None:
    """Sign out the visitors who came through these links."""
    if not link_ids:
        return
    session.execute(
        update(BrowserAuthSession)
        .where(
            BrowserAuthSession.id.in_(
                select(ProjectLinkSession.browser_session_id).where(
                    ProjectLinkSession.link_id.in_(link_ids)
                )
            ),
            BrowserAuthSession.revoked_at.is_(None),
        )
        .values(revoked_at=utcnow())
        .execution_options(synchronize_session=False)
    )


def withdraw_links_to_session(session: Session, session_id: str) -> None:
    """End the review links of one language and delete what reviewers sent through them.

    Nothing else refers to a submission. An accepted correction is a version of
    the translation by then, and goes with it.
    """
    links = list(
        session.scalars(select(ProjectLink.id).where(ProjectLink.target_session_id == session_id))
    )
    if not links:
        return
    session.execute(
        delete(ProjectLinkSubmission)
        .where(ProjectLinkSubmission.link_id.in_(links))
        .execution_options(synchronize_session=False)
    )
    session.execute(
        update(ProjectLink)
        .where(ProjectLink.id.in_(links), ProjectLink.revoked_at.is_(None))
        .values(revoked_at=utcnow(), revision=ProjectLink.revision + 1)
        .execution_options(synchronize_session=False)
    )
    revoke_link_sessions(session, links)
