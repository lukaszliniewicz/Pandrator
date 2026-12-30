"""Generation workspace services and compatibility exports."""

from __future__ import annotations

import hashlib
import xml.etree.ElementTree as ET
from collections.abc import Callable, Mapping
from copy import deepcopy
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, insert, select
from sqlalchemy.orm import Session

from pandrator.logic.dubbing.repair_markers import EARLY_REPAIR_MARKER_KEY, REGROUP_MARKER_KEY

from ..access.contracts import ProjectAction
from ..access.current_session_policy import require_current_session_access
from ..access.generation_resource_policy import (
    require_generation_content_write,
    require_generation_resource_access,
)
from ..access.voice_policy import require_current_voice_library_read
from ..artifacts.output_assembly_lifecycle import mark_output_assemblies_stale
from ..cast import plan_blocks
from ..cast.project_segment_settings import PreparedSegmentSpeechWrite
from ..cast.project_segment_speech import retained_voice_projection
from ..cast.project_speech_references import (
    clear_project_speech_reference,
    get_project_speech_reference,
    normalize_speech_reference_slot,
)
from ..db.block_content import BLOCK_END_PLAN_KEYS, PAUSE_BEFORE_OVERRIDE_KEY
from ..db.database import Database
from ..db.frozen_scope import RUN_REQUEST_KEYS
from ..db.job_execution import current_job_lease
from ..db.models import (
    Artifact,
    AudioTake,
    GenerationPlan,
    GenerationPlanRevision,
    GenerationRun,
    GenerationSegment,
    GenerationSegmentRevision,
    Job,
    OutputAssembly,
    SessionRecord,
    Voice,
    generation_run_takes_table,
    utcnow,
)
from ..jobs.generation_scheduling import (
    canonical_regeneration_root,
    enqueue_generation_resume,
    generation_resource_keys,
    interrupt_generation,
    release_interrupted_run,
    revoke_regeneration_batons,
)
from ..jobs.job_lane_kinds import is_quick_selection
from ..jobs.jobs import JobQueue
from ..plans import block_successors
from ..plans.generation_topology import GenerationTopologyService, TopologyBatch
from ..plans.performance_plans import adopted_plan_fits, follow_block_edits
from ..plans.speech_boundaries import record_pause_metadata
from ..plans.speech_plan_audio_reuse import take_words_match
from ..plans.speech_plan_state import plan_has_edits, plan_is_reviewed
from ..plans.speech_plan_workspace import (
    HISTORICAL_PLAN_MESSAGE,
    SEGMENT_CHANGED_MESSAGE,
    SEGMENTS_CHANGED_MESSAGE,
)
from ..projects.identity import session_project
from ..providers.installed_speech_model import ManagerInventory, keep_installed_model
from ..settings.project_settings_policy import validate_project_speech_preferences
from ..settings.settings_policy import (
    RevisionConflict,
    _merge,
    _secret_free,
    adapt_runtime_settings,
    merge_over,
    stable_hash,
    without_zero_chapter_pauses,
)
from ..settings.workspace_settings import WorkspaceSettingsService
from ..sounds.sound_project_revisions import unplace_edited_words
from .generation_history_reads import GenerationHistoryReader
from .generation_segment_reads import GenerationSegmentReader, updated_segment_payload

if TYPE_CHECKING:
    from ..cast.generation_rendering import ParsedMarkupMemo

# What a segment edit writes in place on the active revision's block: the manual
# pause, applied at assembly.
_IN_PLACE_KEYS = frozenset({"silence_after_ms"})

# Changes whenever assembly output changes for the same settings; it is part of
# the stored assembly snapshot, so earlier assemblies no longer match. Bumping
# it invalidates every stored assembly: they are rebuilt at the next export.
OUTPUT_ASSEMBLY_ALGORITHM_VERSION = 2
# Assemblies stored before the version field existed predate version 2.
LEGACY_OUTPUT_ASSEMBLY_ALGORITHM_VERSION = 1
# Segment changes that alter what an assembly renders, so its stored output no
# longer matches the plan.
_ASSEMBLY_CHANGE_KEYS = frozenset(
    {
        "text",
        "optimized_text",
        "speech_plan",
        "node_kind",
        "paragraph_break_after",
        "voice_id",
        "voice",
        "language",
        "silence_after_ms",
        "removed",
    }
)

ACTIVE_JOB_STATUSES = frozenset({"queued", "running", "cancel_requested"})


def _names_any(value: Any, names: set[str]) -> bool:
    """Whether a job payload holds one of these IDs, at any depth."""

    if isinstance(value, str):
        return value in names
    if isinstance(value, dict):
        return any(_names_any(item, names) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(_names_any(item, names) for item in value)
    return False


def _job_voiced_every_block(job: Job) -> bool:
    """Whether a finished generation job left no block without audio."""

    result = job.result_json if isinstance(job.result_json, dict) else {}
    return bool(
        job.kind == "generation.run"
        and job.status == "succeeded"
        and (
            result.get("status") == "completed"
            or (result.get("remaining") == 0 and not result.get("failed_segments"))
        )
    )


def output_assembly_settings_snapshot(
    snapshot: dict[str, Any], *, session_name: str | None = None
) -> dict[str, Any]:
    """Return the settings that materially define assembled audio.

    ``generation_run_id`` selects the take snapshot and is stored separately on
    ``OutputAssembly``. It must not change the settings hash for otherwise
    identical assembly parameters. ``session_name`` resolves the default
    output title, so renaming the project makes earlier exports out of date.
    """

    output = dict(snapshot.get("output") or {})
    assembly_output_keys = (
        "format",
        "bitrate",
        "title",
        "artist",
        "album",
        "genre",
        "language",
        "cover_artifact_id",
        "resolved_title",
    )
    audio = without_zero_chapter_pauses(snapshot.get("audio") or {})
    # Preserve the assembly hashes of runs saved before this opt-in existed.
    if audio.get("trailing_breath_removal_enabled") is False:
        audio.pop("trailing_breath_removal_enabled")
    resolved_output = {key: output.get(key) for key in assembly_output_keys}
    if session_name is not None:
        resolved_output["resolved_title"] = str(output.get("title") or session_name)
    return {
        "audio": audio,
        "output": resolved_output,
        # Bumped whenever assembly output changes for settings that did not
        # change, so an assembly built by an earlier algorithm stops matching
        # and is rebuilt at the next export. Version 2 trims the silence
        # around each speech block before fitting it to the subtitle timing.
        "assembly_algorithm": OUTPUT_ASSEMBLY_ALGORITHM_VERSION,
    }


def output_assembly_settings_hash(
    snapshot: dict[str, Any], *, session_name: str | None = None
) -> str:
    return stable_hash(output_assembly_settings_snapshot(snapshot, session_name=session_name))


def _require_live_inline_job_lease(session: Session, session_id: str, job_id: str) -> None:
    """Refuse to stage an inline child unless its parent lease is current."""
    lease = current_job_lease.get()
    if (
        not isinstance(lease, dict)
        or lease.get("job_id") != job_id
        or not isinstance(lease.get("owner_id"), str)
        or not lease.get("owner_id")
        or type(lease.get("lease_generation")) is not int
        or lease["lease_generation"] <= 0
    ):
        raise RevisionConflict("The inline job lease is no longer current.")
    job = session.get(Job, job_id)
    if (
        job is None
        or job.session_id != session_id
        or job.status != "running"
        or job.lease_owner != lease["owner_id"]
        or job.lease_generation != lease["lease_generation"]
        or job.lease_expires_at is None
    ):
        raise RevisionConflict("The inline job lease is no longer current.")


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


def expected_output_assembly_snapshot(
    session: Session,
    run: GenerationRun,
    resolved_settings_snapshot: dict[str, Any],
) -> dict[str, Any]:
    """Return the material assembly settings plus the selected run's pauses.

    The run's boundary facts are resolved with the given (current) audio settings,
    so a pause setting change makes an earlier assembly of the run out of date.
    """

    from ..plans.speech_boundaries import resolve_run_boundaries

    project = session.get(SessionRecord, run.session_id)
    snapshot = output_assembly_settings_snapshot(
        resolved_settings_snapshot,
        session_name=str(project.name or "") if project is not None else None,
    )
    snapshot["speech_boundaries"] = resolve_run_boundaries(
        session,
        run.plan_revision_id,
        run.settings_snapshot_json or {},
        snapshot.get("audio") or {},
        run_id=run.id,
    )
    return snapshot


_BOUNDARY_FACTS = ("text_hash", "boundary_after", "silence_after_ms")


def _assembly_boundaries_match(
    stored_boundaries: dict[str, Any],
    expected_boundaries: dict[str, Any],
) -> bool:
    """Compare boundaries block by block on what shapes the assembled audio.

    Other entry fields (the end voices a run records) are left out, so an
    assembly stored before they existed still matches while its pauses do.
    """

    if set(stored_boundaries) != set(expected_boundaries):
        return False
    for block_id, expected in expected_boundaries.items():
        stored = stored_boundaries[block_id]
        if not isinstance(stored, dict) or not isinstance(expected, dict):
            if stored != expected:
                return False
            continue
        if any(stored.get(key) != expected.get(key) for key in _BOUNDARY_FACTS):
            return False
    return True


def output_assembly_matches(
    assembly: OutputAssembly,
    *,
    expected_snapshot: dict[str, Any],
    expected_settings_hash: str,
    expected_plan_revision_id: str,
    earlier_boundaries: Callable[[], dict[str, Any] | None] | None = None,
    file_title: str | None = None,
) -> bool:
    """Use one compatibility-aware freshness rule for every export path.

    ``earlier_boundaries`` gives the pauses audio of the run was finished with
    before 0.21.3; such audio stays current until a setting changes.
    """

    if assembly.status != "completed" or not assembly.artifact_id:
        return False
    settings_container = dict(assembly.settings_json or {})
    if str(settings_container.get("plan_revision_id") or "") != str(
        expected_plan_revision_id or ""
    ):
        return False
    stored_resolved = settings_container.get("resolved")
    stored_resolved = stored_resolved if isinstance(stored_resolved, dict) else {}
    expected_boundaries = expected_snapshot.get("speech_boundaries")
    expected_boundaries = expected_boundaries if isinstance(expected_boundaries, dict) else {}
    stored_boundaries = stored_resolved.get("speech_boundaries")
    if isinstance(stored_boundaries, dict):
        if not _assembly_boundaries_match(stored_boundaries, expected_boundaries):
            earlier = earlier_boundaries() if earlier_boundaries is not None else None
            if earlier is None or not _assembly_boundaries_match(stored_boundaries, earlier):
                return False
    elif expected_boundaries:
        return False
    stored_algorithm = stored_resolved.get("assembly_algorithm")
    if not isinstance(stored_algorithm, int) or isinstance(stored_algorithm, bool):
        stored_algorithm = LEGACY_OUTPUT_ASSEMBLY_ALGORITHM_VERSION
    if stored_algorithm != OUTPUT_ASSEMBLY_ALGORITHM_VERSION:
        # The stored render was produced by different assembly code, so its
        # output for the same settings is not the one the caller expects.
        return False
    stored_output = stored_resolved.get("output")
    stored_output = stored_output if isinstance(stored_output, dict) else {}
    expected_output = expected_snapshot.get("output") or {}
    expected_title = expected_output.get("resolved_title")
    if "resolved_title" not in stored_output and expected_title is not None:
        # Exports finished before the resolved title entered the snapshot stay
        # current when the title written into their file is the resolved one;
        # where the file's title is not known, keep the old comparison.
        if file_title is not None and str(file_title) != str(expected_title):
            return False
        legacy_expected = {
            **expected_snapshot,
            "output": {
                key: value for key, value in expected_output.items() if key != "resolved_title"
            },
        }
        legacy_hash = output_assembly_settings_hash(legacy_expected)
        return (
            assembly.settings_hash == legacy_hash
            or output_assembly_settings_hash(stored_resolved) == legacy_hash
        )
    return (
        assembly.settings_hash == expected_settings_hash
        or output_assembly_settings_hash(stored_resolved) == expected_settings_hash
    )


def find_matching_output_assembly(
    session: Session,
    *,
    session_id: str,
    run: GenerationRun,
    resolved_settings_snapshot: dict[str, Any],
    artifact_id: str | None = None,
    audio_version_side: str = "after",
) -> tuple[OutputAssembly | None, dict[str, Any], str]:
    """Find the current assembly that exactly matches one selected generation run."""

    from .generation_audio_version_assembly import audio_version_assembly_selection

    selection, _rows = audio_version_assembly_selection(
        session, session_id, run, audio_version_side
    )
    expected_snapshot = expected_output_assembly_snapshot(
        session,
        run,
        resolved_settings_snapshot,
    )
    expected_settings_hash = output_assembly_settings_hash(expected_snapshot)
    filters = [
        OutputAssembly.session_id == session_id,
        OutputAssembly.generation_run_id == run.id,
        OutputAssembly.status == "completed",
        Artifact.state == "current",
    ]
    if artifact_id:
        filters.append(OutputAssembly.artifact_id == artifact_id)
    candidates = list(
        session.scalars(
            select(OutputAssembly)
            .join(Artifact, Artifact.id == OutputAssembly.artifact_id)
            .where(*filters)
            .order_by(
                OutputAssembly.created_at.desc(),
                OutputAssembly.id.desc(),
            )
        ).all()
    )
    from ..plans.speech_boundaries import boundaries_of_an_earlier_run

    earlier_boundaries = cache(
        lambda: boundaries_of_an_earlier_run(
            session, run.plan_revision_id, run.settings_snapshot_json or {}
        )
    )

    def file_title(candidate: OutputAssembly) -> str | None:
        artifact = session.get(Artifact, candidate.artifact_id)
        info = (artifact.metadata_json or {}).get("metadata") if artifact is not None else None
        title = info.get("title") if isinstance(info, dict) else None
        return str(title) if isinstance(title, str) else None

    match = next(
        (
            candidate
            for candidate in candidates
            if (
                selection is None
                or all(
                    (candidate.settings_json or {}).get(key) == value
                    for key, value in selection.items()
                )
            )
            and output_assembly_matches(
                candidate,
                expected_snapshot=expected_snapshot,
                expected_settings_hash=expected_settings_hash,
                expected_plan_revision_id=run.plan_revision_id,
                earlier_boundaries=earlier_boundaries,
                file_title=file_title(candidate),
            )
        ),
        None,
    )
    return match, expected_snapshot, expected_settings_hash


def find_current_recordings_assembly(
    session: Session,
    *,
    session_id: str,
    resolved_settings_snapshot: dict[str, Any],
    tts_settings: Mapping[str, Any],
) -> tuple[OutputAssembly | None, dict[str, Any], str, str]:
    """Find the current assembly of the recordings chosen now, whichever runs made them.

    With it come the settings, their hash and the speech plan revision that a new one
    is made from. Choosing another recording marks such an assembly outdated, so one
    that is current holds the present choice.
    """

    from ..plans.speech_boundaries import freeze_current_boundaries

    revision_id = session.scalar(
        select(GenerationPlan.active_revision_id).where(GenerationPlan.session_id == session_id)
    )
    if not revision_id:
        raise ValueError("There are no recordings yet. Generate speech before exporting.")
    project = session.get(SessionRecord, session_id)
    snapshot = output_assembly_settings_snapshot(
        resolved_settings_snapshot,
        session_name=str(project.name or "") if project is not None else None,
    )
    snapshot["speech_boundaries"] = freeze_current_boundaries(
        session, revision_id, snapshot.get("audio") or {}, tts_settings
    )
    settings_hash = output_assembly_settings_hash(snapshot)
    rows = session.execute(
        select(OutputAssembly, Artifact)
        .join(Artifact, Artifact.id == OutputAssembly.artifact_id)
        .where(
            OutputAssembly.session_id == session_id,
            OutputAssembly.generation_run_id.is_(None),
            OutputAssembly.status == "completed",
            Artifact.state == "current",
        )
        .order_by(OutputAssembly.created_at.desc(), OutputAssembly.id.desc())
    ).all()
    for assembly, artifact in rows:
        written = (artifact.metadata_json or {}).get("metadata")
        title = written.get("title") if isinstance(written, dict) else None
        if output_assembly_matches(
            assembly,
            expected_snapshot=snapshot,
            expected_settings_hash=settings_hash,
            expected_plan_revision_id=revision_id,
            file_title=title if isinstance(title, str) else None,
        ):
            return assembly, snapshot, settings_hash, revision_id
    return None, snapshot, settings_hash, revision_id


class GenerationService(GenerationHistoryReader):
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

    def create_plan(
        self,
        session_id: str,
        *,
        source_revision_id: str | None,
        segments: list[dict[str, Any]],
        settings: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return GenerationTopologyService(self.database, self.jobs).create_plan(
            session_id, source_revision_id=source_revision_id, segments=segments, settings=settings
        )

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

    @staticmethod
    def _updated_segment_payload(segment: GenerationSegment) -> dict[str, Any]:
        return updated_segment_payload(segment)

    @staticmethod
    def _changes_block_content(changes: dict[str, Any]) -> bool:
        """Whether an edit writes a block's content, not only its run state.

        ``marked`` is run state and ``removed`` a column of the revision's list
        row, so neither makes the write a copy-on-write one.
        """

        return not set(changes) <= {"marked", "removed"}

    @staticmethod
    def _pause_only(changes: dict[str, Any]) -> bool:
        """Whether an edit sets or clears a block's manual pause and nothing else.

        ``marked`` may come with it. The pause is applied at assembly, so such
        an edit writes the active revision's block in place:
        no edit copy and no successor, the same block ID, and its takes and
        take reuse as they are. Only re-assembly follows.
        """

        keys = set(changes)
        return bool(keys & _IN_PLACE_KEYS) and keys <= _IN_PLACE_KEYS | {"marked"}

    @staticmethod
    def _require_active_listing(session: Session, segments: list[GenerationSegment]) -> None:
        """Refuse a pause edit of a block as a revision other than the active one lists it."""

        for segment in segments:
            plan = session.get(GenerationPlan, segment.plan_id)
            if plan is None or plan.active_revision_id != segment.plan_revision_id:
                raise RevisionConflict(HISTORICAL_PLAN_MESSAGE)

    @staticmethod
    def _pause_edit_fits(
        session: Session, block_ids: list[str], active_revision_id: str
    ) -> dict[str, tuple[list[str], bool]]:
        """The revisions whose adopted plan follows a pause edit of these blocks.

        Read before the write. Every revision that lists a block sees the new
        pause, so each whose adopted plan fitted keeps fitting; the active
        revision's plan also follows when it did not fit, as after any edit of
        it, which judges it whole.
        """

        followed: dict[str, tuple[list[str], bool]] = {}
        for revision_id, listed in plan_blocks.revisions_listing(session, block_ids).items():
            fitted = adopted_plan_fits(session, revision_id)
            if fitted is None or (not fitted and revision_id != active_revision_id):
                continue
            followed[revision_id] = (listed, fitted)
        return followed

    @staticmethod
    def _follow_pause_edits(
        session: Session,
        active_revision_id: str,
        followed: dict[str, tuple[list[str], bool]],
    ) -> None:
        """Bring each followed revision's adopted plan onto the blocks' new pause."""

        if not followed:
            return
        session.flush()
        written = {block_id for listed, _fitted in followed.values() for block_id in listed}
        # A block another revision lists was written through the active
        # revision's row object; that revision's object, if loaded, is reread.
        for value in list(session.identity_map.values()):
            if (
                isinstance(value, GenerationSegment)
                and value.id in written
                and value.plan_revision_id != active_revision_id
            ):
                session.expire(value)
        for revision_id, (listed, fitted) in followed.items():
            follow_block_edits(session, revision_id, listed, fitted_before=fitted)

    def _cleared_pause(
        self,
        session: Session,
        segment: GenerationSegment,
        before: Any,
        pause_kind: Any,
    ) -> int:
        """The stored pause a block keeps once its manual pause is cleared.

        The pause it had before its first manual pause, when that was kept;
        else, for a block with a pause kind, that kind's current setting, as
        assembly reads it, so reads and the speech preview stop showing the
        manual pause; else the stored pause as it is.
        """

        if before is not None:
            return max(0, int(before))
        if pause_kind not in {"clause", "sentence", "paragraph"}:
            return segment.silence_after_ms
        revision = session.get(GenerationPlanRevision, segment.plan_revision_id)
        plan = session.get(GenerationPlan, revision.plan_id) if revision is not None else None
        if plan is None:
            return segment.silence_after_ms
        audio = self.settings.get_in_session(session, plan.session_id, "audio")["effective"]
        return max(0, int(audio.get(f"{pause_kind}_silence_ms", segment.silence_after_ms)))

    def _apply_segment_changes(
        self,
        session,
        segment: GenerationSegment,
        changes: dict[str, Any],
        *,
        completed_takes: list[AudioTake] | None = None,
        mark_assemblies: bool = True,
        _speech_reference_managed: bool = False,
    ) -> dict[str, Any]:
        allowed = {
            "text",
            "optimized_text",
            "node_kind",
            "paragraph_break_after",
            "voice_id",
            "voice",
            "language",
            "silence_after_ms",
            "marked",
            "removed",
        }
        if {"voice_id", "voice"}.intersection(changes) and not _speech_reference_managed:
            session_id = require_generation_content_write(session, "segment", segment.id)
            if changes.get("voice_id"):
                workspace_id = session_project(session, session_id).workspace_id
                require_current_voice_library_read(session, workspace_id)
                with session.no_autoflush:
                    available = session.scalar(
                        select(Voice.id).where(
                            Voice.id == changes["voice_id"],
                            Voice.workspace_id == workspace_id,
                        )
                    )
                if available is None:
                    raise ValueError("Managed voice is unavailable in this project.")
            try:
                slot = normalize_speech_reference_slot("segment:" + segment.id)
            except ValueError:
                slot = None
            if slot is not None:

                def guard(unit: Session) -> None:
                    require_generation_content_write(unit, "session", session_id)

                saved = get_project_speech_reference(
                    session, session_id, slot, authorization_guard=guard
                )
                if saved is not None:
                    clear_project_speech_reference(
                        session,
                        session_id,
                        slot,
                        expected_revision=saved.revision,
                        authorization_guard=guard,
                    )
        session.add(
            GenerationSegmentRevision(
                generation_segment_id=segment.id,
                revision=segment.revision,
                ordinal=segment.ordinal,
                source_segment_ids_json=list(segment.source_segment_ids_json or []),
                speech_block_provenance_json=dict(segment.speech_block_provenance_json or {}),
                alignment_group=segment.alignment_group,
                node_kind=segment.node_kind,
                paragraph_break_after=segment.paragraph_break_after,
                speaker=segment.speaker,
                text=segment.text,
                optimized_text=segment.optimized_text,
                speech_plan_json=dict(segment.speech_plan_json or {}),
                optimization_status=segment.optimization_status,
                optimization_reviewed=segment.optimization_reviewed,
                marked=segment.marked,
                removed=segment.removed,
                voice_id=segment.voice_id,
                voice=segment.voice,
                language=segment.language,
                silence_after_ms=segment.silence_after_ms,
            )
        )
        pause_metadata = {
            key: value
            for key, value in (segment.speech_plan_json or {}).items()
            if key in BLOCK_END_PLAN_KEYS
        }
        # Keys a cleared manual pause takes out of the block's speech plan.
        dropped_pause_keys: set[str] = set()
        if "silence_after_ms" in changes:
            if changes["silence_after_ms"] is None:
                # The manual pause is cleared: the rules apply again, and the
                # stored pause is the one the block had before its first
                # manual pause, when that was recorded.
                before = pause_metadata.pop(PAUSE_BEFORE_OVERRIDE_KEY, None)
                pause_metadata.pop("silence_override_ms", None)
                if (
                    before is None
                    and "pause_kind" not in pause_metadata
                    and segment.node_kind != "subtitle_cue"
                ):
                    # A pause supplied at segmentation (or set before the
                    # earlier pause was kept) left the block no pause kind:
                    # give it the one segmentation gives a block without one.
                    pause_metadata.update(
                        record_pause_metadata(
                            {
                                "text": segment.text,
                                "paragraph_break_after": segment.paragraph_break_after,
                            }
                        )
                    )
                dropped_pause_keys |= {"silence_override_ms", PAUSE_BEFORE_OVERRIDE_KEY}
                changes = {
                    **changes,
                    "silence_after_ms": self._cleared_pause(
                        session, segment, before, pause_metadata.get("pause_kind")
                    ),
                }
            else:
                # Noted on the first edit, also over a supplied pause: the note is
                # what tells this pause from a supplied one later. A manual pause
                # from before the note existed gives its kind's setting.
                if PAUSE_BEFORE_OVERRIDE_KEY not in pause_metadata:
                    pause_metadata[PAUSE_BEFORE_OVERRIDE_KEY] = (
                        self._cleared_pause(
                            session, segment, None, pause_metadata.get("pause_kind")
                        )
                        if "silence_override_ms" in pause_metadata
                        else segment.silence_after_ms
                    )
                pause_metadata["silence_override_ms"] = max(0, int(changes["silence_after_ms"]))
        old_optimized_text = segment.optimized_text
        old_effective_speech = segment.optimized_text or segment.text
        old_speech_xml = (segment.speech_plan_json or {}).get("speech_xml")
        explicit_optimized = "optimized_text" in changes
        text_changed = "text" in changes and str(changes["text"]).strip() != segment.text
        optimized_changed = (
            "optimized_text" in changes
            and (str(changes["optimized_text"] or "").strip() or None) != segment.optimized_text
        )
        for key, value in changes.items():
            if key not in allowed:
                continue
            if key == "text":
                value = str(value).strip()
                if not value:
                    raise ValueError("Generation text cannot be blank; remove the segment instead.")
            elif key == "optimized_text":
                value = str(value or "").strip() or None
            elif key == "silence_after_ms":
                # The manual pause itself is written with the pause metadata below.
                value = max(0, int(value))
            elif key == "node_kind" and value not in {
                "paragraph",
                "heading",
                "chapter_marker",
                "subtitle_cue",
            }:
                raise ValueError("Unsupported generation segment type.")
            setattr(segment, key, value)
        if explicit_optimized:
            # A combined PATCH honors its explicit optimized_text instead of
            # the legacy text-change clear. Voiceover cue-only replacement
            # sends {text: newCue, optimized_text: existingSpoken} to keep a
            # TTS override while editing display text.
            if text_changed or optimized_changed:
                if text_changed:
                    segment.optimization_model = None
                segment.optimization_status = "reviewed" if segment.optimized_text else "pending"
                segment.optimization_source_hash = hashlib.sha256(
                    segment.text.encode("utf-8")
                ).hexdigest()
                segment.optimization_reviewed = bool(segment.optimized_text)
                speech_plan = dict(segment.speech_plan_json or {})
                if segment.optimized_text:
                    segment.speech_plan_json = {
                        **speech_plan,
                        "version": int(speech_plan.get("version") or 1),
                        "status": "manual_override",
                        "compiled_text": segment.optimized_text,
                        "reviewed": True,
                    }
                else:
                    segment.speech_plan_json = {}
        elif text_changed:
            segment.optimized_text = None
            segment.speech_plan_json = {}
            segment.optimization_status = "stale"
            segment.optimization_source_hash = None
            segment.optimization_reviewed = False
            segment.optimization_model = None
        elif optimized_changed:
            segment.optimization_status = "reviewed" if segment.optimized_text else "pending"
            segment.optimization_source_hash = hashlib.sha256(
                segment.text.encode("utf-8")
            ).hexdigest()
            segment.optimization_reviewed = bool(segment.optimized_text)
            speech_plan = dict(segment.speech_plan_json or {})
            if segment.optimized_text:
                segment.speech_plan_json = {
                    **speech_plan,
                    "version": int(speech_plan.get("version") or 1),
                    "status": "manual_override",
                    "compiled_text": segment.optimized_text,
                    "reviewed": True,
                }
            else:
                segment.speech_plan_json = {}
        if pause_metadata or dropped_pause_keys:
            segment.speech_plan_json = {
                **{
                    key: value
                    for key, value in (segment.speech_plan_json or {}).items()
                    if key not in dropped_pause_keys
                },
                **pause_metadata,
            }
        new_effective_speech = segment.optimized_text or segment.text
        if (
            new_effective_speech != old_effective_speech
            and isinstance(old_speech_xml, str)
            and not (explicit_optimized and segment.optimized_text is None)
        ):
            from pandrator.logic.speech_markup import (
                parse_speech_markup,
                plain_speech_markup,
            )

            from ..cast.generation_controls import get_generation_controls

            plan_revision = session.get(GenerationPlanRevision, segment.plan_revision_id)
            plan = session.get(GenerationPlan, plan_revision.plan_id) if plan_revision else None
            characters = (
                get_generation_controls(session, plan.session_id).get("characters") or []
                if plan is not None
                else []
            )
            parsed_markup = parse_speech_markup(
                old_speech_xml,
                expected_segment_id=segment.id,
                expected_text=old_effective_speech,
                characters=characters,
            )
            old_root = ET.fromstring(parsed_markup.xml)
            if list(old_root):
                raise ValueError(
                    "Speech text with speaker, delivery, or event markup cannot be "
                    "changed by a plain text edit. Clear and reapply the annotations explicitly first."
                )
            elif segment.optimized_text:
                new_root = ET.fromstring(plain_speech_markup(segment.id, new_effective_speech))
                for attribute in ("version", "boundary_after"):
                    if attribute in old_root.attrib:
                        new_root.set(attribute, old_root.attrib[attribute])
                speech_plan = dict(segment.speech_plan_json or {})
                speech_plan["speech_xml"] = parse_speech_markup(
                    ET.tostring(new_root, encoding="unicode"),
                    expected_segment_id=segment.id,
                    expected_text=new_effective_speech,
                    characters=characters,
                ).xml
                segment.speech_plan_json = speech_plan
        text_changed_from_effective = new_effective_speech != old_effective_speech
        spoken_still_current = not text_changed_from_effective
        if text_changed_from_effective:
            # One passage edited alone brings no takes with it, as a batch does.
            if completed_takes is None:
                completed_takes = list(
                    session.scalars(
                        select(AudioTake).where(
                            AudioTake.generation_segment_id == segment.id,
                            AudioTake.status == "completed",
                        )
                    ).all()
                )
            active_take = next((take for take in completed_takes if take.is_active), None)
            artifact = (
                session.get(Artifact, active_take.artifact_id)
                if active_take is not None and active_take.artifact_id
                else None
            )
            metadata = (artifact.metadata_json or {}) if artifact is not None else {}
            # Without a record of its words, an edited passage counts as changed. So does
            # one whose spoken form was edited, unless the recording speaks just that.
            spoken_still_current = metadata.get("synthesized_text") == new_effective_speech or (
                segment.optimized_text == old_optimized_text
                and take_words_match(metadata, segment) is True
            )
        audio_stale = (text_changed_from_effective and not spoken_still_current) or any(
            key in changes for key in ("voice_id", "voice", "language")
        )
        if audio_stale:
            segment.status = "stale"
            takes = completed_takes
            if takes is None:
                takes = list(
                    session.scalars(
                        select(AudioTake).where(
                            AudioTake.generation_segment_id == segment.id,
                            AudioTake.status == "completed",
                        )
                    ).all()
                )
            for take in takes:
                take.status = "stale"
        elif text_changed_from_effective and spoken_still_current:
            segment.status = "completed"
        assembly_changed = not _ASSEMBLY_CHANGE_KEYS.isdisjoint(changes)
        if mark_assemblies and assembly_changed:
            plan_revision = session.get(GenerationPlanRevision, segment.plan_revision_id)
            plan = session.get(GenerationPlan, plan_revision.plan_id) if plan_revision else None
            if plan is not None:
                mark_output_assemblies_stale(session, plan.session_id)
        segment.revision += 1
        segment.updated_at = utcnow()
        session.flush()
        return self._updated_segment_payload(segment)

    def update_segment(
        self,
        segment_id: str,
        expected_revision: int,
        changes: dict[str, Any],
        *,
        viewed_revision_id: str | None = None,
    ) -> dict[str, Any]:
        with self.database.immediate_session() as session:
            return self.update_segment_in_session(
                session,
                segment_id,
                expected_revision,
                changes,
                viewed_revision_id=viewed_revision_id,
            )

    def update_segment_in_session(
        self,
        session: Session,
        segment_id: str,
        expected_revision: int,
        changes: dict[str, Any],
        *,
        viewed_revision_id: str | None = None,
        _speech_write: PreparedSegmentSpeechWrite | None = None,
    ) -> dict[str, Any]:
        """Update one segment without committing a caller-owned transaction.

        ``viewed_revision_id`` is the plan revision the caller is looking at.
        The block is then the one that revision lists, whichever revision a
        bare ID would resolve to, so the rules for an older plan apply to an
        edit made from a view of one. A block that revision no longer lists
        was replaced there since the caller read it.
        """
        session_id = require_generation_content_write(session, "segment", segment_id)
        segment = plan_blocks.block_by_id(session, segment_id)
        if segment is None:
            raise KeyError(segment_id)
        if viewed_revision_id is not None and segment.plan_revision_id != viewed_revision_id:
            segment = plan_blocks.block_in_revision(session, viewed_revision_id, segment_id)
            if segment is None:
                raise RevisionConflict(SEGMENT_CHANGED_MESSAGE)
        if segment.revision != expected_revision:
            raise RevisionConflict(SEGMENT_CHANGED_MESSAGE)
        from ..plans.speech_plan_workspace import prepare_segment_edit_targets

        original_id = segment.id
        listed_by = segment.plan_revision_id
        if _speech_write is not None:
            _speech_write.validate_updates(
                session, [{"id": original_id, "revision": expected_revision, "changes": changes}]
            )
        pause_only = self._pause_only(changes)
        if pause_only:
            # Written in place on the active revision's block; see _pause_only.
            self._require_active_listing(session, [segment])
            targets = {original_id: segment}
        else:
            targets = prepare_segment_edit_targets(
                self, session, {original_id: segment}, [{"id": original_id, "changes": changes}]
            )
        writes_content = not pause_only and self._changes_block_content(changes)
        if writes_content:
            # Another revision may list this block; its content is written on a
            # successor this revision alone lists.
            targets = {
                key: block_successors.own_block(session, value) for key, value in targets.items()
            }
        # Whether the plan fitted is read before the write: the edit changes
        # the revision's signature, and only a plan that fitted just before the
        # edit follows the blocks it changed.
        fitted_before = (
            adopted_plan_fits(session, targets[original_id].plan_revision_id)
            if writes_content
            else None
        )
        pause_followed = (
            self._pause_edit_fits(session, [original_id], listed_by) if pause_only else {}
        )
        references = (
            _speech_write.publish_for_targets(session, targets) if _speech_write is not None else {}
        )
        result = self._apply_segment_changes(
            session,
            targets[original_id],
            changes,
            _speech_reference_managed=_speech_write is not None
            and original_id in _speech_write.handled_ids,
        )
        retained = references.get(original_id)
        if retained is not None:
            result["retained_voice"] = retained_voice_projection(retained)
        if writes_content:
            session.flush()
            if fitted_before is not None:
                follow_block_edits(
                    session,
                    targets[original_id].plan_revision_id,
                    [targets[original_id].id],
                    fitted_before=fitted_before,
                )
            # A sound measured at a word of this block may no longer be where
            # it was heard; the sounds of every other passage stay as they are.
            unplace_edited_words(
                session,
                session_id,
                targets[original_id].plan_revision_id,
                [targets[original_id].id],
            )
        self._follow_pause_edits(session, listed_by, pause_followed)
        if result["id"] != original_id:
            # A new ID in the same revision is a successor in place; in another
            # revision it is the block's copy in an edit copy of the plan.
            result["previous_segment_id"] = original_id
            result["previous_plan_revision_id"] = listed_by
        return result

    def update_segments(
        self,
        session_id: str,
        updates: list[dict[str, Any]],
        *,
        viewed_revision_id: str | None = None,
    ) -> dict[str, Any]:
        with self.database.immediate_session() as session:
            return self.update_segments_in_session(
                session, session_id, updates, viewed_revision_id=viewed_revision_id
            )

    def update_segments_in_session(
        self,
        session: Session,
        session_id: str,
        updates: list[dict[str, Any]],
        *,
        viewed_revision_id: str | None = None,
        _speech_write: PreparedSegmentSpeechWrite | None = None,
    ) -> dict[str, Any]:
        require_generation_content_write(session, "session", session_id)
        if not updates:
            raise ValueError("At least one generation segment update is required.")
        segment_ids = [str(item.get("id") or "").strip() for item in updates]
        if any(not segment_id for segment_id in segment_ids):
            raise ValueError("Every generation segment update requires an ID.")
        if len(set(segment_ids)) != len(segment_ids):
            raise ValueError("A generation segment can only be updated once per request.")
        if any(not dict(item.get("changes") or {}) for item in updates):
            raise ValueError("Every generation segment update requires at least one change.")

        if session.get(SessionRecord, session_id) is None:
            raise KeyError(session_id)
        segments = plan_blocks.blocks_by_id(session, segment_ids)
        if len(segments) != len(segment_ids):
            missing = next(segment_id for segment_id in segment_ids if segment_id not in segments)
            raise KeyError(missing)

        revision_ids = {segment.plan_revision_id for segment in segments.values()}
        plan_revisions = {
            revision.id: revision
            for revision in session.scalars(
                select(GenerationPlanRevision).where(GenerationPlanRevision.id.in_(revision_ids))
            ).all()
        }
        plan_ids = {revision.plan_id for revision in plan_revisions.values()}
        plans = {
            plan.id: plan
            for plan in session.scalars(
                select(GenerationPlan).where(GenerationPlan.id.in_(plan_ids))
            ).all()
        }
        for segment_id in segment_ids:
            segment = segments[segment_id]
            revision = plan_revisions.get(segment.plan_revision_id)
            plan = plans.get(revision.plan_id) if revision is not None else None
            if plan is None or plan.session_id != session_id:
                raise KeyError(segment_id)
        if viewed_revision_id is not None and any(
            segment.plan_revision_id != viewed_revision_id for segment in segments.values()
        ):
            # The blocks are the ones the viewed revision lists. One it no
            # longer lists was replaced there, so nothing of the batch is
            # written.
            segments = plan_blocks.blocks_in_revision(session, viewed_revision_id, segment_ids)
            if len(segments) != len(segment_ids):
                raise RevisionConflict(SEGMENTS_CHANGED_MESSAGE)

        for item in updates:
            segment = segments[str(item["id"])]
            if segment.revision != int(item["revision"]):
                raise RevisionConflict(SEGMENTS_CHANGED_MESSAGE)

        from ..plans.speech_plan_workspace import prepare_segment_edit_targets

        listed_by = {key: segment.plan_revision_id for key, segment in segments.items()}
        if _speech_write is not None:
            _speech_write.validate_updates(session, updates)
        # A pause-only item (a manual pause) is written in place on
        # the active revision's block (see _pause_only), so it alone never makes
        # an edit copy. An edit copy another item makes still moves every block
        # of the batch, as before.
        pause_only = {
            str(item["id"]) for item in updates if self._pause_only(dict(item["changes"]))
        }
        if pause_only:
            self._require_active_listing(
                session, [segments[block_id] for block_id in sorted(pause_only)]
            )
        segments = prepare_segment_edit_targets(
            self,
            session,
            segments,
            [item for item in updates if str(item["id"]) not in pause_only],
        )
        if any(segment.plan_revision_id != listed_by[key] for key, segment in segments.items()):
            pause_only = set()
        # Another revision may list these blocks; their content is written on
        # successors this revision alone lists, one batch per revision.
        replaced = [
            str(item["id"])
            for item in updates
            if str(item["id"]) not in pause_only
            and self._changes_block_content(dict(item["changes"]))
        ]
        by_revision: dict[str, list[str]] = {}
        for block_id in replaced:
            by_revision.setdefault(segments[block_id].plan_revision_id, []).append(block_id)
        for revision_id, block_ids in by_revision.items():
            succeeded = block_successors.own_blocks(session, revision_id, block_ids)
            if not succeeded:
                continue
            successors = plan_blocks.blocks_in_revision(session, revision_id, succeeded.values())
            for old_id, successor_id in succeeded.items():
                segments[old_id] = successors[successor_id]
        # Whether each revision's plan fitted is read before the write: the
        # edit changes that revision's signature, and only a plan that fitted
        # just before the edit follows the blocks it changed.
        fitted_before = {
            revision_id: adopted_plan_fits(session, revision_id) for revision_id in by_revision
        }
        active_revision_id = next(
            (segments[block_id].plan_revision_id for block_id in sorted(pause_only)), None
        )
        pause_followed = (
            self._pause_edit_fits(session, sorted(pause_only), active_revision_id)
            if active_revision_id is not None
            else {}
        )
        references = (
            _speech_write.publish_for_targets(session, segments)
            if _speech_write is not None
            else {}
        )
        segment_ids = [segment.id for segment in segments.values()]
        completed_takes_by_segment: dict[str, list[AudioTake]] = {}
        for take in session.scalars(
            select(AudioTake).where(
                AudioTake.generation_segment_id.in_(segment_ids),
                AudioTake.status == "completed",
            )
        ).all():
            completed_takes_by_segment.setdefault(take.generation_segment_id, []).append(take)

        assembly_changed = False
        results = []
        for item in updates:
            segment = segments[str(item["id"])]
            changes = dict(item["changes"])
            assembly_changed = assembly_changed or bool(_ASSEMBLY_CHANGE_KEYS.intersection(changes))
            results.append(
                self._apply_segment_changes(
                    session,
                    segment,
                    changes,
                    completed_takes=completed_takes_by_segment.get(segment.id, []),
                    mark_assemblies=False,
                    _speech_reference_managed=_speech_write is not None
                    and str(item["id"]) in _speech_write.handled_ids,
                )
            )
        for request_item, result in zip(updates, results, strict=True):
            retained = references.get(str(request_item["id"]))
            if retained is not None:
                result["retained_voice"] = retained_voice_projection(retained)
            if result["id"] != str(request_item["id"]):
                result["previous_segment_id"] = str(request_item["id"])
                result["previous_plan_revision_id"] = listed_by[str(request_item["id"])]
        edited_by_revision: dict[str, list[str]] = {}
        for block_id in replaced:
            segment = segments[block_id]
            edited_by_revision.setdefault(segment.plan_revision_id, []).append(segment.id)
        # Only these blocks have new words; a pause edit moves no sound.
        reworded = {revision: tuple(ids) for revision, ids in edited_by_revision.items()}
        if edited_by_revision:
            session.flush()
        # The active revision's plan follows the pause edits with its other
        # edits, in one judgement read before either was written.
        if active_revision_id in edited_by_revision:
            listed, _fitted = pause_followed.pop(active_revision_id, ([], False))
            edited_by_revision[active_revision_id].extend(listed)
        for revision_id, block_ids in edited_by_revision.items():
            follow_block_edits(
                session,
                revision_id,
                block_ids,
                fitted_before=fitted_before[revision_id],
            )
            unplace_edited_words(session, session_id, revision_id, reworded[revision_id])
        if active_revision_id is not None:
            self._follow_pause_edits(session, active_revision_id, pause_followed)
        if assembly_changed:
            mark_output_assemblies_stale(session, session_id)
        session.flush()
        return {"items": results}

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

    def revise_topology(
        self,
        session_id: str,
        expected_revision_id: str,
        operation: dict[str, Any],
    ) -> dict[str, Any]:
        with self.database.immediate_session() as session:
            return self.revise_topology_in_session(
                session, session_id, expected_revision_id, operation
            )

    def topology_batch(
        self,
        session: Session,
        session_id: str,
        plan: GenerationPlan,
        current: GenerationPlanRevision,
    ) -> TopologyBatch:
        return GenerationTopologyService(self.database, self.jobs).topology_batch(
            session, session_id, plan, current
        )

    def revise_topology_in_session(
        self,
        session: Session,
        session_id: str,
        expected_revision_id: str,
        operation: dict[str, Any],
        *,
        activate: bool = True,
    ) -> dict[str, Any]:
        return GenerationTopologyService(self.database, self.jobs).revise_topology_in_session(
            session, session_id, expected_revision_id, operation, activate=activate
        )

    def select_take(self, segment_id: str, take_id: str, expected_revision: int) -> dict[str, Any]:
        with self.database.immediate_session() as session:
            return self.select_take_in_session(session, segment_id, take_id, expected_revision)

    def select_take_in_session(
        self, session: Session, segment_id: str, take_id: str | None, expected_revision: int
    ) -> dict[str, Any]:
        """Select a take without committing a caller-owned transaction."""
        require_generation_content_write(session, "segment", segment_id)
        segment = plan_blocks.block_by_id(session, segment_id)
        take = session.get(AudioTake, take_id) if take_id else None
        if segment is None or (
            take_id is not None and (take is None or take.generation_segment_id != segment_id)
        ):
            raise KeyError(take_id)
        if segment.revision != expected_revision:
            raise RevisionConflict("The generation segment changed in another client.")
        if take is not None and (take.status not in {"completed", "stale"} or not take.artifact_id):
            raise ValueError("Only an available audio take can be selected.")
        session.add(
            GenerationSegmentRevision(
                generation_segment_id=segment.id,
                revision=segment.revision,
                ordinal=segment.ordinal,
                source_segment_ids_json=list(segment.source_segment_ids_json or []),
                speech_block_provenance_json=dict(segment.speech_block_provenance_json or {}),
                alignment_group=segment.alignment_group,
                node_kind=segment.node_kind,
                paragraph_break_after=segment.paragraph_break_after,
                speaker=segment.speaker,
                text=segment.text,
                optimized_text=segment.optimized_text,
                speech_plan_json=dict(segment.speech_plan_json or {}),
                optimization_status=segment.optimization_status,
                optimization_reviewed=segment.optimization_reviewed,
                marked=segment.marked,
                removed=segment.removed,
                voice_id=segment.voice_id,
                voice=segment.voice,
                language=segment.language,
                silence_after_ms=segment.silence_after_ms,
            )
        )
        for item in session.scalars(
            select(AudioTake).where(AudioTake.generation_segment_id == segment_id)
        ).all():
            item.is_active = item.id == take_id
            item.revision += 1
        segment.revision += 1
        plan_revision = session.get(GenerationPlanRevision, segment.plan_revision_id)
        plan = session.get(GenerationPlan, plan_revision.plan_id) if plan_revision else None
        if take is None:
            segment.status = "ready"
        else:
            artifact = session.get(Artifact, take.artifact_id) if take.artifact_id else None
            metadata = (artifact.metadata_json or {}) if artifact is not None else {}
            segment.status = (
                "stale" if take_words_match(metadata, segment) is False else "completed"
            )
        segment.updated_at = utcnow()
        if plan is not None:
            mark_output_assemblies_stale(session, plan.session_id)
        return {
            "id": segment.id,
            "active_take_id": take.id if take else None,
            "revision": segment.revision,
        }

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

    def require_live_inline_job_lease(self, session: Session, session_id: str, job_id: str) -> None:
        """Expose the inline-parent fence to a caller's own writer unit."""
        _require_live_inline_job_lease(session, session_id, job_id)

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
            _require_live_inline_job_lease(session, session_id, existing_job_id)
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

    def request_timing_repair(self, run_id: str, *, preview: bool = False) -> dict[str, Any]:
        """Queue or preview a timing-only pass for a completed voiceover."""
        with self.database.immediate_session() as session:
            return self.request_timing_repair_in_session(session, run_id, preview=preview)

    def request_timing_repair_in_session(
        self, session: Session, run_id: str, *, preview: bool = False
    ) -> dict[str, Any]:
        from ..settings.settings_policy import repair_thresholds
        from .repair_continuation import (
            continuation_refusal,
            interrupted_repair_pass,
            repair_root_refusal,
        )

        require_generation_resource_access(session, "run", run_id, ProjectAction.RUN)
        run = session.get(GenerationRun, run_id)
        if run is None:
            raise KeyError(run_id)
        plan = session.scalar(
            select(GenerationPlan).where(GenerationPlan.session_id == run.session_id)
        )
        source = session.get(SessionRecord, run.session_id)
        # A pass that accepted a repair and then stopped is the same pass
        # picked up: it is admitted on that evidence, names its own root and
        # keeps the thresholds the first part froze. Without one, every check
        # below is exactly the single-pass admission it was.
        continuation = interrupted_repair_pass(session, run_id)
        repair_target_id = continuation.root_id if continuation is not None else run_id
        if continuation is not None:
            root = session.get(GenerationRun, continuation.root_id)
            active = session.get(GenerationRun, continuation.active_run_id)
            if (
                source is None
                or source.workflow_kind != "voiceover"
                or root is None
                or active is None
            ):
                raise ValueError(
                    "Timing repair requires a completed voiceover on its active speech plan."
                )
            # The root-job rule concerns only the repair job, so it is
            # applied after the preview branch, which queues no repair.
            refusal = continuation_refusal(session, root, check_root_job=False)
            if refusal is not None:
                raise ValueError(refusal)
            if active.audio_version_json is not None:
                raise ValueError(
                    "Timing repair requires a completed voiceover on its active speech plan."
                )
        elif (
            plan is None
            or source is None
            or source.workflow_kind != "voiceover"
            or run.status != "completed"
            or plan.active_revision_id != run.plan_revision_id
            or run.audio_version_json is not None
        ):
            raise ValueError(
                "Timing repair requires a completed voiceover on its active speech plan."
            )
        snapshot = dict(run.settings_snapshot_json or {})
        if continuation is None and (
            snapshot.get(EARLY_REPAIR_MARKER_KEY) or snapshot.get(REGROUP_MARKER_KEY)
        ):
            # The optional second pass is intentionally single-pass. A staged
            # child must not start another automatic repair/regroup cycle.
            raise ValueError(
                "This generation is already an automatic second-pass result; "
                "timing repair runs at most once."
            )
        # The automatic pass skips casting and performance voiceovers
        # (``select_second_pass``): a repair replaces blocks, and the speaker
        # plan is reviewed block by block. The explicit request follows the
        # same rule, for the preview too, so it never offers a repair that
        # would activate a revision without its speaker plan.
        from ..plans.generation_performance_snapshot import performance_runtime_settings

        directed = performance_runtime_settings(snapshot)
        if continuation is None and (
            directed.get("performance_enabled") or directed.get("casting_enabled")
        ):
            raise ValueError(
                "Timing repair is not available for a voiceover generated with "
                "casting or performance directions. A repair replaces speech "
                "blocks, and the speaker plan is reviewed block by block. Split "
                "the affected blocks in the speech plan, review the speaker "
                "plan, and regenerate them instead."
            )
        if continuation is not None:
            # The first part's thresholds decide what the rest of the pass
            # considers a candidate, so the continuation inherits them.
            thresholds = continuation.thresholds
        else:
            # An explicit request is a separate decision from the run's frozen
            # automatic-pass flag: it uses the thresholds resolved right now, so
            # a finished voiceover can be repaired without re-synthesising it.
            resolved, _settings_hash = self.settings.resolve_in_session(
                session, run.session_id, ["tts"]
            )
            thresholds = repair_thresholds(resolved.get("tts") or {})
        if preview:
            # Measuring 480 blocks costs about a minute of placement work, so
            # the preview is a CPU-only job rather than an HTTP response.
            if self.artifacts is None:
                raise ValueError("Timing repair preview requires managed audio access.")
            for previous in session.scalars(
                select(Job)
                .where(
                    Job.session_id == run.session_id,
                    Job.kind == "generation.repair-preview",
                    Job.status.in_(("queued", "running")),
                )
                .order_by(Job.created_at.desc())
            ).all():
                previous_payload = previous.payload_json or {}
                if previous_payload.get("generation_run_id") != repair_target_id:
                    continue
                # The preview reports the thresholds in force, so a queued job
                # measured with other thresholds cannot answer this request.
                if previous_payload.get("repair_thresholds") != thresholds:
                    continue
                return {
                    "job_id": previous.id,
                    "generation_run_id": run_id,
                    "session_id": run.session_id,
                    "status": previous.status,
                    "reused_job": True,
                }
            payload: dict[str, Any] = {
                "session_id": run.session_id,
                "generation_run_id": repair_target_id,
            }
            if thresholds is not None:
                payload["repair_thresholds"] = thresholds
            job = self.jobs.enqueue_in_session(
                session,
                "generation.repair-preview",
                payload,
                session_id=run.session_id,
                resource_keys=[f"session:{run.session_id}"],
            )
            return {
                "job_id": job.id,
                "generation_run_id": run_id,
                "session_id": run.session_id,
                "status": job.status,
                "reused_job": False,
            }

        # The preview only measures; a repair job must be one the execution
        # policy will run, or it would only fail at dispatch.
        root_run = session.get(GenerationRun, repair_target_id)
        refusal = repair_root_refusal(session, root_run) if root_run is not None else None
        if refusal is not None:
            raise ValueError(refusal)
        # The exact immutable root can only be checked once successfully.
        # A canceled or failed job can be retried using a fresh job; an active
        # one is returned rather than racing another synthesis pass. A
        # successful fail-closed skip is also retryable: it inspected no
        # speech block, so it must not suppress a later explicit request.
        existing_jobs = session.scalars(
            select(Job)
            .where(
                Job.session_id == run.session_id,
                Job.kind == "generation.repair-existing",
                Job.status.in_(("queued", "running", "cancel_requested", "succeeded")),
            )
            .order_by(Job.created_at.desc())
        ).all()
        for previous in existing_jobs:
            payload = previous.payload_json or {}
            if payload.get("generation_run_id") != repair_target_id:
                continue
            if previous.status == "cancel_requested":
                # The prior optional pass is still acknowledging cancellation.
                # Reusing it would promise work it will never run, while
                # enqueueing now would race its worker. Start a fresh attempt
                # only after the cancellation becomes terminal.
                raise ValueError("A timing repair for this generation is still stopping.")
            result = previous.result_json if isinstance(previous.result_json, dict) else {}
            if previous.status == "succeeded" and not (
                int(result.get("repair_checked_blocks") or 0) > 0
                or int(result.get("repaired_blocks") or 0) > 0
            ):
                # A completed pass with zero inspected blocks is a fail-closed
                # skip, not proof that this run has nothing to repair.
                continue
            rejections = result.get("repair_rejection_reasons")
            rejection_keys = set(rejections) if isinstance(rejections, dict) else set()
            if previous.status == "succeeded" and (
                result.get("repair_completed") is False
                or bool(result.get("repair_inspection_failed"))
                or bool(rejection_keys & {"timing_inspection_failed", "generation_stopped"})
            ):
                # A stop or a failed timing inspection can leave some blocks
                # checked without proving the rest are unaffected, so this
                # receipt is not a completed pass. Older receipts predate
                # repair_completed and are recognised by the stop reason.
                # If an earlier repair was already applied, the active-plan
                # validation above rejects a retry against the stale root and
                # the applied child is terminal for this single-pass flow, so
                # no duplicate repair is queued. If nothing was applied, this
                # root is still current and a fresh job is safe.
                continue
            return {
                "job_id": previous.id,
                "generation_run_id": run_id,
                "session_id": run.session_id,
                "status": previous.status,
                "reused_job": True,
            }
        repair_payload: dict[str, Any] = {
            "session_id": run.session_id,
            "generation_run_id": repair_target_id,
        }
        if thresholds is not None:
            # A continuation of the automatic pass keeps using the thresholds
            # frozen with the run, so its payload carries none.
            repair_payload["repair_thresholds"] = thresholds
        job = self.jobs.enqueue_in_session(
            session,
            "generation.repair-existing",
            repair_payload,
            session_id=run.session_id,
            resource_keys=generation_resource_keys(run.session_id, snapshot),
        )
        return {
            "job_id": job.id,
            "generation_run_id": run_id,
            "session_id": run.session_id,
            "status": job.status,
            "reused_job": False,
        }

    def _active_timing_repair(
        self, session: Session, run: GenerationRun
    ) -> tuple[Job, GenerationRun] | None:
        """Return the active post-run repair job that owns this logical run.

        Repair children carry the repair job on ``job_id`` while their frozen
        snapshot points at the completed root. The root itself keeps its
        original, already succeeded synthesis job. Both must resolve to the
        same repair payload so a pause or cancel can stop the optional pass
        without touching another session or an unrelated root.
        """
        snapshot = (
            run.settings_snapshot_json if isinstance(run.settings_snapshot_json, dict) else {}
        )
        from .repair_continuation import on_active_chain

        parent = snapshot.get(EARLY_REPAIR_MARKER_KEY)
        root_id = parent if isinstance(parent, str) and parent else run.id
        if run.id != root_id and (run.job_id is None or run.source_generation_run_id is None):
            return None
        root = run if run.id == root_id else session.get(GenerationRun, root_id)
        if root is None or root.session_id != run.session_id:
            return None
        # The optional pass is only active for the completed generation it
        # was requested for. After a resume the root is queued/running and a
        # stale cancel_requested repair must never pause the new attempt.
        if root.status != "completed":
            return None
        root_job = session.get(Job, root.job_id) if root.job_id else None
        newer_generation_job = None
        if root_job is not None and root_job.kind == "generation.run":
            root_payload = root_job.payload_json if isinstance(root_job.payload_json, dict) else {}
            if str(root_payload.get("generation_run_id") or "") == str(root.id):
                newer_generation_job = root_job
        candidates = session.scalars(
            select(Job)
            .where(
                Job.session_id == run.session_id,
                Job.kind == "generation.repair-existing",
                Job.status.in_(("queued", "running", "cancel_requested")),
            )
            .order_by(Job.created_at.desc(), Job.id.desc())
        ).all()
        for job in candidates:
            payload = job.payload_json if isinstance(job.payload_json, dict) else {}
            if str(payload.get("generation_run_id") or "") != root_id:
                continue
            if (
                newer_generation_job is not None
                and job.created_at < newer_generation_job.created_at
            ):
                # A newer generation attempt owns the root now. This repair
                # was superseded by the resume that created it.
                continue
            session_id = payload.get("session_id")
            if session_id is not None and session_id != run.session_id:
                continue
            if (
                run.id != root_id
                and run.job_id != job.id
                and (run.status != "completed" or not on_active_chain(session, root, run.id))
            ):
                # A continuation drives the pass through the completed
                # children its earlier part accepted; those name this pass
                # too. An unfinished child of another job is not its work,
                # and neither is a completed one a later check rejected:
                # the marker and status hold for both, only acceptance puts
                # a child on the active chain.
                continue
            return job, root
        return None

    @staticmethod
    def _running_root_of_accepted_child(
        session: Session, run: GenerationRun
    ) -> GenerationRun | None:
        """The running root whose generation job continues this child's pass.

        A resumed voiceover continues an interrupted timing repair inside its
        own generation job, while the plan shows the children that pass
        accepted.
        A stop sent to that completed child is meant for the voiceover, so it
        goes to the root, whose job owns the remaining work.
        """

        if run.status != "completed":
            return None
        snapshot = (
            run.settings_snapshot_json if isinstance(run.settings_snapshot_json, dict) else {}
        )
        root_id = snapshot.get(EARLY_REPAIR_MARKER_KEY)
        if not isinstance(root_id, str) or not root_id or root_id == run.id:
            return None
        root = session.get(GenerationRun, root_id)
        if (
            root is None
            or root.session_id != run.session_id
            or root.status not in {"queued", "running", "pausing"}
        ):
            return None
        from .repair_continuation import on_active_chain

        # Only a child the plan still holds is the voiceover; a rejected one
        # is history, and a stop on it must not reach the running root.
        return root if on_active_chain(session, root, run.id) else None

    def request_pause(self, run_id: str) -> dict[str, Any]:
        with self.database.immediate_session() as session:
            require_generation_resource_access(session, "run", run_id, ProjectAction.CANCEL_ANY)
            run = session.get(GenerationRun, run_id)
            if run is None:
                raise KeyError(run_id)
            repair = self._active_timing_repair(session, run)
            if repair is None:
                run = self._running_root_of_accepted_child(session, run) or run
            if repair is not None:
                job, root = repair
                # The optional repair has no resumable progress of its own.
                # Stop its worker, keep the completed audio, and expose the
                # logical root as paused so a normal resume can replay the
                # configured pass instead of leaving ``pausing`` behind.
                if root.status != "paused" or not root.pause_requested:
                    root.pause_requested = True
                    root.cancel_requested = False
                    root.status = "paused"
                    root.updated_at = utcnow()
                revoke_regeneration_batons(session, root.id, root.session_id)
                self.jobs.request_cancel_in_session(session, job.id)
                return {"id": run.id, "job_id": job.id, "status": "paused"}
            if run.status not in {"queued", "running", "pausing", "paused"}:
                raise ValueError(f"Run cannot be paused from {run.status}.")
            run.pause_requested = True
            if run.status != "paused":
                run.status = "pausing"
            run.updated_at = utcnow()
            # An explicit pause wins over a temporary pause requested by a
            # targeted regeneration. Remove the child's durable resume marker
            # so it cannot revive the source run behind the user's back.
            revoke_regeneration_batons(session, run.id, run.session_id)
            return {"id": run.id, "job_id": run.job_id, "status": run.status}

    def resume(self, run_id: str) -> dict[str, Any]:
        with self.database.immediate_session() as session:
            require_generation_resource_access(session, "run", run_id, ProjectAction.RUN)
            run = session.get(GenerationRun, run_id)
            if run is None:
                raise KeyError(run_id)
            if run.status != "paused":
                raise ValueError("Only a paused generation run can be resumed.")
            job = enqueue_generation_resume(session, self.jobs, run)
        return {"id": run_id, "job_id": job.id, "status": "queued"}

    def cancel(self, run_id: str) -> dict[str, Any]:
        with self.database.immediate_session() as session:
            return self.cancel_in_session(session, run_id)

    def cancel_in_session(self, session: Session, run_id: str) -> dict[str, Any]:
        """Request cancellation inside a caller's existing write transaction."""
        require_generation_resource_access(session, "run", run_id, ProjectAction.CANCEL_ANY)
        run = session.get(GenerationRun, run_id)
        if run is None:
            raise KeyError(run_id)
        repair = self._active_timing_repair(session, run)
        if repair is not None:
            job, root = repair
            # Canceling the optional pass must not cancel the completed
            # generation it was derived from. A staged child can still show
            # its own immediate stop; the finished root stays completed.
            if run.id != root.id and run.job_id == job.id and run.status != "completed":
                # Only an unfinished child this job staged is stopped; a
                # completed child, accepted by this part or an earlier one,
                # keeps its audio and its status, so the pass stays
                # continuable.
                run.cancel_requested = True
                run.status = "cancel_requested"
                run.updated_at = utcnow()
            if root.status != "completed" or root.pause_requested or root.cancel_requested:
                # The completed source run's audio is always retained. Only
                # its optional post-run repair is being canceled.
                root.pause_requested = False
                root.cancel_requested = False
                root.status = "completed"
                root.updated_at = utcnow()
            self.jobs.request_cancel_in_session(session, job.id)
            return {
                "id": run.id,
                "job_id": job.id,
                "status": root.status if run.id == root.id else run.status,
            }
        owner = self._running_root_of_accepted_child(session, run)
        if owner is not None:
            return self.cancel_in_session(session, owner.id)
        if run.status == "completed":
            # The post-run repair already ended or never existed. A completed
            # run has nothing to cancel, and must keep its original job link.
            return {"id": run.id, "job_id": run.job_id, "status": run.status}
        if run.status in {"partial", "failed", "canceled"}:
            # It has already ended; a late click changes nothing.
            return {"id": run.id, "job_id": run.job_id, "status": run.status}
        job_id = run.job_id
        job = session.get(Job, job_id) if job_id else None
        if run.status == "paused" and (job is None or job.status not in ACTIVE_JOB_STATUSES):
            # The job that paused the run has finished, and the queue would
            # read its success as that of the run. Only a pause of the optional
            # pass after the last block left the voiceover whole.
            run.status = (
                "completed" if job is not None and _job_voiced_every_block(job) else "canceled"
            )
            run.pause_requested = False
            run.cancel_requested = False
            run.updated_at = utcnow()
            # The run it paused for its own work goes on now.
            release_interrupted_run(session, self.jobs, run)
            return {"id": run.id, "job_id": run.job_id, "status": run.status}
        run.cancel_requested = True
        run.status = "cancel_requested"
        run.updated_at = utcnow()
        if job is not None and (
            job.session_id != run.session_id or job.kind == "generation.repair-existing"
        ):
            # A stale or crafted link cannot authorize touching another
            # session's job or a repair job whose same-root ownership was
            # already rejected above.
            job = None
        if job_id and job is not None:
            self.jobs.request_cancel_in_session(session, job_id)
        else:
            run.status = "canceled"
            run.cancel_requested = False
            run.updated_at = utcnow()
        return {"id": run.id, "job_id": job_id, "status": run.status}

    @staticmethod
    def _takes_later_revisions_list(session: Session, takes: list[AudioTake]) -> set[str]:
        """The usable takes on blocks that a revision newer than their run's lists."""

        usable = [
            take for take in takes if take.status in ("completed", "stale") and take.artifact_id
        ]
        if not usable:
            return set()
        run_numbers = dict(
            session.execute(
                select(GenerationRun.id, GenerationPlanRevision.revision_number)
                .join(
                    GenerationPlanRevision,
                    GenerationPlanRevision.id == GenerationRun.plan_revision_id,
                )
                .where(GenerationRun.id.in_({take.generation_run_id for take in usable}))
            ).all()
        )
        newest = plan_blocks.newest_listing_numbers(
            session, {take.generation_segment_id for take in usable}
        )
        return {
            take.id
            for take in usable
            if take.generation_run_id in run_numbers
            and newest.get(take.generation_segment_id, -1) > run_numbers[take.generation_run_id]
        }

    @staticmethod
    def _takes_other_runs_list(session: Session, run_ids: list[str]) -> set[str]:
        """The takes these runs produced that a run outside them lists."""

        if not run_ids:
            return set()
        return set(
            session.scalars(
                select(generation_run_takes_table.c.take_id)
                .join(AudioTake, AudioTake.id == generation_run_takes_table.c.take_id)
                .where(
                    AudioTake.generation_run_id.in_(run_ids),
                    generation_run_takes_table.c.run_id.not_in(run_ids),
                )
            )
        )

    @staticmethod
    def _require_no_work_on_runs(
        session: Session,
        session_id: str,
        run_ids: list[str],
        assemblies: list[OutputAssembly],
    ) -> None:
        """Refuse while queued or running work names these runs or their audio."""

        names = {*run_ids, *(assembly.id for assembly in assemblies)}
        assembly_job_ids = {assembly.job_id for assembly in assemblies if assembly.job_id}
        for job in session.scalars(
            select(Job).where(
                Job.session_id == session_id,
                Job.status.in_(ACTIVE_JOB_STATUSES),
            )
        ):
            if job.id in assembly_job_ids or _names_any(job.payload_json, names):
                raise ValueError(
                    "Queued or running work still needs this run. Wait for it to "
                    "finish, or cancel it, before deleting the run."
                )

    @staticmethod
    def _reselect_after_deletion(
        session: Session,
        session_id: str,
        segment_ids: set[str],
        unselected_segment_ids: set[str],
    ) -> None:
        """Select other audio only where the selected take was deleted.

        ``segment_ids`` are the blocks that lost any take and
        ``unselected_segment_ids`` those among them that lost the selected one.
        """

        blocks = plan_blocks.blocks_by_id(session, segment_ids)
        for segment_id in segment_ids:
            replacement = None
            if segment_id in unselected_segment_ids:
                replacement = session.scalar(
                    select(AudioTake)
                    .where(
                        AudioTake.generation_segment_id == segment_id,
                        AudioTake.status == "completed",
                        AudioTake.artifact_id.is_not(None),
                    )
                    .order_by(AudioTake.created_at.desc(), AudioTake.id.desc())
                    .limit(1)
                )
                if replacement is not None:
                    replacement.is_active = True
            block = blocks.get(segment_id)
            if (
                block is not None
                and block.status in {"completed", "stale"}
                and replacement is None
                and session.scalar(
                    select(AudioTake.id)
                    .where(
                        AudioTake.generation_segment_id == segment_id,
                        AudioTake.is_active.is_(True),
                    )
                    .limit(1)
                )
                is None
            ):
                block.status = "ready"
                block.updated_at = utcnow()
        if unselected_segment_ids:
            mark_output_assemblies_stale(session, session_id)

    def delete_run(self, run_id: str) -> dict[str, Any]:
        paths_to_remove: list[Path] = []
        with self.database.immediate_session() as session:
            require_generation_resource_access(session, "run", run_id, ProjectAction.EDIT)
            run = session.get(GenerationRun, run_id)
            if run is None:
                raise KeyError(run_id)
            if run.status in {"queued", "running", "pausing", "cancel_requested"}:
                raise ValueError("Stop or cancel this run before deleting it.")
            current_job = session.get(Job, run.job_id) if run.job_id else None
            if current_job is not None and current_job.status in ACTIVE_JOB_STATUSES:
                raise ValueError("Wait for this run's job to stop before deleting it.")
            grouped_children = []
            if run.output_generation_run_id is None:
                history = self._run_payload(session, run) or {}
                repair_ids = {
                    version["generation_run_id"]
                    for version in (history.get("timing_repair") or {}).get("versions", [])
                }
                output_ids = {run.id, *repair_ids}
                grouped_children = list(
                    session.scalars(
                        select(GenerationRun).where(
                            GenerationRun.session_id == run.session_id,
                            (GenerationRun.id.in_(repair_ids))
                            | (GenerationRun.output_generation_run_id.in_(output_ids)),
                        )
                    ).all()
                )
                active_statuses = {
                    "queued",
                    "running",
                    "pausing",
                    "cancel_requested",
                }
                active_child = next(
                    (
                        child
                        for child in grouped_children
                        if child.status in active_statuses
                        or (
                            child.job_id
                            and (child_job := session.get(Job, child.job_id)) is not None
                            and child_job.status in ACTIVE_JOB_STATUSES
                        )
                    ),
                    None,
                )
                if active_child is not None:
                    raise ValueError(
                        "Stop or cancel grouped regeneration before deleting its output run."
                    )
            run_ids = [run.id, *(child.id for child in grouped_children)]
            takes = list(
                session.scalars(
                    select(AudioTake).where(AudioTake.generation_run_id.in_(run_ids))
                ).all()
            )
            # A revision made after a run lists the blocks it leaves alone,
            # takes and all, so such a take is now that plan's audio too. And a
            # run that keeps a block's audio lists the take that made it, so a
            # take another run lists is that run's audio. Either way it stays,
            # without a run, as the copy a derived revision used to get.
            carried = self._takes_later_revisions_list(session, takes)
            carried |= self._takes_other_runs_list(session, run_ids)
            for take in takes:
                if take.id in carried:
                    take.generation_run_id = None
            carried_artifact_ids = {take.artifact_id for take in takes if take.id in carried}
            takes = [take for take in takes if take.id not in carried]
            assemblies = list(
                session.scalars(
                    select(OutputAssembly).where(OutputAssembly.generation_run_id.in_(run_ids))
                ).all()
            )
            self._require_no_work_on_runs(session, run.session_id, run_ids, assemblies)
            affected_segment_ids = {take.generation_segment_id for take in takes}
            unselected_segment_ids = {
                take.generation_segment_id for take in takes if take.is_active
            }
            artifact_ids = {take.artifact_id for take in takes if take.artifact_id}
            artifact_ids.update(item.artifact_id for item in assemblies if item.artifact_id)
            artifact_ids.difference_update(carried_artifact_ids)
            # Repair versions clone takes and share their audio artifacts. A
            # later independent run may still use one of those same files.
            if artifact_ids:
                shared_take_artifacts = session.scalars(
                    select(AudioTake.artifact_id).where(
                        AudioTake.artifact_id.in_(artifact_ids),
                        (AudioTake.generation_run_id.is_(None))
                        | (AudioTake.generation_run_id.not_in(run_ids)),
                    )
                ).all()
                shared_assembly_artifacts = session.scalars(
                    select(OutputAssembly.artifact_id).where(
                        OutputAssembly.artifact_id.in_(artifact_ids),
                        (OutputAssembly.generation_run_id.is_(None))
                        | (OutputAssembly.generation_run_id.not_in(run_ids)),
                    )
                ).all()
                artifact_ids.difference_update(shared_take_artifacts)
                artifact_ids.difference_update(shared_assembly_artifacts)
            artifacts = (
                list(session.scalars(select(Artifact).where(Artifact.id.in_(artifact_ids))).all())
                if artifact_ids
                else []
            )
            if self.artifacts is not None:
                for artifact in artifacts:
                    try:
                        paths_to_remove.append(
                            self.artifacts.paths.managed_path(artifact.relative_path)
                        )
                    except ValueError:
                        pass
            from ..artifacts.artifacts import ArtifactService

            for artifact in artifacts:
                ArtifactService._mark_descendants_stale(session, artifact.id)
            for assembly in assemblies:
                session.delete(assembly)
            for take in takes:
                session.delete(take)
            session.flush()
            self._reselect_after_deletion(
                session, run.session_id, affected_segment_ids, unselected_segment_ids
            )
            for artifact in artifacts:
                session.delete(artifact)
            child_job_ids = {
                child.job_id
                for child in grouped_children
                if child.job_id and child.job_id != run.job_id
            }
            for job_id in child_job_ids:
                outside_group = session.scalar(
                    select(GenerationRun.id)
                    .where(
                        GenerationRun.job_id == job_id,
                        GenerationRun.id.not_in(run_ids),
                    )
                    .limit(1)
                )
                child_job = session.get(Job, job_id)
                if outside_group is None and child_job is not None:
                    session.delete(child_job)
            # Flush output-owned tasks first so their owners' cascades do not
            # delete the same rows again in an unordered ORM delete batch.
            for child in grouped_children:
                if child.output_generation_run_id:
                    session.delete(child)
            session.flush()
            # Repair lineage uses source links, not the output-owner cascade.
            for child in grouped_children:
                if not child.output_generation_run_id:
                    session.delete(child)
            session.flush()
            session.delete(run)
        for path in paths_to_remove:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        return {"id": run_id, "status": "deleted"}

    def prepare_assembly(
        self,
        session_id: str,
        *,
        generation_run_id: str | None = None,
        audio_version_side: str = "after",
        run_override: dict[str, Any] | None = None,
        source_translation_lineage: tuple[str, int | None] | None = None,
        refresh_translation_pin: dict[str, str] | None = None,
        resolved_snapshot: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        from .generation_audio_version_assembly import audio_version_assembly_selection

        with self.database.snapshot_session() as session:
            require_current_session_access(session, session_id, ProjectAction.RUN)
            project = session.get(SessionRecord, session_id)
            if project is None:
                raise KeyError(session_id)
            session_name = str(project.name or "")
            run = session.get(GenerationRun, generation_run_id) if generation_run_id else None
            if generation_run_id and (run is None or run.session_id != session_id):
                raise KeyError(generation_run_id)
            selection, rows = audio_version_assembly_selection(
                session, session_id, run, audio_version_side
            )
        if selection is not None:
            from pandrator.runtime import DataPaths

            paths = self.artifacts.paths if self.artifacts else DataPaths(self.database.path.parent)
            for segment, _take, artifact in rows:
                if not paths.managed_path(artifact.relative_path).is_file():
                    raise ValueError(
                        f"Audio take file is missing for segment {segment.ordinal + 1}."
                    )
        if resolved_snapshot is not None:
            if run_override:
                raise ValueError(
                    "A resolved settings snapshot cannot be combined with a run override."
                )
            snapshot = deepcopy(resolved_snapshot)
        else:
            snapshot, _settings_hash = self.settings.resolve(
                session_id,
                sections=["audio", "output"],
                run_override=run_override,
            )
        include_sounds = (snapshot.get("output") or {}).get("include_sounds", True)
        snapshot = output_assembly_settings_snapshot(snapshot, session_name=session_name)
        settings_hash = stable_hash(snapshot)
        output_format = str((snapshot.get("output") or {}).get("format") or "wav").lower()
        from pandrator.logic.media.audio_assembly import OUTPUT_FORMATS

        if output_format not in OUTPUT_FORMATS:
            raise ValueError(f"Unsupported audio output format: {output_format}")
        result = {
            "snapshot": snapshot,
            "settings_hash": settings_hash,
            "include_sounds": include_sounds,
            "audio_version_side": audio_version_side,
            "audio_version_selection": selection,
        }
        if source_translation_lineage is not None:
            result["source_translation_lineage"] = {
                "artifact_id": str(source_translation_lineage[0]),
                "revision": source_translation_lineage[1],
            }
        if refresh_translation_pin is not None:
            result["refresh_translation_pin"] = dict(refresh_translation_pin)
        return result

    def create_assembly(
        self,
        session_id: str,
        *,
        generation_run_id: str | None = None,
        audio_version_side: str = "after",
        run_override: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        prepared = self.prepare_assembly(
            session_id,
            generation_run_id=generation_run_id,
            audio_version_side=audio_version_side,
            run_override=run_override,
        )
        with self.database.immediate_session() as session:
            return self.create_assembly_in_session(
                session,
                session_id,
                generation_run_id=generation_run_id,
                prepared=prepared,
            )

    def create_assembly_in_session(
        self,
        session: Session,
        session_id: str,
        *,
        generation_run_id: str | None = None,
        prepared: dict[str, Any],
        existing_job_id: str | None = None,
    ) -> dict[str, Any]:
        """Create the durable output assembly and queued job atomically.

        When ``existing_job_id`` is given the assembly belongs to that running
        job (the refresh operation) instead of enqueueing a new assembly job.
        """
        require_current_session_access(session, session_id, ProjectAction.RUN)
        if existing_job_id is not None:
            if not isinstance(existing_job_id, str) or not existing_job_id.strip():
                raise ValueError("An inline assembly requires its owning job id.")
            _require_live_inline_job_lease(session, session_id, existing_job_id)
        snapshot = deepcopy(prepared["snapshot"])
        settings_hash = str(prepared["settings_hash"])
        if session.get(SessionRecord, session_id) is None:
            raise KeyError(session_id)
        run = session.get(GenerationRun, generation_run_id) if generation_run_id else None
        if generation_run_id and (run is None or run.session_id != session_id):
            raise KeyError(generation_run_id)
        from .generation_audio_version_assembly import (
            audio_version_assembly_selection,
            revalidate_audio_version_assembly,
        )

        side = prepared.get("audio_version_side", "after")
        frozen_selection = prepared.get("audio_version_selection")
        if frozen_selection is not None:
            revalidate_audio_version_assembly(session, session_id, run, frozen_selection)
            if side != frozen_selection.get("audio_version_side"):
                raise RevisionConflict(
                    "The requested audio version side changed after preparation."
                )
        else:
            selection, _rows = audio_version_assembly_selection(session, session_id, run, side)
            if selection is not None:
                raise RevisionConflict(
                    "Prepare the selected recast audio version before assembling it."
                )
            if run is not None and run.status != "completed":
                raise ValueError("Only a completed generation run can be assembled.")
        plan = session.scalar(select(GenerationPlan).where(GenerationPlan.session_id == session_id))
        plan_revision_id = (
            run.plan_revision_id if run else plan.active_revision_id if plan else None
        )
        if not plan_revision_id:
            raise ValueError("Create generation segments before assembling audio.")
        from ..plans.speech_boundaries import freeze_current_boundaries, resolve_run_boundaries

        if run:
            # The run's boundary facts with the current pause settings. A block
            # a run started before 0.16 did not freeze is read from its markup.
            snapshot["speech_boundaries"] = resolve_run_boundaries(
                session,
                plan_revision_id,
                run.settings_snapshot_json or {},
                snapshot.get("audio") or {},
                run_id=run.id,
            )
        else:
            snapshot["speech_boundaries"] = freeze_current_boundaries(
                session,
                plan_revision_id,
                snapshot.get("audio") or {},
                # With the connection and provider defaults, as the playlist reads it.
                self.settings.resolve_in_session(session, session_id, ["tts"])[0]["tts"],
            )
        settings_hash = stable_hash(snapshot)
        assembly_settings = {
            "resolved": snapshot,
            "include_sounds": prepared.get("include_sounds", True),
            "plan_revision_id": plan_revision_id,
            **(frozen_selection or {}),
        }
        source_lineage = prepared.get("source_translation_lineage")
        if isinstance(source_lineage, dict) and source_lineage.get("artifact_id"):
            assembly_settings["source_translation_lineage"] = dict(source_lineage)
        translation_pin = prepared.get("refresh_translation_pin")
        if isinstance(translation_pin, dict) and translation_pin.get("branch_id"):
            assembly_settings["refresh_translation_pin"] = dict(translation_pin)
        record = OutputAssembly(
            session_id=session_id,
            generation_run_id=run.id if run else None,
            status="queued",
            settings_json=assembly_settings,
            settings_hash=settings_hash,
        )
        session.add(record)
        session.flush()
        if existing_job_id is not None:
            if not isinstance(existing_job_id, str) or not existing_job_id.strip():
                raise ValueError("An inline assembly requires its owning job id.")
            record.job_id = existing_job_id
            record.updated_at = utcnow()
            session.flush()
            return self._assembly_payload(record, session.get(Job, existing_job_id))
        job = self.jobs.enqueue_in_session(
            session,
            "generation.assemble",
            {"output_assembly_id": record.id},
            session_id=session_id,
            resource_keys=[f"session:{session_id}"],
        )
        record.job_id = job.id
        record.updated_at = utcnow()
        session.flush()
        return self._assembly_payload(record, job)

    def latest_assembly(self, session_id: str) -> dict[str, Any] | None:
        with self.database.session() as session:
            require_current_session_access(session, session_id)
            record = session.scalar(
                select(OutputAssembly)
                .where(OutputAssembly.session_id == session_id)
                .order_by(OutputAssembly.created_at.desc())
            )
            job = session.get(Job, record.job_id) if record is not None and record.job_id else None
            return self._assembly_payload(record, job) if record is not None else None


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
