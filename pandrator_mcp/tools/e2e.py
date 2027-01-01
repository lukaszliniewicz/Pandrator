"""Safe host-file import, catalog-backed TTS, export planning, and delivery."""

from __future__ import annotations

import errno
import hashlib
import mimetypes
import os
import stat
import unicodedata
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Any

from ..briefly import gigabytes, known, languages, sentence
from ..clients.application import partial_download
from ..context import McpRuntime
from ..errors import NextAction, PandratorMcpError
from ..network_policy import TargetMode
from ..next_steps import missing_input
from ..results import ToolOutcome
from ..schemas.e2e import (
    AudioCppCatalogueInput,
    BrowseLocalSourcesInput,
    ConfigureTtsInput,
    CreateTextSourceInput,
    DownloadArtifactInput,
    ImportLocalSourceInput,
    ListGenerationRunsInput,
    PlanExportVariantInput,
    TtsCatalogInput,
    TtsCatalogRefreshInput,
)
from ..waits import effective_wait_seconds
from ..workflow_results import workflow_plan_outcome
from .downloads import Transfers


def _named_source_root(runtime: McpRuntime, name: str) -> tuple[str, Path]:
    profile = runtime.current_profile()
    if profile is None:
        raise PandratorMcpError(
            "application_unavailable",
            "The selected target profile is unavailable.",
        )
    match = next(
        (item for item in profile.local_source_roots if item.name.casefold() == name.casefold()),
        None,
    )
    if match is None:
        raise PandratorMcpError(
            "not_found",
            "That local source root is not configured.",
            details={"available_roots": [item.name for item in profile.local_source_roots]},
        )
    try:
        root = Path(match.path).resolve(strict=True)
    except OSError as error:
        raise PandratorMcpError(
            "source_unavailable",
            "The configured local source root is currently unavailable.",
            details={"root_name": match.name},
            retryable=True,
        ) from error
    if not root.is_dir():
        raise PandratorMcpError(
            "source_unavailable",
            "The configured local source root is not a directory.",
            details={"root_name": match.name},
        )
    return match.name, root


def _relative_parts(value: str, *, allow_empty: bool) -> tuple[str, ...]:
    raw = str(value or "")
    if "\\" in raw or "\x00" in raw:
        raise PandratorMcpError(
            "validation_error",
            "Local source paths must use safe POSIX-style relative components.",
        )
    relative = PurePosixPath(raw)
    if relative.is_absolute() or any(part in {"", ".", ".."} for part in relative.parts):
        if allow_empty and not raw:
            return ()
        raise PandratorMcpError(
            "validation_error",
            "Local source paths must stay inside their configured root.",
        )
    if not relative.parts and not allow_empty:
        raise PandratorMcpError("validation_error", "A local source file is required.")
    return tuple(relative.parts)


def _hidden(name: str, info: os.stat_result) -> bool:
    """What a file manager does not show either: settings, keys, caches."""

    attributes = getattr(info, "st_file_attributes", 0)
    return name.startswith(".") or bool(attributes & stat.FILE_ATTRIBUTE_HIDDEN)


def _refuse_hidden(root: Path, parts: tuple[str, ...]) -> None:
    """The approved folder itself may be a hidden one; what is hidden inside it stays so."""

    place = root
    for part in parts:
        place = place / part
        try:
            hidden = _hidden(part, place.lstat())
        except OSError:
            hidden = part.startswith(".")
        if hidden:
            raise PandratorMcpError(
                "network_policy_denied",
                "Hidden files and folders are not read. Choose another file, or ask the "
                "person to approve that folder itself.",
            )


def _contained(root: Path, parts: tuple[str, ...], *, file_required: bool) -> Path:
    _refuse_hidden(root, parts)
    candidate = root.joinpath(*parts).resolve(strict=True)
    try:
        candidate.relative_to(root)
    except ValueError as error:
        raise PandratorMcpError(
            "network_policy_denied",
            "The selected path escapes its configured local source root.",
        ) from error
    # A junction of Windows has a name of its own.
    _refuse_hidden(root, candidate.relative_to(root).parts)
    if file_required and not candidate.is_file():
        raise PandratorMcpError("not_found", "The selected local source is not a file.")
    if not file_required and not candidate.is_dir():
        raise PandratorMcpError("not_found", "The selected local directory was not found.")
    return candidate


def _open_contained_file(root: Path, parts: tuple[str, ...]) -> int:
    """Open a regular file without escaping the approved source root."""

    base_flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
    if os.name == "nt":
        # Windows does not support the POSIX openat/dir_fd contract used below.
        # Resolve the full path first so junctions/reparse points that leave the
        # approved root are rejected by _contained, then open the resolved file.
        candidate = _contained(root, parts, file_required=True)
        try:
            return os.open(candidate, base_flags)
        except OSError as error:
            if error.errno == errno.ENOENT:
                raise PandratorMcpError(
                    "not_found",
                    "The selected local source was not found.",
                ) from error
            raise PandratorMcpError(
                "source_unavailable",
                "The selected local source could not be opened.",
                retryable=True,
            ) from error

    _refuse_hidden(root, parts)
    no_follow = getattr(os, "O_NOFOLLOW", 0)
    directory_flags = base_flags | getattr(os, "O_DIRECTORY", 0) | no_follow
    directory_fd: int | None = None
    try:
        directory_fd = os.open(root, directory_flags)
        for part in parts[:-1]:
            next_fd = os.open(part, directory_flags, dir_fd=directory_fd)
            os.close(directory_fd)
            directory_fd = next_fd
        descriptor = os.open(
            parts[-1],
            base_flags | no_follow,
            dir_fd=directory_fd,
        )
    except OSError as error:
        if error.errno in {errno.ELOOP, errno.ENOTDIR}:
            raise PandratorMcpError(
                "network_policy_denied",
                "The selected local source traverses a symbolic link.",
            ) from error
        if error.errno == errno.ENOENT:
            raise PandratorMcpError(
                "not_found",
                "The selected local source was not found.",
            ) from error
        raise PandratorMcpError(
            "source_unavailable",
            "The selected local source could not be opened.",
            retryable=True,
        ) from error
    finally:
        if directory_fd is not None:
            os.close(directory_fd)
    return descriptor


#: Files and folders looked at in one call; nearer folders come first.
_BROWSED_ENTRIES = 20_000


def _visible_entries(base: Path, *, levels: int) -> Iterator[os.DirEntry[str]]:
    """Files and folders below ``base``, level by level, without links and hidden ones."""

    folders = deque([(base, 1)])
    while folders:
        folder, level = folders.popleft()
        try:
            with os.scandir(folder) as found:
                entries = sorted(found, key=lambda entry: entry.name)
        except OSError:
            continue
        for entry in entries:
            try:
                info = entry.stat(follow_symlinks=False)
                if entry.is_symlink() or _hidden(entry.name, info):
                    continue
                is_folder = entry.is_dir(follow_symlinks=False)
                if is_folder and Path(entry.path).resolve(strict=True) != Path(entry.path):
                    continue
            except (OSError, RuntimeError):
                continue
            yield entry
            if is_folder and level < levels:
                folders.append((Path(entry.path), level + 1))


def browse_local_sources(
    runtime: McpRuntime,
    arguments: BrowseLocalSourcesInput,
) -> dict[str, Any]:
    profile = runtime.current_profile()
    if profile is None:
        raise PandratorMcpError(
            "application_unavailable",
            "The selected target profile is unavailable.",
        )
    if arguments.root_name is None:
        return {
            "schema_version": "1",
            "roots": [
                {
                    "name": item.name,
                    "available": Path(item.path).is_dir(),
                }
                for item in profile.local_source_roots
            ],
        }
    root_name, root = _named_source_root(runtime, arguments.root_name)
    base_parts = _relative_parts(arguments.directory, allow_empty=True)
    base = _contained(root, base_parts, file_required=False)
    query = str(arguments.query or "").casefold()
    entries: list[dict[str, Any]] = []
    cut = False
    visible = _visible_entries(base, levels=5 if arguments.recursive else 1)
    for scanned, candidate in enumerate(visible):
        if scanned >= _BROWSED_ENTRIES:
            cut = True
            break
        if query and query not in candidate.name.casefold():
            continue
        try:
            info = candidate.stat(follow_symlinks=False)
        except OSError:
            continue
        if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
            continue
        entries.append(
            {
                "relative_path": Path(candidate.path).relative_to(root).as_posix(),
                "name": candidate.name,
                "kind": "directory" if stat.S_ISDIR(info.st_mode) else "file",
                "size_bytes": info.st_size if stat.S_ISREG(info.st_mode) else None,
                "modified_at_unix": info.st_mtime,
            }
        )
    entries.sort(
        key=(
            (lambda item: (-float(item["modified_at_unix"]), str(item["relative_path"])))
            if arguments.sort == "modified_desc"
            else (lambda item: str(item["relative_path"]).casefold())
        )
    )
    return {
        "schema_version": "1",
        "root_name": root_name,
        "directory": PurePosixPath(*base_parts).as_posix() if base_parts else "",
        "items": entries[: arguments.limit],
        "truncated": len(entries) > arguments.limit or cut,
    }


def _derived_upload_key(arguments: ImportLocalSourceInput, digest: str) -> str:
    material = "\x00".join(
        (
            arguments.idempotency_key,
            arguments.root_name.casefold(),
            arguments.relative_path,
            digest,
        )
    )
    return "mcp-upload:" + hashlib.sha256(material.encode("utf-8")).hexdigest()


def _source_workspace_arguments(
    application: Any,
    session_id: str,
    workspace_id: str | None,
) -> dict[str, str]:
    if workspace_id is None:
        return {}
    target = application.get_session(session_id)
    if target.get("workspace_id") != workspace_id:
        raise PandratorMcpError(
            "validation_error", "The source workspace must match the target project."
        )
    return {"workspace_id": workspace_id}


def import_local_source(
    runtime: McpRuntime,
    arguments: ImportLocalSourceInput,
) -> ToolOutcome:
    """Send a local file to Pandrator; a large one goes on while the call answers."""

    # The same arguments mean the same import, whoever asks how far it is.
    key = "import:" + arguments.model_dump_json(exclude={"wait_seconds"})
    progress: dict[str, Any] = {}
    result = _transfers.wait(
        key,
        (key,),
        lambda: _send_local_source(runtime, arguments, progress),
        effective_wait_seconds(runtime, arguments.wait_seconds),
        progress=progress,
    )
    if result is None:
        return ToolOutcome(
            result={
                "schema_version": "1",
                "relative_path": arguments.relative_path,
                **_transfers.progress_of(key),
            },
            next_actions=[
                NextAction(
                    tool="pandrator_import_local_source",
                    arguments=arguments.model_dump(mode="json", exclude_none=True),
                    reason="The file is still on its way. The same call waits for it again.",
                )
            ],
        )
    return ToolOutcome(
        result={"schema_version": "1", "state": "completed", **result},
        next_actions=[
            NextAction(
                tool="pandrator_get_workflow",
                arguments={"session_id": arguments.session_id},
                reason="Inspect the attached source and the workflow prerequisites.",
            )
        ],
    )


def _send_local_source(
    runtime: McpRuntime, arguments: ImportLocalSourceInput, progress: dict[str, Any]
) -> dict[str, Any]:
    application = None
    workspace_arguments = {}
    if arguments.workspace_id is not None:
        application = runtime.require_application()
        workspace_arguments = _source_workspace_arguments(
            application, arguments.session_id, arguments.workspace_id
        )
    root_name, root = _named_source_root(runtime, arguments.root_name)
    parts = _relative_parts(arguments.relative_path, allow_empty=False)
    source_name = parts[-1]
    descriptor = _open_contained_file(root, parts)
    try:
        handle = os.fdopen(descriptor, "rb")
    except Exception:
        # From here on the file object closes it, and nobody else.
        os.close(descriptor)
        raise
    with handle:
        before = os.fstat(handle.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_size <= 0:
            raise PandratorMcpError(
                "source_invalid",
                "The selected local source must be a non-empty regular file.",
            )
        progress.update(state="reading", bytes_sent=0, total_bytes=before.st_size)
        digest = hashlib.sha256()
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
        content_hash = digest.hexdigest()
        if application is None:
            application = runtime.require_application()
        current_sources = (
            application.list_sources(workspace_id=arguments.workspace_id)
            if arguments.workspace_id is not None
            else application.list_sources()
        ).get("items")
        existing = next(
            (
                item
                for item in (current_sources or [])
                if isinstance(item, dict)
                and item.get("state") == "current"
                and item.get("content_hash") == content_hash
                and int(item.get("size_bytes") or -1) == before.st_size
            ),
            None,
        )
        reused = existing is not None
        if existing is not None:
            source_asset_id = str(existing["id"])
            artifact_id = str(existing.get("artifact_id") or "")
        else:
            upload = application.initialize_upload(
                filename=source_name,
                size_bytes=before.st_size,
                mime_type=mimetypes.guess_type(source_name)[0],
                sha256=content_hash,
                idempotency_key=_derived_upload_key(arguments, content_hash),
                **workspace_arguments,
            )
            result = upload.get("result") if upload.get("state") == "completed" else None
            if not isinstance(result, dict):
                upload_id = str(upload.get("id") or "")
                chunk_size = int(upload.get("chunk_size") or 0)
                if not upload_id or chunk_size <= 0:
                    raise PandratorMcpError(
                        "downstream_unavailable",
                        "Pandrator returned an invalid resumable-upload state.",
                    )
                received = {int(value) for value in upload.get("received") or []}
                handle.seek(0)
                for index in range(int(upload.get("chunk_count") or 0)):
                    body = handle.read(chunk_size)
                    progress.update(state="uploading", bytes_sent=index * chunk_size)
                    if index in received:
                        continue
                    application.upload_chunk(
                        upload_id,
                        index,
                        body,
                        sha256=hashlib.sha256(body).hexdigest(),
                    )
                after = os.fstat(handle.fileno())
                if (
                    before.st_dev,
                    before.st_ino,
                    before.st_size,
                    before.st_mtime_ns,
                ) != (
                    after.st_dev,
                    after.st_ino,
                    after.st_size,
                    after.st_mtime_ns,
                ):
                    raise PandratorMcpError(
                        "source_changed",
                        "The local source changed while it was being uploaded.",
                    )
                # Pandrator puts the parts together and checks them.
                progress.update(state="assembling", bytes_sent=before.st_size)
                result = application.complete_upload(upload_id, size_bytes=before.st_size)
            source_asset_id = str(result.get("source_asset_id") or "")
            artifact_id = str(result.get("artifact_id") or "")
            if not source_asset_id:
                raise PandratorMcpError(
                    "downstream_unavailable",
                    "The completed upload did not create a source asset.",
                )
    attachment = runtime.require_application().attach_existing_source(
        arguments.session_id,
        source_asset_id=source_asset_id,
        role=arguments.role,
        expected_session_revision=arguments.expected_session_revision,
        idempotency_key=arguments.idempotency_key,
    )
    return {
        "root_name": root_name,
        **workspace_arguments,
        "relative_path": PurePosixPath(*parts).as_posix(),
        "artifact_id": artifact_id,
        "source_asset_id": source_asset_id,
        "content_hash": content_hash,
        "size_bytes": before.st_size,
        "reused_existing_source": reused,
        "attachment": attachment,
    }


def create_text_source(
    runtime: McpRuntime,
    arguments: CreateTextSourceInput,
) -> ToolOutcome:
    """Create one managed UTF-8 text source and attach it to the session."""

    filename = str(arguments.filename).strip()
    if (
        not filename
        or filename in {".", ".."}
        or "/" in filename
        or "\\" in filename
        or "\x00" in filename
    ):
        raise PandratorMcpError(
            "validation_error",
            "The text source filename must be a plain filename without directory components.",
        )
    content = arguments.text.encode("utf-8")
    if not arguments.text.strip():
        raise PandratorMcpError(
            "validation_error",
            "The text source cannot be empty or whitespace only.",
        )
    content_hash = hashlib.sha256(content).hexdigest()
    application = runtime.require_application()
    workspace_arguments = _source_workspace_arguments(
        application, arguments.session_id, arguments.workspace_id
    )
    current_sources = (
        application.list_sources(workspace_id=arguments.workspace_id)
        if arguments.workspace_id is not None
        else application.list_sources()
    ).get("items")
    existing = next(
        (
            item
            for item in (current_sources or [])
            if isinstance(item, dict)
            and item.get("state") == "current"
            and item.get("content_hash") == content_hash
            and int(item.get("size_bytes") or -1) == len(content)
        ),
        None,
    )
    reused = existing is not None
    if existing is not None:
        source_asset_id = str(existing["id"])
        artifact_id = str(existing.get("artifact_id") or "")
    else:
        upload = application.initialize_upload(
            filename=filename,
            size_bytes=len(content),
            mime_type="text/plain; charset=utf-8",
            sha256=content_hash,
            idempotency_key=(
                "mcp-text:"
                + hashlib.sha256(
                    f"{arguments.idempotency_key}\0{content_hash}".encode("utf-8")
                ).hexdigest()
            ),
            **workspace_arguments,
        )
        result = upload.get("result") if upload.get("state") == "completed" else None
        if not isinstance(result, dict):
            upload_id = str(upload.get("id") or "")
            chunk_size = int(upload.get("chunk_size") or 0)
            chunk_count = int(upload.get("chunk_count") or 0)
            if not upload_id or chunk_size <= 0 or chunk_count <= 0:
                raise PandratorMcpError(
                    "downstream_unavailable",
                    "Pandrator returned an invalid resumable-upload state.",
                )
            received = {int(value) for value in upload.get("received") or []}
            for index in range(chunk_count):
                if index in received:
                    continue
                start = index * chunk_size
                body = content[start : start + chunk_size]
                application.upload_chunk(
                    upload_id,
                    index,
                    body,
                    sha256=hashlib.sha256(body).hexdigest(),
                )
            result = application.complete_upload(upload_id)
        source_asset_id = str(result.get("source_asset_id") or "")
        artifact_id = str(result.get("artifact_id") or "")
        if not source_asset_id:
            raise PandratorMcpError(
                "downstream_unavailable",
                "The completed upload did not create a source asset.",
            )
    attachment = application.attach_existing_source(
        arguments.session_id,
        source_asset_id=source_asset_id,
        role=arguments.role,
        expected_session_revision=arguments.expected_session_revision,
        idempotency_key=arguments.idempotency_key,
    )
    return ToolOutcome(
        result={
            "schema_version": "1",
            "filename": filename,
            **workspace_arguments,
            "artifact_id": artifact_id,
            "source_asset_id": source_asset_id,
            "content_hash": content_hash,
            "size_bytes": len(content),
            "reused_existing_source": reused,
            "attachment": attachment,
        },
        next_actions=[
            NextAction(
                tool="pandrator_get_workflow",
                arguments={"session_id": arguments.session_id},
                reason="Inspect the attached text source and workflow prerequisites.",
            )
        ],
    )


def _normalized_id(value: object) -> str:
    return str(value or "").strip().casefold().replace("-", "_").replace(" ", "_")


def _safe_tts_service(
    service: dict[str, Any],
    *,
    detail: str = "summary",
    model_ids: list[str] | None = None,
) -> dict[str, Any]:
    compact_keys = (
        "id",
        "name",
        "adapter",
        "kind",
        "catalogue_role",
        "replacement_service_id",
        "replacement_model_family",
        "available",
        "online",
        "availability_reason",
        "health_checked_at",
        "catalogue",
        "credential_origin",
        "credential_configured",
        "vertex_project",
        "vertex_location",
        "models",
        "default_model",
        "default_voice",
        "languages",
        "generation_prompt_models",
        "supports_voice_cloning",
        "supports_dynamic_catalog",
        "supports_batch_synthesis",
        "batch_synthesis",
    )
    result = {key: service.get(key) for key in compact_keys if key in service}
    if _normalized_id(service.get("adapter") or service.get("id")) == "audio_cpp":
        selected = set(model_ids if model_ids is not None else service.get("models") or [])
        model_catalog = service.get("model_catalog")
        model_catalog = model_catalog if isinstance(model_catalog, list) else []
        availability = service.get("available")
        result["model_states"] = [
            {
                "id": str(item["id"]),
                "listed": item["id"] in selected,
                "selectable": (availability if isinstance(availability, bool) else None)
                if item["id"] in selected
                else False,
                "selectability_reason": (
                    "not_advertised"
                    if item["id"] not in selected
                    else "available"
                    if availability is True
                    else "service_unavailable"
                    if availability is False
                    else "health_unknown"
                ),
                "loaded": item.get("loaded") if isinstance(item.get("loaded"), bool) else None,
            }
            for item in model_catalog[:64]
            if isinstance(item, dict)
            and item.get("id")
            and (model_ids is None or item["id"] in selected)
        ]
    raw_models = result.get("models")
    if model_ids is not None and isinstance(raw_models, list):
        retained = {str(value).casefold() for value in model_ids}
        result["models"] = [value for value in raw_models if str(value).casefold() in retained]
    if "catalogue_role" not in result:
        result["catalogue_role"] = "external"
    raw_voices = service.get("voices")
    voices: list[Any] = raw_voices if isinstance(raw_voices, list) else []
    voice_count = service.get("voice_count")
    result["voice_count"] = (
        voice_count if type(voice_count) is int and voice_count >= len(voices) else len(voices)
    )
    if detail == "full":
        for key in (
            "model_catalog",
            "expressive_capabilities",
            "model_voice_modes",
            "voices",
            "default_voices",
            "default_voices_by_language",
            "voice_catalogues",
            "defaults_by_model",
            "voice_metadata",
        ):
            if key in service:
                value = service.get(key)
                if model_ids is not None:
                    retained = {str(item).casefold() for item in model_ids}
                    if key == "model_catalog" and isinstance(value, list):
                        value = [
                            item
                            for item in value
                            if isinstance(item, dict)
                            and str(item.get("id") or "").casefold() in retained
                        ]
                    elif key in {
                        "expressive_capabilities",
                        "model_voice_modes",
                        "voice_catalogues",
                        "defaults_by_model",
                        "default_voices",
                        "default_voices_by_language",
                    } and isinstance(value, dict):
                        value = {
                            name: item
                            for name, item in value.items()
                            if str(name).casefold() in retained
                        }
                    elif key == "voice_metadata" and isinstance(value, dict):
                        # Retain shared voices and exact model-prefix metadata.
                        # Provider voice IDs themselves may contain colons.
                        known_voices = {str(voice) for voice in service.get("voices") or []}
                        filtered_metadata = {}
                        known_models = {
                            str(model).casefold() for model in service.get("models") or []
                        }
                        for name, item in value.items():
                            raw_key = str(name)
                            identity = (
                                (item.get("voice_id") or item.get("id"))
                                if isinstance(item, dict)
                                else None
                            )
                            if isinstance(identity, str) and identity:
                                if raw_key == identity:
                                    filtered_metadata[name] = item
                                    continue
                                suffix = f":{identity}"
                                if raw_key.endswith(suffix):
                                    if raw_key[: -len(suffix)].casefold() in retained:
                                        filtered_metadata[name] = item
                                    continue
                            if raw_key in known_voices or any(
                                raw_key.casefold().startswith(f"{model}:")
                                for model in known_models & retained
                            ):
                                filtered_metadata[name] = item
                        value = filtered_metadata
                result[key] = value
    elif voices:
        result["voices_preview"] = voices[:20]
    return result


#: Of the person's own voices, in the catalogue of speech services.
_VOICES_NAMED = 40


def _project_tts_catalog(
    payload: dict[str, Any],
    arguments: TtsCatalogInput,
    *,
    _for_configuration: bool = False,
    managed_voices: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    requested_service = _normalized_id(arguments.service_id) if arguments.service_id else None
    requested_model = str(arguments.model or "").casefold().strip()
    query = str(arguments.query or "").casefold().strip()
    services: list[dict[str, Any]] = []
    for item in payload.get("services") or []:
        if not isinstance(item, dict):
            continue
        requested_item_id = _normalized_id(item.get("id") or item.get("name"))
        if requested_service and requested_item_id != requested_service:
            continue
        if (
            str(item.get("catalogue_role") or "external").casefold() == "compatibility"
            and not arguments.include_compatibility
            and requested_service is None
        ):
            continue
        if arguments.available_only and item.get("available") is not True:
            continue
        models = [str(value) for value in item.get("models") or []]
        if (
            requested_model
            and not _for_configuration
            and not any(value.casefold() == requested_model for value in models)
        ):
            continue
        retained_models = models
        restrict_models = bool(requested_model)
        if query:
            service_text = " ".join(
                [str(item.get("id") or ""), str(item.get("name") or "")]
            ).casefold()
            haystack = " ".join([service_text, *models]).casefold()
            if query not in haystack:
                continue
            if query not in service_text:
                restrict_models = True
                retained_models = [
                    model_value for model_value in models if query in model_value.casefold()
                ]
        if requested_model:
            retained_models = [
                model_value
                for model_value in retained_models
                if model_value.casefold() == requested_model
            ]
        if _for_configuration and requested_model and not retained_models:
            # A default-only model still needs its mode and voice metadata for
            # reference validation; its advertised IDs remain independent.
            retained_models = [str(arguments.model)]
        projected = _safe_tts_service(
            item,
            detail=arguments.detail,
            model_ids=retained_models if restrict_models else None,
        )
        if _for_configuration:
            # Configuration validates actual advertised IDs even when the
            # requested model is absent; only heavy model detail is restricted.
            projected["models"] = models
        services.append(projected)
    voices = managed_voices or []
    result = {
        "schema_version": "1",
        "default_service": payload.get("default_service"),
        "recommended_service": payload.get("recommended_service", "audio_cpp"),
        "revision": payload.get("revision"),
        "services": services,
        "managed_voices": voices if _for_configuration else voices[:_VOICES_NAMED],
    }
    if len(voices) > _VOICES_NAMED and not _for_configuration:
        result["managed_voices_total"] = len(voices)
        result["more"] = 'pandrator_get_voice_catalog with kind="managed" searches and pages them.'
    for key in ("workspace_id", "can_manage", "can_refresh"):
        if key in payload:
            result[key] = payload[key]
    return result


def _project_managed_voices(items: Any) -> list[dict[str, Any]]:
    voices: list[dict[str, Any]] = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        registrations = {}
        providers = (item.get("metadata_json") or {}).get("providers")
        if isinstance(providers, dict):
            for service_id, registration in list(providers.items())[:40]:
                if isinstance(registration, dict):
                    registrations[str(service_id)] = {
                        key: registration.get(key)
                        for key in ("status", "voice_id", "stale_reason")
                        if key in registration
                    }
        voices.append(
            {
                "id": item.get("id"),
                "name": item.get("name"),
                "language": item.get("language"),
                **({"registrations": registrations} if registrations else {}),
                "revision": item.get("revision"),
            }
        )
    return voices


def _catalog_scope_arguments(
    arguments: TtsCatalogInput, requested_service: str | None
) -> dict[str, Any]:
    scope: dict[str, Any] = {
        "service_id": requested_service,
    }
    for key in ("workspace_id", "session_id"):
        value = getattr(arguments, key)
        if value is not None:
            scope[key] = value
    return scope


def _detail_model_for_service(
    service: dict[str, Any], requested_model: str, query: str = ""
) -> str:
    models = [str(value) for value in service.get("models") or []]
    if requested_model:
        match = _catalog_value(models, requested_model)
        if match:
            return match
    wanted = query.casefold().strip()
    named = f"{service.get('id') or ''} {service.get('name') or ''}".casefold()
    if wanted and wanted not in named:
        # The search is for a model, so the details are those of one it finds.
        found = [value for value in models if wanted in value.casefold()]
        if found and str(service.get("default_model") or "") not in found:
            return found[0]
    default = str(service.get("default_model") or "").strip()
    if default:
        return default
    return models[0] if models else ""


@contextmanager
def _naming_speech_services(
    application: Any, service_id: str | None, place: dict[str, Any] | None = None
):
    """Answer a speech service that does not exist with those that do.

    ``place`` is the workspace and session asked about: their services can
    differ from those of the caller's own workspace.
    """

    try:
        yield
    except PandratorMcpError as error:
        if error.code != "not_found" or not service_id:
            raise
        where = {
            key: value
            for key, value in (place or {}).items()
            if key in ("workspace_id", "session_id")
        }
        listed = application.tts_catalog(view="compact", **where).get("services")
        names = [
            str(item.get("id") or item.get("name") or "")[:80]
            for item in listed or []
            if isinstance(item, dict)
        ][:50]
        if _normalized_id(service_id) in {_normalized_id(name) for name in names}:
            raise
        raise PandratorMcpError(
            "not_found",
            f"There is no speech service called {service_id[:80]}."
            + (f" The services are: {', '.join(names)}." if names else ""),
            details={"services": names},
        ) from error


def tts_catalog(
    runtime: McpRuntime,
    arguments: TtsCatalogInput,
    *,
    _for_configuration: bool = False,
) -> dict[str, Any]:
    application = runtime.require_application()
    requested_service = _normalized_id(arguments.service_id) if arguments.service_id else None
    scope = _catalog_scope_arguments(arguments, requested_service)
    with _naming_speech_services(application, arguments.service_id, scope):
        if arguments.detail == "full":
            if requested_service and arguments.model:
                payload = application.tts_catalog(**scope, view="full", model=arguments.model)
            else:
                compact = application.tts_catalog(**scope, view="compact")
                raw_services = compact.get("services") if isinstance(compact, dict) else None
                compact_services = raw_services if isinstance(raw_services, list) else []
                detail_services: list[dict[str, Any]] = []
                for item in compact_services:
                    if not isinstance(item, dict):
                        continue
                    item_id = _normalized_id(item.get("id") or item.get("name"))
                    if requested_service and item_id != requested_service:
                        continue
                    if arguments.model and not _for_configuration:
                        advertised = [str(value) for value in item.get("models") or []]
                        if not any(
                            value.casefold() == arguments.model.casefold() for value in advertised
                        ):
                            continue
                    detail_model = _detail_model_for_service(
                        item, arguments.model or "", arguments.query or ""
                    )
                    if not detail_model:
                        detail_services.append(item)
                        continue
                    detail_scope = {
                        "service_id": str(item.get("id") or item.get("name") or ""),
                        "model": detail_model,
                        "view": "full",
                    }
                    for key in ("workspace_id", "session_id"):
                        if key in scope:
                            detail_scope[key] = scope[key]
                    detail_payload = application.tts_catalog(**detail_scope)
                    detail_rows = (
                        detail_payload.get("services") if isinstance(detail_payload, dict) else None
                    )
                    detail_row = None
                    if isinstance(detail_rows, list):
                        detail_row = next(
                            (
                                row
                                for row in detail_rows
                                if isinstance(row, dict)
                                and _normalized_id(row.get("id") or row.get("name")) == item_id
                            ),
                            None,
                        )
                    if detail_row is None and isinstance(detail_payload, dict):
                        single = detail_payload.get("service")
                        if isinstance(single, dict):
                            detail_row = single
                    detail_services.append(detail_row if detail_row is not None else item)
                payload = {**compact, "services": detail_services}
        else:
            payload = application.tts_catalog(**scope)
        if requested_service and not arguments.model and not payload.get("services"):
            raise PandratorMcpError("not_found", "The requested TTS service is not configured.")
    voices: list[dict[str, Any]] = []
    if arguments.include_managed_voices:
        authoritative_workspace = payload.get("workspace_id")
        if isinstance(authoritative_workspace, str) and authoritative_workspace.strip():
            voice_scope = {"workspace_id": authoritative_workspace}
        else:
            voice_scope = {
                key: getattr(arguments, key)
                for key in ("workspace_id", "session_id")
                if getattr(arguments, key) is not None
            }
        if voice_scope:
            raw_voices = application.list_voices(**voice_scope).get("items")
        else:
            raw_voices = application.list_voices().get("items")
        voices = _project_managed_voices(raw_voices)
    return _project_tts_catalog(
        payload,
        arguments,
        _for_configuration=_for_configuration,
        managed_voices=voices,
    )


def refresh_tts_catalog(
    runtime: McpRuntime,
    arguments: TtsCatalogRefreshInput,
) -> dict[str, Any]:
    application = runtime.require_application()
    refresh_arguments = {
        key: getattr(arguments, key)
        for key in ("workspace_id", "service_id")
        if getattr(arguments, key) is not None
    }
    payload = application.refresh_tts_catalog(**refresh_arguments)
    projection_arguments = TtsCatalogInput(
        service_id=arguments.service_id,
        include_managed_voices=False,
    )
    result = _project_tts_catalog(payload, projection_arguments, managed_voices=[])
    for service in result["services"]:
        service.pop("voices_preview", None)
    return result


def audio_cpp_catalogue(
    runtime: McpRuntime,
    arguments: AudioCppCatalogueInput,
) -> dict[str, Any]:
    """Browse the static, versioned audio.cpp inventory through the application."""

    full = arguments.detail == "full"
    catalogue = runtime.require_application().audio_cpp_catalogue(
        category=arguments.category,
        family=arguments.family,
        query=arguments.query,
        language=arguments.language,
        capability=arguments.capability,
        commercial_use=arguments.commercial_use,
        recommended_only=arguments.recommended_only,
        # Everything about one model is some 2,000 tokens.
        limit=min(arguments.limit, 8) if full else arguments.limit,
        offset=arguments.offset,
    )
    families: dict[str, list[str]] = {}
    for family in catalogue.pop("families", None) or []:
        families.setdefault(str(family.get("category")), []).append(str(family.get("id")))
    return {
        **catalogue,
        "items": catalogue["items"] if full else [_model_line(row) for row in catalogue["items"]],
        # By name once a category was chosen.
        "families": families.get(arguments.category)
        if arguments.category
        else {category: len(names) for category, names in families.items()},
        **({} if full else {"more": 'detail="full" with a family or query gives every field.'}),
    }


def _model_line(row: dict[str, Any]) -> dict[str, Any]:
    return known(
        {
            **{
                key: row.get(key)
                for key in ("id", "label", "category", "family", "voice_mode", "recommended_for")
            },
            "tasks": row.get("tasks"),
            "languages": languages(row.get("supported_languages")),
            "commercial_use": (row.get("license") or {}).get("commercial_use"),
            "download_gb": gigabytes(row.get("estimated_download_bytes")),
            "installable": (row.get("package_availability") or {}).get("status") == "installable",
            "description": sentence(row.get("description"), 120),
        }
    )


def _catalog_value(values: Any, requested: str) -> str | None:
    if not isinstance(values, list):
        return None
    return next(
        (str(value) for value in values if str(value).casefold() == requested.casefold()),
        None,
    )


def _service_native_voices(service: dict[str, Any], model: str) -> list[Any]:
    catalogue = service.get("voice_catalogues")
    native: list[Any] = []
    if isinstance(catalogue, dict) and model:
        native = catalogue.get(model) or []
    if not native:
        native = service.get("voices") or []
    return native


def _service_voice_default(service: dict[str, Any], model: str, language: str | None) -> str:
    defaults = service.get("default_voices")
    language_defaults = service.get("default_voices_by_language")
    model_defaults = None
    if isinstance(language_defaults, dict) and model:
        model_defaults = next(
            (
                value
                for key, value in language_defaults.items()
                if str(key).casefold() == model.casefold()
            ),
            None,
        )
    language_voice = None
    if isinstance(model_defaults, dict) and language:
        language_voice = next(
            (
                value
                for key, value in model_defaults.items()
                if str(key).casefold() == language.casefold()
            ),
            None,
        )
    return str(
        language_voice
        or (defaults.get(model) if isinstance(defaults, dict) and model else "")
        or service.get("default_voice")
        or ""
    )


def _managed_voice_id(catalog: dict[str, Any], service_id: str, value: str) -> str:
    if not value:
        return ""
    normalized_service = _normalized_id(service_id)
    for managed in catalog.get("managed_voices") or []:
        if not isinstance(managed, dict):
            continue
        registrations = managed.get("registrations")
        registrations = registrations if isinstance(registrations, dict) else {}
        matches_managed = (
            str(managed.get("id") or "").casefold() == value.casefold()
            or str(managed.get("name") or "").casefold() == value.casefold()
            or any(
                _normalized_id(key) == normalized_service
                and isinstance(registration, dict)
                and str(registration.get("voice_id") or "").casefold() == value.casefold()
                for key, registration in registrations.items()
            )
        )
        if not matches_managed:
            continue
        registration = next(
            (
                entry
                for key, entry in registrations.items()
                if _normalized_id(key) == normalized_service
            ),
            None,
        )
        if (
            isinstance(registration, dict)
            and registration.get("status") == "ready"
            and registration.get("voice_id")
        ):
            return str(registration["voice_id"])
    return ""


def _voice_is_valid_for_model(
    service: dict[str, Any],
    catalog: dict[str, Any],
    service_id: str,
    model: str,
    voice: str,
) -> bool:
    if not voice:
        return False
    native = _service_native_voices(service, model)
    if _catalog_value(native, voice):
        return True
    defaults = service.get("default_voices")
    model_default = defaults.get(model) if isinstance(defaults, dict) and model else None
    catalogues = service.get("voice_catalogues")
    own_voices = catalogues.get(model) if isinstance(catalogues, dict) and model else None
    if voice.casefold() == str(model_default or "").casefold():
        return True
    # A model with a list of its own does not have to know the service's default.
    if not own_voices and voice.casefold() == str(service.get("default_voice") or "").casefold():
        return True
    return bool(_managed_voice_id(catalog, service_id, voice))


def configure_tts(runtime: McpRuntime, arguments: ConfigureTtsInput) -> ToolOutcome:
    application = runtime.require_application()
    requested_service = _normalized_id(arguments.service_id)
    current = None
    chosen_model = arguments.model or ""
    model_origin = "argument"
    if arguments.model is None:
        current = application.get_session_settings(arguments.session_id, "tts")
        current_override = dict((current or {}).get("override") or {})
        current_service = _normalized_id(
            current_override.get("service") or current_override.get("tts_service") or ""
        )
        same_service_now = bool(current_service) and current_service == requested_service
        current_model = str(
            current_override.get("model") or current_override.get("xtts_model") or ""
        ).strip()
        with _naming_speech_services(
            application, arguments.service_id, {"session_id": arguments.session_id}
        ):
            compact = application.tts_catalog(
                service_id=requested_service,
                session_id=arguments.session_id,
                view="compact",
            )
        raw_services = compact.get("services") if isinstance(compact, dict) else None
        compact_services = raw_services if isinstance(raw_services, list) else []
        compact_item = next(
            (
                item
                for item in compact_services
                if isinstance(item, dict)
                and _normalized_id(item.get("id") or item.get("name")) == requested_service
            ),
            None,
        )
        if compact_item is not None:
            advertised = [str(value) for value in compact_item.get("models") or []]
            default_model = str(compact_item.get("default_model") or "").strip()
            if not default_model and advertised:
                default_model = advertised[0]
            if (
                same_service_now
                and current_model
                and (
                    not advertised
                    or any(value.casefold() == current_model.casefold() for value in advertised)
                    or current_model.casefold() == default_model.casefold()
                )
            ):
                chosen_model = current_model
                model_origin = "session"
            else:
                chosen_model = default_model
                model_origin = "default"
        else:
            chosen_model = ""
            model_origin = "default"

    catalog = tts_catalog(
        runtime,
        TtsCatalogInput(
            service_id=arguments.service_id,
            model=(chosen_model or None) if arguments.model is None else arguments.model,
            detail="full",
            session_id=arguments.session_id,
        ),
        _for_configuration=True,
    )
    if not catalog["services"]:
        raise PandratorMcpError("not_found", "The requested TTS service is not configured.")
    service = catalog["services"][0]
    service_id = str(service.get("id") or arguments.service_id)
    if service.get("available") is False:
        raise PandratorMcpError(
            "source_unavailable",
            str(service.get("availability_reason") or "The requested TTS service is unavailable."),
        )
    models = service.get("models") if isinstance(service.get("models"), list) else []
    model = ""
    if arguments.model:
        model = _catalog_value(models, arguments.model) or ""
        if (
            not model
            and arguments.model.casefold() != str(service.get("default_model") or "").casefold()
        ):
            raise PandratorMcpError(
                "validation_error",
                "The requested TTS model is not advertised by that service.",
                details={"available_models": models[:100]},
            )
        model = model or arguments.model
    else:
        model = chosen_model or str(service.get("default_model") or (models[0] if models else ""))
        if not chosen_model:
            model_origin = "default"
    profiles = service.get("expressive_capabilities")
    profile = profiles.get(model) if isinstance(profiles, dict) else None
    if arguments.tts_context_mode not in (None, "off"):
        if not isinstance(profile, dict) or profile.get("semantic_context") not in {
            "prompt",
            "field",
        }:
            raise PandratorMcpError(
                "validation_error",
                "The selected model does not advertise semantic context support.",
            )
    if arguments.style_instructions:
        if isinstance(profile, dict):
            instructions_supported = profile.get("instructions") not in {None, "", "none"}
        elif profile is None:
            instructions_supported = model in (service.get("generation_prompt_models") or [])
        else:
            instructions_supported = False
        if not instructions_supported:
            raise PandratorMcpError(
                "validation_error",
                "The selected model does not advertise style instructions support.",
            )
    if arguments.performance_allow_vocalizations is True:
        if not isinstance(profile, dict) or not profile.get("event_tags"):
            raise PandratorMcpError(
                "validation_error",
                "The selected model does not advertise vocalization events.",
            )
    voice_settings = arguments.elevenlabs_voice_settings
    if voice_settings is not None:
        adapter = _normalized_id(service.get("adapter") or service_id)
        if adapter not in {"elevenlabs", "elevenlabs_native"}:
            raise PandratorMcpError(
                "validation_error",
                "Native ElevenLabs voice settings require the ElevenLabs service.",
            )
    if current is None:
        current = application.get_session_settings(arguments.session_id, "tts")
    override = dict((current or {}).get("override") or {})
    current_service = _normalized_id(override.get("service") or override.get("tts_service") or "")
    same_service = bool(current_service) and current_service == _normalized_id(service_id)
    current_model = str(override.get("model") or override.get("xtts_model") or "").strip()
    current_voice = str(override.get("voice") or override.get("speaker") or "").strip()
    voice = ""
    voice_origin = "argument"
    if arguments.voice:
        native = _service_native_voices(service, model)
        voice = _catalog_value(native, arguments.voice) or ""
        if not voice:
            resolved_managed = _managed_voice_id(catalog, service_id, arguments.voice)
            if not resolved_managed:
                raise PandratorMcpError(
                    "validation_error",
                    "The requested voice is neither native to this service nor a ready managed registration.",
                )
            voice = resolved_managed
    else:
        model_unchanged = (
            same_service
            and bool(current_model)
            and current_model.casefold() == str(model).casefold()
        )
        if model_unchanged and _voice_is_valid_for_model(
            service, catalog, service_id, model, current_voice
        ):
            voice = current_voice
            voice_origin = "session"
        else:
            voice = _service_voice_default(service, model, arguments.language)
            voice_origin = "default"
    if service_id == "audio_cpp":
        voice_mode = (service.get("model_voice_modes") or {}).get(model)
        linked_voice = any(
            _normalized_id(key) == "audio_cpp"
            and isinstance(registration, dict)
            and registration.get("status") == "ready"
            and str(registration.get("voice_id") or "").casefold() == voice.casefold()
            for managed in catalog.get("managed_voices") or []
            if isinstance(managed, dict)
            for key, registration in (managed.get("registrations") or {}).items()
            if voice
        )
        needs_reference = voice_mode == "cloning" or (
            voice_mode == "optional_cloning" and bool(voice)
        )
        if needs_reference and not linked_voice:
            raise PandratorMcpError(
                "validation_error",
                "Choose a ready audio.cpp reference link for this cloning model before switching.",
            )
        override["provider_switch_reviewed"] = True
    override.pop("elevenlabs_model", None)
    override.pop("elevenlabs_voice_id", None)
    override.update(
        service=service_id,
        tts_service=service_id,
        model=model,
        xtts_model=model,
        voice=voice,
        speaker=voice,
    )
    if arguments.language:
        override["language"] = arguments.language
    if arguments.style_instructions is not None:
        override["generation_prompt"] = arguments.style_instructions
        override["openai_audio_instructions"] = arguments.style_instructions
    for key in (
        "tts_context_mode",
        "performance_context_before",
        "performance_context_after",
        "performance_context_max_chars",
        "performance_allow_vocalizations",
    ):
        value = getattr(arguments, key)
        if value is not None:
            override[key] = value
    if voice_settings is not None:
        override["elevenlabs_voice_settings"] = voice_settings.model_dump(exclude_unset=True)
    result = application.update_session_settings(
        arguments.session_id,
        section="tts",
        value=override,
        expected_revision=arguments.expected_revision,
        idempotency_key=arguments.idempotency_key,
    )
    defaults_applied = [
        name
        for name, origin in (("model", model_origin), ("voice", voice_origin))
        if origin == "default"
    ]
    return ToolOutcome(
        result={
            "schema_version": "1",
            "selection": {
                "service_id": service_id,
                "model": model or None,
                "voice": voice or None,
                "language": arguments.language,
                "style_instructions_applied": arguments.style_instructions is not None,
                "model_origin": model_origin,
                "voice_origin": voice_origin,
                "defaults_applied": defaults_applied,
                "context": {
                    "mode": override.get("tts_context_mode", "off"),
                    "before": override.get("performance_context_before", 2),
                    "after": override.get("performance_context_after", 1),
                    "max_chars": override.get("performance_context_max_chars", 4000),
                    "allow_vocalizations": override.get("performance_allow_vocalizations", False),
                },
                "elevenlabs_voice_settings": (
                    voice_settings.model_dump(exclude_unset=True)
                    if voice_settings is not None
                    else None
                ),
            },
            "settings_revision": result.get("revision"),
            # The backend's post-change read names the route and its origins;
            # this tool never resolves provenance itself.
            "tts_route": result.get("tts_route"),
        },
        next_actions=[
            NextAction(
                tool="pandrator_plan_workflow",
                arguments={
                    "session_id": arguments.session_id,
                    "target_stage": "generate_audio",
                },
                reason="Review the exact generation plan and provider disclosures.",
            )
        ],
    )


def list_generation_runs(
    runtime: McpRuntime,
    arguments: ListGenerationRunsInput,
) -> dict[str, Any]:
    # Bound the HTTP response at the application, before the client's byte cap.
    options = (
        {"generation_run_id": arguments.generation_run_id}
        if arguments.generation_run_id is not None
        else {}
    )
    payload = runtime.require_application().list_generation_runs(
        arguments.session_id,
        limit=arguments.limit,
        include_repairs=arguments.include_repairs,
        view=arguments.view,
        **options,
    )
    items = []
    for item in payload.get("items") or []:
        if not isinstance(item, dict):
            continue
        if not arguments.include_repairs and item.get("early_repair_parent_run_id"):
            continue
        items.append(
            {
                key: value
                for key, value in item.items()
                if arguments.view == "full" or key != "settings_snapshot"
            }
        )
        if len(items) >= arguments.limit:
            break

    return {
        "schema_version": "1",
        "session_id": arguments.session_id,
        "items": items,
    }


def plan_export_variant(
    runtime: McpRuntime,
    arguments: PlanExportVariantInput,
) -> ToolOutcome:
    output: dict[str, Any] = {
        "audio_version_side": arguments.audio_version_side,
        "subtitle_mode": arguments.subtitle_mode,
        "subtitle_text_source": arguments.subtitle_text_source,
        "subtitle_format": arguments.subtitle_format,
    }
    if arguments.export_mode is not None:
        output["export_mode"] = arguments.export_mode
    if arguments.audio_mode is not None:
        output["audio_mode"] = arguments.audio_mode
    if arguments.subtitle_selection is not None:
        output["subtitle_selection"] = arguments.subtitle_selection
    if arguments.generation_run_id and arguments.current_recordings:
        raise PandratorMcpError(
            "validation_error",
            "Choose one: generation_run_id exports what that run recorded, "
            "current_recordings the recording chosen now for every passage.",
        )
    if arguments.generation_run_id:
        output["generation_run_id"] = arguments.generation_run_id
    if arguments.current_recordings:
        output["current_recordings"] = True
    application = runtime.require_application()
    try:
        plan = application.create_workflow_plan(
            arguments.session_id,
            target_stage="export",
            overrides={"output": output},
            expires_in_minutes=arguments.expires_in_minutes,
            continuation=False,
        )
    except PandratorMcpError as error:
        raise missing_input(error, application, arguments.session_id, "export") from error
    return workflow_plan_outcome(plan, view=arguments.view)


_WINDOWS_DEVICES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        "CONIN$",
        "CONOUT$",
        *(f"{prefix}{digit}" for prefix in ("COM", "LPT") for digit in "123456789¹²³"),
    }
)


def _at_most(text: str, size: int) -> str:
    return text.encode("utf-8")[:size].decode("utf-8", "ignore")


def _safe_filename(value: str) -> str:
    """Keep the letters of every script, and nothing a file system refuses."""
    kept = "".join(
        character
        for character in str(value).replace("\\", "/")
        if character not in '<>:"|?*' and unicodedata.category(character)[0] != "C"
    )
    path = PurePosixPath(unicodedata.normalize("NFC", kept))
    suffix = _at_most(path.suffix, 40)
    stem = _at_most(path.stem, 239 - len(suffix.encode("utf-8")))
    name = f"{stem.rstrip()}{suffix}".strip(" .")
    if not name:
        raise PandratorMcpError("validation_error", "The local output filename is invalid.")
    # Windows keeps "CON.v1.wav" for the device as well.
    return f"_{name}" if name.split(".", 1)[0].upper() in _WINDOWS_DEVICES else name


def download_artifact(
    runtime: McpRuntime,
    arguments: DownloadArtifactInput,
) -> dict[str, Any]:
    profile = runtime.current_profile()
    output_root = profile.local_output_root if profile else None
    if (
        not output_root
        and profile
        and profile.mode == TargetMode.LOCAL_MANAGED
        and profile.workspace
    ):
        output_root = str(Path(profile.workspace) / "exports")
    if not output_root:
        # Only the operator can approve a local folder, so the message names
        # the host command rather than a tool.
        target = profile.name if profile else "<target>"
        raise PandratorMcpError(
            "precondition_required",
            "This target has no local output root, so artifacts cannot be "
            "downloaded. Ask the operator to set one on the MCP host: "
            f"pandrator-mcp target output-root-set {target} <folder>.",
        )
    application = runtime.require_application()
    context = application.artifact_context(arguments.artifact_id)
    artifact = context.get("artifact")
    if not isinstance(artifact, dict) or artifact.get("state") == "deleted":
        raise PandratorMcpError("not_found", "The requested artifact is unavailable.")
    expected_size = int(artifact.get("size_bytes") or 0)
    if expected_size <= 0:
        raise PandratorMcpError(
            "source_unavailable",
            "The requested artifact has no materialized content to download.",
        )
    root = Path(output_root).resolve(strict=False)
    root.mkdir(parents=True, exist_ok=True)
    source_name = str(
        arguments.filename
        or (artifact.get("metadata_json") or {}).get("original_filename")
        or Path(str(artifact.get("relative_path") or "")).name
        or f"artifact-{arguments.artifact_id[:8]}"
    )
    destination = (root / _safe_filename(source_name)).resolve(strict=False)
    try:
        destination.relative_to(root)
    except ValueError as error:
        raise PandratorMcpError(
            "network_policy_denied",
            "The local output filename escapes the configured output root.",
        ) from error
    expected_hash = str(artifact.get("content_hash")) if artifact.get("content_hash") else None

    def fetch() -> dict[str, Any]:
        def to(path: Path) -> dict[str, Any]:
            return application.download_artifact(
                arguments.artifact_id,
                path,
                expected_size=expected_size,
                expected_hash=expected_hash,
            )

        try:
            return to(destination)
        except PandratorMcpError as error:
            if error.code != "revision_conflict" or not destination.is_file():
                raise
            # Another file has this name. The answer gives the path that was used.
            mark = f" ({arguments.artifact_id[:8]})"
            return to(destination.with_name(f"{destination.stem}{mark}{destination.suffix}"))

    result = _transfers.wait(
        destination,
        (arguments.artifact_id, expected_size, expected_hash),
        fetch,
        effective_wait_seconds(runtime, arguments.wait_seconds),
    )
    answer: dict[str, Any] = {
        "schema_version": "1",
        "artifact_id": arguments.artifact_id,
    }
    if result is not None:
        return {**answer, "state": "completed", **result}
    return {
        **answer,
        "state": "downloading",
        "path": str(destination),
        "bytes_written": _bytes_written(destination, arguments.artifact_id),
        "total_bytes": expected_size,
        "next_step": (
            "The download goes on. Call pandrator_download_artifact again with the "
            "same arguments to wait for it."
        ),
    }


_transfers = Transfers()


def _bytes_written(destination: Path, artifact_id: str) -> int:
    for path in (partial_download(destination, artifact_id), destination):
        try:
            return path.stat().st_size
        except FileNotFoundError:
            continue
    return 0
