"""Application projects domain request builders."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from .application_requests import ApplicationRequests


class ApplicationProjectMethods(ApplicationRequests):
    def get_translation_project(self, session_id: str) -> dict[str, Any]:
        return self._request_json(
            f"/api/v1/sessions/{quote(session_id, safe='')}/translation-project"
        )

    def create_translation_project(
        self,
        session_id: str,
        *,
        checkpoint_artifact_id: str,
        expected_revision: int,
        idempotency_key: str,
        name: str | None = None,
        create_planned_branches: bool = False,
        run_as_job: bool = False,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "checkpoint_artifact_id": checkpoint_artifact_id,
            "expected_revision": expected_revision,
            "create_planned_branches": create_planned_branches,
        }
        if name is not None:
            body["name"] = name
        if run_as_job:
            body["run_as_job"] = True
        return self._request_json(
            f"/api/v1/sessions/{quote(session_id, safe='')}/translation-project",
            method="POST",
            body=body,
            idempotency_key=idempotency_key,
        )

    def patch_translation_project_settings(
        self,
        project_id: str,
        section: str,
        *,
        patch: dict[str, Any],
        languages: list[str] | None,
        exceptions: dict[str, dict[str, Any]],
        expected_revisions: dict[str, int] | None,
        idempotency_key: str,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"patch": patch, "exceptions": exceptions}
        if languages is not None:
            body["languages"] = languages
        if expected_revisions is not None:
            body["expected_revisions"] = expected_revisions
        return self._request_json(
            f"/api/v1/translation-projects/{quote(project_id, safe='')}"
            f"/settings/{quote(section, safe='')}",
            method="PATCH",
            body=body,
            idempotency_key=idempotency_key,
        )

    def create_translation_branches(
        self,
        project_id: str,
        *,
        expected_revision: int,
        targets: list[dict[str, Any]],
        idempotency_key: str,
    ) -> dict[str, Any]:
        return self._request_json(
            f"/api/v1/translation-projects/{quote(project_id, safe='')}/branches",
            method="POST",
            body={"expected_revision": expected_revision, "targets": targets},
            idempotency_key=idempotency_key,
            # Each branch prepares its own project files before the reply.
            request_timeout_seconds=max(self.timeout_seconds, 120.0),
        )

    def preview_translation_project_operation(
        self,
        project_id: str,
        *,
        selected_branch_ids: list[str],
        expected_project_revision: int,
        action: str,
        export_kind: str,
        idempotency_key: str,
        expected_translation_artifact_ids: dict[str, str] | None = None,
        outputs: list[str] | None = None,
        override_hold_ids: list[str] | None = None,
        override_note: str | None = None,
        mode: str = "missing",
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "selected_branch_ids": selected_branch_ids,
            "expected_project_revision": expected_project_revision,
            "action": action,
            "export_kind": export_kind,
        }
        if mode != "missing":
            # The default is left out: a Pandrator older than 0.22.1 refuses the field.
            body["mode"] = mode
        if expected_translation_artifact_ids is not None:
            body["expected_translation_artifact_ids"] = expected_translation_artifact_ids
        if outputs is not None:
            body["outputs"] = outputs
        if override_hold_ids is not None:
            body["override_hold_ids"] = override_hold_ids
        if override_note is not None:
            body["override_note"] = override_note
        return self._request_json(
            f"/api/v1/translation-projects/{quote(project_id, safe='')}/operations/preview",
            method="POST",
            body=body,
            idempotency_key=idempotency_key,
        )

    def get_translation_project_operation(self, operation_id: str) -> dict[str, Any]:
        return self._request_json(
            f"/api/v1/translation-project-operations/{quote(operation_id, safe='')}"
        )

    def list_translation_project_operations(self, project_id: str) -> dict[str, Any]:
        return self._request_json(
            f"/api/v1/translation-projects/{quote(project_id, safe='')}/operations"
        )

    def execute_translation_project_operation(
        self,
        operation_id: str,
        *,
        preview_digest: str,
        accepted_confirmations: list[str],
        idempotency_key: str,
    ) -> dict[str, Any]:
        return self._request_json(
            f"/api/v1/translation-project-operations/{quote(operation_id, safe='')}/execute",
            method="POST",
            body={
                "preview_digest": preview_digest,
                "accepted_confirmations": accepted_confirmations,
            },
            idempotency_key=idempotency_key,
        )

    def cancel_translation_project_operation(
        self,
        operation_id: str,
        *,
        idempotency_key: str,
    ) -> dict[str, Any]:
        return self._request_json(
            f"/api/v1/translation-project-operations/{quote(operation_id, safe='')}/cancel",
            method="POST",
            body={},
            idempotency_key=idempotency_key,
        )

    def retry_translation_project_operation_preview(
        self,
        operation_id: str,
        *,
        expected_project_revision: int,
        idempotency_key: str,
    ) -> dict[str, Any]:
        return self._request_json(
            f"/api/v1/translation-project-operations/{quote(operation_id, safe='')}/retry-preview",
            method="POST",
            body={"expected_project_revision": expected_project_revision},
            idempotency_key=idempotency_key,
        )

    def get_translation_project_export_manifest(self, operation_id: str) -> dict[str, Any]:
        return self._request_json(
            f"/api/v1/translation-project-operations/{quote(operation_id, safe='')}/exports/manifest"
        )

    def request_translation_project_export_bundle(
        self,
        operation_id: str,
        *,
        expected_manifest_digest: str,
        idempotency_key: str,
    ) -> dict[str, Any]:
        return self._request_json(
            f"/api/v1/translation-project-operations/{quote(operation_id, safe='')}/exports/bundle",
            method="POST",
            body={"expected_manifest_digest": expected_manifest_digest},
            idempotency_key=idempotency_key,
        )

    def create_translation_branch_hold(
        self,
        branch_id: str,
        *,
        holder: str,
        ref: str,
        label: str,
        expires_at: str | None,
        request_key: str,
    ) -> dict[str, Any]:
        return self._request_json(
            f"/api/v1/translation-branches/{quote(branch_id, safe='')}/holds",
            method="POST",
            body={
                "holder": holder,
                "ref": ref,
                "label": label,
                "expires_at": expires_at,
                "request_key": request_key,
            },
        )

    def release_translation_branch_hold(
        self,
        branch_id: str,
        hold_id: str,
        *,
        expected_revision: int,
        note: str,
    ) -> dict[str, Any]:
        return self._request_json(
            f"/api/v1/translation-branches/{quote(branch_id, safe='')}/holds/"
            f"{quote(hold_id, safe='')}/release",
            method="POST",
            body={"expected_revision": expected_revision, "note": note},
        )

    def list_translation_branch_holds(
        self, branch_id: str, *, include: str | None = None
    ) -> dict[str, Any]:
        path = f"/api/v1/translation-branches/{quote(branch_id, safe='')}/holds"
        if include is None:
            return self._request_json(path)
        return self._request_json(path, parameters={"include": include})

    def list_translation_branch_outputs(self, branch_id: str, *, kind: str) -> dict[str, Any]:
        return self._request_json(
            f"/api/v1/translation-branches/{quote(branch_id, safe='')}/outputs",
            parameters={"kind": kind},
        )
