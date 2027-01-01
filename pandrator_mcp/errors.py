"""Typed failures shared by CLI, clients, and MCP tool envelopes."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

FailureCode = Literal[
    "application_unavailable",
    "application_response_timeout",
    "manager_unavailable",
    "manager_response_timeout",
    "recovery_enrollment_required",
    "administrator_enrollment_required",
    "account_not_found",
    "stale_account",
    "login_name_taken",
    "last_administrator",
    "initial_administrator_required",
    "workspace_revision_conflict",
    "workflow_conflict",
    "state_conflict",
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
    "authentication_required",
    "scope_denied",
    "target_identity_mismatch",
    "network_policy_denied",
    "tls_validation_failed",
    "not_found",
    "revision_conflict",
    "evidence_revision_conflict",
    "response_too_large",
    "run_not_claimable",
    "idempotency_conflict",
    "idempotency_in_progress",
    "idempotency_key_conflict",
    "idempotency_key_required",
    "review_hold_active",
    "translation_moved",
    "speech_plan_review_required",
    "plan_stale",
    "plan_consumed",
    "plan_digest_mismatch",
    "plan_expired",
    "plan_invalid",
    "confirmation_required",
    "reuse_unavailable",
    "batch_completed",
    "batch_not_ready",
    "dispatch_busy",
    "dispatch_sequential",
    "duplicate_session",
    "finalization_conflict",
    "finalization_incomplete",
    "ineligible_source",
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
    "lease_conflict",
    "lease_expired",
    "materialization_failed",
    "materialization_rejected",
    "precondition_required",
    "preparation_conflict",
    "result_kind_mismatch",
    "result_phase_mismatch",
    "run_preparing",
    "run_busy",
    "run_completed",
    "run_failed",
    "run_finalizing",
    "run_not_preparable",
    "session_busy",
    "source_changed",
    "source_empty",
    "source_deleted",
    "source_hash_unavailable",
    "source_hash_missing",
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
    "structured_speech_source_required",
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
    "target_language_required",
    "unsupported_source_format",
    "validation_error",
    "rate_limited",
    "downstream_unavailable",
    "incompatible_downstream",
    "tool_not_loaded",
    "tool_renamed",
    "internal_error",
]


class UserConsentRequirement(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str
    message: str


class NextAction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tool: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    reason: str
    needs_your_users_consent: list[UserConsentRequirement] = Field(
        default_factory=list,
        exclude_if=lambda value: not value,
    )


class ToolFailure(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: FailureCode
    message: str
    request_id: str
    details: dict[str, Any] = Field(default_factory=dict)
    retryable: bool = False
    next_actions: list[NextAction] = Field(default_factory=list)


# A server answers 503 with this code while it prepares its library.
APPLICATION_STARTING_CODE = "starting"
APPLICATION_STARTING_MESSAGE = (
    "Pandrator is getting ready: its library is being prepared or upgraded. Try again in a minute."
)


class PandratorMcpError(RuntimeError):
    """Internal typed exception converted to a model-safe ToolFailure."""

    def __init__(
        self,
        code: FailureCode,
        message: str,
        *,
        details: dict[str, Any] | None = None,
        retryable: bool = False,
        next_actions: list[NextAction] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.details = dict(details or {})
        self.retryable = retryable
        self.next_actions = list(next_actions or [])


class TargetResolutionError(PandratorMcpError):
    def __init__(self, message: str, *, details: dict[str, Any] | None = None):
        super().__init__(
            "network_policy_denied",
            message,
            details=details,
        )


class CredentialResolutionError(PandratorMcpError):
    def __init__(self, message: str, *, details: dict[str, Any] | None = None):
        super().__init__(
            "authentication_required",
            message,
            details=details,
        )
