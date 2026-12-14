"""Attribution A for subtitle revisions: who made a revision, through what.

The shape is the shared contract from the course-subtitles design, section 7.
``actor`` always comes from the authenticated principal, never from a request
body; ``on_behalf_of`` is stored exactly as the calling token asserted it.
"""

from __future__ import annotations

import re
from copy import deepcopy
from typing import Any, Protocol

_SUBJECT = re.compile(r"^[A-Za-z0-9._:/-]{1,191}$")
_VIA = ("browser", "token", "link")
_WRITTEN_AS = ("person", "model")


class _PrincipalLike(Protocol):
    @property
    def user_id(self) -> str | None: ...

    @property
    def subject(self) -> str: ...

    @property
    def token_id(self) -> str | None: ...

    @property
    def browser_session_id(self) -> str | None: ...

    @property
    def kind(self) -> str: ...


def _via(token_id: str | None, browser_session_id: str | None, kind: str | None) -> str:
    if token_id is not None:
        return "token"
    if kind == "project_link":
        return "link"
    if browser_session_id is not None or kind is not None:
        return "browser"
    return "token"


def _check_subject(value: object, field: str) -> str:
    if not isinstance(value, str) or not _SUBJECT.fullmatch(value):
        raise ValueError(f"{field} must match ^[A-Za-z0-9._:/-]{{1,191}}$")
    return value


def _check_name(value: object, field: str) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= 120:
        raise ValueError(f"{field} must contain 1 to 120 characters")
    return value


def validate_on_behalf_of(value: object) -> dict[str, Any] | None:
    """Validate and normalize an ``on_behalf_of`` assertion, or ``None``."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("on_behalf_of must be an object or null")
    allowed = {"system", "subject", "name", "written_as", "accepted_by", "worker"}
    unknown = set(value) - allowed
    if unknown:
        raise ValueError(f"on_behalf_of has unknown keys: {', '.join(sorted(unknown))}")
    missing = {"system", "subject", "name", "written_as"} - set(value)
    if missing:
        raise ValueError(f"on_behalf_of is missing: {', '.join(sorted(missing))}")
    system = value["system"]
    if not isinstance(system, str) or not system or len(system) > 80:
        raise ValueError("on_behalf_of.system must contain 1 to 80 characters")
    written_as = value["written_as"]
    if written_as not in _WRITTEN_AS:
        raise ValueError("on_behalf_of.written_as must be person or model")
    accepted_by = value.get("accepted_by")
    if accepted_by is not None:
        if not isinstance(accepted_by, dict) or set(accepted_by) != {"subject", "name"}:
            raise ValueError("on_behalf_of.accepted_by must hold subject and name, or be null")
        accepted_by = {
            "subject": _check_subject(accepted_by["subject"], "accepted_by.subject"),
            "name": _check_name(accepted_by["name"], "accepted_by.name"),
        }
    worker = value.get("worker")
    if worker is not None and (not isinstance(worker, str) or not 1 <= len(worker) <= 255):
        raise ValueError("on_behalf_of.worker must be a string of 1 to 255 characters, or null")
    return {
        "system": system,
        "subject": _check_subject(value["subject"], "on_behalf_of.subject"),
        "name": _check_name(value["name"], "on_behalf_of.name"),
        "written_as": written_as,
        "accepted_by": accepted_by,
        "worker": worker,
    }


def validate_attribution(value: object) -> dict[str, Any]:
    """Validate a complete Attribution A value built inside Pandrator."""
    if not isinstance(value, dict) or set(value) != {"actor", "on_behalf_of", "note"}:
        raise ValueError("attribution must hold actor, on_behalf_of and note")
    actor = value["actor"]
    if not isinstance(actor, dict) or set(actor) != {"user_id", "via", "token_id"}:
        raise ValueError("attribution.actor must hold user_id, via and token_id")
    if not isinstance(actor["user_id"], str) or not actor["user_id"]:
        raise ValueError("attribution.actor.user_id must be a non-empty string")
    if actor["via"] not in _VIA:
        raise ValueError("attribution.actor.via must be browser, token or link")
    if actor["token_id"] is not None and not isinstance(actor["token_id"], str):
        raise ValueError("attribution.actor.token_id must be a string or null")
    note = value["note"]
    if not isinstance(note, str) or len(note) > 2_000:
        raise ValueError("attribution.note must contain at most 2000 characters")
    return {
        "actor": deepcopy(actor),
        "on_behalf_of": validate_on_behalf_of(value["on_behalf_of"]),
        "note": note,
    }


def attribution_actor_from_principal(principal: _PrincipalLike) -> dict[str, Any]:
    """The ``actor`` half of Attribution A, from the resolved principal only."""
    kind = getattr(principal, "kind", None)
    return {
        "user_id": principal.user_id or principal.subject,
        "via": _via(principal.token_id, principal.browser_session_id, kind),
        "token_id": principal.token_id,
    }


def attribution_from_principal(
    principal: _PrincipalLike,
    *,
    on_behalf_of: object = None,
    note: str = "",
) -> dict[str, Any]:
    """Build Attribution A for a request, with the actor from its principal."""
    return validate_attribution(
        {
            "actor": attribution_actor_from_principal(principal),
            "on_behalf_of": on_behalf_of,
            "note": note,
        }
    )


def attribution_from_actor(actor: object) -> dict[str, Any] | None:
    """Actor-only attribution from a bound execution actor, when there is one.

    Host (CLI) actors have no account, so they record nothing. The actor's
    principal kind travels through, so a project link's write reads
    ``via: "link"`` rather than the browser it arrived over.
    """
    token_id = getattr(actor, "token_id", None)
    browser_session_id = getattr(actor, "browser_session_id", None)
    user_id = getattr(actor, "user_id", None)
    if user_id is None:
        return None
    return {
        "actor": {
            "user_id": user_id,
            "via": _via(
                token_id, browser_session_id, getattr(actor, "principal_kind", None)
            ),
            "token_id": token_id,
        },
        "on_behalf_of": None,
        "note": "",
    }


def reviewed_for(attribution: dict[str, Any] | None) -> bool:
    """Whether a person stands behind a revision made with this attribution.

    Only a write asserted as a model's (``written_as: "model"``) is not
    reviewed. A browser save, and a bare token write with no
    ``on_behalf_of``, are their actor's own acts and count as reviewed.
    Internal callers that pass no attribution keep the historical reviewed
    meaning of the review save path. Deliberateness for continuation reuse
    is recorded separately (``saved_review`` on the artifact), so a model
    write is still reused without being called reviewed.
    """
    if attribution is None:
        return True
    on_behalf_of = attribution.get("on_behalf_of")
    if isinstance(on_behalf_of, dict) and on_behalf_of.get("written_as") == "model":
        return False
    return True
