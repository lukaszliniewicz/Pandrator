"""Application sources domain request builders."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from .application_requests import ApplicationRequests


class ApplicationSourceMethods(ApplicationRequests):
    def list_left_out(
        self,
        session_id: str,
        artifact_id: str,
        *,
        offset: int = 0,
        limit: int = 100,
        reason: str | None = None,
    ) -> dict[str, Any]:
        parameters: dict[str, Any] = {"offset": offset, "limit": limit}
        if reason:
            parameters["reason"] = reason
        return self._request_json(
            f"/api/v1/sessions/{quote(session_id, safe='')}/sources/"
            f"{quote(artifact_id, safe='')}/left-out",
            parameters=parameters,
        )

    def put_back_left_out(
        self,
        session_id: str,
        artifact_id: str,
        *,
        entry_ids: list[str] | None = None,
        reason: str | None = None,
        expected_clean_text_artifact_id: str | None = None,
        expected_content_hash: str | None = None,
        take_back: bool = False,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"take_back": take_back}
        if entry_ids:
            body["entry_ids"] = entry_ids
        if reason:
            body["reason"] = reason
        if expected_clean_text_artifact_id:
            body["expected_clean_text_artifact_id"] = expected_clean_text_artifact_id
        if expected_content_hash:
            body["expected_content_hash"] = expected_content_hash
        return self._request_json(
            f"/api/v1/sessions/{quote(session_id, safe='')}/sources/"
            f"{quote(artifact_id, safe='')}/left-out/restore",
            method="POST",
            body=body,
            idempotency_key=idempotency_key,
        )

    def delete_output(
        self,
        session_id: str,
        artifact_id: str,
    ) -> dict[str, Any]:
        """Permanently remove exactly one session output by durable ID."""

        return self._request_json(
            f"/api/v1/sessions/{quote(session_id, safe='')}/outputs/{quote(artifact_id, safe='')}",
            method="DELETE",
        )

    def list_sources(
        self,
        *,
        include_trashed: bool = False,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        parameters = {"view": "compact"}
        if include_trashed:
            parameters["include_trashed"] = "true"
        if workspace_id is not None:
            parameters["workspace_id"] = workspace_id
        return self._request_json(
            "/api/v1/sources",
            parameters=parameters or None,
        )

    def import_source_url(
        self,
        session_id: str,
        *,
        url: str,
    ) -> dict[str, Any]:
        """Queue one public-URL download on the Pandrator host."""

        return self._request_json(
            f"/api/v1/sessions/{quote(session_id, safe='')}/sources/url",
            method="POST",
            body={"url": url},
        )

    def attach_existing_source(
        self,
        session_id: str,
        *,
        source_asset_id: str,
        role: str,
        expected_session_revision: int,
        idempotency_key: str,
    ) -> dict[str, Any]:
        return self._request_json(
            f"/api/v1/sessions/{quote(session_id, safe='')}/sources",
            method="POST",
            body={
                "source_asset_id": source_asset_id,
                "role": role,
            },
            idempotency_key=idempotency_key,
            if_match_revision=expected_session_revision,
        )

    def list_artifacts(
        self,
        *,
        session_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
        role: str | None = None,
        kind: str | None = None,
        summary: bool = False,
    ) -> dict[str, Any]:
        parameters: dict[str, Any] = {
            "limit": max(1, min(int(limit), 100)),
        }
        if offset > 0:
            parameters["offset"] = int(offset)
        if session_id:
            parameters["session_id"] = session_id
        if role:
            parameters["role"] = role
        if kind:
            parameters["kind"] = kind
        if summary:
            parameters["view"] = "summary"
        return self._request_json("/api/v1/artifacts", parameters=parameters)

    def artifact_context(self, artifact_id: str) -> dict[str, Any]:
        # Context for a large media artifact can take longer than a plain read.
        return self._request_json(
            f"/api/v1/artifacts/{quote(artifact_id, safe='')}/context",
            request_timeout_seconds=max(self.timeout_seconds, 60.0),
        )

    def initialize_upload(
        self,
        *,
        filename: str,
        size_bytes: int,
        mime_type: str | None,
        sha256: str,
        idempotency_key: str,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        return self._request_json(
            "/api/v1/uploads/init",
            method="POST",
            body={
                "filename": filename,
                "size_bytes": int(size_bytes),
                "mime_type": mime_type,
                "sha256": sha256,
                **({"workspace_id": workspace_id} if workspace_id is not None else {}),
            },
            idempotency_key=idempotency_key,
        )

    def upload_chunk(
        self,
        upload_id: str,
        index: int,
        body: bytes,
        *,
        sha256: str,
    ) -> dict[str, Any]:
        return self._request_binary_json(
            f"/api/v1/uploads/{quote(upload_id, safe='')}/chunks/{int(index)}",
            method="PUT",
            body=body,
            content_type="application/octet-stream",
            extra_headers={"X-Chunk-SHA256": sha256},
        )

    def complete_upload(self, upload_id: str, *, size_bytes: int = 0) -> dict[str, Any]:
        """Have the parts put together, which reads and writes the whole file once more."""

        return self._request_json(
            f"/api/v1/uploads/{quote(upload_id, safe='')}/complete",
            method="POST",
            body={},
            # A slow disk manages about 10 MB of both in a second.
            request_timeout_seconds=min(3_600.0, 60.0 + size_bytes / 10_000_000),
        )

    def initialize_transcription(
        self,
        *,
        filename: str,
        size_bytes: int,
        sha256: str,
        format: str,
        language: str | None,
        engine: str | None,
        model_quantization: str | None,
        compute_backend: str | None,
        idempotency_key: str,
        qwen_asr_model: str | None = None,
        transcription_vocal_isolation: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "filename": filename,
            "size_bytes": int(size_bytes),
            "sha256": sha256,
            "format": format,
        }
        optional = {
            "language": language,
            "engine": engine,
            "model_quantization": model_quantization,
            "compute_backend": compute_backend,
            "qwen_asr_model": qwen_asr_model,
            "transcription_vocal_isolation": transcription_vocal_isolation,
        }
        body.update({key: value for key, value in optional.items() if value is not None})
        return self._request_json(
            "/api/v1/transcriptions",
            method="POST",
            body=body,
            idempotency_key=idempotency_key,
        )

    def upload_transcription_chunk(
        self,
        transcription_id: str,
        index: int,
        body: bytes,
    ) -> dict[str, Any]:
        if len(body) > 8 * 1024 * 1024:
            raise ValueError("Transcription chunks may not exceed 8 MiB.")
        return self._request_binary_json(
            f"/api/v1/transcriptions/{quote(transcription_id, safe='')}/chunks/{int(index)}",
            method="PUT",
            body=body,
            content_type="application/octet-stream",
            # The same part twice changes nothing on the server.
            replay_safe=True,
        )

    def start_transcription(
        self,
        transcription_id: str,
        *,
        wait_seconds: int = 0,
    ) -> dict[str, Any]:
        return self._request_json(
            f"/api/v1/transcriptions/{quote(transcription_id, safe='')}/start",
            method="POST",
            body={"wait_seconds": max(0, min(int(wait_seconds), 30))},
            request_timeout_seconds=max(self.timeout_seconds, min(int(wait_seconds), 30) + 5.0),
        )

    def get_transcription(
        self,
        transcription_id: str,
        *,
        format: str | None = None,
        wait_seconds: int = 0,
    ) -> dict[str, Any]:
        parameters: dict[str, Any] = {
            "wait_seconds": max(0, min(int(wait_seconds), 30)),
        }
        if format is not None:
            parameters["format"] = format
        return self._request_json(
            f"/api/v1/transcriptions/{quote(transcription_id, safe='')}",
            parameters=parameters,
            request_timeout_seconds=max(self.timeout_seconds, min(int(wait_seconds), 30) + 5.0),
        )

    def get_transcription_result(
        self,
        transcription_id: str,
        *,
        format: str = "txt",
        offset: int = 0,
        limit: int = 16_000,
    ) -> dict[str, Any]:
        return self._request_json(
            f"/api/v1/transcriptions/{quote(transcription_id, safe='')}/result",
            parameters={
                "format": format,
                "offset": max(0, int(offset)),
                "limit": max(1, min(int(limit), 32_768)),
            },
        )

    def cancel_transcription(self, transcription_id: str) -> dict[str, Any]:
        return self._request_json(
            f"/api/v1/transcriptions/{quote(transcription_id, safe='')}/cancel",
            method="POST",
            body={},
        )

    def delete_transcription(self, transcription_id: str) -> dict[str, Any]:
        return self._request_json(
            f"/api/v1/transcriptions/{quote(transcription_id, safe='')}",
            method="DELETE",
        )
