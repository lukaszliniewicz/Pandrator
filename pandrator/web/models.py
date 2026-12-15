"""Authoritative SQLAlchemy models for the browser application."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Table,
    Text,
    UniqueConstraint,
    event,
    join,
    select,
    text,
)
from sqlalchemy.orm import Mapped, column_property, mapped_column

from .accounts.actor_models import AuditActorRecord as AuditActorRecord
from .accounts.actor_models import JobActorRecord as JobActorRecord
from .accounts.auth_models import BrowserAuthSession as BrowserAuthSession
from .accounts.auth_models import PasswordResetGrant as PasswordResetGrant
from .accounts.auth_models import UserCredential as UserCredential
from .accounts.models import User as User
from .accounts.models import Workspace as Workspace
from .accounts.models import WorkspaceMembership as WorkspaceMembership
from .accounts.private_work_models import QuickTranscriptionOwner as QuickTranscriptionOwner
from .accounts.resource_grant_models import ApiTokenProjectGrant as ApiTokenProjectGrant
from .accounts.resource_grant_models import ApiTokenWorkspaceGrant as ApiTokenWorkspaceGrant
from .accounts.resource_grant_models import (
    AutomationClientProjectGrant as AutomationClientProjectGrant,
)
from .accounts.resource_grant_models import (
    AutomationClientWorkspaceGrant as AutomationClientWorkspaceGrant,
)
from .accounts.resource_grant_models import AutomationCodeProjectGrant as AutomationCodeProjectGrant
from .accounts.resource_grant_models import (
    AutomationCodeWorkspaceGrant as AutomationCodeWorkspaceGrant,
)
from .accounts.resource_grant_models import BrowserAuthProjectGrant as BrowserAuthProjectGrant
from .accounts.resource_grant_models import BrowserAuthWorkspaceGrant as BrowserAuthWorkspaceGrant
from .accounts.workspace_models import WorkspaceInvitation as WorkspaceInvitation
from .model_base import Base, new_id, utcnow
from .projects.models import Project as Project
from .projects.models import ProjectMembership as ProjectMembership
from .projects.speech_reference_models import ProjectSpeechReference as ProjectSpeechReference
from .public_links.models import ProjectLink as ProjectLink
from .public_links.models import ProjectLinkSession as ProjectLinkSession
from .public_links.models import ProjectLinkSubmission as ProjectLinkSubmission


class AppSetting(Base):
    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(120), primary_key=True)
    value_json: Mapped[Any] = mapped_column(JSON, nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class AppSettingHistory(Base):
    __tablename__ = "app_settings_history"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    key: Mapped[str] = mapped_column(String(120), nullable=False, index=True)
    value_json: Mapped[Any] = mapped_column(JSON, nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class WorkspaceSetting(Base):
    __tablename__ = "workspace_settings"

    workspace_id: Mapped[str] = mapped_column(
        ForeignKey(
            "workspaces.id",
            ondelete="RESTRICT",
            name="fk_workspace_settings_workspace_id_workspaces",
        ),
        primary_key=True,
    )
    key: Mapped[str] = mapped_column(String(120), primary_key=True)
    value_json: Mapped[Any] = mapped_column(JSON, nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class WorkspaceSettingHistory(Base):
    __tablename__ = "workspace_settings_history"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    workspace_id: Mapped[str] = mapped_column(
        ForeignKey(
            "workspaces.id",
            ondelete="RESTRICT",
            name="fk_workspace_settings_history_workspace_id_workspaces",
        ),
        nullable=False,
    )
    key: Mapped[str] = mapped_column(String(120), nullable=False)
    value_json: Mapped[Any] = mapped_column(JSON, nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )

    __table_args__ = (
        Index(
            "ix_workspace_settings_history_workspace_key", "workspace_id", "key"
        ),
    )


class StoredCredential(Base):
    """A write-only provider credential stored in the application database."""

    __tablename__ = "stored_credentials"

    workspace_id: Mapped[str] = mapped_column(
        ForeignKey(
            "workspaces.id",
            ondelete="RESTRICT",
            name="fk_stored_credentials_workspace_id_workspaces",
        ),
        primary_key=True,
    )
    key: Mapped[str] = mapped_column(String(255), primary_key=True)
    label: Mapped[str] = mapped_column(String(160), nullable=False)
    secret_value: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    revision: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )


class Provider(Base):
    __tablename__ = "providers"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    kind: Mapped[str] = mapped_column(String(32), nullable=False, default="llm")
    provider_key: Mapped[str] = mapped_column(String(80), nullable=False)
    label: Mapped[str] = mapped_column(String(160), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    base_url: Mapped[str | None] = mapped_column(Text)
    secret_ref: Mapped[str | None] = mapped_column(String(255))
    options_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    workspace_id: Mapped[str] = mapped_column(
        ForeignKey(
            "workspaces.id",
            ondelete="RESTRICT",
            name="fk_providers_workspace_id_workspaces",
        ),
        nullable=False,
        index=True,
    )

    __table_args__ = (
        UniqueConstraint(
            "workspace_id",
            "kind",
            "provider_key",
            "label",
            name="uq_provider_workspace_identity",
        ),
    )


class ProviderModel(Base):
    __tablename__ = "provider_models"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    provider_id: Mapped[str] = mapped_column(
        ForeignKey("providers.id", ondelete="CASCADE"), nullable=False
    )
    model_id: Mapped[str] = mapped_column(String(255), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_default: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    default_temperature: Mapped[float | None] = mapped_column(Float)
    default_reasoning_effort: Mapped[str | None] = mapped_column(String(80))
    input_cost_per_million: Mapped[float | None] = mapped_column(Float)
    cached_input_cost_per_million: Mapped[float | None] = mapped_column(Float)
    output_cost_per_million: Mapped[float | None] = mapped_column(Float)
    context_window_tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, default=262_144
    )
    max_output_tokens: Mapped[int | None] = mapped_column(Integer)
    input_modalities_json: Mapped[list[str]] = mapped_column(
        JSON, nullable=False, default=lambda: ["text"]
    )
    output_modalities_json: Mapped[list[str]] = mapped_column(
        JSON, nullable=False, default=lambda: ["text"]
    )
    options_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )

    __table_args__ = (
        UniqueConstraint("provider_id", "model_id", name="uq_provider_model"),
    )


class SessionRecord(Base):
    __tablename__ = "sessions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(
        ForeignKey(
            "projects.id", ondelete="RESTRICT", name="fk_sessions_project_id_projects"
        ),
        index=True,
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    storage_key: Mapped[str] = mapped_column(
        String(36), nullable=False, unique=True, default=new_id
    )
    legacy_name: Mapped[str | None] = mapped_column(String(255), index=True)
    legacy_path: Mapped[str | None] = mapped_column(Text)
    workflow_kind: Mapped[str] = mapped_column(
        String(32), nullable=False, default="audiobook"
    )
    interface_mode: Mapped[str] = mapped_column(
        String(16), nullable=False, default="advanced", server_default="advanced"
    )
    source_language: Mapped[str] = mapped_column(
        String(40), nullable=False, default="auto"
    )
    target_language: Mapped[str | None] = mapped_column(String(40))
    workflow_preset: Mapped[str] = mapped_column(
        String(64), nullable=False, default="custom"
    )
    included_stages_json: Mapped[list[str]] = mapped_column(
        JSON, nullable=False, default=list
    )
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="idle", index=True
    )
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False, index=True
    )
    trashed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    purge_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)


class SessionPurge(Base):
    """Durable cleanup journal; deliberately has no session foreign key."""

    __tablename__ = "session_purges"

    session_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    state: Mapped[str] = mapped_column(String(24), nullable=False, default="purging")
    manifest_json: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    expected_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    impact_token: Mapped[str] = mapped_column(String(64), nullable=False)
    error_message: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class TranslationProject(Base):
    __tablename__ = "translation_projects"
    __table_args__ = (
        UniqueConstraint(
            "project_root_id", name="uq_translation_projects_project_root_id"
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_root_id: Mapped[str] = mapped_column(
        ForeignKey(
            "projects.id",
            ondelete="RESTRICT",
            name="fk_translation_projects_project_root_id_projects",
        ),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    source_session_id: Mapped[str] = mapped_column(
        ForeignKey("sessions.id", ondelete="RESTRICT"), nullable=False, unique=True
    )
    checkpoint_artifact_id: Mapped[str] = mapped_column(
        ForeignKey("artifacts.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    source_content_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    source_language: Mapped[str] = mapped_column(String(40), nullable=False)
    source_media_edit_revision_id: Mapped[str | None] = mapped_column(String(36))
    source_media_edit_content_hash: Mapped[str | None] = mapped_column(String(128))
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class TranslationProjectBranch(Base):
    __tablename__ = "translation_project_branches"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(
        ForeignKey("translation_projects.id", ondelete="CASCADE"), nullable=False, index=True
    )
    session_id: Mapped[str] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False, unique=True
    )
    target_language: Mapped[str] = mapped_column(String(40), nullable=False)
    source_checkpoint_artifact_id: Mapped[str] = mapped_column(
        ForeignKey("artifacts.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    source_content_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)

    __table_args__ = (
        UniqueConstraint("project_id", "target_language", name="uq_translation_project_language"),
    )


class ProjectFolder(Base):
    __tablename__ = "project_folders"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    workspace_id: Mapped[str] = mapped_column(
        ForeignKey(
            "workspaces.id",
            ondelete="RESTRICT",
            name="fk_project_folders_workspace_id_workspaces",
        ),
        index=True,
        nullable=False,
    )
    parent_id: Mapped[str | None] = mapped_column(
        ForeignKey("project_folders.id", ondelete="RESTRICT"), index=True
    )
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class ProjectFolderMembership(Base):
    __tablename__ = "project_folder_memberships"
    __table_args__ = (
        CheckConstraint("position >= 0", name="ck_project_folder_membership_position"),
        Index("ix_project_folder_memberships_project_session_id", "project_session_id"),
        UniqueConstraint(
            "folder_id", "project_id", name="uq_project_folder_memberships_folder_project"
        ),
    )

    folder_id: Mapped[str] = mapped_column(
        ForeignKey("project_folders.id", ondelete="CASCADE"), primary_key=True
    )
    project_session_id: Mapped[str] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), primary_key=True
    )
    # Indexed by migration 0095_foreign_key_indexes rather than Base.metadata
    # because 0059_project_ownership drops this column via batch_alter_table
    # without dropping an index first.
    project_id: Mapped[str] = mapped_column(
        ForeignKey(
            "projects.id",
            ondelete="CASCADE",
            name="fk_project_folder_memberships_project_id_projects",
        ),
        nullable=False,
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False)


class TranslationBranchHold(Base):
    """A live review hold on a translation branch, with its attributed changes."""

    __tablename__ = "translation_branch_holds"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    branch_id: Mapped[str] = mapped_column(
        ForeignKey(
            "translation_project_branches.id",
            ondelete="CASCADE",
            name="fk_translation_branch_holds_branch_id_translation_project_branches",
        ),
        nullable=False,
        index=True,
    )
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    holder: Mapped[str] = mapped_column(String(80), nullable=False)
    ref: Mapped[str] = mapped_column(String(255), nullable=False)
    label: Mapped[str] = mapped_column(String(120), nullable=False)
    request_key: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attribution_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    overrides_json: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON, nullable=False, default=list
    )
    release_note: Mapped[str | None] = mapped_column(Text)
    release_attribution_json: Mapped[dict[str, Any] | None] = mapped_column(JSON)

    __table_args__ = (
        UniqueConstraint(
            "branch_id",
            "request_key",
            name="uq_translation_branch_holds_branch_request_key",
        ),
    )


class TranslationProjectOperation(Base):
    """Principal-bound captures and child receipts, not workflow/artifact state."""

    __tablename__ = "translation_project_operations"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(
        ForeignKey("translation_projects.id", ondelete="CASCADE"), nullable=False, index=True
    )
    principal_subject: Mapped[str] = mapped_column(String(255), nullable=False)
    target_instance_id: Mapped[str] = mapped_column(String(255), nullable=False)
    action: Mapped[str] = mapped_column(String(24), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="preview")
    preview_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    preview_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    children_json: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    cancel_requested: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class SessionSetting(Base):
    __tablename__ = "session_settings"

    session_id: Mapped[str] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), primary_key=True
    )
    section: Mapped[str] = mapped_column(String(80), primary_key=True)
    value_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class SessionSettingHistory(Base):
    __tablename__ = "session_settings_history"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    session_id: Mapped[str] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    section: Mapped[str] = mapped_column(String(80), nullable=False)
    value_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class OutcomePlan(Base):
    __tablename__ = "outcome_plans"

    session_id: Mapped[str] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), primary_key=True
    )
    value_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class OutcomePlanHistory(Base):
    __tablename__ = "outcome_plan_history"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    session_id: Mapped[str] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    value_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class SourceRecord(Base):
    __tablename__ = "sources"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    session_id: Mapped[str] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    kind: Mapped[str] = mapped_column(String(48), nullable=False)
    display_name: Mapped[str] = mapped_column(String(255), nullable=False)
    artifact_id: Mapped[str | None] = mapped_column(
        ForeignKey("artifacts.id", ondelete="SET NULL"), index=True
    )
    external_path: Mapped[str | None] = mapped_column(Text)
    content_hash: Mapped[str | None] = mapped_column(String(128))
    metadata_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class SourceAsset(Base):
    __tablename__ = "source_assets"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    workspace_id: Mapped[str] = mapped_column(
        ForeignKey(
            "workspaces.id",
            ondelete="RESTRICT",
            name="fk_source_assets_workspace_id_workspaces",
        ),
        index=True,
        nullable=False,
    )
    artifact_id: Mapped[str | None] = mapped_column(
        ForeignKey("artifacts.id", ondelete="SET NULL"), index=True
    )
    display_name: Mapped[str] = mapped_column(String(255), nullable=False)
    kind: Mapped[str] = mapped_column(String(48), nullable=False)
    mime_type: Mapped[str | None] = mapped_column(String(160))
    external_path: Mapped[str | None] = mapped_column(Text)
    size_bytes: Mapped[int | None] = mapped_column(Integer)
    content_hash: Mapped[str | None] = mapped_column(String(128), index=True)
    state: Mapped[str] = mapped_column(
        String(32), nullable=False, default="current", index=True
    )
    metadata_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class SessionSource(Base):
    __tablename__ = "session_sources"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    session_id: Mapped[str] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    source_asset_id: Mapped[str] = mapped_column(
        ForeignKey("source_assets.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    role: Mapped[str] = mapped_column(String(80), nullable=False, default="primary")
    is_current: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )

    __table_args__ = (
        UniqueConstraint(
            "session_id", "source_asset_id", "role", name="uq_session_source_attachment"
        ),
    )


class WorkflowRun(Base):
    __tablename__ = "workflow_runs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    session_id: Mapped[str] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    preset: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="pending")
    settings_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class StageRun(Base):
    __tablename__ = "stage_runs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    workflow_run_id: Mapped[str] = mapped_column(
        ForeignKey("workflow_runs.id", ondelete="CASCADE"), nullable=False
    )
    stage_key: Mapped[str] = mapped_column(String(80), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="ready")
    settings_hash: Mapped[str | None] = mapped_column(String(128))
    artifact_id: Mapped[str | None] = mapped_column(
        ForeignKey("artifacts.id", ondelete="SET NULL"), index=True
    )
    detail: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        UniqueConstraint("workflow_run_id", "stage_key", name="uq_workflow_stage"),
    )


class Job(Base):
    __tablename__ = "jobs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    kind: Mapped[str] = mapped_column(String(120), nullable=False, index=True)
    workspace_id: Mapped[str] = mapped_column(
        ForeignKey(
            "workspaces.id",
            ondelete="RESTRICT",
            name="fk_jobs_workspace_id_workspaces",
        ),
        index=True,
        nullable=False,
    )
    project_id: Mapped[str | None] = mapped_column(
        ForeignKey(
            "projects.id",
            ondelete="RESTRICT",
            name="fk_jobs_project_id_projects",
        ),
        index=True,
    )
    session_id: Mapped[str | None] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), index=True
    )
    workflow_run_id: Mapped[str | None] = mapped_column(
        ForeignKey("workflow_runs.id", ondelete="CASCADE"), index=True
    )
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="queued", index=True
    )
    payload_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    resource_keys_json: Mapped[list[str]] = mapped_column(
        JSON, nullable=False, default=list
    )
    result_json: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    external_effect_json: Mapped[dict[str, Any] | None] = mapped_column(
        JSON(none_as_null=True), nullable=True
    )
    progress: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    progress_detail: Mapped[str | None] = mapped_column(Text)
    progress_state_json: Mapped[dict[str, Any] | None] = mapped_column(
        JSON(none_as_null=True), nullable=True
    )
    error_code: Mapped[str | None] = mapped_column(String(120))
    error_message: Mapped[str | None] = mapped_column(Text)
    lease_owner: Mapped[str | None] = mapped_column(String(120), index=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), index=True
    )
    lease_generation: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    available_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), index=True
    )
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False, index=True
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class StorageReservation(Base):
    """Estimated remaining output bytes, fenced by the owning job lease."""

    __tablename__ = "storage_reservations"

    job_id: Mapped[str] = mapped_column(
        ForeignKey("jobs.id", ondelete="CASCADE"), primary_key=True
    )
    filesystem_key: Mapped[str] = mapped_column(String(128), primary_key=True)
    lease_owner: Mapped[str] = mapped_column(String(120), nullable=False)
    lease_generation: Mapped[int] = mapped_column(Integer, nullable=False)
    reserved_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )

    __table_args__ = (
        CheckConstraint("reserved_bytes >= 0", name="ck_storage_reservations_bytes"),
    )


class QuickTranscription(Base):
    """Private, expiring transcription workspace; never a session/library asset."""

    __tablename__ = "quick_transcriptions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    owner_subject: Mapped[str] = mapped_column(String(255), index=True)
    job_id: Mapped[str | None] = mapped_column(
        ForeignKey("jobs.id", ondelete="SET NULL"), unique=True
    )
    source_suffix: Mapped[str] = mapped_column(String(16))
    size_bytes: Mapped[int] = mapped_column(Integer)
    sha256: Mapped[str] = mapped_column(String(64))
    uploaded_bytes: Mapped[int] = mapped_column(Integer, default=0)
    next_chunk_index: Mapped[int] = mapped_column(Integer, default=0)
    format: Mapped[str] = mapped_column(String(8), default="txt")
    settings_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    state: Mapped[str] = mapped_column(String(24), default="uploading")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class JobEvent(Base):
    __tablename__ = "job_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[str | None] = mapped_column(
        ForeignKey("jobs.id", ondelete="CASCADE"), index=True
    )
    event_type: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    payload_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False, index=True
    )


class Artifact(Base):
    __tablename__ = "artifacts"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    workspace_id: Mapped[str] = mapped_column(
        ForeignKey(
            "workspaces.id",
            ondelete="RESTRICT",
            name="fk_artifacts_workspace_id_workspaces",
        ),
        index=True,
        nullable=False,
    )
    project_id: Mapped[str | None] = mapped_column(
        ForeignKey(
            "projects.id",
            ondelete="SET NULL",
            name="fk_artifacts_project_id_projects",
        ),
        index=True,
    )
    session_id: Mapped[str | None] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    role: Mapped[str] = mapped_column(String(120), nullable=False, default="artifact")
    relative_path: Mapped[str] = mapped_column(Text, nullable=False)
    mime_type: Mapped[str | None] = mapped_column(String(160))
    size_bytes: Mapped[int | None] = mapped_column(Integer)
    content_hash: Mapped[str | None] = mapped_column(String(128), index=True)
    state: Mapped[str] = mapped_column(String(32), nullable=False, default="current")
    settings_hash: Mapped[str | None] = mapped_column(String(128))
    metadata_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )

    __table_args__ = (
        UniqueConstraint("relative_path", name="uq_artifact_relative_path"),
    )


class ArtifactEdge(Base):
    __tablename__ = "artifact_edges"

    parent_artifact_id: Mapped[str] = mapped_column(
        ForeignKey("artifacts.id", ondelete="CASCADE"), primary_key=True
    )
    child_artifact_id: Mapped[str] = mapped_column(
        ForeignKey("artifacts.id", ondelete="CASCADE"), primary_key=True
    )
    relation: Mapped[str] = mapped_column(
        String(80), nullable=False, default="derived_from"
    )


class SubtitleEvidence(Base):
    """A durable, bounded re-transcription request for one subtitle cue."""

    __tablename__ = "subtitle_evidence"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    session_id: Mapped[str] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    source_artifact_id: Mapped[str] = mapped_column(
        ForeignKey("artifacts.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    source_media_artifact_id: Mapped[str | None] = mapped_column(
        ForeignKey("artifacts.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    source_revision_id: Mapped[str] = mapped_column(
        ForeignKey("document_revisions.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    source_segment_id: Mapped[str | None] = mapped_column(
        ForeignKey("segments.id", ondelete="SET NULL"), index=True
    )
    cue_id: Mapped[int] = mapped_column(Integer, nullable=False)
    start_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    end_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    clip_start_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    clip_end_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    routes_json: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    audio_model_ids_json: Mapped[list[str]] = mapped_column(
        JSON, nullable=False, default=list
    )
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="queued", index=True
    )
    job_id: Mapped[str | None] = mapped_column(
        ForeignKey("jobs.id", ondelete="SET NULL"), unique=True, index=True
    )
    clip_artifact_id: Mapped[str | None] = mapped_column(
        ForeignKey("artifacts.id", ondelete="SET NULL"), index=True
    )
    candidates_json: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON, nullable=False, default=list
    )
    resolution_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    error_message: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class SessionStageSelection(Base):
    """The artifact currently chosen for a transformation stage.

    Artifact ``state`` describes the historical default path retained for
    compatibility with older clients.  This table is the explicit user-facing
    selection and may intentionally point at a historical (``stale``) artifact.
    """

    __tablename__ = "session_stage_selections"

    session_id: Mapped[str] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), primary_key=True
    )
    stage_key: Mapped[str] = mapped_column(String(80), primary_key=True)
    artifact_id: Mapped[str | None] = mapped_column(
        ForeignKey("artifacts.id", ondelete="SET NULL"), nullable=True, index=True
    )
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class Document(Base):
    __tablename__ = "documents"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    session_id: Mapped[str] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    stage: Mapped[str] = mapped_column(String(80), nullable=False)
    language: Mapped[str | None] = mapped_column(String(40))
    active_revision_id: Mapped[str | None] = mapped_column(String(36))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class DocumentRevision(Base):
    __tablename__ = "document_revisions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    document_id: Mapped[str] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE"), nullable=False, index=True
    )
    parent_revision_id: Mapped[str | None] = mapped_column(
        ForeignKey("document_revisions.id", ondelete="SET NULL"), index=True
    )
    revision_number: Mapped[int] = mapped_column(Integer, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    reviewed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    settings_hash: Mapped[str | None] = mapped_column(String(128))
    # Attribution A for review-path revisions; null for older revisions and
    # for revisions no save path attributed.
    attribution_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )

    __table_args__ = (
        UniqueConstraint("document_id", "revision_number", name="uq_document_revision"),
    )


class Segment(Base):
    __tablename__ = "segments"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    revision_id: Mapped[str] = mapped_column(
        ForeignKey("document_revisions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    node_kind: Mapped[str] = mapped_column(
        String(40), nullable=False, default="subtitle_cue"
    )
    start_ms: Mapped[int | None] = mapped_column(Integer)
    end_ms: Mapped[int | None] = mapped_column(Integer)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    speaker: Mapped[str | None] = mapped_column(String(160))
    metadata_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )

    __table_args__ = (
        UniqueConstraint("revision_id", "ordinal", name="uq_revision_segment_ordinal"),
    )


class SegmentLineage(Base):
    __tablename__ = "segment_lineage"

    parent_segment_id: Mapped[str] = mapped_column(
        ForeignKey("segments.id", ondelete="CASCADE"), primary_key=True
    )
    child_segment_id: Mapped[str] = mapped_column(
        ForeignKey("segments.id", ondelete="CASCADE"), primary_key=True, index=True
    )
    relation: Mapped[str] = mapped_column(String(40), nullable=False, default="derived")
    sequence: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class TimedWord(Base):
    __tablename__ = "timed_words"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    revision_id: Mapped[str] = mapped_column(
        ForeignKey("document_revisions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    segment_id: Mapped[str | None] = mapped_column(
        ForeignKey("segments.id", ondelete="SET NULL"), index=True
    )
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    start_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    end_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    speaker: Mapped[str | None] = mapped_column(String(160))
    confidence: Mapped[float | None] = mapped_column(Float)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )

    __table_args__ = (
        UniqueConstraint("revision_id", "ordinal", name="uq_timed_word_ordinal"),
    )


class GenerationPlan(Base):
    __tablename__ = "generation_plans"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    session_id: Mapped[str] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
        index=True,
    )
    active_revision_id: Mapped[str | None] = mapped_column(String(36))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class GenerationPlanRevision(Base):
    __tablename__ = "generation_plan_revisions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    plan_id: Mapped[str] = mapped_column(
        ForeignKey("generation_plans.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    source_revision_id: Mapped[str | None] = mapped_column(
        ForeignKey("document_revisions.id", ondelete="SET NULL"), index=True
    )
    parent_revision_id: Mapped[str | None] = mapped_column(
        ForeignKey("generation_plan_revisions.id", ondelete="SET NULL"), index=True
    )
    revision_number: Mapped[int] = mapped_column(Integer, nullable=False)
    settings_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    operation_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    content_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )

    __table_args__ = (
        UniqueConstraint(
            "plan_id", "revision_number", name="uq_generation_plan_revision"
        ),
    )


class SpeechPlanReview(Base):
    """Review metadata is separate from immutable speech-plan content."""

    __tablename__ = "speech_plan_reviews"

    revision_id: Mapped[str] = mapped_column(
        ForeignKey("generation_plan_revisions.id", ondelete="CASCADE"), primary_key=True
    )
    content_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    reviewed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class MediaEditPlan(Base):
    """The active immutable media-edit revision for one session."""

    __tablename__ = "media_edit_plans"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    session_id: Mapped[str] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
        index=True,
    )
    active_revision_id: Mapped[str | None] = mapped_column(String(36))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class MediaEditPlanRevision(Base):
    """An immutable media-edit snapshot."""

    __tablename__ = "media_edit_plan_revisions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    plan_id: Mapped[str] = mapped_column(
        ForeignKey("media_edit_plans.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    parent_revision_id: Mapped[str | None] = mapped_column(
        ForeignKey("media_edit_plan_revisions.id", ondelete="SET NULL"),
        index=True,
    )
    revision_number: Mapped[int] = mapped_column(Integer, nullable=False)
    source_media_artifact_id: Mapped[str] = mapped_column(
        ForeignKey("artifacts.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    editorial_transcript_artifact_id: Mapped[str] = mapped_column(
        ForeignKey("artifacts.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    timing_artifact_id: Mapped[str | None] = mapped_column(
        ForeignKey("artifacts.id", ondelete="SET NULL"),
        index=True,
    )
    duration_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    instructions: Mapped[str] = mapped_column(Text, nullable=False, default="")
    keep_ranges_json: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON, nullable=False, default=list
    )
    cues_json: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON, nullable=False, default=list
    )
    evidence_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    operation_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    reviewed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    content_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )

    __table_args__ = (
        UniqueConstraint(
            "plan_id", "revision_number", name="uq_media_edit_plan_revision"
        ),
    )


class GenerationRun(Base):
    __tablename__ = "generation_runs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    session_id: Mapped[str] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    plan_revision_id: Mapped[str] = mapped_column(
        ForeignKey("generation_plan_revisions.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    source_generation_run_id: Mapped[str | None] = mapped_column(
        ForeignKey("generation_runs.id", ondelete="SET NULL"), index=True
    )
    output_generation_run_id: Mapped[str | None] = mapped_column(
        ForeignKey("generation_runs.id", ondelete="CASCADE"), index=True
    )
    job_id: Mapped[str | None] = mapped_column(
        ForeignKey("jobs.id", ondelete="SET NULL"), index=True
    )
    sequence_number: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    operation: Mapped[str] = mapped_column(
        String(32), nullable=False, default="generate"
    )
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="ready", index=True
    )
    pause_requested: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )
    cancel_requested: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )
    resume_source_on_completion: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )
    settings_snapshot_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    audio_version_json: Mapped[dict[str, Any] | None] = mapped_column(
        JSON(none_as_null=True)
    )
    settings_hash: Mapped[str | None] = mapped_column(String(128))
    estimate_service: Mapped[str | None] = mapped_column(String(128))
    estimate_model: Mapped[str | None] = mapped_column(String(255))
    estimate_concurrency: Mapped[int | None] = mapped_column(Integer)
    interrupted_generation_run_id: Mapped[str | None] = mapped_column(
        String(64), index=True
    )
    settings_snapshot_hash: Mapped[str | None] = mapped_column(String(64))
    has_audio_version: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("0")
    )
    run_summary_json: Mapped[dict[str, Any] | None] = mapped_column(
        JSON(none_as_null=True)
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )

    __table_args__ = (
        UniqueConstraint(
            "session_id", "sequence_number", name="uq_generation_run_sequence"
        ),
    )


class PerformancePlan(Base):
    """Reviewable performance sidecar; adopted content is never edited in place.

    The row says what the plan is and who adopted it. Its content is the entries
    ``performance_plan_entries`` lists for it, and only ``performance_entries``
    reads or writes those two tables.
    """

    __tablename__ = "performance_plans"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    session_id: Mapped[str] = mapped_column(ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False, index=True)
    plan_revision_id: Mapped[str] = mapped_column(ForeignKey("generation_plan_revisions.id", ondelete="CASCADE"), nullable=False, index=True)
    base_signature: Mapped[str] = mapped_column(String(128), nullable=False)
    settings_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="draft", index=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    job_id: Mapped[str | None] = mapped_column(String(36))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    adopted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PerformanceBatch(Base):
    """Leased immutable input batches with idempotent, checkpointed results."""

    __tablename__ = "performance_batches"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    performance_plan_id: Mapped[str] = mapped_column(ForeignKey("performance_plans.id", ondelete="CASCADE"), nullable=False, index=True)
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    segment_ids_json: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="pending", index=True)
    lease_token: Mapped[str | None] = mapped_column(String(64))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    annotations_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    response_hash: Mapped[str | None] = mapped_column(String(128))
    usage_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    __table_args__ = (UniqueConstraint("performance_plan_id", "ordinal", name="uq_performance_batch_ordinal"),)


# A speaker plan keeps one entry per block it plans, as a revision keeps one
# list row per block it holds. An entry holds the unit the block was planned
# with and the annotation the plan has for it; a plan lists the entries it uses.
# Both are Core tables without a mapped class, like the block tables below, and
# ``performance_entries`` is the only module that names them.
#
# ``unit_json`` holds the unit without its block ID, position and spoken text:
# the last three are columns beside it, and the position is the block's own
# place in the plan's revision, so it is not stored. ``spoken_text``, the four
# structure columns, ``decision`` and ``locked`` repeat values of the unit and
# the record for SQL to compare; a unit or record read back is built from the
# JSON, never from those columns.
performance_entries_table = Table(
    "performance_entries",
    Base.metadata,
    Column("id", String(36), primary_key=True, default=new_id),
    Column(
        "session_id",
        ForeignKey("sessions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    Column(
        "block_id",
        ForeignKey("generation_segments.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    Column("spoken_text", Text),
    Column("speaker", Text),
    Column("language", Text),
    Column("node_kind", Text),
    Column("section_id", Text),
    # ``none_as_null`` writes SQL NULL for "no unit" and "no record": the JSON
    # text ``null`` would satisfy ``IS NOT NULL`` and read as a unit.
    Column("unit_json", JSON(none_as_null=True)),
    Column("annotation_json", JSON(none_as_null=True)),
    # True when the record came from anything but a batch: a person's edit, an
    # adoption that accepted the block unchanged, a carried or copied entry. A
    # batch never replaces such a record.
    Column("manual", Boolean, nullable=False, default=False),
    Column("decision", String(32)),
    Column("locked", Boolean, nullable=False, default=False),
    Column("created_at", DateTime(timezone=True), default=utcnow, nullable=False),
)

performance_plan_entries_table = Table(
    "performance_plan_entries",
    Base.metadata,
    Column(
        "plan_id",
        ForeignKey("performance_plans.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column(
        "block_id",
        ForeignKey("generation_segments.id", ondelete="CASCADE"),
        primary_key=True,
        index=True,
    ),
    Column(
        "entry_id",
        ForeignKey("performance_entries.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
)


# A block of a generation plan is stored in two parts. ``generation_segments``
# holds what the block is: its text, voice, markup and run state. It belongs to
# a plan and is shared by every revision that leaves it unchanged.
# ``generation_revision_blocks`` holds where a revision lists it: its position,
# its alignment group (which depends on the neighbours) and whether that
# revision lists it as removed. A new revision that changes one block writes one
# block row and a new list, not a copy of every block.
# Migration 0096 owns the SQLite partial expression index
# ``ix_generation_segments_plan_boundary_flags`` on ``(plan_id, id)`` WHERE
# ``json_type(speech_block_provenance_json, '$.risk_flags') = 'array' AND
# json_array_length(speech_block_provenance_json, '$.risk_flags') > 0`` so
# ``Base.metadata`` stays portable across dialects and pre-0096 tests.
generation_blocks_table = Table(
    "generation_segments",
    Base.metadata,
    Column("id", String(36), primary_key=True, default=new_id),
    Column(
        "plan_id",
        ForeignKey("generation_plans.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    Column("source_segment_ids_json", JSON, nullable=False, default=list),
    Column("speech_block_provenance_json", JSON, nullable=False, default=dict),
    Column("node_kind", String(40), nullable=False, default="paragraph"),
    Column("paragraph_break_after", Boolean, nullable=False, default=False),
    Column("speaker", String(160)),
    Column("text", Text, nullable=False),
    Column("optimized_text", Text),
    Column("speech_plan_json", JSON, nullable=False, default=dict),
    Column(
        "optimization_status",
        String(32),
        nullable=False,
        default="not_requested",
        index=True,
    ),
    Column("optimization_source_hash", String(128)),
    Column("optimization_reviewed", Boolean, nullable=False, default=False),
    Column("optimization_model", String(255)),
    Column("voice_id", ForeignKey("voices.id", ondelete="SET NULL"), index=True),
    Column("voice", String(255)),
    Column("language", String(40)),
    Column("silence_after_ms", Integer, nullable=False, default=0),
    Column("marked", Boolean, nullable=False, default=False, index=True),
    Column("status", String(32), nullable=False, default="ready", index=True),
    Column("revision", Integer, nullable=False, default=1),
    # The hash of this block's own content, kept current by the block class.
    # ``plan_blocks.block_content_hash`` defines it; a block written before the
    # column existed carries NULL and is hashed from its fields when read.
    Column("content_hash", String(64)),
    Column("created_at", DateTime(timezone=True), default=utcnow, nullable=False),
    Column("updated_at", DateTime(timezone=True), default=utcnow, nullable=False),
)

generation_revision_blocks_table = Table(
    "generation_revision_blocks",
    Base.metadata,
    Column(
        "revision_id",
        ForeignKey("generation_plan_revisions.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column(
        "block_id",
        ForeignKey("generation_segments.id", ondelete="CASCADE"),
        primary_key=True,
        index=True,
    ),
    Column("ordinal", Integer, nullable=False),
    Column("alignment_group", String(64)),
    Column("removed", Boolean, nullable=False, default=False),
    UniqueConstraint(
        "revision_id", "ordinal", name="uq_generation_revision_block_ordinal"
    ),
    Index(
        "ix_generation_revision_blocks_rev_removed_ordinal",
        "revision_id",
        "removed",
        "ordinal",
    ),
)


# A block made from other blocks (the successor of an edited block, the parts of
# a split, the result of a merge) names them here.
generation_block_parents_table = Table(
    "generation_block_parents",
    Base.metadata,
    Column(
        "block_id",
        ForeignKey("generation_segments.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column(
        "parent_id",
        ForeignKey("generation_segments.id", ondelete="CASCADE"),
        primary_key=True,
        index=True,
    ),
)


# The takes a run uses without having made them. A stale-only or
# missing-only start keeps the audio of the blocks it does not render by
# listing the take here; it used to copy the take into the run.
generation_run_takes_table = Table(
    "generation_run_takes",
    Base.metadata,
    Column(
        "run_id",
        ForeignKey("generation_runs.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    # Indexed by migration 0095_foreign_key_indexes rather than Base.metadata
    # so 0094_generation_run_takes fresh-database tests keep their exact
    # pre-0095 index set.
    Column(
        "block_id",
        ForeignKey("generation_segments.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column(
        "take_id",
        ForeignKey("audio_takes.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
)


# Per-segment rows of a v2 recast audio version. Only run_id is a foreign key
# (CASCADE on run deletion); segment_id and *_take_id are immutable historical
# strings so deleting a block or take never silently alters a pinned manifest
# or turns a missing baseline take into a NULL clear during undo checks.
generation_audio_version_segments_table = Table(
    "generation_audio_version_segments",
    Base.metadata,
    Column(
        "run_id",
        String(36),
        ForeignKey("generation_runs.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column("segment_id", String(36), primary_key=True),
    Column("is_target", Boolean, nullable=False, default=False),
    Column("target_ordinal", Integer, nullable=True),
    Column("before_take_id", String(36), nullable=True),
    Column("generated_take_id", String(36), nullable=True),
    Column("applied_take_id", String(36), nullable=True),
    Column("applied_take_revision", Integer, nullable=True),
    Index(
        "ix_generation_audio_version_segments_run_applied",
        "run_id",
        "segment_id",
        sqlite_where=text("applied_take_id IS NOT NULL"),
    ),
)


class GenerationSegment(Base):
    """A block as one revision lists it.

    The class reads and writes the join of the two tables above under the
    attribute names a block has always had, so "the blocks of revision R" is
    an ordinary query. Its identity is the pair (revision, block): a block
    that several revisions list is one object per revision, all showing the
    same content and run state. Load one by ID through ``plan_blocks``, which
    knows which listing is meant, and create or delete block rows there too.
    """

    __table__ = join(
        generation_revision_blocks_table,
        generation_blocks_table,
        generation_revision_blocks_table.c.block_id == generation_blocks_table.c.id,
    )
    __mapper_args__ = {
        "primary_key": [
            generation_revision_blocks_table.c.revision_id,
            generation_revision_blocks_table.c.block_id,
        ]
    }

    id: Mapped[str] = column_property(
        generation_blocks_table.c.id, generation_revision_blocks_table.c.block_id
    )
    plan_id: Mapped[str] = column_property(generation_blocks_table.c.plan_id)
    plan_revision_id: Mapped[str] = column_property(
        generation_revision_blocks_table.c.revision_id
    )
    ordinal: Mapped[int] = column_property(generation_revision_blocks_table.c.ordinal)
    source_segment_ids_json: Mapped[list[str | int]] = column_property(
        generation_blocks_table.c.source_segment_ids_json
    )
    speech_block_provenance_json: Mapped[dict[str, Any]] = column_property(
        generation_blocks_table.c.speech_block_provenance_json
    )
    alignment_group: Mapped[str | None] = column_property(
        generation_revision_blocks_table.c.alignment_group
    )
    node_kind: Mapped[str] = column_property(generation_blocks_table.c.node_kind)
    paragraph_break_after: Mapped[bool] = column_property(
        generation_blocks_table.c.paragraph_break_after
    )
    speaker: Mapped[str | None] = column_property(generation_blocks_table.c.speaker)
    text: Mapped[str] = column_property(generation_blocks_table.c.text)
    optimized_text: Mapped[str | None] = column_property(
        generation_blocks_table.c.optimized_text
    )
    speech_plan_json: Mapped[dict[str, Any]] = column_property(
        generation_blocks_table.c.speech_plan_json
    )
    optimization_status: Mapped[str] = column_property(
        generation_blocks_table.c.optimization_status
    )
    optimization_source_hash: Mapped[str | None] = column_property(
        generation_blocks_table.c.optimization_source_hash
    )
    optimization_reviewed: Mapped[bool] = column_property(
        generation_blocks_table.c.optimization_reviewed
    )
    optimization_model: Mapped[str | None] = column_property(
        generation_blocks_table.c.optimization_model
    )
    voice_id: Mapped[str | None] = column_property(generation_blocks_table.c.voice_id)
    voice: Mapped[str | None] = column_property(generation_blocks_table.c.voice)
    language: Mapped[str | None] = column_property(generation_blocks_table.c.language)
    silence_after_ms: Mapped[int] = column_property(
        generation_blocks_table.c.silence_after_ms
    )
    marked: Mapped[bool] = column_property(generation_blocks_table.c.marked)
    removed: Mapped[bool] = column_property(generation_revision_blocks_table.c.removed)
    status: Mapped[str] = column_property(generation_blocks_table.c.status)
    revision: Mapped[int] = column_property(generation_blocks_table.c.revision)
    content_hash: Mapped[str | None] = column_property(
        generation_blocks_table.c.content_hash
    )
    created_at: Mapped[datetime] = column_property(generation_blocks_table.c.created_at)
    updated_at: Mapped[datetime] = column_property(generation_blocks_table.c.updated_at)


@event.listens_for(GenerationSegment, "before_insert")
def _block_takes_the_plan_of_its_revision(_mapper, connection, target) -> None:
    """Fill ``plan_id`` for a block built with only its revision.

    The plan follows from the revision, so code that builds a block by hand
    need not repeat it. Writers of many blocks pass it and skip this lookup.
    """

    if target.plan_id is None:
        target.plan_id = connection.scalar(
            select(GenerationPlanRevision.plan_id).where(
                GenerationPlanRevision.id == target.plan_revision_id
            )
        )


class GenerationSegmentRevision(Base):
    __tablename__ = "generation_segment_revisions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    generation_segment_id: Mapped[str] = mapped_column(
        ForeignKey("generation_segments.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    ordinal: Mapped[int | None] = mapped_column(Integer)
    source_segment_ids_json: Mapped[list[str | int]] = mapped_column(
        JSON, nullable=False, default=list
    )
    speech_block_provenance_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    alignment_group: Mapped[str | None] = mapped_column(String(64))
    node_kind: Mapped[str] = mapped_column(
        String(40), nullable=False, default="paragraph"
    )
    paragraph_break_after: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )
    speaker: Mapped[str | None] = mapped_column(String(160))
    text: Mapped[str] = mapped_column(Text, nullable=False)
    optimized_text: Mapped[str | None] = mapped_column(Text)
    speech_plan_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    optimization_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="not_requested"
    )
    optimization_reviewed: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )
    marked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    removed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    voice_id: Mapped[str | None] = mapped_column(String(36))
    voice: Mapped[str | None] = mapped_column(String(255))
    language: Mapped[str | None] = mapped_column(String(40))
    silence_after_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class AudioTake(Base):
    __tablename__ = "audio_takes"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    generation_segment_id: Mapped[str] = mapped_column(
        ForeignKey("generation_segments.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    generation_run_id: Mapped[str | None] = mapped_column(
        ForeignKey("generation_runs.id", ondelete="CASCADE"), index=True
    )
    artifact_id: Mapped[str | None] = mapped_column(
        ForeignKey("artifacts.id", ondelete="SET NULL"), index=True
    )
    parent_take_id: Mapped[str | None] = mapped_column(
        ForeignKey("audio_takes.id", ondelete="SET NULL"), index=True
    )
    kind: Mapped[str] = mapped_column(String(32), nullable=False, default="tts")
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="queued", index=True
    )
    settings_hash: Mapped[str | None] = mapped_column(String(128))
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class OutputAssembly(Base):
    __tablename__ = "output_assemblies"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    session_id: Mapped[str] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    generation_run_id: Mapped[str | None] = mapped_column(
        ForeignKey("generation_runs.id", ondelete="SET NULL"), index=True
    )
    job_id: Mapped[str | None] = mapped_column(
        ForeignKey("jobs.id", ondelete="SET NULL"), index=True
    )
    artifact_id: Mapped[str | None] = mapped_column(
        ForeignKey("artifacts.id", ondelete="SET NULL"), index=True
    )
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="queued")
    settings_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    settings_hash: Mapped[str | None] = mapped_column(String(128))
    error_message: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class ResourceClaim(Base):
    __tablename__ = "resource_claims"

    resource_key: Mapped[str] = mapped_column(String(160), primary_key=True)
    job_id: Mapped[str] = mapped_column(
        ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    lease_owner: Mapped[str] = mapped_column(String(120), nullable=False, index=True)
    lease_generation: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class UploadSessionRecord(Base):
    __tablename__ = "upload_sessions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    session_id: Mapped[str | None] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), index=True
    )
    workspace_id: Mapped[str] = mapped_column(
        ForeignKey(
            "workspaces.id",
            ondelete="RESTRICT",
            name="fk_upload_sessions_workspace_id_workspaces",
        ),
        index=True,
        nullable=False,
    )
    project_id: Mapped[str | None] = mapped_column(
        ForeignKey(
            "projects.id",
            ondelete="RESTRICT",
            name="fk_upload_sessions_project_id_projects",
        ),
        index=True,
    )
    attach_to_session: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="1"
    )
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    mime_type: Mapped[str | None] = mapped_column(String(160))
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    chunk_size: Mapped[int] = mapped_column(Integer, nullable=False)
    chunk_count: Mapped[int] = mapped_column(Integer, nullable=False)
    received_json: Mapped[dict[str, str]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    expected_hash: Mapped[str | None] = mapped_column(String(128))
    temporary_relative_path: Mapped[str] = mapped_column(Text, nullable=False)
    state: Mapped[str] = mapped_column(
        String(32), nullable=False, default="open", index=True
    )
    result_json: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )


class AgentRun(Base):
    __tablename__ = "agent_runs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    kind: Mapped[str] = mapped_column(
        String(80), nullable=False, default="source_cleaning", index=True
    )
    session_id: Mapped[str] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    source_artifact_id: Mapped[str | None] = mapped_column(
        ForeignKey("artifacts.id", ondelete="SET NULL"), index=True
    )
    result_artifact_id: Mapped[str | None] = mapped_column(
        ForeignKey("artifacts.id", ondelete="SET NULL"), index=True
    )
    job_id: Mapped[str | None] = mapped_column(
        ForeignKey("jobs.id", ondelete="SET NULL"), index=True
    )
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="ready", index=True
    )
    source_content_hash: Mapped[str | None] = mapped_column(String(128), index=True)
    settings_hash: Mapped[str | None] = mapped_column(String(128), index=True)
    checkpoint_revision: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error_message: Mapped[str | None] = mapped_column(Text)
    settings_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class DispatchRun(Base):
    """A passive, externally processed subtitle correction/translation run."""

    __tablename__ = "dispatch_runs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    session_id: Mapped[str] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    kind: Mapped[str] = mapped_column(String(24), nullable=False, index=True)
    output_role: Mapped[str] = mapped_column(String(120), nullable=False)
    source_artifact_id: Mapped[str] = mapped_column(
        ForeignKey("artifacts.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    source_revision_id: Mapped[str] = mapped_column(
        ForeignKey("document_revisions.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    source_state: Mapped[str] = mapped_column(
        String(24), nullable=False, default="current"
    )
    source_content_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    source_language: Mapped[str] = mapped_column(
        String(40), nullable=False, default="auto"
    )
    target_language: Mapped[str | None] = mapped_column(String(40))
    settings_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    selection_snapshot_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    input_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    output_head_artifact_id: Mapped[str | None] = mapped_column(
        ForeignKey("artifacts.id", ondelete="SET NULL"), index=True
    )
    result_artifact_id: Mapped[str | None] = mapped_column(
        ForeignKey("artifacts.id", ondelete="SET NULL"), index=True
    )
    result_revision_id: Mapped[str | None] = mapped_column(
        ForeignKey("document_revisions.id", ondelete="SET NULL"), index=True
    )
    glossary_json: Mapped[dict[str, str]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    status: Mapped[str] = mapped_column(
        String(24), nullable=False, default="ready", index=True
    )
    batch_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    completed_batch_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0
    )
    error_code: Mapped[str | None] = mapped_column(String(120))
    error_message: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False, index=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False, index=True
    )


class DispatchBatch(Base):
    """An immutable semantic subtitle block and its externally supplied result."""

    __tablename__ = "dispatch_batches"
    __table_args__ = (
        UniqueConstraint(
            "dispatch_run_id", "ordinal", name="uq_dispatch_batch_ordinal"
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    dispatch_run_id: Mapped[str] = mapped_column(
        ForeignKey("dispatch_runs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    input_json: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON, nullable=False, default=list
    )
    input_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(
        String(24), nullable=False, default="ready", index=True
    )
    lease_token: Mapped[str | None] = mapped_column(String(160))
    claim_key: Mapped[str | None] = mapped_column(String(200))
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), index=True
    )
    normalized_output_json: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON)
    output_hash: Mapped[str | None] = mapped_column(String(64))
    submission_key: Mapped[str | None] = mapped_column(String(200))
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class SourceCleaningDispatchRun(Base):
    """A passive, externally reviewed PDF/EPUB source-cleaning run."""

    __tablename__ = "source_cleaning_dispatch_runs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    session_id: Mapped[str] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    job_id: Mapped[str | None] = mapped_column(
        ForeignKey("jobs.id", ondelete="SET NULL"), index=True
    )
    source_artifact_id: Mapped[str] = mapped_column(
        ForeignKey("artifacts.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    source_state: Mapped[str] = mapped_column(
        String(24), nullable=False, default="current"
    )
    source_content_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    source_format: Mapped[str] = mapped_column(String(16), nullable=False)
    settings_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    selection_snapshot_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    input_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    output_head_artifact_id: Mapped[str | None] = mapped_column(
        ForeignKey("artifacts.id", ondelete="SET NULL"), index=True
    )
    baseline_artifact_id: Mapped[str | None] = mapped_column(
        ForeignKey("artifacts.id", ondelete="SET NULL"), index=True
    )
    index_artifact_id: Mapped[str | None] = mapped_column(
        ForeignKey("artifacts.id", ondelete="SET NULL"), index=True
    )
    result_artifact_id: Mapped[str | None] = mapped_column(
        ForeignKey("artifacts.id", ondelete="SET NULL"), index=True
    )
    status: Mapped[str] = mapped_column(
        String(24), nullable=False, default="preparing", index=True
    )
    batch_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    completed_batch_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0
    )
    accepted_operation_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0
    )
    rejected_proposal_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0
    )
    validation_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    error_code: Mapped[str | None] = mapped_column(String(120))
    error_message: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False, index=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False, index=True
    )


class SourceCleaningDispatchBatch(Base):
    """One durable, lease-scoped source-cleaning editorial phase."""

    __tablename__ = "source_cleaning_dispatch_batches"
    __table_args__ = (
        UniqueConstraint(
            "dispatch_run_id",
            "ordinal",
            name="uq_source_cleaning_dispatch_batch_ordinal",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    dispatch_run_id: Mapped[str] = mapped_column(
        ForeignKey("source_cleaning_dispatch_runs.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    phase: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    input_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    input_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(
        String(24), nullable=False, default="ready", index=True
    )
    lease_token: Mapped[str | None] = mapped_column(String(160))
    claim_key: Mapped[str | None] = mapped_column(String(200))
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), index=True
    )
    normalized_output_json: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    output_hash: Mapped[str | None] = mapped_column(String(64))
    submission_key: Mapped[str | None] = mapped_column(String(200))
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class SpeechOptimizationDispatchRun(Base):
    """A provider-free, externally processed speech-text optimisation run."""

    __tablename__ = "speech_optimization_dispatch_runs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    session_id: Mapped[str] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    source_artifact_id: Mapped[str] = mapped_column(
        ForeignKey("artifacts.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    source_state: Mapped[str] = mapped_column(
        String(24), nullable=False, default="current"
    )
    source_content_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    source_format: Mapped[str] = mapped_column(String(16), nullable=False)
    language: Mapped[str] = mapped_column(String(40), nullable=False, default="auto")
    voice_language: Mapped[str | None] = mapped_column(String(40))
    tts_service: Mapped[str | None] = mapped_column(String(80))
    settings_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    selection_snapshot_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    input_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    output_head_artifact_id: Mapped[str | None] = mapped_column(
        ForeignKey("artifacts.id", ondelete="SET NULL"), index=True
    )
    result_artifact_id: Mapped[str | None] = mapped_column(
        ForeignKey("artifacts.id", ondelete="SET NULL"), index=True
    )
    result_revision_id: Mapped[str | None] = mapped_column(
        ForeignKey("document_revisions.id", ondelete="SET NULL"), index=True
    )
    status: Mapped[str] = mapped_column(
        String(24), nullable=False, default="ready", index=True
    )
    batch_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    completed_batch_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0
    )
    error_code: Mapped[str | None] = mapped_column(String(120))
    error_message: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False, index=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False, index=True
    )


class SpeechOptimizationDispatchBatch(Base):
    """One durable, lease-scoped batch of immutable speech-text units."""

    __tablename__ = "speech_optimization_dispatch_batches"
    __table_args__ = (
        UniqueConstraint(
            "dispatch_run_id",
            "ordinal",
            name="uq_speech_optimization_dispatch_batch_ordinal",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    dispatch_run_id: Mapped[str] = mapped_column(
        ForeignKey("speech_optimization_dispatch_runs.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    input_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    input_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(
        String(24), nullable=False, default="ready", index=True
    )
    lease_token: Mapped[str | None] = mapped_column(String(160))
    claim_key: Mapped[str | None] = mapped_column(String(200))
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), index=True
    )
    normalized_output_json: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON)
    output_hash: Mapped[str | None] = mapped_column(String(64))
    submission_key: Mapped[str | None] = mapped_column(String(200))
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class MediaEditDispatchRun(Base):
    """A provider-free, whole-recording passive media-edit run."""

    __tablename__ = "media_edit_dispatch_runs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    session_id: Mapped[str] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    source_revision_id: Mapped[str] = mapped_column(
        ForeignKey("media_edit_plan_revisions.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    source_revision_number: Mapped[int] = mapped_column(Integer, nullable=False)
    source_content_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    instructions: Mapped[str] = mapped_column(Text, nullable=False, default="")
    settings_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    input_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(
        String(24), nullable=False, default="ready", index=True
    )
    batch_count: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    completed_batch_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0
    )
    result_revision_id: Mapped[str | None] = mapped_column(
        ForeignKey("media_edit_plan_revisions.id", ondelete="SET NULL"), index=True
    )
    error_code: Mapped[str | None] = mapped_column(String(120))
    error_message: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False, index=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False, index=True
    )


class MediaEditDispatchBatch(Base):
    """The immutable whole-recording cue packet and accepted cut proposal."""

    __tablename__ = "media_edit_dispatch_batches"
    __table_args__ = (
        UniqueConstraint(
            "dispatch_run_id",
            "ordinal",
            name="uq_media_edit_dispatch_batch_ordinal",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    dispatch_run_id: Mapped[str] = mapped_column(
        ForeignKey("media_edit_dispatch_runs.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    input_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    input_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(
        String(24), nullable=False, default="ready", index=True
    )
    lease_token: Mapped[str | None] = mapped_column(String(160))
    claim_key: Mapped[str | None] = mapped_column(String(200))
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), index=True
    )
    normalized_output_json: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    output_hash: Mapped[str | None] = mapped_column(String(64))
    submission_key: Mapped[str | None] = mapped_column(String(200))
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class AgentStep(Base):
    __tablename__ = "agent_steps"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    agent_run_id: Mapped[str] = mapped_column(
        ForeignKey("agent_runs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    unit_key: Mapped[str | None] = mapped_column(String(160))
    input_hash: Mapped[str | None] = mapped_column(String(128))
    phase: Mapped[str] = mapped_column(String(80), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="completed")
    summary: Mapped[str | None] = mapped_column(Text)
    input_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    output_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    cost_usd: Mapped[float | None] = mapped_column(Float)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )

    __table_args__ = (
        UniqueConstraint("agent_run_id", "ordinal", name="uq_agent_step_ordinal"),
        UniqueConstraint("agent_run_id", "unit_key", name="uq_agent_step_unit_key"),
    )


class KnowledgeLedger(Base):
    """Versioned, session-scoped research or terminology knowledge."""

    __tablename__ = "knowledge_ledgers"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    session_id: Mapped[str] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    source_language: Mapped[str] = mapped_column(
        String(40), nullable=False, default="auto"
    )
    target_language: Mapped[str] = mapped_column(String(40), nullable=False, default="")
    payload_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )

    __table_args__ = (
        UniqueConstraint(
            "session_id",
            "kind",
            "source_language",
            "target_language",
            name="uq_knowledge_ledger_scope",
        ),
    )


class ResearchCacheEntry(Base):
    """Credential-free persistent cache for bounded web-research tool results."""

    __tablename__ = "research_cache_entries"

    cache_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(
        ForeignKey(
            "workspaces.id",
            ondelete="RESTRICT",
            name="fk_research_cache_entries_workspace_id_workspaces",
        ),
        index=True,
        nullable=False,
    )
    project_id: Mapped[str | None] = mapped_column(
        ForeignKey(
            "projects.id",
            ondelete="CASCADE",
            name="fk_research_cache_entries_project_id_projects",
        ),
        index=True,
    )
    provider: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    operation: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    request_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    response_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )


class PronunciationEntry(Base):
    """Reviewed or proposed pronunciation reusable by speech-plan compilation."""

    __tablename__ = "pronunciation_entries"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    workspace_id: Mapped[str] = mapped_column(
        ForeignKey(
            "workspaces.id",
            ondelete="RESTRICT",
            name="fk_pronunciation_entries_workspace_id_workspaces",
        ),
        index=True,
        nullable=False,
    )
    project_id: Mapped[str | None] = mapped_column(
        ForeignKey(
            "projects.id",
            ondelete="CASCADE",
            name="fk_pronunciation_entries_project_id_projects",
        ),
        index=True,
    )
    scope: Mapped[str] = mapped_column(
        String(16), nullable=False, default="global", index=True
    )
    session_id: Mapped[str | None] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"),
        index=True,
    )
    source_form: Mapped[str] = mapped_column(Text, nullable=False)
    normalized_form: Mapped[str] = mapped_column(
        String(512), nullable=False, index=True
    )
    language: Mapped[str] = mapped_column(
        String(40), nullable=False, default="und", index=True
    )
    phonetic: Mapped[str] = mapped_column(Text, nullable=False)
    alphabet: Mapped[str] = mapped_column(
        String(32), nullable=False, default="respelling"
    )
    backend: Mapped[str] = mapped_column(
        String(80), nullable=False, default="*", index=True
    )
    status: Mapped[str] = mapped_column(
        String(24), nullable=False, default="reviewed", index=True
    )
    source: Mapped[str] = mapped_column(String(40), nullable=False, default="manual")
    notes: Mapped[str | None] = mapped_column(Text)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )

    __table_args__ = (
        UniqueConstraint(
            "scope",
            "session_id",
            "normalized_form",
            "language",
            "backend",
            name="uq_pronunciation_entry_identity",
        ),
        Index(
            "uq_pronunciation_entries_workspace_global",
            "workspace_id",
            "normalized_form",
            "language",
            "backend",
            unique=True,
            sqlite_where=text("scope = 'global' AND session_id IS NULL"),
        ),
    )


class Voice(Base):
    __tablename__ = "voices"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    workspace_id: Mapped[str] = mapped_column(
        ForeignKey(
            "workspaces.id",
            ondelete="RESTRICT",
            name="fk_voices_workspace_id_workspaces",
        ),
        index=True,
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    language: Mapped[str | None] = mapped_column(String(40))
    description: Mapped[str | None] = mapped_column(Text)
    rvc_model_ref: Mapped[str | None] = mapped_column(String(255))
    metadata_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )

    __table_args__ = (
        UniqueConstraint("workspace_id", "name", name="uq_voices_workspace_name"),
    )


class VoiceSample(Base):
    __tablename__ = "voice_samples"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    workspace_id: Mapped[str] = mapped_column(
        ForeignKey(
            "workspaces.id",
            ondelete="RESTRICT",
            name="fk_voice_samples_workspace_id_workspaces",
        ),
        index=True,
        nullable=False,
    )
    voice_id: Mapped[str] = mapped_column(
        ForeignKey("voices.id", ondelete="CASCADE"), nullable=False, index=True
    )
    artifact_id: Mapped[str] = mapped_column(
        ForeignKey("artifacts.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    transcript: Mapped[str | None] = mapped_column(Text)
    transcript_language: Mapped[str | None] = mapped_column(String(40))
    transcript_reviewed: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class TrainingRun(Base):
    __tablename__ = "training_runs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    workspace_id: Mapped[str] = mapped_column(
        ForeignKey(
            "workspaces.id",
            ondelete="RESTRICT",
            name="fk_training_runs_workspace_id_workspaces",
        ),
        index=True,
        nullable=False,
    )
    kind: Mapped[str] = mapped_column(String(48), nullable=False, default="xtts")
    voice_id: Mapped[str | None] = mapped_column(
        ForeignKey("voices.id", ondelete="SET NULL"), index=True
    )
    job_id: Mapped[str | None] = mapped_column(
        ForeignKey("jobs.id", ondelete="SET NULL"), unique=True
    )
    source_artifact_id: Mapped[str | None] = mapped_column(
        ForeignKey("artifacts.id", ondelete="SET NULL"), index=True
    )
    # Indexed by migration 0095_foreign_key_indexes rather than Base.metadata
    # because 0004_output_assembly_jobs drops this column via batch_alter_table
    # without dropping an index first.
    source_text_artifact_id: Mapped[str | None] = mapped_column(
        ForeignKey("artifacts.id", ondelete="SET NULL")
    )
    output_artifact_id: Mapped[str | None] = mapped_column(
        ForeignKey("artifacts.id", ondelete="SET NULL"), index=True
    )
    model_name: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="queued", index=True
    )
    settings_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    error_message: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )

    __table_args__ = (
        Index(
            "ix_training_runs_workspace_created_at_id",
            "workspace_id",
            "created_at",
            "id",
        ),
    )


class UsageEvent(Base):
    __tablename__ = "usage_events"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    workspace_id: Mapped[str] = mapped_column(
        ForeignKey(
            "workspaces.id",
            ondelete="RESTRICT",
            name="fk_usage_events_workspace_id_workspaces",
        ),
        index=True,
        nullable=False,
    )
    project_id: Mapped[str | None] = mapped_column(
        ForeignKey(
            "projects.id",
            ondelete="RESTRICT",
            name="fk_usage_events_project_id_projects",
        ),
        index=True,
    )
    session_id: Mapped[str | None] = mapped_column(
        ForeignKey("sessions.id", ondelete="SET NULL"), index=True
    )
    workflow_run_id: Mapped[str | None] = mapped_column(
        ForeignKey("workflow_runs.id", ondelete="SET NULL"), index=True
    )
    job_id: Mapped[str | None] = mapped_column(
        ForeignKey("jobs.id", ondelete="SET NULL"), index=True
    )
    artifact_id: Mapped[str | None] = mapped_column(
        ForeignKey("artifacts.id", ondelete="SET NULL"), index=True
    )
    generation_run_id: Mapped[str | None] = mapped_column(
        ForeignKey("generation_runs.id", ondelete="SET NULL"), index=True
    )
    agent_run_id: Mapped[str | None] = mapped_column(
        ForeignKey("agent_runs.id", ondelete="SET NULL"), index=True
    )
    request_key: Mapped[str | None] = mapped_column(String(200))
    stage: Mapped[str | None] = mapped_column(String(80))
    provider_key: Mapped[str] = mapped_column(String(80), nullable=False)
    model_id: Mapped[str] = mapped_column(String(255), nullable=False)
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cached_input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cost_usd: Mapped[float | None] = mapped_column(Float)
    cost_source: Mapped[str | None] = mapped_column(String(40))
    raw_usage_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False, index=True
    )

    __table_args__ = (
        UniqueConstraint(
            "agent_run_id",
            "request_key",
            name="uq_usage_event_agent_request",
        ),
    )


class ExportRecord(Base):
    __tablename__ = "exports"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    session_id: Mapped[str] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    job_id: Mapped[str | None] = mapped_column(
        ForeignKey("jobs.id", ondelete="SET NULL"), index=True
    )
    artifact_id: Mapped[str | None] = mapped_column(
        ForeignKey("artifacts.id", ondelete="SET NULL"), index=True
    )
    options_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="pending")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class OwnerAccount(Base):
    __tablename__ = "owner_account"

    singleton_id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    password_hash: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class AutomationClient(Base):
    __tablename__ = "automation_clients"
    __table_args__ = (
        CheckConstraint(
            "(user_id IS NULL AND user_auth_revision IS NULL) OR "
            "(user_id IS NOT NULL AND user_auth_revision IS NOT NULL "
            "AND user_auth_revision >= 1)",
            name="ck_automation_clients_user_auth_pair",
        ),
        Index("ix_automation_clients_user_id", "user_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    subject: Mapped[str] = mapped_column(String(200), nullable=False, unique=True)
    redirect_uris_json: Mapped[list[str]] = mapped_column(
        JSON, nullable=False, default=list
    )
    allowed_scopes_json: Mapped[list[str]] = mapped_column(
        JSON, nullable=False, default=list
    )
    target_instance_id: Mapped[str] = mapped_column(String(36), nullable=False)
    canonical_origin: Mapped[str] = mapped_column(Text, nullable=False)
    created_by: Mapped[str] = mapped_column(String(200), nullable=False)
    user_id: Mapped[str | None] = mapped_column(
        ForeignKey(
            "users.id",
            ondelete="RESTRICT",
            name="fk_automation_clients_user_id_users",
        )
    )
    user_auth_revision: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), index=True
    )


class AutomationEnrollmentGrant(Base):
    __tablename__ = "automation_enrollment_grants"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    client_id: Mapped[str] = mapped_column(
        ForeignKey("automation_clients.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    code_hash: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    code_prefix: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    redirect_uri: Mapped[str | None] = mapped_column(Text)
    scopes_json: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    code_challenge: Mapped[str] = mapped_column(String(128), nullable=False)
    code_challenge_method: Mapped[str] = mapped_column(
        String(16), nullable=False, default="S256"
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )
    token_expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class ApiToken(Base):
    __tablename__ = "api_tokens"
    __table_args__ = (
        CheckConstraint(
            "(user_id IS NULL AND user_auth_revision IS NULL) OR "
            "(user_id IS NOT NULL AND user_auth_revision IS NOT NULL "
            "AND user_auth_revision >= 1)",
            name="ck_api_tokens_user_auth_pair",
        ),
        Index("ix_api_tokens_user_id", "user_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    label: Mapped[str] = mapped_column(String(160), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    token_prefix: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    subject: Mapped[str | None] = mapped_column(String(200), index=True)
    scopes_json: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), index=True
    )
    principal_kind: Mapped[str] = mapped_column(
        String(40), nullable=False, default="api_token"
    )
    created_by: Mapped[str | None] = mapped_column(String(200))
    user_id: Mapped[str | None] = mapped_column(
        ForeignKey(
            "users.id",
            ondelete="RESTRICT",
            name="fk_api_tokens_user_id_users",
        )
    )
    user_auth_revision: Mapped[int | None] = mapped_column(Integer)
    client_id: Mapped[str | None] = mapped_column(
        ForeignKey("automation_clients.id", ondelete="SET NULL"),
        index=True,
    )
    target_instance_id: Mapped[str | None] = mapped_column(String(36))
    canonical_origin: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AuditEvent(Base):
    __tablename__ = "audit_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    request_id: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    traceparent: Mapped[str | None] = mapped_column(String(80))
    principal_subject: Mapped[str] = mapped_column(
        String(200), nullable=False, index=True
    )
    principal_kind: Mapped[str] = mapped_column(String(40), nullable=False)
    scopes_json: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    action: Mapped[str] = mapped_column(String(160), nullable=False, index=True)
    method: Mapped[str] = mapped_column(String(12), nullable=False)
    path: Mapped[str] = mapped_column(String(500), nullable=False)
    idempotency_key: Mapped[str | None] = mapped_column(String(200), index=True)
    plan_id: Mapped[str | None] = mapped_column(String(120), index=True)
    plan_digest: Mapped[str | None] = mapped_column(String(128))
    resource_kind: Mapped[str | None] = mapped_column(String(80))
    resource_id: Mapped[str | None] = mapped_column(String(160), index=True)
    outcome: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    status_code: Mapped[int] = mapped_column(Integer, nullable=False)
    duration_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False, index=True
    )


class ApiIdempotency(Base):
    __tablename__ = "api_idempotency"
    __table_args__ = (
        UniqueConstraint(
            "principal_subject",
            "operation_id",
            "idempotency_key",
            name="uq_api_idempotency_principal_operation_key",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    principal_subject: Mapped[str] = mapped_column(String(200), nullable=False)
    operation_id: Mapped[str] = mapped_column(String(160), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(200), nullable=False)
    request_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    state: Mapped[str] = mapped_column(
        String(24), nullable=False, default="in_progress"
    )
    status_code: Mapped[int | None] = mapped_column(Integer)
    response_json: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    resource_kind: Mapped[str | None] = mapped_column(String(80))
    resource_id: Mapped[str | None] = mapped_column(String(160), index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )


class WorkflowExecutionPlan(Base):
    __tablename__ = "workflow_execution_plans"

    id: Mapped[str] = mapped_column(
        String(36),
        primary_key=True,
        default=new_id,
    )
    session_id: Mapped[str] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    principal_subject: Mapped[str] = mapped_column(
        String(200),
        nullable=False,
        index=True,
    )
    target_instance_id: Mapped[str] = mapped_column(
        String(36),
        nullable=False,
    )
    plan_digest: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        index=True,
    )
    plan_json: Mapped[dict[str, Any]] = mapped_column(
        JSON,
        nullable=False,
    )
    state_fingerprint: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
    )
    required_confirmations_json: Mapped[list[str]] = mapped_column(
        JSON,
        nullable=False,
        default=list,
    )
    resulting_job_id: Mapped[str | None] = mapped_column(
        ForeignKey("jobs.id", ondelete="SET NULL"),
        index=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
        nullable=False,
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        index=True,
    )
    consumed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        index=True,
    )


class CapabilitySnapshot(Base):
    __tablename__ = "capability_snapshots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    payload_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False, index=True
    )


class VoiceCollection(Base):
    __tablename__ = "voice_collections"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    workspace_id: Mapped[str] = mapped_column(
        ForeignKey(
            "workspaces.id",
            ondelete="RESTRICT",
            name="fk_voice_collections_workspace_id_workspaces",
        ),
        index=True,
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )

    __table_args__ = (
        UniqueConstraint(
            "workspace_id", "name", name="uq_voice_collections_workspace_name"
        ),
    )


class VoiceCollectionMember(Base):
    __tablename__ = "voice_collection_members"

    workspace_id: Mapped[str] = mapped_column(
        ForeignKey(
            "workspaces.id",
            ondelete="RESTRICT",
            name="fk_voice_collection_members_workspace_id_workspaces",
        ),
        index=True,
        nullable=False,
    )
    collection_id: Mapped[str] = mapped_column(
        ForeignKey("voice_collections.id", ondelete="CASCADE"), primary_key=True
    )
    voice_key: Mapped[str] = mapped_column(String(1024), primary_key=True)
    voice_ref_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    managed_voice_id: Mapped[str | None] = mapped_column(
        ForeignKey("voices.id", ondelete="CASCADE"), index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class VoiceCatalogOverride(Base):
    __tablename__ = "voice_catalog_overrides"

    workspace_id: Mapped[str] = mapped_column(
        ForeignKey(
            "workspaces.id",
            ondelete="RESTRICT",
            name="fk_voice_catalog_overrides_workspace_id_workspaces",
        ),
        primary_key=True,
    )
    voice_key: Mapped[str] = mapped_column(String(1024), primary_key=True)
    voice_ref_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    name: Mapped[str | None] = mapped_column(String(255))
    description: Mapped[str | None] = mapped_column(Text)
    voice_category: Mapped[str | None] = mapped_column(String(20))
    profile_json: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


Index(
    "idx_segments_revision_timing",
    Segment.revision_id,
    Segment.start_ms,
    Segment.end_ms,
)
Index(
    "idx_jobs_session_kind_created",
    Job.session_id,
    Job.kind,
    Job.created_at.desc(),
    Job.id.desc(),
)
Index(
    "idx_jobs_status_created",
    Job.status,
    Job.created_at,
    Job.id,
)
Index(
    "idx_artifacts_session_role_created",
    Artifact.session_id,
    Artifact.role,
    Artifact.created_at.desc(),
    Artifact.id.desc(),
)
Index(
    "idx_artifact_edges_child_parent",
    ArtifactEdge.child_artifact_id,
    ArtifactEdge.parent_artifact_id,
)
Index(
    "idx_audio_takes_active_status_segment_created",
    AudioTake.is_active,
    AudioTake.status,
    AudioTake.generation_segment_id,
    AudioTake.created_at.desc(),
    AudioTake.id.desc(),
)
Index(
    "idx_session_sources_current_updated",
    SessionSource.session_id,
    SessionSource.is_current.desc(),
    SessionSource.updated_at.desc(),
    SessionSource.id,
)
Index(
    "idx_usage_events_session_stage_created",
    UsageEvent.session_id,
    UsageEvent.stage,
    UsageEvent.created_at.desc(),
    UsageEvent.id.desc(),
)
Index(
    "idx_output_assemblies_session_created",
    OutputAssembly.session_id,
    OutputAssembly.created_at.desc(),
    OutputAssembly.id.desc(),
)


class SoundItem(Base):
    """A reusable, session-independent sound-library entry."""

    __tablename__ = "sound_items"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    workspace_id: Mapped[str] = mapped_column(
        ForeignKey(
            "workspaces.id",
            ondelete="RESTRICT",
            name="fk_sound_items_workspace_id_workspaces",
        ),
        index=True,
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    tags_json: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    archived: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    preferred_variant_id: Mapped[str | None] = mapped_column(
        ForeignKey("sound_variants.id", ondelete="RESTRICT"), index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )

    __table_args__ = (
        Index("ix_sound_items_archived_created_at_id", "archived", "created_at", "id"),
        Index(
            "ix_sound_items_workspace_archived_created_at_id",
            "workspace_id",
            "archived",
            "created_at",
            "id",
        ),
    )


class SoundVariant(Base):
    """An immutable generated or imported audio candidate."""

    __tablename__ = "sound_variants"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    workspace_id: Mapped[str] = mapped_column(
        ForeignKey(
            "workspaces.id",
            ondelete="RESTRICT",
            name="fk_sound_variants_workspace_id_workspaces",
        ),
        index=True,
        nullable=False,
    )
    item_id: Mapped[str | None] = mapped_column(
        ForeignKey("sound_items.id", ondelete="RESTRICT")
    )
    job_id: Mapped[str | None] = mapped_column(
        ForeignKey("jobs.id", ondelete="RESTRICT"), index=True
    )
    artifact_id: Mapped[str | None] = mapped_column(
        ForeignKey("artifacts.id", ondelete="RESTRICT"), index=True
    )
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="queued")
    fingerprint: Mapped[str | None] = mapped_column(String(64))
    provenance_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    sample_rate: Mapped[int | None] = mapped_column(Integer)
    channels: Mapped[int | None] = mapped_column(Integer)
    frame_count: Mapped[int | None] = mapped_column(Integer)
    duration_seconds: Mapped[float | None] = mapped_column(Float)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )

    __table_args__ = (
        Index("ix_sound_variants_item_created_at_id", "item_id", "created_at", "id"),
        Index("ix_sound_variants_fingerprint_state", "fingerprint", "state"),
        Index(
            "ix_sound_variants_workspace_fingerprint_state",
            "workspace_id",
            "fingerprint",
            "state",
        ),
        Index(
            "ix_sound_variants_workspace_created_at_id",
            "workspace_id",
            "created_at",
            "id",
        ),
    )
