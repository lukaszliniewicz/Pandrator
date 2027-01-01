"""Bounded application API client for one opaque target binding."""

from __future__ import annotations

import hashlib
import json
import math
import os
import threading
import time
import unicodedata
from collections.abc import Callable, Container
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from urllib.parse import quote

import requests
from requests.cookies import RequestsCookieJar

from ..credentials import CredentialResolver
from ..errors import (
    APPLICATION_STARTING_CODE,
    APPLICATION_STARTING_MESSAGE,
    FailureCode,
    PandratorMcpError,
)
from ..network_policy import TargetMode, normalize_origin
from ..refusals import OPAQUE_CONFLICT_CODES, envelope, safe_details
from ..request_context import correlation_headers
from ..schemas.common import IDEMPOTENCY_KEY as _IDEMPOTENCY_KEY
from ..targets import ResolvedTarget, TargetBinding
from ..transport import never_connected
from .application_accounts import ApplicationAccountMethods
from .application_dispatch import ApplicationDispatchMethods
from .application_editor import ApplicationEditorMethods
from .application_generation import ApplicationGenerationMethods
from .application_generation_operations import ApplicationGenerationOperationMethods
from .application_media_edit import ApplicationMediaEditMethods
from .application_project_copy import ApplicationProjectCopyMethods
from .application_project_sharing import ApplicationProjectSharingMethods
from .application_projects import ApplicationProjectMethods
from .application_pronunciations import ApplicationPronunciationMethods
from .application_public_links import ApplicationPublicLinkMethods
from .application_sessions import ApplicationSessionMethods
from .application_sounds import ApplicationSoundMethods
from .application_sources import ApplicationSourceMethods
from .application_voices import ApplicationVoiceMethods
from .application_work_manager import ApplicationWorkManagerMethods
from .application_workspaces import ApplicationWorkspaceMethods
from .connections import (
    Connections,
    LocalSignIn,
    read_answer,
    refuse_redirect,
    transport_options,
)

LocalBootstrap = Callable[
    [ResolvedTarget, requests.Session],
    str | None,
]


def _credential_rejection_message(target: ResolvedTarget) -> str:
    if target.mode == TargetMode.LOCAL_MANAGED:
        # Such a target signs in through the Manager; there is nothing to enroll.
        return (
            "Pandrator on this computer did not accept the sign-in that the Manager "
            "gave. Check in the Manager that Pandrator runs, restart it there, and "
            "try again."
        )
    command = f"pandrator-mcp target login {target.profile_name}"
    expiry = str(target.credential_expires_at or "").strip()
    if not expiry:
        return (
            "The Pandrator application credential was rejected. "
            f"Run `{command}` again to replace it."
        )
    expired = False
    try:
        parsed = datetime.fromisoformat(expiry.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        expired = parsed <= datetime.now(UTC)
    except (TypeError, ValueError):
        pass
    if expired:
        return (
            f"The Pandrator application credential expired at {expiry}. "
            f"Run `{command}` again to replace it."
        )
    return (
        f"The Pandrator application credential was rejected; it expires at {expiry}. "
        f"Run `{command}` again to replace it."
    )


_DEFAULT_REQUEST_TIMEOUT_LIMIT_SECONDS = 120.0
# Longer than the application waits for its database (30 s), so that a blocked
# change gets the application's own answer in place of an unknown outcome.
_WRITE_REQUEST_TIMEOUT_SECONDS = 45.0
# A keyed write whose answer was lost is looked up, and sent once more when the
# application says it was completed, for this long before its outcome is
# reported as unknown, and for less after an already long wait. With the write
# itself it stays under the minute many hosts allow a tool.
_OUTCOME_LOOKUP_SECONDS = 12.0
_OUTCOME_LOOKUP_AFTER_LONG_WRITE_SECONDS = 10.0
# What a completed write that is sent again may meet without this saying
# anything about the write itself.
_ANSWER_STILL_MISSING = frozenset(
    {
        "application_response_timeout",
        "application_unavailable",
        "downstream_unavailable",
        "idempotency_in_progress",
        "rate_limited",
        "revision_conflict",
        "state_conflict",
    }
)
_LONG_WRITE_SECONDS = 120.0
# What a refusal is called, and what it says when its answer brought no words.
_REFUSAL_BY_STATUS: dict[int, tuple[FailureCode, str]] = {
    403: ("scope_denied", "The enrolled application principal lacks the required scope."),
    404: ("not_found", "The Pandrator resource was not found."),
    409: ("state_conflict", "Pandrator refused the request in its current state."),
    410: ("not_found", "The Pandrator resource is gone."),
    413: ("validation_error", "The request is too large for Pandrator or a proxy in front of it."),
    422: ("validation_error", "Pandrator rejected one or more request fields."),
}
_OUTCOME_LOOKUP_INTERVAL_SECONDS = 2.0
# Failures of a lookup that a later attempt can outlast.
_OUTCOME_LOOKUP_RETRY_CODES = frozenset(
    {"application_unavailable", "application_response_timeout", "rate_limited"}
)
_PASSTHROUGH_ERROR_CODES = frozenset(
    {
        "batch_completed",
        "batch_not_ready",
        "confirmation_required",
        "dispatch_busy",
        "dispatch_sequential",
        "duplicate_session",
        "finalization_conflict",
        "finalization_incomplete",
        "ineligible_source",
        "structured_speech_source_required",
        "account_not_found",
        "stale_account",
        "login_name_taken",
        "last_administrator",
        "initial_administrator_required",
        "workspace_revision_conflict",
        "workflow_conflict",
        "media_edit_word_timing_incomplete",
        "personal_workspace_protected",
        "last_workspace_manager",
        "user_not_available",
        "invitation_not_found",
        "invitation_unavailable",
        "collaboration_disabled",
        "collaboration_not_available",
        "administrator_password_required",
        "installation_revision_conflict",
        "installation_policy_invalid",
        "invalid_workspace_name",
        "invalid_workspace_role",
        "account_disabled",
        "invalid_login_name",
        "invalid_display_name",
        "invalid_role",
        "invalid_account_state",
        "model_acquisition_required",
        "ineligible_session",
        "invalid_kind",
        "invalid_model_response",
        "invalid_annotation_spans",
        "sample_artifact_changed",
        "invalid_reference_artifact",
        "unsafe_reference_artifact",
        "reference_artifact_changed",
        "current_reference_required",
        "invalid_cleanup_result",
        "invalid_output_role",
        "idempotency_conflict",
        "idempotency_in_progress",
        "idempotency_key_conflict",
        "idempotency_key_required",
        "review_hold_active",
        "translation_moved",
        "speech_plan_review_required",
        "lease_conflict",
        "lease_expired",
        "materialization_failed",
        "materialization_rejected",
        "not_found",
        "plan_consumed",
        "plan_digest_mismatch",
        "plan_expired",
        "plan_invalid",
        "plan_stale",
        "precondition_required",
        "preparation_conflict",
        "reuse_unavailable",
        "revision_conflict",
        "evidence_revision_conflict",
        "response_too_large",
        "result_kind_mismatch",
        "result_phase_mismatch",
        "run_not_claimable",
        "run_preparing",
        "run_busy",
        "run_completed",
        "run_failed",
        "run_finalizing",
        "run_not_preparable",
        "scope_denied",
        "session_busy",
        "source_changed",
        "source_empty",
        "source_deleted",
        "source_hash_missing",
        "source_hash_unavailable",
        "source_invalid",
        "source_language_mismatch",
        "source_language_missing",
        "source_not_found",
        "source_revision_missing",
        "source_revision_mismatch",
        "source_segments_invalid",
        "source_session_mismatch",
        "source_unavailable",
        "source_unmaterialized",
        "transcription_expired",
        "transcription_limit",
        "invalid_chunk",
        "upload_closed",
        "chunk_conflict",
        "chunk_out_of_order",
        "invalid_chunk_size",
        "upload_incomplete",
        "source_hash_mismatch",
        "invalid_format",
        "invalid_page",
        "result_not_ready",
        "result_unavailable",
        "source_too_large",
        "index_changed",
        "index_unavailable",
        "target_identity_mismatch",
        "target_language_required",
        "unsupported_source_format",
        "validation_error",
    }
)


def _decoded_answer(raw: bytes, status_code: int) -> dict[str, Any]:
    """The body of an answer. A refusal without JSON is judged by its status."""

    try:
        payload = json.loads(raw.decode("utf-8")) if raw else {}
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        if status_code >= 400:
            return {}
        raise PandratorMcpError(
            "downstream_unavailable",
            "Pandrator returned an invalid JSON response.",
            details={"status": status_code},
        ) from error
    if isinstance(payload, dict):
        return payload
    if status_code >= 400:
        return {}
    raise PandratorMcpError(
        "downstream_unavailable",
        "Pandrator returned an unexpected JSON value.",
    )


def _lookup_details(found: dict[str, Any] | None) -> dict[str, Any]:
    """Say in an error's details what looking up a lost write found."""

    return {} if found is None else {"lookup": {"state": found.get("state")}}


def _raise_for_response(
    status_code: int,
    payload: dict[str, Any],
    retry_policy: str,
    retry_details: dict[str, Any],
) -> None:
    """Raise what an application answer with this status and body means.

    A refusal in Pandrator's envelope (4xx or 503) keeps its message, its code
    and its details, whether or not this client knows the code.
    """

    if status_code < 400:
        return
    downstream_code, message, raw_details = envelope(payload)
    details = safe_details(raw_details)
    if (
        status_code == 405
        or downstream_code == "route_not_found"
        # Before 0.23.2 a missing route had the code of a missing project.
        or (status_code == 404 and message == "API route not found.")
    ):
        raise PandratorMcpError(
            "incompatible_downstream",
            "This Pandrator does not know what the tool asks of it, so its version is older than "
            "that of these tools. Update Pandrator with the Manager. Nothing was changed.",
            details={"status": status_code},
        )
    if downstream_code in _PASSTHROUGH_ERROR_CODES:
        raise PandratorMcpError(
            cast(FailureCode, downstream_code),
            message or "Pandrator rejected the request.",
            details={**details, "status": status_code},
            retryable=bool(details.get("retryable")),
        )
    if downstream_code:
        details = {**details, "status": status_code, "downstream_code": downstream_code}
    else:
        details = {"status": status_code}
    if status_code == 503 and downstream_code == APPLICATION_STARTING_CODE:
        raise PandratorMcpError(
            "application_unavailable",
            APPLICATION_STARTING_MESSAGE,
            details={"status": status_code},
            retryable=True,
        )
    if status_code == 409 and downstream_code in OPAQUE_CONFLICT_CODES:
        raise PandratorMcpError(
            "state_conflict",
            "Pandrator refused the request in its current state; the reason is "
            "kept on the Pandrator host.",
            details={"status": status_code, "downstream_code": downstream_code},
        )
    if status_code == 503 and downstream_code:
        raise PandratorMcpError(
            "manager_unavailable"
            if downstream_code == "manager_unavailable"
            else "application_unavailable",
            message or "Pandrator cannot take the request at the moment.",
            details={**details, "reason": downstream_code, **retry_details},
            retryable=retry_policy != "inspect_state",
        )
    if status_code == 429:
        raise PandratorMcpError(
            "rate_limited",
            message or "Pandrator is rate limiting this principal.",
            details=details,
            retryable=True,
        )
    if status_code < 500:
        code, fallback = _REFUSAL_BY_STATUS.get(
            status_code,
            ("validation_error", "Pandrator rejected the request."),
        )
        raise PandratorMcpError(code, message or fallback, details=details)
    raise PandratorMcpError(
        "downstream_unavailable",
        "Pandrator, or a proxy in front of it, did not answer the request."
        if status_code in {502, 503, 504}
        else "Pandrator rejected the request.",
        details={**details, **retry_details},
        retryable=retry_policy != "inspect_state",
    )


def partial_download(destination: Path, artifact_id: str) -> Path:
    """Where a file arrives. Named after the artifact, so that another one never goes on with it."""

    kept = "".join(c if c.isalnum() or c == "-" else "_" for c in artifact_id)
    return destination.with_name(f".pandrator-{kept}.part")


def _path_key(path: Path) -> str:
    """One form for names that a file system may take for the same file."""

    return unicodedata.normalize("NFC", os.path.normcase(str(path))).casefold()


def remove_abandoned_downloads(folder: Path, in_use: Container[str] = ()) -> None:
    """What was begun a week ago and never finished: nobody sees it, and it can be large."""

    for partial in folder.glob(".pandrator-*.part"):
        if _path_key(folder.resolve() / partial.name) in in_use:
            continue
        with suppress(OSError):
            if time.time() - partial.lstat().st_mtime > 7 * 24 * 3600:
                partial.unlink()


class ApplicationClient(
    ApplicationEditorMethods,
    ApplicationSoundMethods,
    ApplicationDispatchMethods,
    ApplicationVoiceMethods,
    ApplicationSessionMethods,
    ApplicationSourceMethods,
    ApplicationGenerationMethods,
    ApplicationGenerationOperationMethods,
    ApplicationProjectMethods,
    ApplicationProjectCopyMethods,
    ApplicationProjectSharingMethods,
    ApplicationPublicLinkMethods,
    ApplicationPronunciationMethods,
    ApplicationAccountMethods,
    ApplicationWorkspaceMethods,
    ApplicationMediaEditMethods,
    ApplicationWorkManagerMethods,
):
    """HTTP-only Pandrator client; endpoints always come from TargetRegistry.

    Each request has a session of its own, so none waits for another; only signing in to a
    local Pandrator happens one at a time, under ``_sign_in_lock``. A caller that brings a
    ``session`` has its JSON and binary requests sent on that one. Artifact content always
    streams on a fresh one from ``stream_session_factory`` (a plain ``requests.Session`` by
    default).
    """

    def __init__(
        self,
        binding: TargetBinding,
        credentials: CredentialResolver,
        *,
        session: requests.Session | None = None,
        stream_session_factory: Callable[[], requests.Session] | None = None,
        local_bootstrap: LocalBootstrap | None = None,
        timeout_seconds: float = 15.0,
        maximum_response_bytes: int = 8 * 1024 * 1024,
    ) -> None:
        self.binding = binding
        self.credentials = credentials
        self.connections = Connections(session, stream_session_factory or requests.Session)
        self.session = self.connections.session
        self._sign_in_lock = threading.Lock()
        self._local_sign_ins: dict[str, LocalSignIn] = {}
        self._local_bootstrap = local_bootstrap
        self._download_paths: set[str] = set()
        self._download_paths_guard = threading.Lock()
        self.timeout_seconds = max(1.0, min(float(timeout_seconds), 1200.0))
        self.maximum_response_bytes = max(
            64 * 1024,
            min(int(maximum_response_bytes), 16 * 1024 * 1024),
        )

    @staticmethod
    def _url(target: ResolvedTarget, path: str) -> str:
        if (
            not path.startswith("/api/v1/")
            or "://" in path
            or "\\" in path
            or "?" in path
            or "#" in path
            or ".." in path.split("/")
        ):
            raise ValueError("Application paths must be fixed /api/v1 resources.")
        return f"{target.application.origin}{path}"

    def _request_json(
        self,
        path: str,
        *,
        method: str = "GET",
        read_only_operation: bool = False,
        authenticated: bool = True,
        parameters: dict[str, Any] | list[tuple[str, Any]] | None = None,
        body: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
        if_match_revision: int | str | None = None,
        maximum_body_bytes: int = 512 * 1024,
        maximum_response_bytes: int | None = None,
        request_timeout_seconds: float | None = None,
        request_timeout_limit_seconds: float = _DEFAULT_REQUEST_TIMEOUT_LIMIT_SECONDS,
        _allow_retry: bool = True,
        _recover_lost_answer: bool = True,
        _answer_only: bool = False,
        _deadline: float | None = None,
    ) -> dict[str, Any]:
        method = str(method or "GET").upper()
        is_get = method == "GET"
        is_read = is_get or read_only_operation
        retry_policy = (
            "safe_to_retry_read"
            if is_read
            else "same_request_and_idempotency_key"
            if idempotency_key is not None
            else "inspect_state"
        )
        retry_details = {
            "operation_outcome": "not_applicable" if is_read else "unknown",
            "retry_policy": retry_policy,
        }
        if method not in {"GET", "POST", "PUT", "PATCH", "DELETE"}:
            raise ValueError("The application method is not allowlisted.")
        if method in {"GET", "DELETE"} and body is not None:
            raise ValueError(f"{method} application requests cannot include JSON.")
        encoded_body: bytes | None = None
        if body is not None:
            try:
                encoded_body = json.dumps(
                    body,
                    ensure_ascii=False,
                    separators=(",", ":"),
                    allow_nan=False,
                ).encode("utf-8")
            except (TypeError, ValueError) as error:
                raise ValueError("Application request values must be finite JSON.") from error
            body_limit = max(
                64 * 1024,
                min(int(maximum_body_bytes), 16 * 1024 * 1024),
            )
            if len(encoded_body) > body_limit:
                raise PandratorMcpError(
                    "validation_error",
                    (
                        "The application request is too large "
                        f"({len(encoded_body)} bytes; the limit is {body_limit} bytes)."
                    ),
                )
        if idempotency_key is not None and not _IDEMPOTENCY_KEY.fullmatch(idempotency_key):
            raise PandratorMcpError(
                "validation_error",
                "idempotency_key must be 8 to 200 letters, digits or . _ : -, "
                "starting with a letter or digit.",
            )
        if isinstance(request_timeout_limit_seconds, bool):
            raise ValueError(
                "Application request timeout limits must be between 1 and 1200 seconds."
            )
        try:
            request_timeout_limit = float(request_timeout_limit_seconds)
        except (TypeError, ValueError, OverflowError) as error:
            raise ValueError(
                "Application request timeout limits must be finite numbers between 1 and 1200 seconds."
            ) from error
        if not math.isfinite(request_timeout_limit) or not 1.0 <= request_timeout_limit <= 1200.0:
            raise ValueError(
                "Application request timeout limits must be finite numbers between 1 and 1200 seconds."
            )
        request_timeout = (
            self.timeout_seconds
            if is_read
            else max(self.timeout_seconds, _WRITE_REQUEST_TIMEOUT_SECONDS)
        )
        if request_timeout_seconds is not None:
            try:
                request_timeout = float(request_timeout_seconds)
            except (TypeError, ValueError, OverflowError) as error:
                raise ValueError("Application request timeouts must be finite numbers.") from error
            if not math.isfinite(request_timeout):
                raise ValueError("Application request timeouts must be finite numbers.")
        request_timeout = max(1.0, min(request_timeout, request_timeout_limit))
        if if_match_revision is not None:
            if isinstance(if_match_revision, bool):
                raise ValueError("If-Match revisions must be non-negative integers.")
            if isinstance(if_match_revision, int) and if_match_revision < 0:
                raise ValueError("If-Match revisions must be non-negative integers.")
            if isinstance(if_match_revision, str) and not if_match_revision.strip():
                raise ValueError("If-Match revision IDs must not be blank.")
            if not isinstance(if_match_revision, (int, str)):
                raise ValueError("If-Match must contain a revision number or ID.")
        target, sign_in = self._connect(authenticated=authenticated, deadline=_deadline)
        headers = self._headers(target, sign_in, authenticated=authenticated, writes=not is_get)
        if encoded_body is not None:
            headers["Content-Type"] = "application/json"
        if idempotency_key is not None:
            headers["Idempotency-Key"] = idempotency_key
            if _answer_only:
                headers["Idempotency-Answer-Only"] = "1"
        if if_match_revision is not None:
            headers["If-Match"] = f'"{if_match_revision}"'
        if _deadline is not None:
            request_timeout = max(1.0, min(request_timeout, _deadline - time.monotonic()))

        def again(**changes: Any) -> dict[str, Any]:
            return self._request_json(
                path,
                method=method,
                read_only_operation=read_only_operation,
                authenticated=authenticated,
                parameters=parameters,
                body=body,
                idempotency_key=idempotency_key,
                if_match_revision=if_match_revision,
                maximum_body_bytes=maximum_body_bytes,
                maximum_response_bytes=maximum_response_bytes,
                request_timeout_limit_seconds=request_timeout_limit_seconds,
                **changes,
            )

        def resend() -> dict[str, Any]:
            return again(
                request_timeout_seconds=request_timeout_seconds,
                _allow_retry=False,
                _recover_lost_answer=_recover_lost_answer,
                _answer_only=_answer_only,
                _deadline=_deadline,
            )

        def replay(deadline: float) -> dict[str, Any]:
            # The same request with the same key: the application checks the
            # current access and the payload, then returns its stored answer.
            # Without one it refuses, instead of doing the work now.
            return again(_recover_lost_answer=False, _answer_only=True, _deadline=deadline)

        try:
            session = self.connections.for_request(target, sign_in)
            options = {
                "headers": headers,
                "params": parameters,
                "timeout": request_timeout,
                **transport_options(target),
            }
            url = self._url(target, path)
            response = (
                session.get(url, **options)
                if is_get
                else session.request(method, url, data=encoded_body, **options)
            )
            refuse_redirect(response)
            status_code = response.status_code
            content = read_answer(
                response, max(self.maximum_response_bytes, maximum_response_bytes or 0)
            )
        except requests.exceptions.SSLError as error:
            raise PandratorMcpError(
                "tls_validation_failed",
                "The target's TLS identity could not be validated.",
            ) from error
        except requests.exceptions.Timeout as error:
            if never_connected(error):
                raise self._not_delivered(error) from error
            found = None
            if _recover_lost_answer and not is_read and idempotency_key is not None:
                answer, found = self._recover_lost_write(idempotency_key, request_timeout, replay)
                if answer is not None:
                    return answer
            raise PandratorMcpError(
                "application_response_timeout",
                (
                    "The Pandrator read request timed out."
                    if is_read
                    else "The Pandrator mutation timed out before a response; its outcome is unknown."
                ),
                details={
                    "timeout_seconds": request_timeout,
                    **retry_details,
                    **_lookup_details(found),
                },
                retryable=retry_policy != "inspect_state",
            ) from error
        except requests.RequestException as error:
            if never_connected(error):
                # Pandrator may have started again at another address since we asked for it.
                if self.binding.forget_address() and _allow_retry:
                    return resend()
                raise self._not_delivered(error) from error
            found = None
            if _recover_lost_answer and not is_read and idempotency_key is not None:
                answer, found = self._recover_lost_write(idempotency_key, request_timeout, replay)
                if answer is not None:
                    return answer
            raise PandratorMcpError(
                "application_unavailable",
                "The Pandrator application is unavailable.",
                details={**retry_details, **_lookup_details(found)},
                retryable=retry_policy != "inspect_state",
            ) from error
        payload = _decoded_answer(content, status_code)
        if status_code == 401:
            if sign_in is not None and _allow_retry:
                self._forget_local_sign_in(target.application.origin, sign_in)
                return resend()
            raise PandratorMcpError(
                "authentication_required",
                _credential_rejection_message(target),
            )
        found = None
        if (
            status_code in {502, 503, 504}
            and not envelope(payload)[0]
            and _recover_lost_answer
            and not is_read
            and idempotency_key is not None
        ):
            # A proxy answered in Pandrator's place: the write may have arrived.
            answer, found = self._recover_lost_write(idempotency_key, request_timeout, replay)
            if answer is not None:
                return answer
        _raise_for_response(
            status_code,
            payload,
            retry_policy,
            {**retry_details, **_lookup_details(found)},
        )
        return payload

    @staticmethod
    def _not_delivered(error: requests.RequestException) -> PandratorMcpError:
        return PandratorMcpError(
            "application_unavailable",
            "Pandrator could not be reached; nothing was sent to it.",
            details={"operation_outcome": "not_delivered", "retry_policy": "same_request"},
            retryable=True,
        )

    def _connect(
        self, *, authenticated: bool = True, deadline: float | None = None
    ) -> tuple[ResolvedTarget, LocalSignIn | None]:
        """Where to send a request, signed in if the target needs it."""

        target = self.binding.resolve()
        if not authenticated or target.application_credential is not None:
            return target, None
        if target.mode != TargetMode.LOCAL_MANAGED or self._local_bootstrap is None:
            raise PandratorMcpError(
                "authentication_required",
                "This target has no application credential enrollment.",
            )
        try:
            return target, self._local_sign_in(target, deadline)
        except PandratorMcpError as error:
            # Pandrator or its Manager may have started again since we asked for the address.
            if (
                error.code not in {"application_unavailable", "target_identity_mismatch"}
                or not self.binding.forget_address()
            ):
                raise
        target = self.binding.resolve()
        return target, self._local_sign_in(target, deadline)

    def _local_sign_in(self, target: ResolvedTarget, deadline: float | None) -> LocalSignIn:
        """The present sign-in. The first request signs in, and the others wait for that."""

        origin = target.application.origin
        present = self._local_sign_ins.get(origin)
        if present is not None:
            return present
        waiting = -1 if deadline is None else max(0.0, deadline - time.monotonic())
        if not self._sign_in_lock.acquire(timeout=waiting):
            raise PandratorMcpError(
                "application_unavailable",
                "Signing in to Pandrator took all the time there was.",
                retryable=True,
            )
        try:
            present = self._local_sign_ins.get(origin)
            if present is None:
                assert self._local_bootstrap is not None
                session = self.connections.for_signing_in(target)
                csrf_token = self._local_bootstrap(target, session)
                present = self._mark_local_authenticated(origin, csrf_token)
            return present
        finally:
            self._sign_in_lock.release()

    def _headers(
        self,
        target: ResolvedTarget,
        sign_in: LocalSignIn | None,
        *,
        authenticated: bool = True,
        writes: bool = False,
    ) -> dict[str, str]:
        headers = {"Accept": "application/json", **correlation_headers()}
        reference = target.application_credential
        if authenticated and reference is not None:
            secret = self.credentials.resolve(reference, audience="application")
            headers["Authorization"] = f"Bearer {secret.reveal()}"
        if writes and sign_in is not None and sign_in.csrf_token:
            headers["X-CSRF-Token"] = sign_in.csrf_token
        return headers

    def _recover_lost_write(
        self,
        idempotency_key: str,
        write_timeout: float,
        replay: Callable[[float], dict[str, Any]],
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """Get the answer of a keyed write whose answer never arrived.

        Returns the answer, or None and the last thing learnt, so the caller
        reports the loss. A completed request is sent once more in what is
        left of the same budget. A refusal or another payload under the key is
        raised. A changed revision is not: the write itself may have changed it,
        and reporting a conflict would hide that it went through.
        """

        budget = (
            _OUTCOME_LOOKUP_AFTER_LONG_WRITE_SECONDS
            if write_timeout >= _LONG_WRITE_SECONDS
            else _OUTCOME_LOOKUP_SECONDS
        )
        deadline = time.monotonic() + budget
        found = self._look_up_outcome(idempotency_key, deadline)
        if found is None or found["state"] != "completed":
            return None, found
        # No request is given less than a second.
        if deadline - time.monotonic() >= 1.0:
            try:
                return replay(deadline), found
            except PandratorMcpError as error:
                if error.code not in _ANSWER_STILL_MISSING:
                    raise
        return None, found

    def _look_up_outcome(
        self,
        idempotency_key: str,
        deadline: float,
    ) -> dict[str, Any] | None:
        """Ask until the deadline what became of a keyed write.

        Returns the last thing learnt, or None when this application cannot
        say (an older one has no such route).
        """

        found: dict[str, Any] = {"state": "unreachable"}
        while True:
            try:
                answer = self._request_json(
                    f"/api/v1/requests/{quote(idempotency_key, safe='')}",
                    _deadline=deadline,
                )
            except PandratorMcpError as error:
                if error.code not in _OUTCOME_LOOKUP_RETRY_CODES:
                    return None
            else:
                if answer.get("state") not in {"running", "completed", "unknown"}:
                    return None
                found = answer
                if found["state"] == "completed":
                    return found
            if deadline - time.monotonic() <= _OUTCOME_LOOKUP_INTERVAL_SECONDS:
                return found
            time.sleep(_OUTCOME_LOOKUP_INTERVAL_SECONDS)

    def _request_binary_json(
        self,
        path: str,
        *,
        method: str,
        body: bytes,
        content_type: str,
        extra_headers: dict[str, str] | None = None,
        parameters: dict[str, str] | None = None,
        replay_safe: bool = False,
        _allow_retry: bool = True,
    ) -> dict[str, Any]:
        """Send one bounded binary body through the normal target boundary.

        ``replay_safe`` is for a write the server takes twice without another
        change, so that it may be sent again although it carries no key.
        """

        if method.upper() != "PUT":
            raise ValueError("Binary application requests are limited to PUT.")
        if len(body) > 16 * 1024 * 1024:
            raise ValueError("Binary application request exceeds 16 MiB.")
        target, sign_in = self._connect()
        headers = {
            **self._headers(target, sign_in, writes=True),
            "Content-Type": content_type,
            **(extra_headers or {}),
        }
        keyed = "Idempotency-Key" in headers
        retry_policy = (
            "same_request_and_idempotency_key"
            if keyed
            else "same_request"
            if replay_safe
            else "inspect_state"
        )
        retry_details = {"operation_outcome": "unknown", "retry_policy": retry_policy}

        def resend() -> dict[str, Any]:
            return self._request_binary_json(
                path,
                method=method,
                body=body,
                content_type=content_type,
                extra_headers=extra_headers,
                parameters=parameters,
                replay_safe=replay_safe,
                _allow_retry=False,
            )

        try:
            response = self.connections.for_request(target, sign_in).request(
                "PUT",
                self._url(target, path),
                data=body,
                headers=headers,
                timeout=_DEFAULT_REQUEST_TIMEOUT_LIMIT_SECONDS,
                **transport_options(target),
                params=parameters,
            )
            refuse_redirect(response)
            status_code = response.status_code
            content = read_answer(response, self.maximum_response_bytes)
        except requests.exceptions.SSLError as error:
            raise PandratorMcpError(
                "tls_validation_failed",
                "The target's TLS identity could not be validated.",
            ) from error
        except requests.exceptions.Timeout as error:
            if never_connected(error):
                raise self._not_delivered(error) from error
            raise PandratorMcpError(
                "application_response_timeout",
                "The Pandrator upload timed out before a response; its outcome is unknown.",
                details={
                    "timeout_seconds": _DEFAULT_REQUEST_TIMEOUT_LIMIT_SECONDS,
                    **retry_details,
                },
                retryable=keyed or replay_safe,
            ) from error
        except requests.RequestException as error:
            if never_connected(error):
                if self.binding.forget_address() and _allow_retry:
                    return resend()
                raise self._not_delivered(error) from error
            raise PandratorMcpError(
                "application_unavailable",
                "The Pandrator application is unavailable.",
                details=retry_details,
                retryable=True,
            ) from error
        payload = _decoded_answer(content, status_code)
        if status_code == 401 and sign_in is not None and _allow_retry:
            self._forget_local_sign_in(target.application.origin, sign_in)
            return resend()
        if status_code == 401:
            raise PandratorMcpError(
                "authentication_required",
                _credential_rejection_message(target),
            )
        _raise_for_response(status_code, payload, retry_policy, retry_details)
        return payload

    def health(self) -> dict[str, Any]:
        return self._request_json("/api/v1/health", authenticated=False)

    def identity(self, *, validate_expected: bool = True) -> dict[str, Any]:
        payload = self._request_json("/api/v1/system/identity")
        target = self.binding.resolve()
        expected = target.expected_identity
        if payload.get("schema_version") != "1" or payload.get("service") != "pandrator":
            raise PandratorMcpError(
                "incompatible_downstream",
                "The application identity contract is missing or incompatible.",
            )
        try:
            actual_origin = normalize_origin(str(payload.get("canonical_origin") or ""))
        except PandratorMcpError as error:
            raise PandratorMcpError(
                "target_identity_mismatch",
                "The Pandrator canonical public origin is invalid.",
            ) from error
        if target.mode == TargetMode.LOCAL_MANAGED:
            if not payload.get("managed") or not payload.get("manager_instance_id"):
                raise PandratorMcpError(
                    "target_identity_mismatch",
                    "The local Pandrator process is not running under Manager control.",
                )
        elif actual_origin != target.application.origin:
            raise PandratorMcpError(
                "target_identity_mismatch",
                "The Pandrator canonical origin differs from the configured target.",
            )
        # Also before an identity is pinned: this one comes from the computer.
        if (
            target.discovered_manager_instance_id
            and payload.get("manager_instance_id") != target.discovered_manager_instance_id
        ):
            raise PandratorMcpError(
                "target_identity_mismatch",
                "Pandrator is linked to a different local Manager process.",
            )
        if not validate_expected:
            return payload
        if (
            expected.application_instance_id
            and payload.get("instance_id") != expected.application_instance_id
        ):
            raise PandratorMcpError(
                "target_identity_mismatch",
                "The Pandrator application instance has changed.",
            )
        if expected.canonical_application_origin:
            if actual_origin != normalize_origin(expected.canonical_application_origin):
                raise PandratorMcpError(
                    "target_identity_mismatch",
                    "The Pandrator canonical public origin has changed.",
                )
        if (
            expected.manager_instance_id
            and payload.get("manager_instance_id") != expected.manager_instance_id
        ):
            raise PandratorMcpError(
                "target_identity_mismatch",
                "The linked Pandrator Manager instance has changed.",
            )
        return payload

    def openapi(self) -> dict[str, Any]:
        return self._request_json("/api/v1/openapi.json", authenticated=False)

    def capabilities(self) -> dict[str, Any]:
        return self._request_json("/api/v1/capabilities")

    def auth_status(self) -> dict[str, Any]:
        return self._request_json("/api/v1/auth/status")

    def target_summary(self) -> dict[str, Any]:
        target = self.binding.resolve()
        return {
            "schema_version": "1",
            "name": target.profile_name,
            "mode": target.mode.value,
            "network_zone": target.application.zone.value,
            "tls": target.application.scheme == "https",
            "explicit_ca": bool(target.application.ca_bundle),
            "explicit_proxy": bool(target.application.proxy_origin),
            "application_credential_configured": (target.application_credential is not None),
            "manager_recovery_configured": (
                target.manager_recovery is not None
                and target.manager_recovery_credential is not None
            ),
            "identity_pinned": bool(target.expected_identity.application_instance_id),
        }

    def _mark_local_authenticated(self, origin: str, csrf_token: str | None) -> LocalSignIn:
        """Record a local sign-in; the caller holds the lock for signing in."""

        cookies = RequestsCookieJar()
        if isinstance(self.session, requests.Session):
            cookies.update(self.session.cookies)
        sign_in = LocalSignIn(cookies=cookies, csrf_token=csrf_token)
        self._local_sign_ins[origin] = sign_in
        return sign_in

    def _forget_local_sign_in(self, origin: str, sign_in: LocalSignIn) -> None:
        """Drop a rejected local sign-in unless a newer one has replaced it."""

        with self._sign_in_lock:
            if self._local_sign_ins.get(origin) is sign_in:
                del self._local_sign_ins[origin]

    def download_artifact(
        self,
        artifact_id: str,
        destination: Path,
        *,
        expected_size: int,
        expected_hash: str | None,
        _allow_retry: bool = True,
    ) -> dict[str, Any]:
        """Resume one immutable artifact into a caller-approved local path."""

        destination.parent.mkdir(parents=True, exist_ok=True)
        # The stream no longer runs under the session lock, so two callers
        # could otherwise write the same files. A download claims its
        # destination and the partial file of its artifact together, in one Unicode form and
        # case-folded, because macOS volumes by default treat Final.bin and
        # final.bin, or café in composed and decomposed form, as one file; on
        # other volumes this only refuses, while the first download runs,
        # names that differ in case or Unicode form alone.
        parent = destination.parent.resolve()
        keys = {
            _path_key(parent / name)
            for name in (destination.name, partial_download(destination, artifact_id).name)
        }
        with self._download_paths_guard:
            if keys & self._download_paths:
                raise PandratorMcpError(
                    "state_conflict",
                    "Another download is already writing this local output path.",
                    retryable=True,
                )
            self._download_paths |= keys
        try:
            return self._download_claimed(
                artifact_id,
                destination,
                expected_size=expected_size,
                expected_hash=expected_hash,
                _allow_retry=_allow_retry,
            )
        finally:
            with self._download_paths_guard:
                self._download_paths -= keys

    @staticmethod
    def _publish_download(partial: Path, destination: Path) -> None:
        """Give a finished download its name, never over a file saved meanwhile."""

        try:
            os.link(partial, destination)
        except OSError as error:
            if isinstance(error, FileExistsError) or destination.exists():
                raise PandratorMcpError(
                    "revision_conflict",
                    "Another file was saved at the local output path during the download. "
                    f"The finished download is beside it as {partial.name}.",
                ) from error
            # A file system without hard links.
            os.replace(partial, destination)
        else:
            partial.unlink()

    def _download_claimed(
        self,
        artifact_id: str,
        destination: Path,
        *,
        expected_size: int,
        expected_hash: str | None,
        _allow_retry: bool = True,
    ) -> dict[str, Any]:
        partial = partial_download(destination, artifact_id)
        if destination.is_symlink() or partial.is_symlink():
            raise PandratorMcpError(
                "network_policy_denied",
                "Local artifact destinations may not be symbolic links.",
            )
        if destination.is_file():
            size = destination.stat().st_size
            digest = self._sha256_path(destination)
            if size == expected_size and (not expected_hash or digest == expected_hash):
                return {
                    "path": str(destination),
                    "size_bytes": size,
                    "sha256": digest,
                    "resumed": False,
                    "reused": True,
                }
            raise PandratorMcpError(
                "revision_conflict",
                f"{destination.name} is already there with different content. Pass another filename.",
            )
        if destination.exists() and not destination.is_file():
            raise PandratorMcpError(
                "revision_conflict",
                "The local output path is not a regular file destination.",
            )
        if partial.exists() and not partial.is_file():
            raise PandratorMcpError(
                "revision_conflict",
                "The resumable local output path is not a regular file.",
            )
        offset = partial.stat().st_size if partial.is_file() else 0
        if offset > expected_size:
            partial.unlink(missing_ok=True)
            offset = 0
        if offset == expected_size:
            # Everything arrived before; only the name was not given any more.
            return self._finish_download(
                partial,
                destination,
                offset,
                expected_size=expected_size,
                expected_hash=expected_hash,
            )
        if not offset:
            with self._download_paths_guard:
                remove_abandoned_downloads(destination.parent, self._download_paths)
        target, sign_in = self._connect()
        headers = {**self._headers(target, sign_in), "Accept": "application/octet-stream"}
        if offset:
            headers["Range"] = f"bytes={offset}-"
            if expected_hash:
                headers["If-Range"] = f'"{expected_hash}"'
        url = self._url(
            target,
            f"/api/v1/artifacts/{quote(artifact_id, safe='')}/content",
        )
        local_retry = False
        try:
            response = self.connections.for_stream(target, sign_in).get(
                url,
                headers=headers,
                timeout=_DEFAULT_REQUEST_TIMEOUT_LIMIT_SECONDS,
                **transport_options(target),
            )
            refuse_redirect(response)
            if response.status_code == 401 and sign_in is not None and _allow_retry:
                response.close()
                local_retry = True
            elif response.status_code not in {200, 206}:
                status = response.status_code
                response.close()
                if status == 401:
                    raise PandratorMcpError(
                        "authentication_required",
                        _credential_rejection_message(target),
                    )
                if status == 403:
                    raise PandratorMcpError(
                        "scope_denied",
                        "The enrolled application principal lacks the required scope.",
                    )
                if status == 404:
                    raise PandratorMcpError(
                        "not_found",
                        "The requested artifact was not found.",
                    )
                if status == 416:
                    # What is here is longer than the file Pandrator has.
                    partial.unlink(missing_ok=True)
                    raise PandratorMcpError(
                        "source_changed",
                        "The part that was already downloaded does not belong to this file and "
                        "was removed. Call again to download the whole file.",
                        retryable=True,
                    )
                raise PandratorMcpError(
                    "downstream_unavailable",
                    "Pandrator could not stream the requested artifact.",
                    details={"status": status},
                    retryable=status >= 500,
                )
            else:
                append = response.status_code == 206 and offset > 0
                if not append:
                    offset = 0
                flags = (
                    os.O_WRONLY
                    | os.O_CREAT
                    | getattr(os, "O_CLOEXEC", 0)
                    | getattr(os, "O_NOFOLLOW", 0)
                    | (os.O_APPEND if append else os.O_TRUNC)
                )
                try:
                    descriptor = os.open(partial, flags, 0o600)
                    with os.fdopen(descriptor, "ab" if append else "wb") as output:
                        for chunk in response.iter_content(chunk_size=1024 * 1024):
                            if chunk:
                                output.write(chunk)
                        output.flush()
                        os.fsync(output.fileno())
                finally:
                    response.close()
        except requests.exceptions.SSLError as error:
            raise PandratorMcpError(
                "tls_validation_failed",
                "The target's TLS identity could not be validated.",
            ) from error
        except requests.RequestException as error:
            raise PandratorMcpError(
                "application_unavailable",
                "The artifact download was interrupted and can be resumed.",
                retryable=True,
            ) from error
        except OSError as error:
            raise PandratorMcpError(
                "source_unavailable",
                f"The file could not be written to the local output folder: "
                f"{error.strerror or type(error).__name__}. What has arrived is kept; "
                "call again to go on once that is put right.",
                retryable=True,
            ) from error
        if local_retry:
            assert sign_in is not None
            self._forget_local_sign_in(target.application.origin, sign_in)
            return self._download_claimed(
                artifact_id,
                destination,
                expected_size=expected_size,
                expected_hash=expected_hash,
                _allow_retry=False,
            )
        return self._finish_download(
            partial, destination, offset, expected_size=expected_size, expected_hash=expected_hash
        )

    def _finish_download(
        self,
        partial: Path,
        destination: Path,
        offset: int,
        *,
        expected_size: int,
        expected_hash: str | None,
    ) -> dict[str, Any]:
        """Check what arrived and give it its name. What is wrong is not kept."""

        size = partial.stat().st_size
        if size < expected_size:
            raise PandratorMcpError(
                "application_unavailable",
                "The download ended early. Call again to go on with it.",
                details={"expected_size": expected_size, "actual_size": size},
                retryable=True,
            )
        digest = self._sha256_path(partial)
        if size != expected_size or (expected_hash and digest != expected_hash):
            partial.unlink(missing_ok=True)
            raise PandratorMcpError(
                "source_changed",
                "What was downloaded is not the file that Pandrator described, so it was "
                "removed. Call again to download it anew.",
                details={"expected_size": expected_size, "actual_size": size},
                retryable=True,
            )
        self._publish_download(partial, destination)
        return {
            "path": str(destination),
            "size_bytes": size,
            "sha256": digest,
            "resumed": offset > 0,
            "reused": False,
        }

    @staticmethod
    def _sha256_path(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            while chunk := handle.read(1024 * 1024):
                digest.update(chunk)
        return digest.hexdigest()

    def wait_for_job(
        self,
        work_id: str,
        *,
        timeout_seconds: int = 60,
    ) -> dict[str, Any]:
        """Follow one job until it ends or the time is over; the last answer counts.

        A question without an answer says nothing about the job, so it is asked again.
        """

        deadline = time.monotonic() + max(0.0, min(float(timeout_seconds), 3_600.0))
        result: dict[str, Any] | None = None
        while True:
            left = deadline - time.monotonic()
            try:
                result = self.get_work(
                    work_id, timeout_seconds=min(self.timeout_seconds, max(left, 5.0))
                )
            except PandratorMcpError as error:
                if not error.retryable or (result is None and time.monotonic() >= deadline):
                    raise
            left = deadline - time.monotonic()
            if result is not None and (left <= 0 or self._job_is_terminal(result)):
                return result
            try:
                pause = float((result or {}).get("poll_after_ms", 1_000)) / 1_000.0
            except (TypeError, ValueError):
                pause = 0.0
            time.sleep(max(0.0, min(max(0.25, min(pause, 10.0)), left)))

    @staticmethod
    def _job_is_terminal(payload: dict[str, Any]) -> bool:
        state = str(payload.get("state") or payload.get("status") or "").strip().lower()
        return state in {"succeeded", "failed", "cancelled", "canceled"}
