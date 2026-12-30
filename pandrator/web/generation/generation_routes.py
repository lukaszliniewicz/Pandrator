"""HTTP routes for generation plans, runs, and output assemblies."""

from __future__ import annotations

import re

from flask import g, jsonify, request
from sqlalchemy import func, select

from ..access.contracts import ProjectAction
from ..access.generation_resource_policy import require_generation_resource_access
from ..artifacts.export_audio_version import current_recordings, describe_export_audio
from ..cast.project_segment_settings import (
    write_project_segment_settings,
    write_project_segments_settings,
)
from ..db.models import Artifact, GenerationRun, OutputAssembly, SessionRecord
from ..http.domain_blueprints import DomainBlueprints
from ..http.http_idempotency import MutationIdempotency
from ..http.http_serialization import job_payload as _job_payload
from ..http.http_session_access import require_session_action
from ..http.idempotency import IdempotencyConflict, IdempotencyInProgress
from ..http.route_context import RouteContext
from ..http.schemas import (
    GenerationPlanCreate,
    GenerationPlanTopologyRequest,
    GenerationSegmentBatchUpdate,
    GenerationSegmentUpdate,
    GenerationStartRequest,
    OutputAssemblyCreateRequest,
    OutputMixPreviewRequest,
    TimingRepairRequest,
)
from ..plans.generation_topology import compact_topology_receipt
from ..providers.installed_speech_model import SpeechVoiceNotChosen
from ..settings.guest_run_choices import require_guest_run_choices
from ..settings.project_settings_policy import (
    ProjectSpeechPreferencesError,
    public_project_settings,
)
from ..settings.settings_policy import RevisionConflict as WorkspaceRevisionConflict
from ..workflow.workflow_resolution import STAGE_SETTING_SECTIONS, stage_requested_sections
from .generation_admission import (
    GenerationAdmissionStaleInputs,
    admit_generation_in_session,
)
from .generation_history_reads import project_generation_run
from .generation_summary import get_generation_summary

# Inline generation settings may repeat what these sections resolve.
GENERATION_SECTIONS = tuple(stage_requested_sections("generate_audio"))
EXPORT_SECTIONS = STAGE_SETTING_SECTIONS["export"]


def register_generation_routes(
    app: DomainBlueprints,
    context: RouteContext,
    *,
    idempotency: MutationIdempotency,
) -> None:
    services = context.services

    def public_response(value):
        return jsonify(public_project_settings(value))

    database = services.database
    generation = services.generation
    sessions = services.sessions
    jobs = services.jobs
    error_response = context.guards.error_response

    def generation_failure(error: ValueError):
        if isinstance(error, ProjectSpeechPreferencesError):
            return error_response("validation_error", str(error), 422)
        if isinstance(error, SpeechVoiceNotChosen):
            return error_response(error.code, str(error), 409, error.details)
        return error_response("generation_unavailable", str(error), 409)

    def optional_plan_revision_arg():
        """The speech-plan revision a segment edit is made through, if named."""

        value = request.args.get("plan_revision_id")
        if value is None:
            return None, None
        value = value.strip()
        if not value:
            return None, error_response(
                "validation_error",
                "plan_revision_id must be a non-empty speech-plan revision ID.",
                422,
            )
        return value, None

    inline_credential_error = context.guards.inline_credential_error
    connection_scope_error = context.guards.connection_scope_error
    require_scope = context.guards.require_scope
    mutation_idempotency_key = idempotency.require_key
    idempotency_failure = idempotency.failure

    @app.get("/api/v1/sessions/<session_id>/generation/summary")
    @require_scope("app.read")
    @require_session_action(context, ProjectAction.READ)
    def generation_summary(session_id: str):
        try:
            return public_response(get_generation_summary(database, session_id))
        except KeyError:
            return error_response("not_found", "Project not found.", 404)

    @app.post("/api/v1/sessions/<session_id>/generation-plan")
    @require_scope("app.write")
    @require_session_action(context, ProjectAction.EDIT)
    def generation_plan_create(session_id: str):
        payload = GenerationPlanCreate.model_validate(request.get_json(silent=True) or {})
        if rejected := inline_credential_error(payload.settings):
            return rejected
        if rejected := connection_scope_error(
            payload.settings,
            where="generation_plan",
            workspace_id=None,
            session_id=session_id,
            flat_sections=GENERATION_SECTIONS,
        ):
            return rejected
        try:
            result = generation.create_plan(
                session_id,
                source_revision_id=payload.source_revision_id,
                segments=[item.model_dump(exclude_unset=True) for item in payload.segments],
                settings=payload.settings,
            )
        except KeyError:
            return error_response("not_found", "Project, source or speech plan not found.", 404)
        except ValueError as error:
            return error_response("validation_error", str(error), 422)
        return public_response(result), 201

    @app.post("/api/v1/sessions/<session_id>/generation-plan/topology")
    @require_scope("app.write")
    @require_session_action(context, ProjectAction.EDIT)
    def generation_plan_topology(session_id: str):
        payload = GenerationPlanTopologyRequest.model_validate(request.get_json(silent=True) or {})
        raw_etag = request.headers.get("If-Match", "").strip('W/" ')
        if not raw_etag:
            return error_response(
                "precondition_required",
                "If-Match must contain the current plan revision ID.",
                428,
            )
        if raw_etag != payload.expected_revision_id:
            return error_response(
                "revision_conflict",
                "The request revision does not match If-Match.",
                409,
            )
        idempotency_key, idempotency_error = mutation_idempotency_key()
        if idempotency_error is not None:
            return idempotency_error
        if idempotency_key is None:
            return error_response(
                "idempotency_key_required",
                "Speech-block topology revisions require Idempotency-Key.",
                400,
            )
        operation = payload.model_dump(exclude={"expected_revision_id"}, exclude_none=True)
        try:
            with database.immediate_session() as db_session:
                require_generation_resource_access(
                    db_session, "session", session_id, ProjectAction.EDIT
                )
                reservation = services.idempotency.begin(
                    db_session,
                    principal=idempotency.principal(),
                    operation_id="reviseGenerationPlanTopology",
                    idempotency_key=idempotency_key,
                    payload={
                        "session_id": session_id,
                        "expected_revision_id": payload.expected_revision_id,
                        **operation,
                    },
                )
                if reservation.response is not None:
                    result, status_code = reservation.response
                    response = public_response(result)
                    response.status_code = status_code
                    response.headers["Idempotency-Replayed"] = "true"
                    response.headers["ETag"] = f'"{result["plan_revision_id"]}"'
                    return response
                result = generation.revise_topology_in_session(
                    db_session,
                    session_id,
                    payload.expected_revision_id,
                    operation,
                )
                stored = compact_topology_receipt(result)
                services.idempotency.complete(
                    db_session,
                    reservation,
                    response=stored,
                    status_code=201,
                    resource_kind="generation_plan_revision",
                    resource_id=result["plan_revision_id"],
                )
                shown = result if request.args.get("view") == "full" else stored
        except (IdempotencyConflict, IdempotencyInProgress, ValueError) as error:
            if isinstance(error, WorkspaceRevisionConflict):
                return error_response("revision_conflict", str(error), 409)
            return idempotency_failure(error)
        except KeyError:
            return error_response(
                "not_found",
                "Project, generation plan or passage not found.",
                404,
            )
        response = public_response(shown)
        response.status_code = 201
        response.headers["Idempotency-Replayed"] = "false"
        response.headers["ETag"] = f'"{result["plan_revision_id"]}"'
        return response

    @app.get("/api/v1/sessions/<session_id>/generation-plan/revisions")
    @require_scope("app.read")
    @require_session_action(context, ProjectAction.READ)
    def generation_plan_revisions(session_id: str):
        from .generation_review import parse_summary_flag, revision_history

        try:
            # Lists are always short; the legacy flag is still validated so
            # malformed values answer 422 and older servers keep working.
            parse_summary_flag(request.args.get("summary"))
            result = revision_history(
                database,
                session_id,
                limit=int(request.args.get("limit", 50)),
                before_revision_number=int(request.args["before_revision_number"])
                if "before_revision_number" in request.args
                else None,
                generation_run_id=request.args.get("generation_run_id") or None,
            )
        except KeyError:
            return error_response("not_found", "Project or generation run not found.", 404)
        except ValueError as error:
            return error_response("validation_error", str(error), 422)
        return public_response(result)

    @app.get("/api/v1/sessions/<session_id>/generation-plan/revisions/<revision_id>")
    @require_scope("app.read")
    @require_session_action(context, ProjectAction.READ)
    def generation_plan_revision_detail(session_id: str, revision_id: str):
        from .generation_review import revision_detail

        try:
            return public_response(revision_detail(database, session_id, revision_id))
        except KeyError:
            return error_response("not_found", "Project, source or speech plan not found.", 404)
        except ValueError as error:
            return error_response("validation_error", str(error), 422)

    @app.post("/api/v1/sessions/<session_id>/generation-plan/topology/batch")
    @require_scope("app.write")
    @require_session_action(context, ProjectAction.EDIT)
    def generation_plan_topology_batch(session_id: str):
        from ..http.schemas import GenerationPlanBatchRequest
        from .generation_review import revise_topology_batch_in_session

        payload = GenerationPlanBatchRequest.model_validate(request.get_json(silent=True) or {})
        raw_etag = request.headers.get("If-Match", "").strip('W/" ')
        if not raw_etag:
            return error_response(
                "precondition_required",
                "If-Match must contain the current speech-plan revision ID.",
                428,
            )
        if raw_etag != payload.expected_revision_id:
            return error_response(
                "revision_conflict", "The request revision does not match If-Match.", 409
            )
        idempotency_key, idempotency_error = mutation_idempotency_key()
        if idempotency_error is not None:
            return idempotency_error
        if idempotency_key is None:
            return error_response(
                "idempotency_key_required", "Atomic topology batches require Idempotency-Key.", 400
            )
        request_payload = {"session_id": session_id, **payload.model_dump(exclude_none=True)}
        try:
            with database.immediate_session() as db_session:
                require_generation_resource_access(
                    db_session, "session", session_id, ProjectAction.EDIT
                )
                reservation = services.idempotency.begin(
                    db_session,
                    principal=idempotency.principal(),
                    operation_id="reviseGenerationPlanTopologyBatch",
                    idempotency_key=idempotency_key,
                    payload=request_payload,
                )
                if reservation.response is not None:
                    result, status_code = reservation.response
                    response = public_response(result)
                    response.status_code = status_code
                    response.headers["Idempotency-Replayed"] = "true"
                    response.headers["ETag"] = f'"{result["plan_revision_id"]}"'
                    return response
                result = revise_topology_batch_in_session(
                    generation,
                    db_session,
                    session_id,
                    payload.expected_revision_id,
                    [operation.model_dump(exclude_none=True) for operation in payload.operations],
                )
                stored = compact_topology_receipt(result)
                services.idempotency.complete(
                    db_session,
                    reservation,
                    response=stored,
                    status_code=201,
                    resource_kind="generation_plan_revision",
                    resource_id=result["plan_revision_id"],
                )
                shown = result if request.args.get("view") == "full" else stored
        except WorkspaceRevisionConflict as error:
            return error_response("revision_conflict", str(error), 409)
        except (IdempotencyConflict, IdempotencyInProgress, ValueError) as error:
            return idempotency_failure(error)
        except KeyError:
            return error_response(
                "not_found", "Project, generation plan or passage not found.", 404
            )
        response = public_response(shown)
        response.status_code = 201
        response.headers["Idempotency-Replayed"] = "false"
        response.headers["ETag"] = f'"{result["plan_revision_id"]}"'
        return response

    @app.get("/api/v1/sessions/<session_id>/generation-segments")
    @require_scope("app.read")
    @require_session_action(context, ProjectAction.READ)
    def generation_segment_list(session_id: str):
        def optional_bool_arg(name: str, *, default: bool | None = None) -> bool | None:
            raw = request.args.get(name)
            if raw is None:
                return default
            normalized = raw.strip().lower()
            if normalized not in {"true", "false"}:
                raise ValueError(f"{name} must be true or false.")
            return normalized == "true"

        try:
            marked = optional_bool_arg("marked")
            result = generation.list_segments(
                session_id,
                cursor=request.args.get("cursor", 0, type=int),
                limit=request.args.get("limit", 100, type=int),
                status=request.args.get("status"),
                marked=marked,
                verification=request.args.get("verification"),
                generation_run_id=request.args.get("generation_run_id"),
                audio_version_side=request.args.get("audio_version_side", "after"),
                take_history=request.args.get("take_history", "full"),
                plan_revision_id=request.args.get("plan_revision_id"),
                view=request.args.get("view", "full"),
                fields=request.args["fields"].split(",") if "fields" in request.args else None,
                segment_ids=request.args["segment_ids"].split(",")
                if "segment_ids" in request.args
                else None,
                end_ordinal=int(request.args["end_ordinal"])
                if "end_ordinal" in request.args
                else None,
                around_ordinal=int(request.args["around_ordinal"])
                if "around_ordinal" in request.args
                else None,
                source_cue_id=request.args.get("source_cue_id"),
                radius=int(request.args.get("radius", 2)),
                q=request.args.get("q"),
                match_case=optional_bool_arg("match_case", default=False) is True,
                whole_word=optional_bool_arg("whole_word", default=False) is True,
                text_field=request.args.get("text_field", "text"),
                boundary_flags=optional_bool_arg("boundary_flags"),
                operation=request.args.get("operation", "summary"),
                doubtful_only=optional_bool_arg("doubtful_only", default=False) is True,
            )
        except KeyError:
            return error_response(
                "not_found",
                "Project or generation run not found.",
                404,
            )
        except ValueError as error:
            return error_response(
                "validation_error", str(error), 422, getattr(error, "details", None)
            )
        return public_response(result)

    @app.patch("/api/v1/sessions/<session_id>/generation-segments")
    @require_scope("app.write")
    @require_session_action(context, ProjectAction.EDIT)
    def generation_segments_update(session_id: str):
        payload = GenerationSegmentBatchUpdate.model_validate(request.get_json(silent=True) or {})
        clearable = {"optimized_text", "voice_id", "voice", "language", "silence_after_ms"}
        updates = []
        for item in payload.updates:
            changes = item.changes.model_dump(exclude_unset=True)
            if not changes:
                return error_response(
                    "validation_error",
                    "Every generation segment update requires at least one change.",
                    422,
                )
            null_fields = [
                key for key, value in changes.items() if value is None and key not in clearable
            ]
            if null_fields:
                return error_response(
                    "validation_error",
                    f"{', '.join(null_fields)} cannot be null.",
                    422,
                )
            updates.append(
                {
                    "id": item.id,
                    "revision": item.revision,
                    "changes": changes,
                }
            )
        idempotency_key, idempotency_error = mutation_idempotency_key()
        if idempotency_error is not None:
            return idempotency_error
        viewed_revision_id, revision_error = optional_plan_revision_arg()
        if revision_error is not None:
            return revision_error
        try:
            result = write_project_segments_settings(
                database,
                services.paths,
                services.workspace_settings,
                generation,
                session_id=session_id,
                updates=updates,
                idempotency=services.idempotency,
                principal=idempotency.principal(),
                idempotency_key=idempotency_key,
                viewed_revision_id=viewed_revision_id,
            )
        except (IdempotencyConflict, IdempotencyInProgress, ValueError) as error:
            if isinstance(error, WorkspaceRevisionConflict):
                return error_response("revision_conflict", str(error), 409)
            return idempotency_failure(error)
        except KeyError:
            return error_response(
                "not_found",
                "Project or generation passage not found.",
                404,
            )
        response = public_response(result.value)
        response.status_code = result.status_code
        if result.replayed:
            response.headers["Idempotency-Replayed"] = "true"
        return response

    @app.patch("/api/v1/generation-segments/<segment_id>")
    @require_scope("app.write")
    @require_session_action(context, ProjectAction.EDIT, resource="segment")
    def generation_segment_update(segment_id: str):
        payload = GenerationSegmentUpdate.model_validate(request.get_json(silent=True) or {})
        changes = payload.model_dump(exclude_unset=True)
        clearable = {"optimized_text", "voice_id", "voice", "language", "silence_after_ms"}
        null_fields = [
            key for key, value in changes.items() if value is None and key not in clearable
        ]
        if null_fields:
            return error_response(
                "validation_error",
                f"{', '.join(null_fields)} cannot be null.",
                422,
            )
        idempotency_key, idempotency_error = mutation_idempotency_key()
        if idempotency_error is not None:
            return idempotency_error
        raw_etag = request.headers.get("If-Match", "").strip('W/" ')
        try:
            expected = int(raw_etag)
        except ValueError:
            return error_response(
                "precondition_required",
                "If-Match must contain the current segment revision.",
                428,
            )
        viewed_revision_id, revision_error = optional_plan_revision_arg()
        if revision_error is not None:
            return revision_error
        try:
            result = write_project_segment_settings(
                database,
                services.paths,
                services.workspace_settings,
                generation,
                segment_id=segment_id,
                expected_revision=expected,
                changes=changes,
                idempotency=services.idempotency,
                principal=idempotency.principal(),
                idempotency_key=idempotency_key,
                viewed_revision_id=viewed_revision_id,
            )
        except (IdempotencyConflict, IdempotencyInProgress, ValueError) as error:
            if isinstance(error, WorkspaceRevisionConflict):
                return error_response("revision_conflict", str(error), 409)
            if idempotency_key is not None:
                return idempotency_failure(error)
            return error_response("validation_error", str(error), 422)
        except KeyError:
            return error_response("not_found", "Generation segment not found.", 404)
        response = public_response(result.value)
        response.status_code = result.status_code
        if result.replayed:
            response.headers["Idempotency-Replayed"] = "true"
        response.headers["ETag"] = f'"{result.value["revision"]}"'
        return response

    @app.post("/api/v1/generation-segments/<segment_id>/takes/<take_id>/select")
    @require_scope("app.write")
    @require_session_action(context, ProjectAction.EDIT, resource="segment")
    def generation_take_select(segment_id: str, take_id: str):
        idempotency_key, idempotency_error = mutation_idempotency_key()
        if idempotency_error is not None:
            return idempotency_error
        raw_etag = request.headers.get("If-Match", "").strip('W/" ')
        try:
            expected = int(raw_etag)
        except ValueError:
            return error_response(
                "precondition_required",
                "If-Match must contain the current segment revision.",
                428,
            )
        if idempotency_key is not None:
            try:
                with database.immediate_session() as db_session:
                    require_generation_resource_access(
                        db_session, "segment", segment_id, ProjectAction.EDIT
                    )
                    reservation = services.idempotency.begin(
                        db_session,
                        principal=idempotency.principal(),
                        operation_id="selectGenerationTake",
                        idempotency_key=idempotency_key,
                        payload={
                            "segment_id": segment_id,
                            "take_id": take_id,
                            "expected_revision": expected,
                        },
                    )
                    if reservation.response is not None:
                        result, status_code = reservation.response
                        response = public_response(result)
                        response.status_code = status_code
                        response.headers["Idempotency-Replayed"] = "true"
                        response.headers["ETag"] = f'"{result["revision"]}"'
                        return response
                    result = generation.select_take_in_session(
                        db_session, segment_id, take_id, expected
                    )
                    services.idempotency.complete(
                        db_session,
                        reservation,
                        response=result,
                        status_code=200,
                        resource_kind="generation_segment",
                        resource_id=segment_id,
                    )
            except (IdempotencyConflict, IdempotencyInProgress, ValueError) as error:
                if isinstance(error, WorkspaceRevisionConflict):
                    return error_response("revision_conflict", str(error), 409)
                if isinstance(error, ValueError):
                    return error_response("invalid_take", str(error), 409)
                return idempotency_failure(error)
            except KeyError:
                return error_response(
                    "not_found", "Generation segment or audio take not found.", 404
                )
            response = public_response(result)
            response.headers["ETag"] = f'"{result["revision"]}"'
            return response
        try:
            result = generation.select_take(segment_id, take_id, expected)
        except KeyError:
            return error_response("not_found", "Generation segment or audio take not found.", 404)
        except WorkspaceRevisionConflict as error:
            return error_response("revision_conflict", str(error), 409)
        except ValueError as error:
            return error_response("invalid_take", str(error), 409)
        response = public_response(result)
        response.headers["ETag"] = f'"{result["revision"]}"'
        return response

    @app.get("/api/v1/sessions/<session_id>/generation-runs")
    @require_scope("app.read")
    @require_session_action(context, ProjectAction.READ)
    def generation_run_list(session_id: str):
        view = request.args.get("view", "full")
        try:
            project_generation_run({}, view=view)
        except ValueError as error:
            return error_response("validation_error", str(error), 422)
        try:
            sessions.get(session_id)
        except KeyError:
            return error_response("not_found", "Project not found.", 404)
        requested_run_id = request.args.get("generation_run_id")
        if requested_run_id is not None:
            with database.snapshot_session() as db_session:
                require_generation_resource_access(
                    db_session, "session", session_id, ProjectAction.READ
                )
                run = db_session.get(GenerationRun, requested_run_id)
                if run is None or run.session_id != session_id:
                    return error_response(
                        "not_found", "Generation run not found in this project.", 404
                    )
                result = generation._run_payload(db_session, run)
            return public_response(
                {
                    "items": [
                        services.redactor.redact_value(project_generation_run(result, view=view))
                    ]
                }
            )
        raw_limit = request.args.get("limit")
        try:
            limit = int(raw_limit) if raw_limit is not None else None
            if limit is not None and not 1 <= limit <= 100:
                raise ValueError
        except ValueError:
            return error_response(
                "validation_error", "limit must be an integer from 1 through 100", 422
            )
        include_repairs = request.args.get("include_repairs", "true")
        if include_repairs not in {"true", "false"}:
            return error_response("validation_error", "include_repairs must be true or false", 422)
        runs = generation.list_runs(
            session_id,
            include_repairs=include_repairs == "true",
            limit=limit,
            view=view,
        )
        return public_response(
            {"items": [project_generation_run(item, view=view) for item in runs]}
        )

    @app.get("/api/v1/generation-runs/<run_id>")
    @require_scope("app.read")
    @require_session_action(context, ProjectAction.READ, resource="run")
    def generation_run_detail(run_id: str):
        view = request.args.get("view", "full")
        try:
            project_generation_run({}, view=view)
        except ValueError as error:
            return error_response("validation_error", str(error), 422)
        with database.snapshot_session() as db_session:
            require_generation_resource_access(db_session, "run", run_id, ProjectAction.READ)
            run = db_session.get(GenerationRun, run_id)
            if run is None:
                return error_response("not_found", "Generation run not found.", 404)
            result = generation._run_payload(db_session, run)
        return public_response(
            services.redactor.redact_value(project_generation_run(result, view=view))
        )

    @app.post("/api/v1/sessions/<session_id>/generation-runs")
    @require_scope("app.run")
    @require_session_action(context, ProjectAction.RUN)
    def generation_run_start(session_id: str):
        view = request.args.get("view", "full")
        try:
            project_generation_run({}, view=view)
        except ValueError as error:
            return error_response("validation_error", str(error), 422)
        payload = GenerationStartRequest.model_validate(request.get_json(silent=True) or {})
        if rejected := inline_credential_error(payload.run_override):
            return rejected
        if rejected := inline_credential_error(payload.selected_segment_override):
            return rejected
        if rejected := connection_scope_error(
            payload.run_override,
            payload.selected_segment_override,
            where="generation_run",
            workspace_id=None,
            session_id=session_id,
            flat_sections=GENERATION_SECTIONS,
            compare_choices=False,
        ):
            return rejected

        def compare_choices() -> None:
            require_guest_run_choices(
                database,
                session_id,
                payload.run_override,
                payload.selected_segment_override,
                flat_sections=GENERATION_SECTIONS,
            )

        idempotency_key, idempotency_error = mutation_idempotency_key()
        if idempotency_error is not None:
            return idempotency_error
        if idempotency_key is not None:
            principal = idempotency.principal()
            request_payload = {
                "session_id": session_id,
                **payload.model_dump(mode="json"),
            }
            try:
                with database.immediate_session() as db_session:
                    require_generation_resource_access(
                        db_session, "session", session_id, ProjectAction.RUN
                    )
                    reservation = services.idempotency.begin(
                        db_session,
                        principal=principal,
                        operation_id="startGenerationRun",
                        idempotency_key=idempotency_key,
                        payload=request_payload,
                    )
                    if reservation.response is not None:
                        result, status_code = reservation.response
                        response = public_response(project_generation_run(result, view=view))
                        response.status_code = status_code
                        response.headers["Idempotency-Replayed"] = "true"
                        return response
                    # After the stored answer: what the project has may have changed.
                    compare_choices()
            except (IdempotencyConflict, IdempotencyInProgress) as error:
                return idempotency_failure(error)
            except ValueError as error:
                return generation_failure(error)

            reservation_id = reservation.record.id

            def abandon_generation_reservation() -> None:
                try:
                    with database.immediate_session() as db_session:
                        fresh = services.idempotency.load_in_progress(
                            db_session, reservation_id, principal=principal
                        )
                        services.idempotency.abandon_in_progress(db_session, fresh)
                except (IdempotencyInProgress, KeyError):
                    # A completed reservation must never be deleted.  A process
                    # crash can also intentionally leave its marker for stale
                    # recovery rather than turning it into a second execution.
                    pass

            try:
                prepared = generation.prepare_start(
                    session_id,
                    run_override=payload.run_override,
                    selected_segment_override=payload.selected_segment_override,
                    segment_ids=payload.segment_ids,
                    generation_run_id=payload.generation_run_id,
                    settings_source=payload.settings_source,
                    settings_source_run_id=payload.settings_source_run_id,
                    operation=payload.operation,
                    speech_plan_revision_id=payload.speech_plan_revision_id,
                    stale_only=payload.stale_only,
                    missing_only=payload.missing_only,
                    expected_selection_hash=payload.expected_selection_hash,
                    allow_without_speaker_plan=payload.allow_without_speaker_plan,
                )
            except KeyError:
                abandon_generation_reservation()
                return error_response("not_found", "Project not found.", 404)
            except ValueError as error:
                abandon_generation_reservation()
                return generation_failure(error)
            except Exception:
                abandon_generation_reservation()
                raise

            try:
                with database.immediate_session() as db_session:
                    require_generation_resource_access(
                        db_session, "session", session_id, ProjectAction.RUN
                    )
                    reservation = services.idempotency.load_in_progress(
                        db_session, reservation_id, principal=principal
                    )
                    result = generation.start_in_session(db_session, session_id, prepared=prepared)
                    services.idempotency.complete(
                        db_session,
                        reservation,
                        response=result,
                        status_code=202,
                        resource_kind="generation_run",
                        resource_id=str(result["id"]),
                    )
            except (IdempotencyConflict, IdempotencyInProgress) as error:
                return idempotency_failure(error)
            except KeyError:
                abandon_generation_reservation()
                return error_response("not_found", "Project not found.", 404)
            except ValueError as error:
                abandon_generation_reservation()
                return generation_failure(error)
            except Exception:
                abandon_generation_reservation()
                raise
            finally:
                generation.cleanup_prepared_start(prepared)
            return public_response(project_generation_run(result, view=view)), 202
        compare_choices()
        try:
            result = generation.start(
                session_id,
                run_override=payload.run_override,
                selected_segment_override=payload.selected_segment_override,
                segment_ids=payload.segment_ids,
                generation_run_id=payload.generation_run_id,
                settings_source=payload.settings_source,
                settings_source_run_id=payload.settings_source_run_id,
                operation=payload.operation,
                speech_plan_revision_id=payload.speech_plan_revision_id,
                stale_only=payload.stale_only,
                missing_only=payload.missing_only,
                expected_selection_hash=payload.expected_selection_hash,
                allow_without_speaker_plan=payload.allow_without_speaker_plan,
            )
        except KeyError:
            return error_response("not_found", "Project not found.", 404)
        except ValueError as error:
            return generation_failure(error)
        return public_response(project_generation_run(result, view=view)), 202

    @app.post("/api/v1/sessions/<session_id>/generation-admissions")
    @require_scope("app.run")
    @require_session_action(context, ProjectAction.RUN)
    def generation_admission_create(session_id: str):
        payload = GenerationStartRequest.model_validate(request.get_json(silent=True) or {})
        if rejected := inline_credential_error(payload.run_override):
            return rejected
        if rejected := inline_credential_error(payload.selected_segment_override):
            return rejected
        if rejected := connection_scope_error(
            payload.run_override,
            payload.selected_segment_override,
            where="generation_run",
            workspace_id=None,
            session_id=session_id,
            flat_sections=GENERATION_SECTIONS,
            compare_choices=False,
        ):
            return rejected
        key = str(request.headers.get("Idempotency-Key") or "").strip()
        if not key:
            return error_response(
                "idempotency_key_required", "Generation admission requires Idempotency-Key.", 400
            )
        request_fields = payload.model_dump(mode="json")
        traceparent = str(request.headers.get("traceparent") or "").strip()
        if not re.fullmatch(
            r"[0-9a-fA-F]{2}-[0-9a-fA-F]{32}-[0-9a-fA-F]{16}-[0-9a-fA-F]{2}", traceparent
        ):
            traceparent = ""
        try:
            with database.snapshot_session() as db_session:
                require_generation_resource_access(
                    db_session, "session", session_id, ProjectAction.RUN
                )
                answered = services.idempotency.replay_if_present(
                    db_session,
                    principal=idempotency.principal(),
                    operation_id="admitGenerationRun",
                    idempotency_key=key,
                    payload={"session_id": session_id, **request_fields},
                )
            if answered is None:
                # A stored answer is given whatever the project has chosen since.
                require_guest_run_choices(
                    database,
                    session_id,
                    payload.run_override,
                    payload.selected_segment_override,
                    flat_sections=GENERATION_SECTIONS,
                )
                # Asked before the job exists; the worker prepares with the answer.
                generation.keep_installed_model(
                    session_id,
                    run_override=payload.run_override,
                    selected_segment_override=payload.selected_segment_override,
                    settings_source=payload.settings_source,
                    settings_source_run_id=payload.settings_source_run_id,
                    generation_run_id=payload.generation_run_id,
                    operation=payload.operation,
                )
            with database.immediate_session() as db_session:
                require_generation_resource_access(
                    db_session, "session", session_id, ProjectAction.RUN
                )
                reservation = services.idempotency.begin(
                    db_session,
                    principal=idempotency.principal(),
                    operation_id="admitGenerationRun",
                    idempotency_key=key,
                    payload={"session_id": session_id, **request_fields},
                )
                if reservation.response is not None:
                    result, status_code = reservation.response
                    replayed = True
                else:
                    result = admit_generation_in_session(
                        db_session,
                        jobs,
                        generation,
                        session_id,
                        request_fields,
                        request_id=str(getattr(g, "request_id", "")),
                        traceparent=traceparent or None,
                    )
                    services.idempotency.complete(
                        db_session,
                        reservation,
                        response=result,
                        status_code=202,
                        resource_kind="job",
                        resource_id=result["job_id"],
                    )
                    status_code = 202
                    replayed = False
        except (IdempotencyConflict, IdempotencyInProgress) as error:
            return idempotency_failure(error)
        except KeyError:
            return error_response("not_found", "Project not found.", 404)
        except GenerationAdmissionStaleInputs as error:
            return error_response("generation_admission_stale_inputs", str(error), 409)
        except ValueError as error:
            return generation_failure(error)
        g.audit_resource_kind = "job"
        g.audit_resource_id = result["job_id"]
        response = public_response(result)
        response.status_code = status_code
        response.headers["Idempotency-Replayed"] = "true" if replayed else "false"
        return response

    @app.post("/api/v1/sessions/<session_id>/generation-runs/preview")
    @require_scope("app.run")
    @require_session_action(context, ProjectAction.RUN)
    def generation_run_preview(session_id: str):
        payload = GenerationStartRequest.model_validate(request.get_json(silent=True) or {})
        if rejected := inline_credential_error(payload.run_override):
            return rejected
        if rejected := inline_credential_error(payload.selected_segment_override):
            return rejected
        if rejected := connection_scope_error(
            payload.run_override,
            payload.selected_segment_override,
            where="generation_run",
            workspace_id=None,
            session_id=session_id,
            flat_sections=GENERATION_SECTIONS,
        ):
            return rejected
        try:
            result = generation.preview_selection(
                session_id,
                run_override=payload.run_override,
                selected_segment_override=payload.selected_segment_override,
                segment_ids=payload.segment_ids,
                generation_run_id=payload.generation_run_id,
                settings_source=payload.settings_source,
                settings_source_run_id=payload.settings_source_run_id,
                operation=payload.operation,
                speech_plan_revision_id=payload.speech_plan_revision_id,
                stale_only=payload.stale_only,
                missing_only=payload.missing_only,
            )
        except KeyError:
            return error_response("not_found", "Project not found.", 404)
        except ValueError as error:
            return generation_failure(error)
        return public_response(result), 200

    @app.post("/api/v1/generation-runs/<run_id>/pause")
    @require_scope("app.run")
    @require_session_action(context, ProjectAction.CANCEL_ANY, resource="run")
    def generation_run_pause(run_id: str):
        try:
            return public_response(generation.request_pause(run_id)), 202
        except KeyError:
            return error_response("not_found", "Generation run not found.", 404)
        except ValueError as error:
            return error_response("invalid_state", str(error), 409)

    @app.post("/api/v1/generation-runs/<run_id>/resume")
    @require_scope("app.run")
    @require_session_action(context, ProjectAction.RUN, resource="run")
    def generation_run_resume(run_id: str):
        try:
            return public_response(generation.resume(run_id)), 202
        except KeyError:
            return error_response("not_found", "Generation run not found.", 404)
        except ValueError as error:
            return error_response("invalid_state", str(error), 409)

    @app.post("/api/v1/generation-runs/<run_id>/repair-timing")
    @require_scope("app.run")
    @require_session_action(context, ProjectAction.RUN, resource="run")
    def generation_run_repair_timing(run_id: str):
        """Preview or admit a durable timing-only repair for completed voiceover audio."""
        body = request.get_json(silent=True)
        if body is None and request.get_data(cache=True):
            # Malformed JSON must not be read as an empty body: that would
            # admit a real repair from a request the client never completed.
            return error_response("invalid_request", "Request body must be valid JSON.", 400)
        payload = TimingRepairRequest.model_validate(body if body is not None else {})
        idempotency_key, idempotency_error = mutation_idempotency_key()
        if idempotency_error is not None:
            if not payload.preview:
                return idempotency_error
            # A preview without retry identity keeps reading the queue state
            # and admitting its job, as it did before replay was supported.
            idempotency_key = None
        operation_id = (
            "previewGenerationTimingRepair" if payload.preview else "repairExistingGenerationTiming"
        )
        try:
            with database.immediate_session() as db_session:
                require_generation_resource_access(db_session, "run", run_id, ProjectAction.RUN)
                reservation = None
                if idempotency_key is not None:
                    principal = idempotency.principal()
                    reservation = services.idempotency.begin(
                        db_session,
                        principal=principal,
                        operation_id=operation_id,
                        idempotency_key=idempotency_key,
                        payload={"generation_run_id": run_id},
                    )
                    if reservation.response is not None:
                        result, status_code = reservation.response
                        response = public_response(result)
                        response.status_code = status_code
                        response.headers["Idempotency-Replayed"] = "true"
                        return response
                result = services.timing_repairs.request_in_session(
                    db_session, run_id, preview=payload.preview
                )
                status_code = 200 if result["reused_job"] else 202
                if reservation is not None:
                    services.idempotency.complete(
                        db_session,
                        reservation,
                        response=result,
                        status_code=status_code,
                        resource_kind="job",
                        resource_id=result["job_id"],
                    )
        except (IdempotencyConflict, IdempotencyInProgress) as error:
            return idempotency_failure(error)
        except KeyError:
            return error_response("not_found", "Generation run not found.", 404)
        except ValueError as error:
            return error_response("invalid_state", str(error), 409)
        return public_response(result), status_code

    @app.post("/api/v1/generation-runs/<run_id>/cancel")
    @require_scope("app.cancel")
    @require_session_action(context, ProjectAction.CANCEL_ANY, resource="run")
    def generation_run_cancel(run_id: str):
        try:
            return public_response(generation.cancel(run_id)), 202
        except KeyError:
            return error_response("not_found", "Generation run not found.", 404)

    @app.delete("/api/v1/generation-runs/<run_id>")
    @require_scope("app.run")
    @require_session_action(context, ProjectAction.EDIT, resource="run")
    def generation_run_delete(run_id: str):
        try:
            generation.delete_run(run_id)
        except KeyError:
            return error_response("not_found", "Generation run not found.", 404)
        except ValueError as error:
            return error_response("invalid_state", str(error), 409)
        return "", 204

    @app.get("/api/v1/sessions/<session_id>/output-assemblies/latest")
    @require_scope("app.read")
    @require_session_action(context, ProjectAction.READ)
    def output_assembly_latest(session_id: str):
        try:
            sessions.get(session_id)
        except KeyError:
            return error_response("not_found", "Project not found.", 404)
        return public_response({"item": services.assemblies.latest(session_id)})

    @app.get("/api/v1/sessions/<session_id>/export-audio")
    @require_scope("app.read")
    @require_session_action(context, ProjectAction.READ)
    def export_audio_version(session_id: str):
        try:
            sessions.get(session_id)
        except KeyError:
            return error_response("not_found", "Project not found.", 404)
        with database.snapshot_session() as db_session:
            return public_response(
                {
                    **describe_export_audio(db_session, session_id),
                    "current_recordings": current_recordings(db_session, session_id),
                }
            )

    @app.post("/api/v1/sessions/<session_id>/output-assemblies")
    @require_scope("app.write")
    @require_session_action(context, ProjectAction.RUN)
    def output_assembly_create(session_id: str):
        payload = OutputAssemblyCreateRequest.model_validate(request.get_json(silent=True) or {})
        if rejected := inline_credential_error(payload.run_override):
            return rejected
        if rejected := connection_scope_error(
            payload.run_override,
            where="output_assembly",
            workspace_id=None,
            session_id=session_id,
            flat_sections=EXPORT_SECTIONS,
            compare_choices=False,
        ):
            return rejected

        def compare_choices() -> None:
            require_guest_run_choices(
                database, session_id, payload.run_override, flat_sections=EXPORT_SECTIONS
            )

        idempotency_key, idempotency_error = mutation_idempotency_key()
        if idempotency_error is not None:
            return idempotency_error
        if idempotency_key is not None:
            reservation_id = None
            principal = idempotency.principal()

            def abandon_assembly_reservation():
                if reservation_id is None:
                    return
                try:
                    with database.immediate_session() as db_session:
                        pending = services.idempotency.load_in_progress(
                            db_session, reservation_id, principal=principal
                        )
                        services.idempotency.abandon_in_progress(db_session, pending)
                except (IdempotencyInProgress, KeyError):
                    pass

            try:
                with database.immediate_session() as db_session:
                    require_generation_resource_access(
                        db_session, "session", session_id, ProjectAction.RUN
                    )
                    reservation = services.idempotency.begin(
                        db_session,
                        principal=principal,
                        operation_id="createOutputAssembly",
                        idempotency_key=idempotency_key,
                        payload={
                            "session_id": session_id,
                            **payload.model_dump(mode="json"),
                        },
                    )
                    if reservation.response is not None:
                        result, status_code = reservation.response
                        response = public_response(result)
                        response.status_code = status_code
                        response.headers["Idempotency-Replayed"] = "true"
                        return response
                    compare_choices()
                    reservation_id = reservation.record.id
                prepared = services.assemblies.prepare(
                    session_id,
                    generation_run_id=payload.generation_run_id,
                    audio_version_side=payload.audio_version_side,
                    run_override=payload.run_override,
                )
                with database.immediate_session() as db_session:
                    require_generation_resource_access(
                        db_session, "session", session_id, ProjectAction.RUN
                    )
                    reservation = services.idempotency.load_in_progress(
                        db_session, reservation_id, principal=principal
                    )
                    result = services.assemblies.create_in_session(
                        db_session,
                        session_id,
                        generation_run_id=payload.generation_run_id,
                        prepared=prepared,
                    )
                    services.idempotency.complete(
                        db_session,
                        reservation,
                        response=result,
                        status_code=202,
                        resource_kind="output_assembly",
                        resource_id=str(result["id"]),
                    )
            except (IdempotencyConflict, IdempotencyInProgress) as error:
                abandon_assembly_reservation()
                return idempotency_failure(error)
            except KeyError:
                abandon_assembly_reservation()
                return error_response("not_found", "Project or generation run not found.", 404)
            except ValueError as error:
                abandon_assembly_reservation()
                return error_response("assembly_unavailable", str(error), 409)
            except Exception:
                abandon_assembly_reservation()
                raise
            return public_response(result), 202
        compare_choices()
        try:
            result = services.assemblies.create(
                session_id,
                generation_run_id=payload.generation_run_id,
                audio_version_side=payload.audio_version_side,
                run_override=payload.run_override,
            )
        except KeyError:
            return error_response("not_found", "Project or generation run not found.", 404)
        except ValueError as error:
            return error_response("assembly_unavailable", str(error), 409)
        return public_response(result), 202

    @app.post("/api/v1/sessions/<session_id>/output-mix-preview")
    @require_scope("app.run")
    @require_session_action(context, ProjectAction.RUN)
    def output_mix_preview(session_id: str):
        """Queue a bounded audio preview from server-resolved mix inputs."""

        from ..access.contracts import AccessDenied
        from ..access.output_mix_policy import require_output_mix_access
        from ..accounts.execution_actor import execution_actor_scope
        from ..artifacts.output_media_source import resolve_output_media_source

        payload = OutputMixPreviewRequest.model_validate(request.get_json(silent=True) or {})
        access = context.guards.access_context()
        mix_fields = (
            "mix_source_gain_db",
            "mix_voice_gain_db",
            "mix_voice_lufs",
            "mix_ducking",
            "mix_attack_ms",
            "mix_release_ms",
        )
        try:
            with database.immediate_session() as db_session, execution_actor_scope(access.actor):
                require_generation_resource_access(
                    db_session, "session", session_id, ProjectAction.RUN
                )
                record = db_session.get(SessionRecord, session_id)
                if record is None:
                    return error_response("not_found", "Project not found.", 404)
                if record.workflow_kind != "voiceover":
                    return error_response(
                        "mix_preview_unavailable",
                        "Soundtrack mix previews are available for voiceover projects.",
                        409,
                    )
                try:
                    selected_source = resolve_output_media_source(db_session, session_id)
                except ValueError:
                    return error_response(
                        "mix_preview_unavailable",
                        "Render and review the current media edit before previewing the soundtrack mix.",
                        409,
                    )
                source_resolution = selected_source.source
                source = source_resolution.artifact
                if source is None or not source_resolution.has_audio:
                    return error_response(
                        "mix_preview_unavailable",
                        "Attach an audio or video source before previewing the soundtrack mix.",
                        409,
                    )
                assembly_artifact_id = db_session.scalar(
                    select(OutputAssembly.artifact_id)
                    .where(
                        OutputAssembly.session_id == session_id,
                        OutputAssembly.generation_run_id == payload.generation_run_id,
                        func.coalesce(
                            OutputAssembly.settings_json["audio_version_side"].as_string(), "after"
                        )
                        == payload.audio_version_side,
                        OutputAssembly.status == "completed",
                        OutputAssembly.artifact_id.is_not(None),
                    )
                    .order_by(OutputAssembly.created_at.desc())
                )
                if assembly_artifact_id is None:
                    return error_response(
                        "mix_preview_unavailable",
                        "Assemble the selected audio version before previewing its soundtrack mix.",
                        409,
                    )
                dubbing_artifact_id = db_session.scalar(
                    select(Artifact.id).where(
                        Artifact.id == assembly_artifact_id, Artifact.state != "deleted"
                    )
                )
                if dubbing_artifact_id is None:
                    return error_response(
                        "mix_preview_unavailable",
                        "The selected audio version's assembly is unavailable.",
                        409,
                    )
                captured = require_output_mix_access(
                    db_session, session_id, source.id, dubbing_artifact_id
                )
                if captured is None:
                    raise AccessDenied()
                job = jobs.enqueue_in_session(
                    db_session,
                    "output.mix_preview",
                    {
                        "session_id": session_id,
                        "generation_run_id": payload.generation_run_id,
                        "source_artifact_id": source.id,
                        "dubbing_artifact_id": dubbing_artifact_id,
                        "source_content_hash": captured.source.content_hash,
                        "dubbing_content_hash": captured.dubbing.content_hash,
                        "source_edit_revision_id": selected_source.edit_revision_id,
                        "source_edit_content_hash": selected_source.edit_content_hash,
                        "start_seconds": payload.start_seconds,
                        "duration_seconds": payload.duration_seconds,
                        "settings": {field: getattr(payload, field) for field in mix_fields},
                    },
                    session_id=session_id,
                    workspace_id=captured.workspace_id,
                    project_id=captured.project_id,
                    resource_keys=[f"session:{session_id}"],
                )
        except KeyError:
            return error_response("not_found", "Mix preview input not found.", 404)
        return public_response(_job_payload(job)), 202
