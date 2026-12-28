"""Bounded application API client for one opaque target binding."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import threading
import time
import unicodedata
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from urllib.parse import quote

import requests

from ..credentials import CredentialResolver
from ..errors import (
    APPLICATION_STARTING_CODE,
    APPLICATION_STARTING_MESSAGE,
    FailureCode,
    PandratorMcpError,
)
from ..network_policy import TargetMode, normalize_origin
from ..request_context import correlation_headers
from ..targets import ResolvedTarget, TargetBinding
from ..transport import PinnedAddressAdapter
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

LocalBootstrap = Callable[
    [ResolvedTarget, requests.Session],
    str | None,
]

_IDEMPOTENCY_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{7,199}$")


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


# Application 409 codes whose message is prose written by Pandrator itself:
# the reason names the way out and carries no host detail.
_APPLICATION_CONFLICT_CODES = frozenset(
    {
        "already_exists",
        "artifact_in_use",
        "assembly_unavailable",
        "bundled_voice_protected",
        "catalogue_changed",
        "catalogue_refresh_requires_post",
        "configuration_changed",
        "evidence_conflict",
        "export_conflict",
        "generation_admission_stale_inputs",
        "generation_preflight_required",
        "generation_unavailable",
        "invalid_artifact",
        "invalid_state",
        "invalid_take",
        "job_conflict",
        "legacy_registration",
        "media_edit_inputs_changed",
        "mix_preview_unavailable",
        "overwrite_conflict",
        "preview_artifact_changed",
        "preview_preparation_required",
        "public_origin_mismatch",
        "replacement_required",
        "source_in_use",
        "stage_unavailable",
        "training_active",
        "upload_conflict",
        "video_preview_conflict",
        "voice_busy",
    }
)

# Application 409 codes whose message can carry host paths, operating-system
# errors or database text. The code is reported; the message stays on the host.
_OPAQUE_CONFLICT_CODES = frozenset(
    {
        "artifact_delete_failed",
        "checkpoint_missing",
        "folder_conflict",
        "fork_failed",
        "invalid_request",
        "unsafe_storage",
    }
)


def _unmodelled_conflict(downstream: dict[str, Any], status_code: int) -> PandratorMcpError:
    """Report a 409 that this request does not pass through.

    Most known refusals are not revision races (a run that is no longer on the
    active plan, an output that cannot be deleted), so they become
    ``state_conflict``. Only codes audited as application prose keep their
    message. An unrecognised code is never trusted with model context and
    stays an opaque ``revision_conflict``.
    """

    code = str(downstream.get("code") or "").strip()
    message = str(downstream.get("message") or "").strip()
    if code in _APPLICATION_CONFLICT_CODES and message:
        return PandratorMcpError(
            "state_conflict",
            message[:2_000],
            details={"status": status_code, "downstream_code": code},
        )
    if code in _APPLICATION_CONFLICT_CODES or code in _OPAQUE_CONFLICT_CODES:
        return PandratorMcpError(
            "state_conflict",
            "Pandrator refused the request in its current state; the reason is "
            "kept on the Pandrator host.",
            details={"status": status_code, "downstream_code": code},
        )
    return PandratorMcpError(
        "revision_conflict",
        "The Pandrator resource changed since it was inspected.",
        details={"status": status_code},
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
    """Raise what an application answer with this status and body means."""

    raw_downstream_error = payload.get("error")
    downstream_error: dict[str, Any] = (
        raw_downstream_error if isinstance(raw_downstream_error, dict) else {}
    )
    downstream_code = str(downstream_error.get("code") or "").strip()
    if downstream_code in _PASSTHROUGH_ERROR_CODES:
        details = downstream_error.get("details")
        if not isinstance(details, dict):
            details = {}
        raise PandratorMcpError(
            cast(FailureCode, downstream_code),
            str(downstream_error.get("message") or "Pandrator rejected the request.")[:2_000],
            details={
                **{str(key)[:120]: value for key, value in list(details.items())[:20]},
                "status": status_code,
            },
            retryable=bool(details.get("retryable")),
        )
    if status_code == 403:
        raise PandratorMcpError(
            "scope_denied",
            "The enrolled application principal lacks the required scope.",
        )
    if status_code == 404:
        raise PandratorMcpError("not_found", "The Pandrator resource was not found.")
    if status_code == 409:
        raise _unmodelled_conflict(downstream_error, status_code)
    if status_code == 422:
        raise PandratorMcpError(
            "validation_error",
            "Pandrator rejected one or more request fields.",
            details={"status": status_code},
        )
    if status_code == 429:
        raise PandratorMcpError(
            "rate_limited",
            "Pandrator is rate limiting this principal.",
            details={"status": status_code},
            retryable=True,
        )
    if status_code == 503 and downstream_code == APPLICATION_STARTING_CODE:
        raise PandratorMcpError(
            "application_unavailable",
            APPLICATION_STARTING_MESSAGE,
            details={"status": status_code},
            retryable=True,
        )
    if status_code == 503 and downstream_code == "database_busy":
        raise PandratorMcpError(
            "application_unavailable",
            str(downstream_error.get("message") or "Pandrator's database is busy.")[:2_000],
            details={"status": status_code, "reason": downstream_code, **retry_details},
            retryable=retry_policy != "inspect_state",
        )
    if status_code >= 400:
        raise PandratorMcpError(
            "downstream_unavailable",
            "Pandrator rejected the request.",
            details={"status": status_code, **retry_details},
            retryable=status_code >= 500 and retry_policy != "inspect_state",
        )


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

    ``session`` carries every JSON and binary request and the local sign-in,
    under ``_session_lock``. Artifact content streams outside that lock on a
    fresh session from ``stream_session_factory`` (a plain ``requests.Session``
    by default), given the shared session's cookies and its own pinned
    adapter, and closed afterwards. An integration that customises ``session``
    and needs the same behaviour for content passes a factory that returns a
    fresh, equally configured session on every call.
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
        self.session = session or requests.Session()
        self.session.trust_env = False
        self.stream_session_factory = stream_session_factory or requests.Session
        self._session_lock = threading.RLock()
        self._download_paths: set[str] = set()
        self._download_paths_guard = threading.Lock()
        self._local_bootstrap = local_bootstrap
        self._local_authenticated_origins: set[str] = set()
        # Bumped on each local sign-in, so a download that streamed with an
        # older cookie cannot discard a newer sign-in when it is rejected.
        self._local_auth_generation: dict[str, int] = {}
        self._local_csrf_tokens: dict[str, str] = {}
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
        _allow_local_retry: bool = True,
        _recover_lost_answer: bool = True,
        _deadline: float | None = None,
    ) -> dict[str, Any]:
        method = str(method or "GET").upper()
        is_read = method in {"GET", "HEAD"} or read_only_operation
        retry_policy = (
            "safe_to_retry_read" if is_read
            else "same_request_and_idempotency_key" if idempotency_key is not None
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
            raise ValueError("Idempotency keys must contain 8-200 safe ASCII characters.")
        if isinstance(request_timeout_limit_seconds, bool):
            raise ValueError("Application request timeout limits must be between 1 and 1200 seconds.")
        try:
            request_timeout_limit = float(request_timeout_limit_seconds)
        except (TypeError, ValueError, OverflowError) as error:
            raise ValueError(
                "Application request timeout limits must be finite numbers between 1 and 1200 seconds."
            ) from error
        if (
            not math.isfinite(request_timeout_limit)
            or not 1.0 <= request_timeout_limit <= 1200.0
        ):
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
        target = self.binding.resolve()
        local_bootstrap = self._local_bootstrap
        headers = {
            "Accept": "application/json",
            **correlation_headers(),
        }
        if authenticated:
            reference = target.application_credential
            if reference is not None:
                secret = self.credentials.resolve(
                    reference,
                    audience="application",
                )
                headers["Authorization"] = f"Bearer {secret.reveal()}"
            elif target.mode != TargetMode.LOCAL_MANAGED or local_bootstrap is None:
                raise PandratorMcpError(
                    "authentication_required",
                    "This target has no application credential enrollment.",
                )
        verify: bool | str = target.application.ca_bundle or True
        proxies = (
            {
                "http": target.application.proxy_origin,
                "https": target.application.proxy_origin,
            }
            if target.application.proxy_origin
            else {}
        )
        request_auth_generation = 0
        sent = False

        def replay(deadline: float) -> dict[str, Any]:
            # The same request with the same key: the application checks the
            # current access and the payload, then returns its stored answer.
            # Without one it refuses, instead of doing the work now.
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
                _recover_lost_answer=False,
                _deadline=deadline,
            )

        try:
            with self._session_turn(_deadline) as remaining:
                if remaining is not None:
                    request_timeout = max(1.0, min(request_timeout, remaining))
                url = self._url(target, path)
                adapter: PinnedAddressAdapter | None = None
                prior_adapter = None
                if isinstance(self.session, requests.Session):
                    prior_adapter = self.session.get_adapter(url)
                    adapter = PinnedAddressAdapter(
                        target.application.origin,
                        target.application.addresses,
                    )
                    self.session.mount(f"{target.application.origin}/", adapter)
                try:
                    if (
                        authenticated
                        and target.application_credential is None
                        and target.application.origin not in self._local_authenticated_origins
                    ):
                        if local_bootstrap is None:
                            raise PandratorMcpError(
                                "authentication_required",
                                "This local target cannot bootstrap authentication.",
                            )
                        csrf_token = local_bootstrap(
                            target,
                            self.session,
                        )
                        self._mark_local_authenticated(target.application.origin, csrf_token)
                    request_auth_generation = self._local_auth_generation.get(
                        target.application.origin, 0
                    )
                    if encoded_body is not None:
                        headers["Content-Type"] = "application/json"
                    if idempotency_key is not None:
                        headers["Idempotency-Key"] = idempotency_key
                        if not _recover_lost_answer:
                            headers["Idempotency-Answer-Only"] = "1"
                    if if_match_revision is not None:
                        headers["If-Match"] = f'"{if_match_revision}"'
                    if (
                        method not in {"GET", "HEAD", "OPTIONS"}
                        and target.application_credential is None
                    ):
                        csrf_token = self._local_csrf_tokens.get(target.application.origin)
                        if csrf_token:
                            headers["X-CSRF-Token"] = csrf_token
                    request_arguments = {
                        "headers": headers,
                        "params": parameters,
                        "timeout": request_timeout,
                        "allow_redirects": False,
                        "stream": True,
                        "verify": verify,
                        "proxies": proxies,
                    }
                    sent = True
                    if method == "GET":
                        response = self.session.get(
                            url,
                            **request_arguments,
                        )
                    else:
                        response = self.session.request(
                            method,
                            url,
                            data=encoded_body,
                            **request_arguments,
                        )
                    if 300 <= response.status_code < 400:
                        response.close()
                        raise PandratorMcpError(
                            "network_policy_denied",
                            "Pandrator target redirects are not allowed.",
                        )
                    chunks: list[bytes] = []
                    size = 0
                    try:
                        for chunk in response.iter_content(chunk_size=64 * 1024):
                            size += len(chunk)
                            if size > max(
                                self.maximum_response_bytes, maximum_response_bytes or 0
                            ):
                                raise PandratorMcpError(
                                    "response_too_large",
                                    "The Pandrator response exceeded the configured size limit.",
                                )
                            chunks.append(chunk)
                        status_code = response.status_code
                    finally:
                        response.close()
                finally:
                    if adapter is not None and prior_adapter is not None:
                        self.session.mount(
                            f"{target.application.origin}/",
                            prior_adapter,
                        )
                        adapter.close()
        except requests.exceptions.SSLError as error:
            raise PandratorMcpError(
                "tls_validation_failed",
                "The target's TLS identity could not be validated.",
            ) from error
        except requests.exceptions.Timeout as error:
            found = None
            if _recover_lost_answer and sent and not is_read and idempotency_key is not None:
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
            found = None
            if _recover_lost_answer and sent and not is_read and idempotency_key is not None:
                answer, found = self._recover_lost_write(idempotency_key, request_timeout, replay)
                if answer is not None:
                    return answer
            raise PandratorMcpError(
                "application_unavailable",
                "The Pandrator application is unavailable.",
                details={**retry_details, **_lookup_details(found)},
                retryable=retry_policy != "inspect_state",
            ) from error
        raw = b"".join(chunks)
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise PandratorMcpError(
                "downstream_unavailable",
                "Pandrator returned an invalid JSON response.",
            ) from error
        if status_code == 401:
            if (
                authenticated
                and target.mode == TargetMode.LOCAL_MANAGED
                and target.application_credential is None
                and _allow_local_retry
            ):
                self._forget_local_sign_in(target.application.origin, request_auth_generation)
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
                    request_timeout_seconds=request_timeout_seconds,
                    request_timeout_limit_seconds=request_timeout_limit_seconds,
                    _allow_local_retry=False,
                    _recover_lost_answer=_recover_lost_answer,
                    _deadline=_deadline,
                )
            raise PandratorMcpError(
                "authentication_required",
                _credential_rejection_message(target),
            )
        _raise_for_response(status_code, payload, retry_policy, retry_details)
        if not isinstance(payload, dict):
            raise PandratorMcpError(
                "downstream_unavailable",
                "Pandrator returned an unexpected JSON value.",
            )
        return payload

    @contextmanager
    def _session_turn(self, deadline: float | None) -> Iterator[float | None]:
        """Hold the session; with a deadline, yield the time left once it is held."""

        if deadline is None:
            with self._session_lock:
                yield None
            return
        if not self._session_lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
            raise PandratorMcpError(
                "application_unavailable",
                "Other requests to Pandrator took all the time there was.",
                retryable=True,
            )
        try:
            yield deadline - time.monotonic()
        finally:
            self._session_lock.release()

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
        _allow_local_retry: bool = True,
    ) -> dict[str, Any]:
        """Send one bounded binary body through the normal target boundary."""

        if method.upper() != "PUT":
            raise ValueError("Binary application requests are limited to PUT.")
        if len(body) > 16 * 1024 * 1024:
            raise ValueError("Binary application request exceeds 16 MiB.")
        target = self.binding.resolve()
        headers = {
            "Accept": "application/json",
            "Content-Type": content_type,
            **correlation_headers(),
            **(extra_headers or {}),
        }
        reference = target.application_credential
        if reference is not None:
            secret = self.credentials.resolve(reference, audience="application")
            headers["Authorization"] = f"Bearer {secret.reveal()}"
        elif target.mode != TargetMode.LOCAL_MANAGED or self._local_bootstrap is None:
            raise PandratorMcpError(
                "authentication_required",
                "This target has no application credential enrollment.",
            )
        verify: bool | str = target.application.ca_bundle or True
        proxies = (
            {
                "http": target.application.proxy_origin,
                "https": target.application.proxy_origin,
            }
            if target.application.proxy_origin
            else {}
        )
        request_auth_generation = 0
        try:
            with self._session_lock:
                url = self._url(target, path)
                adapter: PinnedAddressAdapter | None = None
                prior_adapter = None
                if isinstance(self.session, requests.Session):
                    prior_adapter = self.session.get_adapter(url)
                    adapter = PinnedAddressAdapter(
                        target.application.origin,
                        target.application.addresses,
                    )
                    self.session.mount(f"{target.application.origin}/", adapter)
                try:
                    if (
                        target.application_credential is None
                        and target.application.origin not in self._local_authenticated_origins
                    ):
                        assert self._local_bootstrap is not None
                        csrf_token = self._local_bootstrap(target, self.session)
                        self._mark_local_authenticated(target.application.origin, csrf_token)
                    request_auth_generation = self._local_auth_generation.get(
                        target.application.origin, 0
                    )
                    csrf_token = self._local_csrf_tokens.get(target.application.origin)
                    if target.application_credential is None and csrf_token:
                        headers["X-CSRF-Token"] = csrf_token
                    request_arguments: dict[str, Any] = {
                        "data": body,
                        "headers": headers,
                        "timeout": _DEFAULT_REQUEST_TIMEOUT_LIMIT_SECONDS,
                        "allow_redirects": False,
                        "stream": True,
                        "verify": verify,
                        "proxies": proxies,
                    }
                    if parameters is not None:
                        request_arguments["params"] = parameters
                    response = self.session.put(url, **request_arguments)
                    if 300 <= response.status_code < 400:
                        response.close()
                        raise PandratorMcpError(
                            "network_policy_denied",
                            "Pandrator target redirects are not allowed.",
                        )
                    chunks: list[bytes] = []
                    size = 0
                    try:
                        for chunk in response.iter_content(chunk_size=64 * 1024):
                            size += len(chunk)
                            if size > self.maximum_response_bytes:
                                raise PandratorMcpError(
                                    "response_too_large",
                                    "The Pandrator response exceeded the configured size limit.",
                                )
                            chunks.append(chunk)
                        status_code = response.status_code
                    finally:
                        response.close()
                finally:
                    if adapter is not None and prior_adapter is not None:
                        self.session.mount(
                            f"{target.application.origin}/",
                            prior_adapter,
                        )
                        adapter.close()
        except requests.exceptions.SSLError as error:
            raise PandratorMcpError(
                "tls_validation_failed",
                "The target's TLS identity could not be validated.",
            ) from error
        except requests.RequestException as error:
            raise PandratorMcpError(
                "application_unavailable",
                "The Pandrator application is unavailable.",
                retryable=True,
            ) from error
        raw = b"".join(chunks)
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise PandratorMcpError(
                "downstream_unavailable",
                "Pandrator returned an invalid JSON response.",
            ) from error
        if status_code == 401 and target.mode == TargetMode.LOCAL_MANAGED and _allow_local_retry:
            self._forget_local_sign_in(target.application.origin, request_auth_generation)
            return self._request_binary_json(
                path,
                method=method,
                body=body,
                content_type=content_type,
                extra_headers=extra_headers,
                parameters=parameters,
                _allow_local_retry=False,
            )
        if status_code == 401:
            raise PandratorMcpError(
                "authentication_required",
                _credential_rejection_message(target),
            )
        downstream = payload.get("error") if isinstance(payload, dict) else None
        downstream = downstream if isinstance(downstream, dict) else {}
        code = str(downstream.get("code") or "").strip()
        if (
            path.startswith("/api/v1/transcriptions/")
            and code in _PASSTHROUGH_ERROR_CODES
        ):
            details = downstream.get("details")
            details = details if isinstance(details, dict) else {}
            raise PandratorMcpError(
                cast(FailureCode, code),
                str(downstream.get("message") or "Pandrator rejected the request.")[:2_000],
                details={**details, "status": status_code},
                retryable=bool(details.get("retryable")),
            )
        if status_code == 403:
            raise PandratorMcpError(
                "scope_denied",
                "The enrolled application principal lacks the required scope.",
            )
        if status_code == 404:
            raise PandratorMcpError("not_found", "The Pandrator resource was not found.")
        if status_code == 409:
            raise _unmodelled_conflict(downstream, status_code)
        if status_code == 422:
            raise PandratorMcpError(
                "validation_error",
                "Pandrator rejected one or more request fields.",
                details={"status": status_code},
            )
        if status_code >= 400:
            raise PandratorMcpError(
                "downstream_unavailable",
                "Pandrator rejected the binary request.",
                details={"status": status_code},
                retryable=status_code >= 500,
            )
        if not isinstance(payload, dict):
            raise PandratorMcpError(
                "downstream_unavailable",
                "Pandrator returned an unexpected JSON value.",
            )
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

    def _mark_local_authenticated(self, origin: str, csrf_token: str | None) -> None:
        """Record a local sign-in; the caller holds the session lock."""

        if csrf_token:
            self._local_csrf_tokens[origin] = csrf_token
        self._local_authenticated_origins.add(origin)
        self._local_auth_generation[origin] = self._local_auth_generation.get(origin, 0) + 1

    def _forget_local_sign_in(self, origin: str, generation: int) -> None:
        """Drop a rejected local sign-in unless a newer one has replaced it."""

        with self._session_lock:
            if self._local_auth_generation.get(origin, 0) == generation:
                self._local_authenticated_origins.discard(origin)
                self._local_csrf_tokens.pop(origin, None)

    def download_artifact(
        self,
        artifact_id: str,
        destination: Path,
        *,
        expected_size: int,
        expected_hash: str | None,
        _allow_local_retry: bool = True,
    ) -> dict[str, Any]:
        """Resume one immutable artifact into a caller-approved local path."""

        destination.parent.mkdir(parents=True, exist_ok=True)
        # The stream no longer runs under the session lock, so two callers
        # could otherwise write the same files. A download claims its
        # destination and its partial file together, in one Unicode form and
        # case-folded, because macOS volumes by default treat Final.bin and
        # final.bin, or café in composed and decomposed form, as one file; on
        # other volumes this only refuses, while the first download runs,
        # names that differ in case or Unicode form alone.
        parent = destination.parent.resolve()
        keys = {
            unicodedata.normalize("NFC", os.path.normcase(str(parent / name))).casefold()
            for name in (destination.name, f".{destination.name}.part")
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
                _allow_local_retry=_allow_local_retry,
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
        _allow_local_retry: bool = True,
    ) -> dict[str, Any]:
        partial = destination.with_name(f".{destination.name}.part")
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
                "The local output path already contains different content.",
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
        target = self.binding.resolve()
        headers = {"Accept": "application/octet-stream", **correlation_headers()}
        if offset:
            headers["Range"] = f"bytes={offset}-"
            if expected_hash:
                headers["If-Range"] = f'"{expected_hash}"'
        reference = target.application_credential
        if reference is not None:
            secret = self.credentials.resolve(reference, audience="application")
            headers["Authorization"] = f"Bearer {secret.reveal()}"
        elif target.mode != TargetMode.LOCAL_MANAGED or self._local_bootstrap is None:
            raise PandratorMcpError(
                "authentication_required",
                "This target has no application credential enrollment.",
            )
        verify: bool | str = target.application.ca_bundle or True
        proxies = (
            {
                "http": target.application.proxy_origin,
                "https": target.application.proxy_origin,
            }
            if target.application.proxy_origin
            else {}
        )
        url = self._url(
            target,
            f"/api/v1/artifacts/{quote(artifact_id, safe='')}/content",
        )
        local_retry = False
        auth_generation = 0
        try:
            with self._session_lock:
                if (
                    target.application_credential is None
                    and target.application.origin not in self._local_authenticated_origins
                ):
                    assert self._local_bootstrap is not None
                    bootstrap_adapter: PinnedAddressAdapter | None = None
                    prior_adapter = None
                    if isinstance(self.session, requests.Session):
                        prior_adapter = self.session.get_adapter(url)
                        bootstrap_adapter = PinnedAddressAdapter(
                            target.application.origin,
                            target.application.addresses,
                        )
                        self.session.mount(f"{target.application.origin}/", bootstrap_adapter)
                    try:
                        csrf_token = self._local_bootstrap(target, self.session)
                    finally:
                        if bootstrap_adapter is not None and prior_adapter is not None:
                            self.session.mount(f"{target.application.origin}/", prior_adapter)
                            bootstrap_adapter.close()
                    self._mark_local_authenticated(target.application.origin, csrf_token)
                cookies = self.session.cookies.copy()
                auth_generation = self._local_auth_generation.get(target.application.origin, 0)
            stream_session = self.stream_session_factory()
            try:
                stream_session.trust_env = False
                stream_session.cookies.update(cookies)
                adapter = PinnedAddressAdapter(
                    target.application.origin,
                    target.application.addresses,
                )
                stream_session.mount(f"{target.application.origin}/", adapter)
                try:
                    response = stream_session.get(
                        url,
                        headers=headers,
                        timeout=_DEFAULT_REQUEST_TIMEOUT_LIMIT_SECONDS,
                        allow_redirects=False,
                        stream=True,
                        verify=verify,
                        proxies=proxies,
                    )
                    if 300 <= response.status_code < 400:
                        response.close()
                        raise PandratorMcpError(
                            "network_policy_denied",
                            "Pandrator target redirects are not allowed.",
                        )
                    if (
                        response.status_code == 401
                        and target.mode == TargetMode.LOCAL_MANAGED
                        and target.application_credential is None
                        and _allow_local_retry
                    ):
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
                finally:
                    adapter.close()
            finally:
                stream_session.close()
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
        if local_retry:
            self._forget_local_sign_in(target.application.origin, auth_generation)
            return self._download_claimed(
                artifact_id,
                destination,
                expected_size=expected_size,
                expected_hash=expected_hash,
                _allow_local_retry=False,
            )
        size = partial.stat().st_size
        digest = self._sha256_path(partial)
        if size != expected_size or (expected_hash and digest != expected_hash):
            raise PandratorMcpError(
                "source_changed",
                "The downloaded artifact did not match its immutable metadata.",
                details={
                    "expected_size": expected_size,
                    "actual_size": size,
                },
                retryable=size < expected_size,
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
        """Poll one application job to terminal, preserving its response shape."""

        timeout = max(0.0, min(float(timeout_seconds), 3_600.0))
        started = time.monotonic()
        deadline = started + timeout
        result = self.get_work(work_id)
        while timeout and not self._job_is_terminal(result):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            poll_after_ms = result.get("poll_after_ms", 0)
            try:
                poll_delay = float(poll_after_ms) / 1_000.0
            except (TypeError, ValueError):
                poll_delay = 0.0
            delay = min(max(0.25, min(poll_delay, 10.0)), remaining)
            time.sleep(delay)
            result = self.get_work(work_id)
        return result

    @staticmethod
    def _job_is_terminal(payload: dict[str, Any]) -> bool:
        state = str(payload.get("state") or payload.get("status") or "").strip().lower()
        return state in {"succeeded", "failed", "cancelled", "canceled"}
