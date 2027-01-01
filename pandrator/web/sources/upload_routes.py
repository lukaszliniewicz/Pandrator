"""Uploads, in one request or in parts."""

from __future__ import annotations

import uuid

from flask import jsonify, request

from ..access.contracts import ProjectAction
from ..access.upload_policy import require_upload_creation_access
from ..artifacts.upload_activity import UploadBusy
from ..artifacts.upload_publication import publish_multipart_upload
from ..artifacts.uploads import (
    DEFAULT_MAX_UPLOAD_SIZE,
    cleanup_initialized_directories,
    safe_upload_filename,
    upload_display_name,
)
from ..http.change_feed import note_changed_session
from ..http.domain_blueprints import DomainBlueprints
from ..http.http_idempotency import MutationIdempotency
from ..http.idempotency import IdempotencyConflict, IdempotencyInProgress
from ..http.route_context import RouteContext
from ..http.schemas import ChunkUploadInitialize
from .source_errors import SubtitleValidationError


def register_upload_routes(app: DomainBlueprints, context: RouteContext) -> None:
    services = context.services
    paths = services.paths
    database = services.database
    artifacts = services.artifacts
    source_library = services.source_library
    chunk_uploads = services.chunk_uploads
    error_response = context.guards.error_response
    require_scope = context.guards.require_scope
    idempotency = MutationIdempotency(context)
    mutation_idempotency_key = idempotency.require_key
    idempotency_failure = idempotency.failure

    @app.post("/api/v1/uploads")
    @context.guards.require_scope("app.write")
    def upload():
        query_session_id = request.args.get("session_id") or None
        query_workspace_id = request.args.get("workspace_id") or None
        if query_session_id or query_workspace_id:
            with database.snapshot_session() as unit:
                require_upload_creation_access(
                    unit, session_id=query_session_id, workspace_id=query_workspace_id
                )
        incoming = request.files.get("file")
        if incoming is None or not incoming.filename:
            return error_response("missing_file", "A multipart file is required.", 400)
        safe_filename = safe_upload_filename(incoming.filename)
        original_filename = upload_display_name(incoming.filename)
        temporary = paths.temporary / f"upload-{uuid.uuid4()}.part"
        form_session_id = request.form.get("session_id") or None
        form_workspace_id = request.form.get("workspace_id") or None
        if (query_session_id and form_session_id and query_session_id != form_session_id) or (
            query_workspace_id and form_workspace_id and query_workspace_id != form_workspace_id
        ):
            return error_response("validation_error", "Upload selectors must agree.", 422)
        requested_session_id = query_session_id or form_session_id
        requested_workspace_id = query_workspace_id or form_workspace_id
        attach_values = request.form.getlist("attach_to_session")
        if len(attach_values) > 1 or (attach_values and attach_values[0] not in {"true", "false"}):
            return error_response(
                "validation_error", "attach_to_session must be true or false.", 422
            )
        attach_to_session = not attach_values or attach_values[0] == "true"
        purpose = str(request.form.get("purpose") or "source").strip().lower()
        if purpose not in {"source", "cover"}:
            return error_response("validation_error", "Unsupported upload purpose.", 422)
        if purpose == "cover" and not requested_session_id:
            return error_response(
                "validation_error", "Cover artwork must belong to a project.", 422
            )
        if not attach_to_session and (not requested_session_id or purpose != "source"):
            return error_response(
                "validation_error", "Staged source uploads require an explicit project.", 422
            )
        note_changed_session(requested_session_id)
        try:
            with database.snapshot_session() as unit:
                require_upload_creation_access(
                    unit, session_id=requested_session_id, workspace_id=requested_workspace_id
                )
            incoming.save(temporary)
            if purpose == "cover":
                if temporary.stat().st_size > 25 * 1024 * 1024:
                    return error_response(
                        "cover_too_large",
                        "Cover artwork must be 25 MiB or smaller.",
                        413,
                    )
                from PIL import Image, UnidentifiedImageError

                try:
                    with Image.open(temporary) as image:
                        if image.format not in {"JPEG", "PNG", "WEBP"}:
                            raise ValueError("Use JPEG, PNG, or WebP artwork.")
                        width, height = image.size
                        if width < 1 or height < 1 or width * height > 100_000_000:
                            raise ValueError(
                                "Artwork dimensions are invalid or exceed 100 megapixels."
                            )
                        image.verify()
                except (
                    Image.DecompressionBombError,
                    OSError,
                    UnidentifiedImageError,
                    ValueError,
                ) as error:
                    return error_response(
                        "invalid_cover",
                        f"Cover artwork is not a readable image: {error}",
                        422,
                    )
            result = publish_multipart_upload(
                temporary,
                filename=safe_filename,
                original_filename=original_filename,
                session_id=requested_session_id,
                purpose=purpose,
                attach_to_session=attach_to_session,
                database=database,
                paths=paths,
                artifacts=artifacts,
                sources=source_library,
                workspace_id=requested_workspace_id,
            )
            return jsonify(result), 201
        except KeyError:
            return error_response("not_found", "Project not found.", 404)
        except UploadBusy:
            raise
        except ValueError as error:
            return error_response("validation_error", str(error), 422)
        finally:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                context.guards.app.logger.warning(
                    "Could not remove staged upload %s", temporary, exc_info=True
                )

    @app.post("/api/v1/uploads/init")
    @context.guards.require_scope("app.write")
    def chunk_upload_init():
        payload = ChunkUploadInitialize.model_validate(request.get_json(silent=True) or {})
        canonical_payload = payload.model_dump(
            mode="json",
            exclude={"workspace_id"} if payload.workspace_id is None else set(),
        )
        if payload.attach_to_session:
            canonical_payload.pop("attach_to_session", None)
        idempotency_key, idempotency_error = mutation_idempotency_key()
        if idempotency_error is not None:
            return idempotency_error
        if idempotency_key is not None:
            upload_id = str(uuid.uuid4())
            created_directories = []
            try:
                with database.immediate_session() as db_session:
                    require_upload_creation_access(
                        db_session, session_id=payload.session_id, workspace_id=payload.workspace_id
                    )
                    reservation = services.idempotency.begin(
                        db_session,
                        principal=idempotency.principal(),
                        operation_id="initializeChunkUpload",
                        idempotency_key=idempotency_key,
                        payload=canonical_payload,
                    )
                    if reservation.response is not None:
                        result, status_code = reservation.response
                        replay_record = chunk_uploads._scoped_record(
                            db_session,
                            str(result.get("id") or ""),
                            workspace_id=payload.workspace_id,
                            action=ProjectAction.EDIT,
                            validate_result=True,
                        )
                        if replay_record.attach_to_session is not payload.attach_to_session:
                            raise ValueError("The upload attachment mode changed.")
                        # Not the first answer: what has arrived since need not be sent again.
                        response = jsonify(chunk_uploads.status_payload(replay_record))
                        response.status_code = status_code
                        response.headers["Idempotency-Replayed"] = "true"
                        return response
                    record = chunk_uploads.initialize_in_session(
                        db_session,
                        filename=payload.filename,
                        size_bytes=payload.size_bytes,
                        mime_type=payload.mime_type,
                        session_id=payload.session_id,
                        attach_to_session=payload.attach_to_session,
                        workspace_id=payload.workspace_id,
                        expected_hash=payload.sha256,
                        chunk_size=payload.chunk_size,
                        max_size=DEFAULT_MAX_UPLOAD_SIZE,
                        upload_id=upload_id,
                        created_directories=created_directories,
                    )
                    result = chunk_uploads.status_payload(record)
                    services.idempotency.complete(
                        db_session,
                        reservation,
                        response=result,
                        status_code=201,
                        resource_kind="upload",
                        resource_id=upload_id,
                    )
                return jsonify(result), 201
            except KeyError:
                cleanup_initialized_directories(created_directories)
                return error_response("not_found", "Project not found.", 404)
            except (
                IdempotencyConflict,
                IdempotencyInProgress,
                ValueError,
            ) as error:
                cleanup_initialized_directories(created_directories)
                return idempotency_failure(error)
            except Exception:
                cleanup_initialized_directories(created_directories)
                raise
        try:
            result = chunk_uploads.initialize(
                filename=payload.filename,
                size_bytes=payload.size_bytes,
                mime_type=payload.mime_type,
                session_id=payload.session_id,
                attach_to_session=payload.attach_to_session,
                workspace_id=payload.workspace_id,
                expected_hash=payload.sha256,
                chunk_size=payload.chunk_size,
                max_size=DEFAULT_MAX_UPLOAD_SIZE,
            )
        except KeyError:
            return error_response("not_found", "Project not found.", 404)
        except ValueError as error:
            return error_response("validation_error", str(error), 422)
        return jsonify(result), 201

    @app.get("/api/v1/uploads/<upload_id>")
    @require_scope("app.read")
    def chunk_upload_status(upload_id: str):
        try:
            return jsonify(chunk_uploads.status(upload_id))
        except KeyError:
            return error_response("not_found", "Upload not found.", 404)
        except ValueError as error:
            return error_response("upload_conflict", str(error), 409)

    @app.put("/api/v1/uploads/<upload_id>/chunks/<int:index>")
    @require_scope("app.write")
    def chunk_upload_write(upload_id: str, index: int):
        if request.content_length is not None and request.content_length > 16 * 1024 * 1024:
            return error_response("chunk_too_large", "Upload chunks may not exceed 16 MiB.", 413)
        try:
            result = chunk_uploads.write_chunk(
                upload_id,
                index,
                request.stream,
                supplied_hash=request.headers.get("X-Chunk-SHA256"),
            )
        except KeyError:
            return error_response("not_found", "Upload not found.", 404)
        except UploadBusy:
            raise
        except ValueError as error:
            return error_response("invalid_chunk", str(error), 422)
        return jsonify(result)

    @app.post("/api/v1/uploads/<upload_id>/complete")
    @require_scope("app.write")
    def chunk_upload_complete(upload_id: str):
        try:
            return jsonify(chunk_uploads.complete(upload_id)), 201
        except KeyError:
            return error_response("not_found", "Upload not found.", 404)
        except SubtitleValidationError as error:
            return error_response("validation_error", str(error), 422)
        except UploadBusy:
            raise
        except ValueError as error:
            return error_response("upload_incomplete", str(error), 409)

    @app.delete("/api/v1/uploads/<upload_id>")
    @require_scope("app.write")
    def chunk_upload_cancel(upload_id: str):
        try:
            chunk_uploads.cancel(upload_id)
        except KeyError:
            return error_response("not_found", "Upload not found.", 404)
        except UploadBusy:
            raise
        except ValueError as error:
            return error_response("upload_conflict", str(error), 409)
        return "", 204
