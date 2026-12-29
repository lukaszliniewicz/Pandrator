"""Authenticated, optimistic and idempotent performance-planning API."""

from __future__ import annotations

from typing import cast

from flask import jsonify, request
from sqlalchemy import select

from . import models as m
from . import performance_entries, plan_blocks
from . import performance_plans as plans
from .access.contracts import ProjectAction
from .access.session_policy import require_session_access
from .guest_choices import require_guest_markup, resolved_sections
from .guest_run_choices import require_guest_run_choices
from .idempotency import IdempotencyConflict, IdempotencyInProgress
from .performance_read_projections import (
    PERFORMANCE_PLAN_VIEWS,
    intern_capability_profiles,
)
from .performance_schemas import (
    PerformanceAdoptRequest,
    PerformanceEditRequest,
    PerformanceLeaseRequest,
    PerformancePlanCreateRequest,
    PerformancePreviewRequest,
    PerformanceRenewRequest,
    PerformanceSubmitRequest,
)
from .project_choices import guest_is_asking
from .request_errors import error_message, not_found_response
from .settings_policy import RevisionConflict, adapt_runtime_settings
from .source_management import ACTIVE_JOB
from .speech_annotation_records import record_markup


def register_performance_routes(app, context) -> None:
    services, guards = context.services, context.guards
    base = "/api/v1/sessions/<session_id>/performance-plans"

    def failure(error):
        if isinstance(error, KeyError):
            return not_found_response(
                error, "Project, performance plan or batch not found.", guards.error_response
            )
        if isinstance(error, RevisionConflict):
            return guards.error_response("revision_conflict", str(error), 409)
        if isinstance(error, (IdempotencyConflict, IdempotencyInProgress)):
            return guards.error_response(
                error.code, str(error), 409, {"retryable": error.retryable}
            )
        return guards.error_response("validation_error", error_message(error), 422)

    def paging():
        offset, limit = (
            int(request.args.get("offset", 0)),
            int(request.args.get("limit", 50)),
        )
        if offset < 0 or not 1 <= limit <= 100:
            raise ValueError("Offset must be nonnegative and limit must be 1–100.")
        return offset, limit

    def read_view():
        value = request.args.get("view", "full")
        if value not in PERFORMANCE_PLAN_VIEWS:
            raise ValueError("view must be one of summary, annotations, full.")
        return value

    def include_units_query(default: bool) -> bool:
        value = request.args.get("include_units")
        if value is None:
            return default
        if value.lower() in {"true", "1"}:
            return True
        if value.lower() in {"false", "0"}:
            return False
        raise ValueError("include_units must be true or false.")

    def segment_ids_query() -> list[str] | None:
        value = request.args.get("segment_ids")
        if value is None:
            return None
        values = [part.strip() for part in value.split(",")]
        if not values or any(not item for item in values):
            raise ValueError("segment_ids must be a comma-separated list of IDs.")
        if len(values) > 100:
            raise ValueError("segment_ids may contain at most 100 IDs.")
        if len(set(values)) != len(values):
            raise ValueError("segment_ids must contain unique IDs.")
        if any(len(item) > 80 for item in values):
            raise ValueError("Each segment ID must be at most 80 characters.")
        return values

    def settings(session, session_id):
        if session.get(m.SessionRecord, session_id) is None:
            raise KeyError(session_id)
        effective = services.workspace_settings.get_in_session(
            session, session_id, "tts"
        )["effective"]
        return adapt_runtime_settings("tts", dict(effective))

    def saved_analysis_model(session, session_id, purpose):
        """The model the project's owner saved for this kind of analysis."""
        if not guest_is_asking():
            return None
        tts = resolved_sections(services.database, session, session_id, ("tts",))["tts"]
        preferences = tts.get("speech_analysis_preferences") or {}
        return (preferences.get(purpose) or {}).get("model_name") or None

    def write(session_id, operation, schema, callback, *, plan_id=None, batch_id=None):
        try:
            body = (
                schema.model_validate(request.get_json(silent=True) or {}).model_dump(
                    mode="json", by_alias=True
                )
                if schema
                else {}
            )
            key = request.headers.get("Idempotency-Key", "")
            try:
                services.idempotency.validate_key(key)
            except ValueError as error:
                return guards.error_response(
                    "idempotency_key_required", str(error), 400
                )
            with services.database.immediate_session() as session:
                if session.get(m.SessionRecord, session_id) is None:
                    raise KeyError(session_id)
                reservation = services.idempotency.begin(
                    session,
                    principal=guards.principal(),
                    operation_id=operation,
                    idempotency_key=key,
                    payload={
                        "session_id": session_id,
                        "plan_id": plan_id,
                        "batch_id": batch_id,
                        **body,
                    },
                )
                if reservation.response is not None:
                    payload, status = reservation.response
                    response = jsonify(payload)
                    response.status_code = status
                    response.headers["Idempotency-Replayed"] = "true"
                    return response
                plan = plans.get_plan(session, session_id, plan_id) if plan_id else None
                result, status = callback(session, plan, body)
                services.idempotency.complete(
                    session,
                    reservation,
                    response=result,
                    status_code=status,
                    resource_kind="performance_plan",
                    resource_id=result.get("id") or plan_id,
                )
            return jsonify(result), status
        except (
            ValueError,
            KeyError,
            RevisionConflict,
            IdempotencyConflict,
            IdempotencyInProgress,
        ) as error:
            return failure(error)

    def require_kept_voices(session, plan, items):
        if not guest_is_asking():
            return
        blocks = [item["segment_id"] for item in items]
        units = plans._unit_map(session, plan, blocks)
        records = performance_entries.annotations(session, plan, blocks)
        require_guest_markup(
            services.database, session, plan.session_id,
            *(
                (
                    item.get("speech_xml"),
                    units.get(item["segment_id"], {}).get("speech_xml"),
                    record_markup(records.get(item["segment_id"])),
                )
                for item in items
            ),
        )

    def enqueue(session, plan):
        plans._assert_current(session, plan, editable=True)
        existing = session.get(m.Job, plan.job_id) if plan.job_id else None
        if existing and existing.status in ACTIVE_JOB:
            raise RevisionConflict(
                "Performance analysis is already queued or running for this draft."
            )
        job = services.jobs.enqueue_in_session(
            session,
            "speech.performance",
            {"session_id": plan.session_id, "performance_plan_id": plan.id},
            session_id=plan.session_id,
            resource_keys=[f"session:{plan.session_id}:performance"],
            max_attempts=1,
        )
        plan.job_id = job.id
        return job.id

    @app.get(base, endpoint="list_performance_plans")
    @guards.require_scope("app.read")
    def list_plans(session_id):
        try:
            offset, limit = paging()
            view = read_view()
            include_units = include_units_query(False)
            with services.database.session() as session:
                runtime = settings(session, session_id)
                statement = select(m.PerformancePlan).where(
                    m.PerformancePlan.session_id == session_id
                )
                revision = request.args.get("plan_revision_id")
                if revision:
                    if len(revision) > 80:
                        raise ValueError("Invalid plan revision identifier.")
                    statement = statement.where(
                        m.PerformancePlan.plan_revision_id == revision
                    )
                rows = list(
                    session.scalars(
                        statement.order_by(
                            m.PerformancePlan.created_at.desc(), m.PerformancePlan.id
                        )
                        .offset(offset)
                        .limit(limit)
                    )
                )
                items = [
                    plans.describe_plan(
                        session,
                        plan,
                        include_units=include_units,
                        view=view,
                    )
                    for plan in rows
                ]
                if view == "full":
                    from pandrator.logic.speech_performance import resolve_capabilities

                    capabilities = resolve_capabilities(runtime)
                else:
                    items, capabilities = intern_capability_profiles(items)
                return jsonify(
                    {
                        "items": items,
                        "offset": offset,
                        "limit": limit,
                        **(
                            {"capabilities": capabilities}
                            if view == "full"
                            else {"capability_profiles": capabilities}
                        ),
                        "performance_enabled": bool(runtime.get("performance_enabled")),
                        "tts_context_mode": runtime.get("tts_context_mode", "off"),
                        **(
                            # The plan an earlier revision adopted, when this
                            # one has none: copy_from_id can bring it over.
                            {
                                "ancestor_adopted_plan": plans.ancestor_adopted_plan(
                                    session, revision, session_id=session_id
                                )
                            }
                            if revision
                            else {}
                        ),
                    }
                )
        except (ValueError, KeyError, RevisionConflict) as error:
            return failure(error)

    @app.post(base, endpoint="create_performance_plan")
    @guards.require_scope("app.run")
    def create(session_id):
        try:
            view = read_view()
            include_units = include_units_query(True)
        except ValueError as error:
            return failure(error)

        def operation(session, _plan, body):
            payload = PerformancePlanCreateRequest.model_validate(body)
            if payload.model_name and payload.model_name != saved_analysis_model(
                session, session_id, payload.purpose
            ):
                require_guest_run_choices(
                    services.database,
                    session_id,
                    {"text": {"tts_optimization_model": payload.model_name}},
                )
            plan = plans.create_plan(
                session, session_id, payload, settings(session, session_id)
            )
            if payload.mode == "llm":
                enqueue(session, plan)
            return plans.describe_plan(
                session,
                plan,
                include_units=include_units,
                view=view,
            ), 201

        return write(
            session_id, "createPerformancePlan", PerformancePlanCreateRequest, operation
        )

    @app.get(base + "/<plan_id>", endpoint="get_performance_plan")
    @guards.require_scope("app.read")
    def get(session_id, plan_id):
        try:
            offset, limit = paging()
            filter_name = request.args.get("filter", "all")
            view = read_view()
            include_units = include_units_query(True)
            segment_ids = segment_ids_query()
            with services.database.session() as session:
                return jsonify(
                    plans.describe_plan(
                        session,
                        plans.get_plan(session, session_id, plan_id),
                        offset=offset,
                        limit=limit,
                        include_units=include_units,
                        filter=filter_name,
                        view=view,
                        segment_ids=segment_ids,
                    )
                )
        except (ValueError, KeyError, RevisionConflict) as error:
            return failure(error)

    @app.patch(base + "/<plan_id>", endpoint="edit_performance_plan")
    @guards.require_scope("app.write")
    def edit(session_id, plan_id):
        def operation(session, plan, body):
            require_kept_voices(session, plan, body["items"])
            return plans.edit_annotations(session, plan, **body), 200

        return write(
            session_id,
            "editPerformancePlan",
            PerformanceEditRequest,
            operation,
            plan_id=plan_id,
        )

    @app.post(base + "/<plan_id>/adopt", endpoint="adopt_performance_plan")
    @guards.require_scope("app.write")
    def adopt(session_id, plan_id):
        def operation(session, plan, body):
            enable = body.pop("enable")
            result = plans.adopt_plan(session, plan, **body)
            if enable and plan.settings_json.get("purpose", "delivery") != "speakers":
                current = services.workspace_settings.get_in_session(
                    session, session_id, "tts"
                )
                services.workspace_settings.update_in_session(
                    session,
                    session_id,
                    "tts",
                    current["revision"],
                    {**current["override"], "performance_enabled": True},
                )
            result["enabled"] = bool(enable and plan.settings_json.get("purpose", "delivery") != "speakers")
            return result, 200

        return write(
            session_id,
            "adoptPerformancePlan",
            PerformanceAdoptRequest,
            operation,
            plan_id=plan_id,
        )

    @app.post(base + "/<plan_id>/analyse", endpoint="analyse_performance_plan")
    @guards.require_scope("app.run")
    def analyse(session_id, plan_id):
        return write(
            session_id,
            "analysePerformancePlan",
            None,
            lambda session, plan, body: (
                {"id": plan.id, "job_id": enqueue(session, plan)},
                202,
            ),
            plan_id=plan_id,
        )

    @app.post(base + "/<plan_id>/preview", endpoint="preview_performance_plan")
    @guards.require_scope("app.read")
    def preview(session_id, plan_id):
        try:
            payload = PerformancePreviewRequest.model_validate(
                request.get_json(silent=True) or {}
            )
            choices = {"service": payload.service, "model": payload.model}
            require_guest_run_choices(
                services.database,
                session_id,
                {"tts": {key: value for key, value in choices.items() if value is not None}},
            )
            with services.database.session() as session:
                project_access = require_session_access(
                    session, guards.access_context(), session_id, ProjectAction.READ
                )
                plan = plans.get_plan(session, session_id, plan_id)
                if payload.speech_xml is not None:
                    require_kept_voices(
                        session,
                        plan,
                        [{"segment_id": payload.segment_id, "speech_xml": payload.speech_xml}],
                    )
                runtime = settings(session, session_id)
                if payload.service is not None:
                    from pandrator.logic.tts_provider_switch import (
                        prepare_tts_provider_switch,
                    )

                    switched = adapt_runtime_settings(
                        "tts",
                        prepare_tts_provider_switch(
                            runtime, {"service": payload.service}
                        ),
                    )
                    runtime = {**runtime, **switched}
                if payload.model is not None:
                    runtime.update(model=payload.model, xtts_model=payload.model)
                for name, value in (
                    ("generation_prompt", payload.generation_prompt),
                    ("tts_context_mode", payload.context_mode),
                    ("performance_context_before", payload.context_before),
                    ("performance_context_after", payload.context_after),
                    ("performance_context_max_chars", payload.context_max_chars),
                    ("casting_enabled", payload.casting_enabled),
                    ("_preview_performance_enabled", payload.performance_enabled),
                    ("performance_allow_vocalizations", payload.allow_vocalizations),
                ):
                    if value is not None:
                        runtime[name] = value
                unit = plans._unit_map(session, plan, [payload.segment_id]).get(
                    payload.segment_id
                )
                if unit is None:
                    raise KeyError(payload.segment_id)
                if unit.get("language"):
                    runtime.update(language=unit["language"])
                result = plans.preview_segment(
                        session,
                        plan,
                        payload.segment_id,
                        runtime,
                        annotation=payload.annotation.model_dump(
                            mode="json", by_alias=True
                        )
                        if payload.annotation is not None
                        else None,
                        speech_xml=payload.speech_xml,
                    )
                result["generation_source"] = {
                    "plan_revision_id": plan.plan_revision_id,
                    "source_artifact_id": (session.get(m.GenerationPlanRevision, plan.plan_revision_id).settings_json or {}).get("_source_artifact_id"),
                }
                from .speech_boundaries import preview_block_pause

                # ``preview_segment`` above already resolved this block.
                row = cast(m.GenerationSegment, plan_blocks.block_by_id(session, payload.segment_id))
                boundary = (result.get("speech_structure") or {}).get("boundary_after")
                # The sections the playlist resolves, connections and provider defaults included.
                resolved, _ = services.workspace_settings.resolve_in_session(
                    session, session_id, sections=["tts", "audio"]
                )
                audio, tts = resolved["audio"], resolved["tts"]
                result["assembly_boundary"] = {
                    "boundary_after": boundary,
                    "stored_silence_after_ms": row.silence_after_ms,
                    "effective_silence_after_ms": preview_block_pause(
                        session,
                        row,
                        boundary,
                        audio,
                        tts,
                        # Only the adopted plan's markup is what the playlist reads.
                        saved_markup=payload.annotation is None
                        and payload.speech_xml is None
                        and plan.status == "adopted",
                    ),
                }
                model = result["capabilities"].get("model")
                backend = result["capabilities"].get("backend")
                catalogue_settings = services.tts_catalogue._settings(
                    db_session=session, workspace_id=project_access.workspace_id
                )
            catalogue, _ = services.tts_catalogue.snapshot(
                refresh=False,
                view="compact",
                include_profiles=False,
                workspace_id=project_access.workspace_id,
                settings_snapshot=catalogue_settings,
                approved_only=True,
                allow_host_adc=False,
            )
            service = next((item for item in catalogue.get("services", []) if item.get("id") == backend), None)
            ready = bool(service and service.get("available") and model in (service.get("models") or []))
            result["readiness"] = {
                "model_available": ready,
                "status": "ready" if ready else "unavailable_or_unverified",
                "compilation_only": True,
                "acoustic_compliance": "not_tested",
            }
            return jsonify(result)
        except (ValueError, KeyError, RevisionConflict) as error:
            return failure(error)

    @app.post(base + "/<plan_id>/claim", endpoint="claim_performance_batch")
    @guards.require_scope("app.run")
    def claim(session_id, plan_id):
        return write(
            session_id,
            "claimPerformanceBatch",
            PerformanceLeaseRequest,
            lambda session, plan, body: (plans.claim_batch(session, plan, **body), 200),
            plan_id=plan_id,
        )

    @app.post(
        base + "/<plan_id>/batches/<batch_id>/submit",
        endpoint="submit_performance_batch",
    )
    @guards.require_scope("app.run")
    def submit(session_id, plan_id, batch_id):
        def operation(session, plan, body):
            require_kept_voices(session, plan, body["items"])
            return plans.submit_batch(
                session, plan, batch_id, body["lease_token"], body["items"],
                character_proposals=body["character_proposals"],
            ), 200

        return write(
            session_id,
            "submitPerformanceBatch",
            PerformanceSubmitRequest,
            operation,
            plan_id=plan_id,
            batch_id=batch_id,
        )

    @app.post(
        base + "/<plan_id>/batches/<batch_id>/renew", endpoint="renew_performance_batch"
    )
    @guards.require_scope("app.run")
    def renew(session_id, plan_id, batch_id):
        return write(
            session_id,
            "renewPerformanceBatch",
            PerformanceRenewRequest,
            lambda session, plan, body: (
                plans.renew_batch(
                    session,
                    plan,
                    batch_id,
                    body["lease_token"],
                    lease_seconds=body["lease_seconds"],
                ),
                200,
            ),
            plan_id=plan_id,
            batch_id=batch_id,
        )

    @app.post(
        base + "/<plan_id>/batches/<batch_id>/release",
        endpoint="release_performance_batch",
    )
    @guards.require_scope("app.run")
    def release(session_id, plan_id, batch_id):
        return write(
            session_id,
            "releasePerformanceBatch",
            PerformanceRenewRequest,
            lambda session, plan, body: (
                plans.renew_batch(
                    session, plan, batch_id, body["lease_token"], release=True
                ),
                200,
            ),
            plan_id=plan_id,
            batch_id=batch_id,
        )
