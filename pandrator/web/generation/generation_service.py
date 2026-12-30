"""The start of a recording: what it would make, from which settings, and the order for it."""

from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, insert, select
from sqlalchemy.orm import Session

from ..access.contracts import ProjectAction
from ..access.current_session_policy import require_current_session_access
from ..cast import plan_blocks
from ..db.database import Database
from ..db.frozen_scope import RUN_REQUEST_KEYS
from ..db.models import (
    Artifact,
    AudioTake,
    GenerationPlan,
    GenerationPlanRevision,
    GenerationRun,
    GenerationSegment,
    generation_run_takes_table,
    utcnow,
)
from ..jobs.generation_scheduling import (
    canonical_regeneration_root,
    generation_resource_keys,
    interrupt_generation,
)
from ..jobs.job_lane_kinds import is_quick_selection
from ..jobs.job_lease_fence import require_inline_job_lease
from ..jobs.jobs import JobQueue
from ..plans.generation_topology import GenerationTopologyService
from ..plans.speech_plan_state import plan_has_edits, plan_is_reviewed
from ..providers.installed_speech_model import ManagerInventory, keep_installed_model
from ..settings.project_settings_policy import validate_project_speech_preferences
from ..settings.settings_policy import (
    RevisionConflict,
    _merge,
    _secret_free,
    adapt_runtime_settings,
    merge_over,
    stable_hash,
)
from ..settings.workspace_settings import WorkspaceSettingsService
from .generation_run_control import GenerationRunControl
from .generation_segment_edits import GenerationSegmentEdits
from .generation_segment_reads import GenerationSegmentReader

if TYPE_CHECKING:
    from ..cast.generation_rendering import ParsedMarkupMemo


def _settings_source_mode(selector: str | None, settings_source_run_id: str | None) -> str:
    if selector is None:
        return "legacy_run" if settings_source_run_id else "legacy_matching"
    if selector == "run":
        if not settings_source_run_id:
            raise ValueError("settings_source_run_id is required when settings_source is 'run'.")
        return "run"
    if selector in {"current", "matching_run"}:
        if settings_source_run_id:
            raise ValueError(
                "settings_source_run_id can only be used when settings_source is 'run' or omitted."
            )
        return selector
    raise ValueError("Unsupported generation settings source.")


def _settings_source_revision_ids(session: Session, revision_id: str | None) -> set[str]:
    """The bound plan revision and its ancestry, for a replayed settings source.

    A generation plan keeps its revision history in ``parent_revision_id``, so
    a run from before a plan edit is still a legitimate settings source for the
    current revision as long as it belongs to the same plan in the same
    session.  The visited set ends a corrupt or cyclic chain.
    """

    revisions: set[str] = set()
    current = revision_id
    while current and current not in revisions:
        revisions.add(current)
        revision = session.get(GenerationPlanRevision, current)
        current = revision.parent_revision_id if revision is not None else None
    return revisions


def _settings_source_identity(run: GenerationRun) -> tuple[dict[str, Any], dict[str, Any]]:
    snapshot = deepcopy(run.settings_snapshot_json or {})
    if not isinstance(snapshot, dict):
        raise ValueError(
            "The selected settings source generation run has an invalid settings snapshot."
        )
    return (
        {
            "id": run.id,
            "session_id": run.session_id,
            "plan_revision_id": run.plan_revision_id,
            "operation": run.operation,
            "sequence_number": run.sequence_number,
            "settings_hash": run.settings_hash,
            "settings_snapshot_hash": stable_hash(snapshot),
        },
        snapshot,
    )


def _resolve_matching_settings_run(
    session: Session,
    session_id: str,
    plan_revision_id: str,
    *,
    expected_identity: dict[str, Any] | None = None,
) -> tuple[GenerationRun, dict[str, Any], dict[str, Any]]:
    """Resolve and validate one frozen settings source for a plan revision."""
    if expected_identity is not None:
        run = session.get(GenerationRun, str(expected_identity.get("id") or ""))
    else:
        run = session.scalar(
            select(GenerationRun)
            .where(
                GenerationRun.session_id == session_id,
                GenerationRun.plan_revision_id == plan_revision_id,
                GenerationRun.operation != "rvc",
                GenerationRun.output_generation_run_id.is_(None),
            )
            .order_by(
                GenerationRun.sequence_number.desc(),
                GenerationRun.created_at.desc(),
            )
        )
        if run is not None:
            run = canonical_regeneration_root(session, run, session_id, plan_revision_id)
    if (
        run is None
        or run.session_id != session_id
        or run.plan_revision_id != plan_revision_id
        or run.operation == "rvc"
    ):
        if expected_identity is not None:
            raise RevisionConflict(
                "The settings source generation run changed while generation was being prepared."
            )
        raise ValueError(
            "No compatible generation run is available for settings_source='matching_run'."
        )
    revision = session.get(GenerationPlanRevision, run.plan_revision_id)
    plan = session.scalar(select(GenerationPlan).where(GenerationPlan.session_id == session_id))
    if revision is None or plan is None or revision.plan_id != plan.id:
        raise ValueError(
            "The selected settings source generation run does not match this session's speech plan."
        )
    identity, snapshot = _settings_source_identity(run)
    if expected_identity is not None and identity != expected_identity:
        raise RevisionConflict(
            "The settings source generation run changed while generation was being prepared."
        )
    return run, snapshot, identity


def _settings_source_receipt(
    *,
    prepared: dict[str, Any],
    snapshot: dict[str, Any],
    settings_hash: str,
    source_run: GenerationRun | None,
) -> dict[str, Any]:
    mode = str(prepared.get("settings_source_mode") or "legacy_matching")
    tts_settings = dict(snapshot.get("tts") or {})
    settings_identity = prepared.get("settings_source_identity")
    if mode == "current":
        effective = "current"
        identity = None
    elif isinstance(settings_identity, dict):
        effective = "run"
        identity = settings_identity
    elif mode == "legacy_matching" and source_run is not None:
        effective = "run"
        identity, _ = _settings_source_identity(source_run)
    else:
        effective = "current"
        identity = None
    return {
        "selector": prepared.get("settings_source_selector"),
        "effective": effective,
        "settings_source_run_id": identity.get("id") if identity else None,
        "settings_source_plan_revision_id": identity.get("plan_revision_id") if identity else None,
        "settings_source_settings_hash": identity.get("settings_hash") if identity else None,
        "settings_hash": settings_hash,
        "generation_run_id": prepared.get("generation_run_id"),
        "source_generation_run_id": source_run.id if source_run else None,
        "flags": {
            "performance_enabled": bool(tts_settings.get("performance_enabled")),
            "casting_enabled": bool(tts_settings.get("casting_enabled")),
            "performance_allow_vocalizations": bool(
                tts_settings.get("performance_allow_vocalizations")
            ),
            "tts_context_mode": str(tts_settings.get("tts_context_mode") or "off"),
        },
    }


class GenerationService(GenerationSegmentEdits, GenerationRunControl):
    def __init__(
        self,
        database: Database,
        jobs: JobQueue,
        settings: WorkspaceSettingsService,
        artifacts=None,
        plan_refresher: Callable[[str, dict[str, Any]], str | None] | None = None,
        manager_bridge: ManagerInventory | None = None,
    ):
        super().__init__(database)
        self.jobs = jobs
        self.settings = settings
        self.artifacts = artifacts
        self.plan_refresher = plan_refresher
        self.manager_bridge = manager_bridge

    def keep_installed_model(
        self,
        session_id: str,
        *,
        run_override: dict[str, Any] | None = None,
        selected_segment_override: dict[str, Any] | None = None,
        settings_source: str | None = None,
        settings_source_run_id: str | None = None,
        generation_run_id: str | None = None,
        operation: str = "generate",
    ) -> None:
        """Settle the speech model of a start that takes the project's settings.

        Refuses with ``SpeechVoiceNotChosen``. A start that replays an earlier
        run's settings, names its own model or makes no speech needs none.
        A selection made again from an earlier run may still take that run's
        settings, so it is not refused here.
        """
        if operation == "rvc" or _settings_source_mode(settings_source, settings_source_run_id) in {
            "run",
            "matching_run",
            "legacy_run",
        }:
            return
        overrides = [
            (values or {}).get("tts") for values in (run_override, selected_segment_override)
        ]
        keep_installed_model(
            self.settings,
            self.manager_bridge,
            session_id,
            run_override=_merge({}, *(value for value in overrides if isinstance(value, dict))),
            required=settings_source == "current" or not generation_run_id,
        )

    def _selected_tts_provider_binding(
        self,
        session_id: str,
        selected_segment_override: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Copy only the selected provider's current, secret-free catalogue record.

        Targeted regeneration starts from an immutable historical run.  Its
        TTS catalogue may predate a provider that is now configured in the
        session, so carry a binding for the selected provider into the new run
        without copying the current provider catalogue or any inline secret.
        Runtime hydration resolves the retained ``secret_ref`` when the worker
        executes the run.
        """
        selected_tts = selected_segment_override.get("tts")
        if not isinstance(selected_tts, dict) or not selected_tts:
            return None

        from pandrator.logic import tts_handler

        resolved, _settings_hash = self.settings.resolve(
            session_id,
            ["tts"],
            run_override={"tts": selected_tts},
        )
        current_tts = resolved.get("tts")
        if not isinstance(current_tts, dict):
            return None
        service_value = str(
            selected_tts.get("service") or selected_tts.get("tts_service") or ""
        ).strip()
        endpoint_value = str(selected_tts.get("openai_audio_endpoint") or "").strip()
        generic_service = service_value.casefold().replace("-", "_") in {
            "custom",
            "openai_compatible",
            "openai_compatible_service",
        }
        candidates = (
            [endpoint_value, service_value]
            if generic_service and endpoint_value
            else [service_value]
        )
        selected = next(
            (
                service
                for candidate in candidates
                if candidate
                for service in [tts_handler.get_service_config(current_tts, candidate)]
                if service is not None
            ),
            None,
        )
        if selected is None:
            return None
        selected_id = str(selected.get("id") or "").strip()
        if not selected_id:
            return None

        configured_records = [
            item
            for key in ("provider_configs", "service_configs")
            for item in (current_tts.get(key) or [])
            if isinstance(item, dict)
        ]
        configured = next(
            (
                item
                for item in configured_records
                if str(item.get("id") or item.get("name") or item.get("provider") or "")
                .strip()
                .casefold()
                .replace("-", "_")
                == selected_id.casefold().replace("-", "_")
            ),
            None,
        )
        # A built-in provider without an explicit current record should remain
        # eligible for its normal defaults/Manager binding.  Custom providers,
        # and explicitly configured built-ins, need the copied record.
        if not bool(selected.get("is_custom")) and configured is None:
            return None
        return _secret_free(deepcopy(configured or selected))

    def list_segments(
        self,
        session_id: str,
        *,
        cursor: int = 0,
        limit: int = 100,
        status: str | None = None,
        marked: bool | None = None,
        verification: str | None = None,
        generation_run_id: str | None = None,
        audio_version_side: str = "after",
        take_history: str = "full",
        plan_revision_id: str | None = None,
        view: str = "full",
        fields: list[str] | None = None,
        segment_ids: list[str] | None = None,
        end_ordinal: int | None = None,
        around_ordinal: int | None = None,
        source_cue_id: str | None = None,
        radius: int = 2,
        q: str | None = None,
        match_case: bool = False,
        whole_word: bool = False,
        text_field: str = "text",
        boundary_flags: bool | None = None,
        operation: str = "summary",
        doubtful_only: bool = False,
    ) -> dict[str, Any]:
        return GenerationSegmentReader(self.database, self.settings).list_segments(
            session_id,
            cursor=cursor,
            limit=limit,
            status=status,
            marked=marked,
            verification=verification,
            generation_run_id=generation_run_id,
            audio_version_side=audio_version_side,
            take_history=take_history,
            plan_revision_id=plan_revision_id,
            view=view,
            fields=fields,
            segment_ids=segment_ids,
            end_ordinal=end_ordinal,
            around_ordinal=around_ordinal,
            source_cue_id=source_cue_id,
            radius=radius,
            q=q,
            match_case=match_case,
            whole_word=whole_word,
            text_field=text_field,
            boundary_flags=boundary_flags,
            operation=operation,
            doubtful_only=doubtful_only,
        )

    _segment_copy_values = staticmethod(GenerationTopologyService._segment_copy_values)
    _provenance_source_refs = staticmethod(GenerationTopologyService._provenance_source_refs)
    _speech_plan_ids = staticmethod(GenerationTopologyService._speech_plan_ids)
    _merge_provenance = GenerationTopologyService._merge_provenance
    _clone_available_takes_batch = staticmethod(
        GenerationTopologyService._clone_available_takes_batch
    )
    _recompute_alignment_groups = staticmethod(
        GenerationTopologyService._recompute_alignment_groups
    )
    _recompute_alignment_group_values = staticmethod(
        GenerationTopologyService._recompute_alignment_group_values
    )

    def prepare_start(
        self,
        session_id: str,
        *,
        run_override: dict[str, Any] | None = None,
        selected_segment_override: dict[str, Any] | None = None,
        segment_ids: list[str] | None = None,
        generation_run_id: str | None = None,
        settings_source: str | None = None,
        settings_source_run_id: str | None = None,
        resolved_settings_source_identity: dict[str, Any] | None = None,
        operation: str = "generate",
        speech_plan_revision_id: str | None = None,
        stale_only: bool = False,
        missing_only: bool = False,
        expected_selection_hash: str | None = None,
        allow_without_speaker_plan: bool = False,
        before_io: Callable[[], None] | None = None,
        retain_speech_inputs: bool = True,
        resolved_snapshot: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Resolve delivery settings and bind one immutable plan before queuing.

        A selected revision is never refreshed. Legacy callers may still refresh
        an untouched automatic plan, but reviewed topology is always preserved.
        The final write transaction rechecks the captured revision.
        """
        with self.database.snapshot_session() as session:
            require_current_session_access(session, session_id, ProjectAction.RUN)
            validate_project_speech_preferences(
                session,
                session_id,
                (run_override or {}).get("tts"),
                (selected_segment_override or {}).get("tts"),
            )
        if resolved_snapshot is None:
            self.keep_installed_model(
                session_id,
                run_override=run_override,
                selected_segment_override=selected_segment_override,
                settings_source=settings_source,
                settings_source_run_id=settings_source_run_id,
                generation_run_id=generation_run_id,
                operation=operation,
            )
        requested_segment_ids = list(
            dict.fromkeys(str(value) for value in (segment_ids or []) if str(value))
        )
        explicit_segment_ids = list(requested_segment_ids)
        run_override = dict(run_override or {})
        selected_segment_override = _secret_free(deepcopy(selected_segment_override or {}))
        settings_source_run_id = str(settings_source_run_id) if settings_source_run_id else None
        settings_source_mode = _settings_source_mode(settings_source, settings_source_run_id)
        if stale_only and missing_only:
            raise ValueError("Stale-only and missing-only generation are mutually exclusive.")
        automatic = stale_only or missing_only
        if automatic and (
            requested_segment_ids
            or generation_run_id
            or operation != "generate"
            or selected_segment_override
        ):
            label = "Missing-only" if missing_only else "Stale-only"
            raise ValueError(
                f"{label} generation cannot be combined with selected segments, an older run, or alternate segment settings."
            )
        if expected_selection_hash and (
            requested_segment_ids
            or generation_run_id
            or operation != "generate"
            or selected_segment_override
        ):
            raise ValueError(
                "A selection hash cannot be combined with selected segments, an older run, alternate segment settings, or a non-generate operation."
            )
        if selected_segment_override and not requested_segment_ids:
            raise ValueError(
                "An alternate segment setting set requires one or more selected segments."
            )
        if selected_segment_override:
            selected_tts = selected_segment_override.get("tts")
            if isinstance(selected_tts, dict):
                selected_tts.pop("provider_configs", None)
                selected_tts.pop("service_configs", None)
                binding = self._selected_tts_provider_binding(session_id, selected_segment_override)
                if binding is not None:
                    selected_tts["provider_configs"] = [binding]

        prepared_source = {
            "run_override": run_override,
            "selected_segment_override": selected_segment_override,
            "settings_source_selector": settings_source,
            "settings_source_mode": settings_source_mode,
            "settings_source_run_id": settings_source_run_id,
            "settings_source_snapshot": None,
            "settings_source_identity": deepcopy(resolved_settings_source_identity),
        }
        settings_source_run = None
        with self.database.session() as session:
            require_current_session_access(session, session_id, ProjectAction.RUN)
            plan = session.scalar(
                select(GenerationPlan).where(GenerationPlan.session_id == session_id)
            )
            current_id = plan.active_revision_id if plan else None
            current = session.get(GenerationPlanRevision, current_id) if current_id else None
            settings_revision_id = speech_plan_revision_id or current_id
            if requested_segment_ids and not speech_plan_revision_id:
                listed = plan_blocks.listing_revisions(session, requested_segment_ids)
                selected_revisions = set(listed.values())
                if len(listed) != len(set(requested_segment_ids)) or len(selected_revisions) != 1:
                    raise ValueError(
                        "Selected generation segments must belong to one available plan revision."
                    )
                settings_revision_id = next(iter(selected_revisions))
                selected_revision = session.get(GenerationPlanRevision, settings_revision_id)
                if (
                    plan is None
                    or selected_revision is None
                    or selected_revision.plan_id != plan.id
                ):
                    raise ValueError("Selected generation segments do not belong to this session.")
            if settings_source_run_id:
                settings_source_run = session.get(GenerationRun, settings_source_run_id)
                if settings_source_run is None or settings_source_run.session_id != session_id:
                    raise ValueError(
                        "The selected settings source generation run is not available in this session."
                    )
                if settings_source_run.operation == "rvc":
                    raise ValueError("An RVC run cannot be used as a generation settings source.")
                source_revision = session.get(
                    GenerationPlanRevision, settings_source_run.plan_revision_id
                )
                if plan is None or source_revision is None or source_revision.plan_id != plan.id:
                    raise ValueError(
                        "The selected settings source generation run does not match this session's speech plan."
                    )
                source_snapshot = deepcopy(settings_source_run.settings_snapshot_json or {})
                if not isinstance(source_snapshot, dict):
                    raise ValueError(
                        "The selected settings source generation run has an invalid settings snapshot."
                    )
                prepared_source["settings_source_snapshot"] = source_snapshot
                prepared_source["settings_source_identity"] = {
                    "id": settings_source_run.id,
                    "session_id": settings_source_run.session_id,
                    "plan_revision_id": settings_source_run.plan_revision_id,
                    "operation": settings_source_run.operation,
                    "sequence_number": settings_source_run.sequence_number,
                    "settings_hash": settings_source_run.settings_hash,
                    "settings_snapshot_hash": stable_hash(source_snapshot),
                }
                if (
                    resolved_settings_source_identity is not None
                    and prepared_source["settings_source_identity"]
                    != resolved_settings_source_identity
                ):
                    raise RevisionConflict(
                        "The settings source generation run changed while generation was being prepared."
                    )
                if settings_source_mode == "run" and (
                    settings_source_run.plan_revision_id != settings_revision_id
                    and settings_source_run.plan_revision_id
                    not in _settings_source_revision_ids(session, settings_revision_id)
                ):
                    raise ValueError(
                        "The selected settings source generation run does not match the selected "
                        "speech-plan revision or its history."
                    )
            elif settings_source_mode == "matching_run":
                if settings_revision_id is None:
                    raise ValueError(
                        "Create generation segments before selecting matching settings."
                    )
                settings_source_run, source_snapshot, source_identity = (
                    _resolve_matching_settings_run(
                        session,
                        session_id,
                        settings_revision_id,
                        expected_identity=resolved_settings_source_identity,
                    )
                )
                prepared_source["settings_source_snapshot"] = source_snapshot
                prepared_source["settings_source_identity"] = source_identity
            reviewed = bool(
                current and (plan_is_reviewed(session, current) or plan_has_edits(session, current))
            )
            if speech_plan_revision_id and speech_plan_revision_id != current_id:
                historical_revision = session.get(GenerationPlanRevision, speech_plan_revision_id)
                if (
                    settings_source_run is None
                    or settings_source_run.plan_revision_id != speech_plan_revision_id
                    or explicit_segment_ids
                    or historical_revision is None
                    or plan is None
                    or historical_revision.plan_id != plan.id
                ):
                    raise RevisionConflict(
                        "The selected speech plan changed. Refresh the revision list before generating."
                    )
        if settings_source_mode in {"run", "matching_run", "legacy_run"}:
            if resolved_snapshot is not None:
                raise ValueError(
                    "A resolved settings snapshot cannot be combined with a settings source run."
                )
            inherited_snapshot = self._start_snapshot(prepared_source, None)
            resolved_for_new = (inherited_snapshot, stable_hash(inherited_snapshot))
        elif resolved_snapshot is not None:
            if run_override:
                raise ValueError(
                    "A resolved settings snapshot cannot be combined with a run override."
                )
            snapshot_copy = deepcopy(resolved_snapshot)
            resolved_for_new = (snapshot_copy, stable_hash(snapshot_copy))
        else:
            resolved_for_new = self.settings.resolve(session_id, run_override=run_override)
        if (
            operation == "generate"
            and not requested_segment_ids
            and not speech_plan_revision_id
            and not automatic
            and not expected_selection_hash
            and not reviewed
            and self.plan_refresher is not None
        ):
            self.plan_refresher(session_id, resolved_for_new[0])
            resolved_for_new = (resolved_for_new[0], stable_hash(resolved_for_new[0]))
        reusable_take_ids: dict[str, str] = {}
        reusable_take_identities: dict[str, str] = {}
        preserved_take_ids: dict[str, str] = {}
        selection_hash: str | None = None
        selection_mode = "all"
        selection_state: dict[str, Any] | None = None
        selection_settings_hash: str | None = None
        selection_guard: str | None = None
        from .generation_start_preparation import SNAPSHOT_GUARD_CONFLICT, snapshot_guard

        with self.database.session() as session:
            require_current_session_access(session, session_id, ProjectAction.RUN)
            plan = session.scalar(
                select(GenerationPlan).where(GenerationPlan.session_id == session_id)
            )
            bound_revision_id = plan.active_revision_id if plan else None
            if speech_plan_revision_id and speech_plan_revision_id != bound_revision_id:
                source_run = (
                    session.get(GenerationRun, settings_source_run_id)
                    if settings_source_run_id
                    else None
                )
                historical_revision = session.get(GenerationPlanRevision, speech_plan_revision_id)
                if (
                    source_run is None
                    or source_run.session_id != session_id
                    or source_run.operation == "rvc"
                    or source_run.plan_revision_id != speech_plan_revision_id
                    or requested_segment_ids
                    or historical_revision is None
                    or plan is None
                    or historical_revision.plan_id != plan.id
                ):
                    raise RevisionConflict(
                        "The selected speech plan changed while generation was being prepared."
                    )
                bound_revision_id = speech_plan_revision_id
            if automatic or expected_selection_hash:
                from .generation_selection import compute_selection, resolve_mode

                selection_mode = resolve_mode(stale_only=stale_only, missing_only=missing_only)
                if automatic and selection_mode == "stale" and bound_revision_id is not None:
                    # Taken before the judgement it protects: this session
                    # holds no read snapshot, so an edit can land while the
                    # selection reads, and the freeze session reads the cast
                    # and the voices later still.
                    selection_guard = snapshot_guard(session, session_id, bound_revision_id)
                selection = compute_selection(
                    session, bound_revision_id, resolved_for_new[0], selection_mode
                )
                selection_hash = selection["selection_hash"]
                selection_state = selection["row_state"]
                selection_settings_hash = stable_hash(resolved_for_new[0])
                if expected_selection_hash and expected_selection_hash != selection_hash:
                    raise RevisionConflict(
                        "The speech plan, audio selection, or settings changed. Refresh the preview before generating."
                    )
                if automatic:
                    if not selection["generate_segment_ids"]:
                        raise ValueError(
                            selection["blocked_reason"] or "There are no speech blocks to generate."
                        )
                    requested_segment_ids.extend(selection["generate_segment_ids"])
                    if selection_mode == "stale":
                        reusable_take_ids = dict(selection["preserve_take_ids"])
                        reusable_take_identities = dict(selection["preserve_identity_fingerprints"])
                    else:
                        preserved_take_ids = dict(selection["preserve_take_ids"])
                elif selection["total_count"] == 0:
                    raise ValueError(
                        selection["blocked_reason"] or "There are no speech blocks to generate."
                    )
        prepared = {
            "requested_segment_ids": requested_segment_ids,
            "explicit_segment_ids": explicit_segment_ids,
            "run_override": run_override,
            "selected_segment_override": selected_segment_override,
            "generation_run_id": generation_run_id,
            "settings_source_selector": settings_source,
            "settings_source_mode": settings_source_mode,
            "settings_source_run_id": settings_source_run_id,
            "settings_source_snapshot": prepared_source["settings_source_snapshot"],
            "settings_source_identity": prepared_source["settings_source_identity"],
            "operation": operation,
            "resolved_for_new": resolved_for_new,
            "speech_plan_revision_id": bound_revision_id,
            "explicit_speech_plan_revision_id": speech_plan_revision_id,
            "stale_only": stale_only,
            "missing_only": missing_only,
            "expected_selection_hash": expected_selection_hash,
            "selection_mode": selection_mode,
            "selection_hash": selection_hash,
            "selection_state": selection_state,
            "selection_settings_hash": selection_settings_hash,
            "reusable_take_ids": reusable_take_ids,
            "reusable_take_identities": reusable_take_identities,
            "preserved_take_ids": preserved_take_ids,
            "selection_snapshot_guard": selection_guard,
        }
        from pandrator.runtime import DataPaths

        from ..cast.project_speech_reference_capture import _current_owner
        from ..cast.speech_input_contracts import PreparedSpeechSelection
        from ..plans.generation_audio_identity import (
            audio_cpp_reference_identity,
            plan_audio_identities,
        )
        from ..plans.speech_boundaries import latest_run_boundaries
        from ..plans.speech_plan_context import plan_signature
        from ..plans.speech_plan_workspace import freeze_speech_snapshot
        from .generation_speech_preparation import GenerationSpeechPreparation

        speech_preparation = None
        try:
            with self.database.session() as session:
                revision_id, source_run = self._start_source(session, session_id, prepared)
                snapshot = self._start_snapshot(prepared, source_run)
                prepared["snapshot_source_run_id"] = source_run.id if source_run else None
                prepared["snapshot_input_hash"] = stable_hash(snapshot)
                # One read of the revision's signature for this preparation:
                # the guard carries it, and the freeze uses it for the
                # snapshot's own signature and the speaker plan's fit check.
                # The guard under the writer reads its own again, which is the
                # check that an edit landing after this read is refused.
                shared_plan_signature = plan_signature(session, revision_id)
                prepared["snapshot_guard"] = snapshot_guard(
                    session, session_id, revision_id, shared_plan_signature
                )
                if (
                    prepared["selection_snapshot_guard"] is not None
                    and prepared["selection_snapshot_guard"] != prepared["snapshot_guard"]
                ):
                    # The selection judged the kept takes after its guard and
                    # before this session read the cast and the voices; nothing
                    # else compares the two.
                    raise RevisionConflict(SNAPSHOT_GUARD_CONFLICT)
                snapshot["speech_plan_revision_id"] = revision_id

                def carrier(current: Session) -> GenerationSpeechPreparation:
                    nonlocal speech_preparation
                    if speech_preparation is None:
                        speech_preparation = GenerationSpeechPreparation(
                            self.database,
                            self.artifacts.paths
                            if self.artifacts
                            else DataPaths(self.database.path.parent),
                            _current_owner(current, session_id),
                            revision_id,
                            operation=operation,
                            selected_override=selected_segment_override or {},
                            before_io=before_io,
                            reference_identity=audio_cpp_reference_identity,
                            reference_item_hash=stable_hash,
                            project_settings=lambda unit: self.settings.resolve_in_session(
                                unit,
                                session_id,
                                ["tts"],
                                _check_host_fields=False,
                            )[0]["tts"],
                        )
                        prepared["_speech_preparation"] = speech_preparation
                    return speech_preparation

                def missing_narrator_selection(
                    current: Session,
                    selector: dict[str, Any],
                    selected: dict[str, Any],
                ) -> PreparedSpeechSelection | None:
                    if "audio_cpp_voice_ref" in selected or operation == "rvc":
                        return None
                    return carrier(current).missing_selection(current, selector, selected)

                def missing_audible_selection(
                    current: Session,
                    selector: dict[str, Any],
                    selected: dict[str, Any],
                ) -> PreparedSpeechSelection | None:
                    if "audio_cpp_voice_ref" in selected or operation == "rvc":
                        return None
                    return carrier(current).missing_audible_selection(current, selector, selected)

                carried_cast = None
                if prepared.get("settings_source_mode") in {"run", "matching_run", "legacy_run"}:
                    candidate = snapshot.get("generation_control_snapshot") or {}
                    if (
                        candidate.get("schema_version") == 2
                        and candidate.get("plan_revision_id") == revision_id
                    ):
                        from ..cast.project_segment_speech import has_selected_voice_override
                        from ..cast.speech_input_contracts import PROJECT_SPEECH_BINDING_KEY

                        entries = list((candidate.get("segments") or {}).values())
                        resolutions = list((candidate.get("resolved_bindings") or {}).values())
                        for entry in entries:
                            resolutions.extend((entry.get("resolved_bindings") or {}).values())
                        retained = any(PROJECT_SPEECH_BINDING_KEY in item for item in resolutions)
                        retained = retained or any(
                            PROJECT_SPEECH_BINDING_KEY
                            in ((entry.get("controls") or {}).get("_base_voice_settings") or {})
                            for entry in entries
                        )
                        if retained and not has_selected_voice_override(snapshot):
                            carried_cast = candidate

                if operation != "rvc" and allow_without_speaker_plan:
                    # Remember, for the start that creates the run, which
                    # lineage plan this revision was acknowledged without.
                    from ..plans.generation_performance_snapshot import performance_runtime_settings
                    from ..plans.performance_plans import missing_speaker_plan

                    waiver = missing_speaker_plan(
                        session, revision_id, performance_runtime_settings(snapshot)
                    )
                    prepared["speaker_plan_waiver"] = (
                        waiver["plan_id"] if waiver is not None else None
                    )
                # One parse per block for the whole start: the freeze and the
                # identity pass share the records.
                parsed_markup: ParsedMarkupMemo = {}
                # A start of some blocks takes the boundaries the session's
                # latest run found for the blocks it keeps, when their markup
                # and characters are unchanged. One run is looked at, never a
                # search back through the history; without a key map there,
                # every block is parsed.
                known_boundaries = (
                    latest_run_boundaries(session, session_id) if requested_segment_ids else None
                )
                freeze_speech_snapshot(
                    session,
                    revision_id,
                    snapshot,
                    guard_revision=bool(speech_plan_revision_id),
                    preserve_words=(
                        operation == "regenerate"
                        or bool(
                            speech_plan_revision_id
                            and plan is not None
                            and speech_plan_revision_id != plan.active_revision_id
                        )
                    ),
                    allow_without_speaker_plan=(allow_without_speaker_plan or operation == "rvc"),
                    segment_ids=requested_segment_ids or None,
                    cast_segment_ids=(requested_segment_ids or None)
                    if retain_speech_inputs
                    else None,
                    _missing_audible_selection=(
                        missing_audible_selection if retain_speech_inputs else None
                    ),
                    _carried_cast_snapshot=carried_cast,
                    _missing_narrator_selection=(
                        missing_narrator_selection if retain_speech_inputs else None
                    ),
                    _parsed_markup=parsed_markup,
                    _known_boundaries=known_boundaries,
                    _plan_signature=shared_plan_signature,
                )
                # The job compares the identities of the blocks it renders (a
                # resume of it requests the same blocks), and no other reader
                # of a stored run indexes a block the run did not render.
                snapshot["generation_audio_identities"] = plan_audio_identities(
                    session,
                    revision_id,
                    snapshot,
                    segment_ids=requested_segment_ids or None,
                    _pending_proof=speech_preparation.pending_proof
                    if speech_preparation is not None
                    else None,
                    _parsed_markup=parsed_markup,
                )
                prepared["frozen_snapshot"] = snapshot
                if speech_preparation is not None:
                    speech_preparation.seal(snapshot)
            from .generation_provider_preflight import generation_provider_preflight

            prepared["provider_preflight"] = (
                generation_provider_preflight(
                    self.database, prepared["frozen_snapshot"], session_id=session_id
                )
                if operation != "rvc"
                else {}
            )
            configuration_warning = prepared["provider_preflight"].get("configuration_warning")
            if configuration_warning:
                raise ValueError(str(configuration_warning))
            return prepared

        except BaseException:
            if speech_preparation is not None:
                speech_preparation.cleanup()
            raise

    def cleanup_prepared_start(self, prepared: dict[str, Any]) -> None:
        """Release unpublished private stages after the caller transaction exits."""
        from .generation_speech_preparation import GenerationSpeechPreparation

        carrier = prepared.get("_speech_preparation")
        if isinstance(carrier, GenerationSpeechPreparation):
            carrier.cleanup()

    def start(
        self,
        session_id: str,
        *,
        run_override: dict[str, Any] | None = None,
        selected_segment_override: dict[str, Any] | None = None,
        segment_ids: list[str] | None = None,
        generation_run_id: str | None = None,
        settings_source: str | None = None,
        settings_source_run_id: str | None = None,
        operation: str = "generate",
        speech_plan_revision_id: str | None = None,
        stale_only: bool = False,
        missing_only: bool = False,
        expected_selection_hash: str | None = None,
        allow_without_speaker_plan: bool = False,
    ) -> dict[str, Any]:
        prepared = self.prepare_start(
            session_id,
            run_override=run_override,
            selected_segment_override=selected_segment_override,
            segment_ids=segment_ids,
            generation_run_id=generation_run_id,
            settings_source=settings_source,
            settings_source_run_id=settings_source_run_id,
            operation=operation,
            speech_plan_revision_id=speech_plan_revision_id,
            stale_only=stale_only,
            missing_only=missing_only,
            expected_selection_hash=expected_selection_hash,
            allow_without_speaker_plan=allow_without_speaker_plan,
        )
        try:
            with self.database.immediate_session() as session:
                return self.start_in_session(session, session_id, prepared=prepared)
        finally:
            self.cleanup_prepared_start(prepared)

    def preview_selection(
        self,
        session_id: str,
        *,
        run_override: dict[str, Any] | None = None,
        selected_segment_override: dict[str, Any] | None = None,
        segment_ids: list[str] | None = None,
        generation_run_id: str | None = None,
        settings_source: str | None = None,
        settings_source_run_id: str | None = None,
        operation: str = "generate",
        speech_plan_revision_id: str | None = None,
        stale_only: bool = False,
        missing_only: bool = False,
        resolved_snapshot: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Read-only preflight for automatic generation modes.

        Never refreshes the speech plan, never writes, never enqueues. Only
        automatic ``generate`` selections are supported; targeted, regenerate,
        and RVC combinations are rejected like in ``prepare_start``.
        """
        from .generation_selection import compute_selection, resolve_mode

        run_override = dict(run_override or {})
        requested = [str(value) for value in (segment_ids or []) if str(value)]
        selected_override = dict(selected_segment_override or {})
        settings_source_run_id = str(settings_source_run_id) if settings_source_run_id else None
        settings_source_mode = _settings_source_mode(settings_source, settings_source_run_id)
        if stale_only and missing_only:
            raise ValueError("Stale-only and missing-only generation are mutually exclusive.")
        if requested or generation_run_id or operation != "generate" or selected_override:
            raise ValueError(
                "Selection preview supports only automatic generate modes, not selected segments, an older run, or alternate segment settings."
            )
        mode = resolve_mode(stale_only=stale_only, missing_only=missing_only)
        if resolved_snapshot is None:
            self.keep_installed_model(
                session_id,
                run_override=run_override,
                settings_source=settings_source,
                settings_source_run_id=settings_source_run_id,
            )
        prepared_source = {
            "run_override": run_override,
            "selected_segment_override": {},
            "settings_source_selector": settings_source,
            "settings_source_mode": settings_source_mode,
            "settings_source_run_id": settings_source_run_id,
            "settings_source_snapshot": None,
            "settings_source_identity": None,
        }
        with self.database.session() as session:
            require_current_session_access(session, session_id, ProjectAction.RUN)
            validate_project_speech_preferences(
                session, session_id, run_override.get("tts"), selected_override.get("tts")
            )
            plan = session.scalar(
                select(GenerationPlan).where(GenerationPlan.session_id == session_id)
            )
            bound_revision_id = plan.active_revision_id if plan else None
            if bound_revision_id is None:
                raise ValueError("Create generation segments before starting audio generation.")
            assert plan is not None
            settings_source_run = None
            if settings_source_run_id:
                settings_source_run = session.get(GenerationRun, settings_source_run_id)
                if settings_source_run is None or settings_source_run.session_id != session_id:
                    raise ValueError(
                        "The selected settings source generation run is not available in this session."
                    )
                if settings_source_run.operation == "rvc":
                    raise ValueError("An RVC run cannot be used as a generation settings source.")
                source_revision = session.get(
                    GenerationPlanRevision, settings_source_run.plan_revision_id
                )
                if source_revision is None or source_revision.plan_id != plan.id:
                    raise ValueError(
                        "The selected settings source generation run does not match this session's speech plan."
                    )
                if settings_source_mode == "run" and (
                    settings_source_run.plan_revision_id != bound_revision_id
                    and settings_source_run.plan_revision_id
                    not in _settings_source_revision_ids(session, bound_revision_id)
                ):
                    raise ValueError(
                        "The selected settings source generation run does not match the "
                        "selected speech-plan revision or its history."
                    )
                source_snapshot = deepcopy(settings_source_run.settings_snapshot_json or {})
                if not isinstance(source_snapshot, dict):
                    raise ValueError(
                        "The selected settings source generation run has an invalid settings snapshot."
                    )
                prepared_source["settings_source_snapshot"] = source_snapshot
            if speech_plan_revision_id and speech_plan_revision_id != bound_revision_id:
                historical_revision = session.get(GenerationPlanRevision, speech_plan_revision_id)
                if (
                    settings_source_run is None
                    or settings_source_run.plan_revision_id != speech_plan_revision_id
                    or historical_revision is None
                    or historical_revision.plan_id != plan.id
                ):
                    raise RevisionConflict(
                        "The selected speech plan changed. Refresh the revision list before generating."
                    )
                bound_revision_id = speech_plan_revision_id
            if settings_source_mode == "matching_run":
                settings_source_run, source_snapshot, source_identity = (
                    _resolve_matching_settings_run(session, session_id, bound_revision_id)
                )
                prepared_source["settings_source_snapshot"] = source_snapshot
                prepared_source["settings_source_identity"] = source_identity
            if resolved_snapshot is not None:
                resolved = resolved_snapshot
            elif settings_source_run_id or settings_source_mode == "matching_run":
                resolved = self._start_snapshot(prepared_source, None)
            else:
                resolved, _ = self.settings.resolve(session_id, run_override=run_override)
            selection = compute_selection(session, bound_revision_id, resolved, mode)
            from ..plans.generation_performance_snapshot import performance_runtime_settings
            from ..plans.performance_plans import missing_speaker_plan

            speaker_plan = missing_speaker_plan(
                session, bound_revision_id, performance_runtime_settings(resolved)
            )
            settings_source_diff: dict[str, dict[str, Any]] = {}
            if (
                settings_source_mode == "run"
                and settings_source_run is not None
                and settings_source_run.plan_revision_id != bound_revision_id
            ):
                settings_source_diff = self._settings_source_material_diff(
                    session,
                    session_id,
                    {
                        "settings_source_snapshot": prepared_source["settings_source_snapshot"],
                        "run_override": run_override,
                    },
                )
            active = session.get(GenerationPlanRevision, bound_revision_id)
            plan_reviewed = active is not None and plan_is_reviewed(session, active)
        public = {
            key: selection[key]
            for key in (
                "mode",
                "speech_plan_revision_id",
                "selection_hash",
                "total_count",
                "generate_count",
                "preserve_count",
                "replace_count",
                "missing_count",
                "reasons",
                "first_generate_ordinal",
                "settings_summary",
            )
        }
        if selection["blocked_reason"] is not None:
            public["blocked_reason"] = selection["blocked_reason"]
        # A start without allow_without_speaker_plan is refused while this is set.
        public["missing_speaker_plan"] = speaker_plan
        public["settings_source_diff"] = settings_source_diff
        from .generation_provider_preflight import generation_provider_preflight

        public["provider_preflight"] = generation_provider_preflight(
            self.database, resolved, session_id=session_id
        )
        text_settings = adapt_runtime_settings("text", dict(resolved.get("text") or {}))
        if plan_reviewed and bool(text_settings.get("llm_tts_optimization")):
            public["optimization_skipped"] = {
                "code": "reviewed_speech_plan",
                "message": (
                    "Speech optimisation is skipped because this speech plan was reviewed. "
                    "Its reviewed wording and pronunciation entries are used instead."
                ),
            }
        return public

    def _start_source(
        self, session: Session, session_id: str, prepared: dict[str, Any]
    ) -> tuple[str, GenerationRun | None]:
        """Resolve the same immutable source in preparation and final commit."""
        requested_segment_ids = list(prepared["requested_segment_ids"])
        generation_run_id = prepared["generation_run_id"]
        operation = prepared["operation"]
        settings_source_run_id = prepared.get("settings_source_run_id")
        settings_source_mode = prepared.get("settings_source_mode") or _settings_source_mode(
            prepared.get("settings_source_selector"), settings_source_run_id
        )
        plan = session.scalar(select(GenerationPlan).where(GenerationPlan.session_id == session_id))
        if plan is None or not plan.active_revision_id:
            raise ValueError("Create generation segments before starting audio generation.")
        settings_source_run = None
        if settings_source_run_id:
            settings_source_run = session.get(GenerationRun, settings_source_run_id)
            expected_identity = prepared.get("settings_source_identity")
            if settings_source_run is None:
                if expected_identity is not None:
                    raise RevisionConflict(
                        "The settings source generation run changed while generation was being prepared."
                    )
                raise ValueError(
                    "The selected settings source generation run is not available in this session."
                )
            if (
                settings_source_run.session_id != session_id
                or settings_source_run.operation == "rvc"
            ):
                if expected_identity is not None:
                    raise RevisionConflict(
                        "The settings source generation run changed while generation was being prepared."
                    )
                raise ValueError(
                    "The selected settings source generation run is not available for synthesis in this session."
                )
            source_revision = session.get(
                GenerationPlanRevision, settings_source_run.plan_revision_id
            )
            source_snapshot = deepcopy(settings_source_run.settings_snapshot_json or {})
            if (
                source_revision is None
                or source_revision.plan_id != plan.id
                or not isinstance(source_snapshot, dict)
            ):
                if expected_identity is not None:
                    raise RevisionConflict(
                        "The settings source generation run changed while generation was being prepared."
                    )
                raise ValueError(
                    "The selected settings source generation run does not match this session's speech plan."
                )
            source_identity = {
                "id": settings_source_run.id,
                "session_id": settings_source_run.session_id,
                "plan_revision_id": settings_source_run.plan_revision_id,
                "operation": settings_source_run.operation,
                "sequence_number": settings_source_run.sequence_number,
                "settings_hash": settings_source_run.settings_hash,
                "settings_snapshot_hash": stable_hash(source_snapshot),
            }
            if expected_identity is not None and source_identity != expected_identity:
                raise RevisionConflict(
                    "The settings source generation run changed while generation was being prepared."
                )
            prepared["settings_source_identity"] = source_identity
            prepared["settings_source_snapshot"] = source_snapshot
        plan_revision_id = plan.active_revision_id
        bound_revision_id = prepared.get("speech_plan_revision_id")
        if bound_revision_id and bound_revision_id != plan.active_revision_id:
            explicit_revision_id = prepared.get("explicit_speech_plan_revision_id")
            explicitly_selected_ids = prepared.get("explicit_segment_ids", requested_segment_ids)
            if (
                explicit_revision_id != bound_revision_id
                or settings_source_run is None
                or settings_source_run.plan_revision_id != bound_revision_id
                or explicitly_selected_ids
            ):
                raise RevisionConflict("The speech plan changed before generation could be queued.")
            plan_revision_id = bound_revision_id
        if requested_segment_ids:
            unique_requested_ids = set(requested_segment_ids)
            listed = plan_blocks.listing_revisions(session, requested_segment_ids)
            requested_revisions = set(listed.values())
            if len(listed) != len(unique_requested_ids) or len(requested_revisions) != 1:
                raise ValueError(
                    "Selected generation segments must belong to one available plan revision."
                )
            requested_revision_id = next(iter(requested_revisions))
            requested_revision = session.get(GenerationPlanRevision, requested_revision_id)
            if requested_revision is None or requested_revision.plan_id != plan.id:
                raise ValueError("Selected generation segments do not belong to this session.")
            if (
                prepared.get("explicit_speech_plan_revision_id")
                and requested_revision_id != bound_revision_id
            ):
                raise RevisionConflict(
                    "Selected segments do not belong to the selected speech-plan revision."
                )
            plan_revision_id = requested_revision_id
        source_run = None
        if requested_segment_ids and generation_run_id:
            source_run = session.get(GenerationRun, generation_run_id)
            if (
                source_run is None
                or source_run.session_id != session_id
                or source_run.plan_revision_id != plan_revision_id
                or source_run.operation == "rvc"
            ):
                raise ValueError(
                    "The selected source generation run does not match these segments."
                )
            if source_run.output_generation_run_id:
                output_run = session.get(GenerationRun, source_run.output_generation_run_id)
                if (
                    output_run is None
                    or output_run.session_id != session_id
                    or output_run.plan_revision_id != plan_revision_id
                    or output_run.operation == "rvc"
                ):
                    raise ValueError(
                        "The selected output generation run does not match this session and plan."
                    )
                source_run = output_run
        elif (
            requested_segment_ids
            and operation != "rvc"
            and not prepared.get("stale_only")
            and not prepared.get("missing_only")
        ):
            source_run = session.scalar(
                select(GenerationRun)
                .where(
                    GenerationRun.session_id == session_id,
                    GenerationRun.plan_revision_id == plan_revision_id,
                    GenerationRun.operation != "rvc",
                    GenerationRun.output_generation_run_id.is_(None),
                )
                .order_by(
                    GenerationRun.sequence_number.desc(),
                    GenerationRun.created_at.desc(),
                )
            )
            if source_run is not None:
                source_run = canonical_regeneration_root(
                    session,
                    source_run,
                    session_id,
                    plan_revision_id,
                )
        if settings_source_mode == "run":
            if settings_source_run is None:
                raise ValueError(
                    "The selected settings source generation run does not match the selected speech-plan revision."
                )
            if (
                settings_source_run.plan_revision_id != plan_revision_id
                and settings_source_run.plan_revision_id
                not in _settings_source_revision_ids(session, plan_revision_id)
            ):
                raise ValueError(
                    "The selected settings source generation run does not match the selected "
                    "speech-plan revision or its history."
                )
            if settings_source_run.plan_revision_id != plan_revision_id:
                # The replay still uses that run's frozen TTS settings, which
                # may differ from today's. Report the material differences so
                # the caller sees what the replay imposes.
                prepared["settings_source_diff"] = self._settings_source_material_diff(
                    session, session_id, prepared
                )
        if settings_source_mode == "matching_run":
            _run, source_snapshot, source_identity = _resolve_matching_settings_run(
                session,
                session_id,
                plan_revision_id,
                expected_identity=prepared.get("settings_source_identity"),
            )
            prepared["settings_source_identity"] = source_identity
            prepared["settings_source_snapshot"] = source_snapshot
        return plan_revision_id, source_run

    def _settings_source_material_diff(
        self, session: Session, session_id: str, prepared: dict[str, Any]
    ) -> dict[str, dict[str, Any]]:
        """Report material TTS differences between a replayed run and today.

        Used only when the settings source run belongs to another revision of
        the same plan. The comparison reuses the audio identity's exclusions,
        so credentials, provider catalogues and keys that never change
        synthesized audio are not disclosed.
        """

        from ..plans.generation_audio_identity import settings_source_material_diff

        source_snapshot = prepared.get("settings_source_snapshot")
        if not isinstance(source_snapshot, dict):
            return {}
        run_override = dict(prepared.get("run_override") or {})
        resolved, _hash = self.settings.resolve_in_session(
            session, session_id, ["tts"], run_override
        )
        # The run override applies to both sides. A setting the override makes
        # equal on both is not something the replay imposes, so it is not a
        # difference to report.
        source_tts = source_snapshot.get("tts")
        override_tts = run_override.get("tts")
        if isinstance(override_tts, dict):
            source_tts = merge_over(
                {"tts": source_tts if isinstance(source_tts, dict) else {}},
                {"tts": override_tts},
            )["tts"]
        return settings_source_material_diff(source_tts, resolved.get("tts"))

    @staticmethod
    def _start_snapshot(
        prepared: dict[str, Any], source_run: GenerationRun | None
    ) -> dict[str, Any]:
        run_override = dict(prepared["run_override"])
        selected_segment_override = deepcopy(prepared["selected_segment_override"])
        settings_source_mode = prepared.get("settings_source_mode") or _settings_source_mode(
            None, prepared.get("settings_source_run_id")
        )
        if settings_source_mode in {"run", "matching_run", "legacy_run"}:
            snapshot = deepcopy(prepared.get("settings_source_snapshot") or {})
            for key in RUN_REQUEST_KEYS:
                snapshot.pop(key, None)
            snapshot = merge_over(snapshot, run_override)
        elif source_run is not None and settings_source_mode != "current":
            source_snapshot = dict(source_run.settings_snapshot_json or {})
            # A previous alternate take is a useful source for ordinary
            # settings, but its *selected-only* precedence must not leak
            # into a later regeneration unless it is requested again.
            source_snapshot.pop("selected_segment_override", None)
            snapshot = merge_over(source_snapshot, run_override)
        else:
            resolved_for_new = prepared["resolved_for_new"]
            snapshot, _ = resolved_for_new
            snapshot = deepcopy(snapshot)
        if selected_segment_override:
            from ..cast.generation_cast_runtime import filter_segment_tts_override

            selected_tts = selected_segment_override.get("tts")
            if isinstance(selected_tts, dict):
                selected_segment_override["tts"] = filter_segment_tts_override(
                    snapshot.get("tts"), selected_tts
                )
            snapshot = merge_over(snapshot, selected_segment_override)
            snapshot["selected_segment_override"] = deepcopy(selected_segment_override)
        return snapshot

    def start_in_session(
        self,
        session: Session,
        session_id: str,
        *,
        prepared: dict[str, Any],
        include_history: bool = True,
        existing_job_id: str | None = None,
    ) -> dict[str, Any]:
        """Create the durable run and its queued job in one caller transaction.

        An inline caller (the refresh operation) already owns a job and passes
        its id, so no second generation job is enqueued.
        """
        require_current_session_access(session, session_id, ProjectAction.RUN)
        if existing_job_id is not None:
            if not isinstance(existing_job_id, str) or not existing_job_id.strip():
                raise ValueError("An inline generation run requires its owning job id.")
            require_inline_job_lease(session, session_id, existing_job_id)
        requested_segment_ids = list(prepared["requested_segment_ids"])
        generation_run_id = prepared["generation_run_id"]
        operation = prepared["operation"]
        plan_revision_id, source_run = self._start_source(session, session_id, prepared)
        snapshot = self._start_snapshot(prepared, source_run)
        from .generation_start_preparation import SNAPSHOT_GUARD_CONFLICT, snapshot_guard

        if (
            (source_run.id if source_run else None) != prepared["snapshot_source_run_id"]
            or stable_hash(snapshot) != prepared["snapshot_input_hash"]
            or snapshot_guard(session, session_id, plan_revision_id) != prepared["snapshot_guard"]
        ):
            raise RevisionConflict(SNAPSHOT_GUARD_CONFLICT)
        if prepared.get("speaker_plan_waiver"):
            # Only a start that creates a run stores the choice: a preview or a
            # refused start never reaches this.
            from ..plans.performance_plans import waive_speaker_plan

            waive_speaker_plan(session, plan_revision_id, prepared["speaker_plan_waiver"])
        if prepared.get("selection_state") is not None:
            # Lightweight write-stage guard: recheck captured row/take/run
            # state and fresh resolved settings without recompiling per-row
            # audio identities under the lock. Identity-input drift
            # (voices, cast, performance) is covered by the snapshot guard.
            from .generation_selection import collect_row_state

            if prepared.get("settings_source_mode") in {
                "run",
                "matching_run",
                "legacy_run",
            }:
                fresh_resolved = self._start_snapshot(prepared, source_run)
            else:
                fresh_resolved, _ = self.settings.resolve_in_session(
                    session, session_id, run_override=dict(prepared["run_override"])
                )
            if stable_hash(fresh_resolved) != prepared["selection_settings_hash"]:
                raise RevisionConflict(
                    "The speech plan, audio selection, or settings changed while generation was being prepared. Refresh and try again."
                )
            if collect_row_state(session, plan_revision_id) != prepared["selection_state"]:
                raise RevisionConflict(
                    "The speech plan, audio selection, or settings changed while generation was being prepared. Refresh and try again."
                )
            if (
                prepared.get("expected_selection_hash")
                and prepared["expected_selection_hash"] != prepared["selection_hash"]
            ):
                raise RevisionConflict(
                    "The speech plan, audio selection, or settings changed since the preview. Refresh the preview before generating."
                )
        snapshot = deepcopy(prepared["frozen_snapshot"])
        from .generation_speech_preparation import GenerationSpeechPreparation

        carrier = prepared.get("_speech_preparation")
        if carrier is not None:
            if not isinstance(carrier, GenerationSpeechPreparation):
                raise ValueError("Invalid generation speech preparation.")
            carrier.publish(session, snapshot, session_id=session_id, revision_id=plan_revision_id)
        auto_resume_source_id = None
        scheduling_run = source_run
        if requested_segment_ids and operation == "regenerate" and not generation_run_id:
            from ..plans.generation_edit_audio import running_edit_ancestor

            scheduling_run = running_edit_ancestor(session, plan_revision_id) or source_run
        if scheduling_run is not None:
            auto_resume_source_id = interrupt_generation(session, scheduling_run, operation)
        # What the source run was for says nothing about this one.
        snapshot.pop("interrupted_generation_run_id", None)
        snapshot.pop("completes_generation_run_id", None)
        if auto_resume_source_id and (source_run is None or source_run.id != auto_resume_source_id):
            snapshot["interrupted_generation_run_id"] = auto_resume_source_id
        snapshot["speech_plan_revision_id"] = plan_revision_id
        from ..plans.generation_edit_audio import (
            capture_selection_guards,
            inherit_edit_copy_audio,
        )

        inherit_edit_copy_audio(session, plan_revision_id)
        snapshot["generation_selection_guards"] = capture_selection_guards(
            session, plan_revision_id
        )
        snapshot["generation_request_segment_ids"] = list(requested_segment_ids)
        # Recorded once, when the run is created, whether it renders the whole
        # plan or only some of it: named blocks, or an automatic selection
        # that kept existing takes. Readers of the second-pass decision use
        # this instead of inferring it from the request's id list, which an
        # automatic selection expands to every block it will render.
        if prepared.get("pinned_plan"):
            # A translation refresh renders against the plan revision and
            # selection its preview showed, and resumes only on that revision.
            # An optional pass that activates a repaired or regrouped revision
            # would break both, so none runs, as before 0.19.
            snapshot["generation_selection_scope"] = "pinned"
        elif prepared.get("missing_only") and prepared.get("preserved_take_ids"):
            # Voicing what an interrupted run left makes one whole voiceover,
            # which gets the timing repair that run never reached. Voicing
            # what was changed afterwards does not.
            from .generation_completion import interrupted_run_to_complete

            completes = interrupted_run_to_complete(session, session_id, plan_revision_id)
            snapshot["generation_selection_scope"] = "completion" if completes else "blocks"
            if completes:
                snapshot["completes_generation_run_id"] = completes
        elif prepared.get("explicit_segment_ids") or (
            prepared.get("stale_only") and prepared.get("reusable_take_ids")
        ):
            snapshot["generation_selection_scope"] = "blocks"
        else:
            snapshot["generation_selection_scope"] = "plan"
        if prepared.get("stale_only"):
            snapshot["stale_only"] = True
        if prepared.get("missing_only"):
            snapshot["missing_only"] = True
        settings_hash = stable_hash(snapshot)
        settings_source_receipt = _settings_source_receipt(
            prepared=prepared,
            snapshot=snapshot,
            settings_hash=settings_hash,
            source_run=source_run,
        )
        sequence_number = (
            int(
                session.scalar(
                    select(func.max(GenerationRun.sequence_number)).where(
                        GenerationRun.session_id == session_id
                    )
                )
                or 0
            )
            + 1
        )
        run = GenerationRun(
            session_id=session_id,
            plan_revision_id=plan_revision_id,
            source_generation_run_id=source_run.id if source_run else None,
            output_generation_run_id=(
                source_run.id
                if operation == "regenerate"
                and requested_segment_ids
                and source_run is not None
                and source_run.audio_version_json is None
                else None
            ),
            sequence_number=sequence_number,
            operation=operation,
            status="queued",
            resume_source_on_completion=bool(auto_resume_source_id),
            settings_snapshot_json=snapshot,
            settings_hash=settings_hash,
        )
        session.add(run)
        session.flush()
        preserved_items = dict(prepared.get("reusable_take_ids") or {})
        preserved_items.update(dict(prepared.get("preserved_take_ids") or {}))
        if preserved_items:
            _list_preserved_takes(
                session,
                run_id=run.id,
                plan_revision_id=plan_revision_id,
                preserved_items=preserved_items,
                row_state=prepared.get("selection_state"),
                missing_only=bool(prepared.get("missing_only")),
                judged=prepared.get("reusable_take_identities") or {},
            )
        if existing_job_id is not None:
            if not isinstance(existing_job_id, str) or not existing_job_id.strip():
                raise ValueError("An inline generation run requires its owning job id.")
            run.job_id = existing_job_id
            run.updated_at = utcnow()
            session.flush()
        else:
            job_payload = {
                "generation_run_id": run.id,
                "speech_plan_revision_id": plan_revision_id,
                "segment_ids": requested_segment_ids,
                "operation": operation,
            }
            if auto_resume_source_id:
                job_payload["auto_resume_source_generation_run_id"] = auto_resume_source_id
            job = self.jobs.enqueue_in_session(
                session,
                "generation.run",
                job_payload,
                session_id=session_id,
                resource_keys=generation_resource_keys(session_id, snapshot),
            )
            job.quick = is_quick_selection(prepared.get("explicit_segment_ids"))
            run.job_id = job.id
            run.updated_at = utcnow()
            session.flush()
        if not include_history:
            return {
                "id": run.id,
                "job_id": run.job_id,
                "session_id": run.session_id,
                "plan_revision_id": run.plan_revision_id,
                "status": run.status,
                "reused_run": False,
                "settings_hash": run.settings_hash,
                "source_generation_run_id": run.source_generation_run_id,
                "settings_source_receipt": settings_source_receipt,
                "settings_source_diff": dict(prepared.get("settings_source_diff") or {}),
            }
        result = self._run_payload(session, run)
        # Kept for compatibility with clients that used the old response flag.
        result["reused_run"] = False
        result["settings_source_receipt"] = settings_source_receipt
        result["settings_source_diff"] = dict(prepared.get("settings_source_diff") or {})
        return result


_ARTIFACT_READ_CHUNK = 500


def _list_preserved_takes(
    session: Session,
    *,
    run_id: str,
    plan_revision_id: str,
    preserved_items: dict[str, str],
    row_state: dict[str, Any] | None,
    missing_only: bool,
    judged: dict[str, str],
) -> None:
    """List each preserved take as this run's audio, in one bulk insert.

    A stale-only or missing-only start renders a few blocks and keeps the audio
    of the rest. It used to write a copy of every kept take into the new run, a
    take row per kept block with the block's selection moved onto it: 5,000 rows
    on a fully rendered book, seen by every revision that lists the blocks. The
    run lists the takes instead, one row per kept block naming the take it
    keeps, so a kept block's takes stop growing with every such start and the
    selected take stays the one it was (plan 17.1, 17.2 rule 2). No take is
    inserted, activated or deactivated.

    One read of the revision's active takes, made here after everything earlier in
    the write transaction (interrupting a run, publishing the speech preparation,
    inheriting edit-copy audio), gives the fresh values the checks use: each
    take's segment, status, activity and artifact, and its segment's status.
    ``row_state``, captured before the start and rechecked by the caller at the
    start of this writer, supplies which take was active per segment and each
    artifact's state; stale-only also reads the artifacts' identity metadata
    here. The same conflict checks as the per-take copy this replaced fail the
    start when any of them no longer holds.

    The stale-only start judges the keeps nowhere else: ``judged`` holds, per
    kept block, the fingerprint of the identity the selection found on that
    take when it decided to keep it. A take whose stored identity is not that
    one any more has changed, and the start is refused.
    """
    if row_state is None:
        raise RevisionConflict("A preserved take changed while generation was being prepared.")
    conflict = (
        "A preserved take changed while missing-only generation was being prepared."
        if missing_only
        else "A reusable take changed while stale-only generation was being prepared."
    )
    artifacts = row_state["artifacts"]
    wanted = set(preserved_items.values())
    # One read of the revision's active takes; a preserved take is always one.
    sources: dict[str, Any] = {
        row.id: row
        for row in session.execute(
            select(
                AudioTake.id,
                AudioTake.generation_segment_id,
                AudioTake.artifact_id,
                AudioTake.status,
                AudioTake.is_active,
                GenerationSegment.status.label("segment_status"),
            )
            .join(GenerationSegment, GenerationSegment.id == AudioTake.generation_segment_id)
            .where(
                GenerationSegment.plan_revision_id == plan_revision_id,
                AudioTake.is_active.is_(True),
            )
        )
        if row.id in wanted
    }
    metadata: dict[str, Any] = {}
    if not missing_only:
        artifact_ids = sorted({row.artifact_id for row in sources.values() if row.artifact_id})
        for offset in range(0, len(artifact_ids), _ARTIFACT_READ_CHUNK):
            chunk = artifact_ids[offset : offset + _ARTIFACT_READ_CHUNK]
            for artifact_id, value in session.execute(
                select(Artifact.id, Artifact.metadata_json).where(Artifact.id.in_(chunk))
            ):
                metadata[artifact_id] = value
    from .generation_selection import stored_identity_fingerprint

    listed: list[dict[str, Any]] = []
    for segment_id, take_id in preserved_items.items():
        source = sources.get(take_id)
        active = next(
            (take for take in row_state["actives"].get(segment_id, ()) if take["id"] == take_id),
            None,
        )
        artifact = (
            artifacts.get(source.artifact_id) if source is not None and source.artifact_id else None
        )
        if (
            source is None
            or active is None
            or artifact is None
            or source.segment_status != "completed"
            or source.generation_segment_id != segment_id
            or source.status != "completed"
            or not source.is_active
            or source.artifact_id != active["artifact_id"]
            or artifact["state"] == "deleted"
        ):
            raise RevisionConflict(conflict)
        if not missing_only and (
            segment_id not in judged
            or judged[segment_id] != stored_identity_fingerprint(metadata.get(source.artifact_id))
        ):
            raise RevisionConflict(conflict)
        listed.append({"run_id": run_id, "block_id": segment_id, "take_id": take_id})
    # A Core executemany: the ORM's bulk path costs more per row than SQLite does,
    # and no ORM object stands for a list row.
    session.execute(insert(generation_run_takes_table), listed)
