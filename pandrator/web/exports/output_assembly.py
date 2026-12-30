"""The finished audio of a project: with which settings it was made, whether it still
fits the recordings, and the order for a new one."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from copy import deepcopy
from functools import cache
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..access.contracts import ProjectAction
from ..access.current_session_policy import require_current_session_access
from ..db.database import Database
from ..db.models import (
    Artifact,
    GenerationPlan,
    GenerationRun,
    Job,
    OutputAssembly,
    SessionRecord,
    utcnow,
)
from ..generation.generation_history_reads import GenerationHistoryReader
from ..jobs.job_lease_fence import require_inline_job_lease
from ..jobs.jobs import JobQueue
from ..settings.settings_policy import (
    RevisionConflict,
    stable_hash,
    without_zero_chapter_pauses,
)
from ..settings.workspace_settings import WorkspaceSettingsService

# Changes whenever assembly output changes for the same settings; it is part of
# the stored assembly snapshot, so earlier assemblies no longer match. Bumping
# it invalidates every stored assembly: they are rebuilt at the next export.
OUTPUT_ASSEMBLY_ALGORITHM_VERSION = 2


# Assemblies stored before the version field existed predate version 2.
LEGACY_OUTPUT_ASSEMBLY_ALGORITHM_VERSION = 1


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

    from ..generation.generation_audio_version_assembly import audio_version_assembly_selection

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


class OutputAssemblyService:
    """Orders the finished audio of a run, or of the recordings chosen now."""

    def __init__(
        self,
        database: Database,
        jobs: JobQueue,
        settings: WorkspaceSettingsService,
        artifacts=None,
    ):
        self.database = database
        self.jobs = jobs
        self.settings = settings
        self.artifacts = artifacts

    def prepare(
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
        from ..generation.generation_audio_version_assembly import audio_version_assembly_selection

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

    def create(
        self,
        session_id: str,
        *,
        generation_run_id: str | None = None,
        audio_version_side: str = "after",
        run_override: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        prepared = self.prepare(
            session_id,
            generation_run_id=generation_run_id,
            audio_version_side=audio_version_side,
            run_override=run_override,
        )
        with self.database.immediate_session() as session:
            return self.create_in_session(
                session,
                session_id,
                generation_run_id=generation_run_id,
                prepared=prepared,
            )

    def create_in_session(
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
            require_inline_job_lease(session, session_id, existing_job_id)
        snapshot = deepcopy(prepared["snapshot"])
        settings_hash = str(prepared["settings_hash"])
        if session.get(SessionRecord, session_id) is None:
            raise KeyError(session_id)
        run = session.get(GenerationRun, generation_run_id) if generation_run_id else None
        if generation_run_id and (run is None or run.session_id != session_id):
            raise KeyError(generation_run_id)
        from ..generation.generation_audio_version_assembly import (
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
            return GenerationHistoryReader._assembly_payload(
                record, session.get(Job, existing_job_id)
            )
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
        return GenerationHistoryReader._assembly_payload(record, job)

    def latest(self, session_id: str) -> dict[str, Any] | None:
        with self.database.session() as session:
            require_current_session_access(session, session_id)
            record = session.scalar(
                select(OutputAssembly)
                .where(OutputAssembly.session_id == session_id)
                .order_by(OutputAssembly.created_at.desc())
            )
            job = session.get(Job, record.job_id) if record is not None and record.job_id else None
            return (
                GenerationHistoryReader._assembly_payload(record, job)
                if record is not None
                else None
            )
