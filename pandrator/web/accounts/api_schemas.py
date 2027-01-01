"""Strict request and response models for account administration HTTP routes."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    field_validator,
    model_validator,
)

AccountRole = Literal["user", "administrator"]


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AccountCreateRequest(_StrictModel):
    login_name: StrictStr = Field(max_length=4096)
    display_name: StrictStr = Field(max_length=4096)
    role: AccountRole = "user"


class AccountUpdateRequest(_StrictModel):
    expected_auth_revision: StrictInt = Field(ge=1)
    display_name: StrictStr | None = Field(default=None, max_length=4096)
    role: AccountRole | None = None
    is_active: StrictBool | None = None

    @model_validator(mode="after")
    def require_non_null_update(self) -> AccountUpdateRequest:
        update_fields = {"display_name", "role", "is_active"}
        supplied = self.model_fields_set & update_fields
        if not supplied:
            raise ValueError("At least one account update field is required.")
        if any(getattr(self, field) is None for field in supplied):
            raise ValueError("Account update fields cannot be null.")
        return self


class AccountResetIssueRequest(_StrictModel):
    expected_auth_revision: StrictInt = Field(ge=1)


class AccountResetCheckRequest(_StrictModel):
    token: StrictStr = Field(min_length=1, max_length=256)

    @field_validator("token")
    @classmethod
    def token_must_be_ascii(cls, value: str) -> str:
        if not value.isascii():
            raise ValueError("The reset token must contain only ASCII characters.")
        return value


class AccountResetRedeemRequest(AccountResetCheckRequest):
    new_password: StrictStr = Field(min_length=15, max_length=1024)


class AccountSignOutRequest(_StrictModel):
    expected_auth_revision: StrictInt = Field(ge=1)


class PasswordChangeRequest(_StrictModel):
    current_password: StrictStr = Field(min_length=1, max_length=1024)
    new_password: StrictStr = Field(min_length=15, max_length=1024)
    withdraw_access: StrictBool = False
    stop_work: StrictBool = False


class PasswordChangeResponse(_StrictModel):
    authenticated: StrictBool
    csrf_token: StrictStr
    access_withdrawn: StrictBool
    withdrawn_assistants: StrictInt
    withdrawn_tokens: StrictInt
    withdrawn_links: StrictInt


class ApiTokenSummaryResponse(_StrictModel):
    id: StrictStr
    label: StrictStr
    token_prefix: StrictStr
    subject: StrictStr | None
    scopes_json: list[StrictStr]
    expires_at: datetime | None
    principal_kind: StrictStr
    created_by: StrictStr | None
    client_id: StrictStr | None
    target_instance_id: StrictStr | None
    canonical_origin: StrictStr | None
    created_at: datetime
    last_used_at: datetime | None
    revoked_at: datetime | None
    current: StrictBool


class ApiTokenListResponse(_StrictModel):
    items: list[ApiTokenSummaryResponse]


class AutomationClientSummaryResponse(_StrictModel):
    id: StrictStr
    name: StrictStr
    kind: Literal["automation_client"]
    subject: StrictStr
    redirect_uris: list[StrictStr]
    allowed_scopes: list[StrictStr]
    target_instance_id: StrictStr
    canonical_origin: StrictStr
    created_by: StrictStr
    created_at: datetime
    last_used_at: datetime | None
    expires_at: datetime | None
    revoked_at: datetime | None
    current: StrictBool


class AutomationClientListResponse(_StrictModel):
    items: list[AutomationClientSummaryResponse]


class AccountSummaryResponse(_StrictModel):
    user_id: StrictStr
    login_name: StrictStr
    display_name: StrictStr
    role: AccountRole
    is_active: StrictBool
    auth_revision: StrictInt
    password_configured: StrictBool


class AccountListResponse(_StrictModel):
    items: list[AccountSummaryResponse]
    initial_user_id: StrictStr
    named_user_access: StrictBool = False


class AccountResetIssueResponse(_StrictModel):
    grant_id: StrictStr
    user_id: StrictStr
    expires_at: datetime
    reset_path: StrictStr


class AccountResetCheckResponse(_StrictModel):
    login_name: StrictStr
    display_name: StrictStr
    first_password: bool
    expires_at: datetime


__all__ = [
    "AccountCreateRequest",
    "AccountListResponse",
    "AccountResetCheckRequest",
    "AccountResetCheckResponse",
    "AccountResetIssueRequest",
    "AccountResetIssueResponse",
    "AccountResetRedeemRequest",
    "AccountSignOutRequest",
    "AccountSummaryResponse",
    "AccountUpdateRequest",
    "ApiTokenListResponse",
    "ApiTokenSummaryResponse",
    "AutomationClientListResponse",
    "AutomationClientSummaryResponse",
    "PasswordChangeRequest",
    "PasswordChangeResponse",
]
