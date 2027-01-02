"""Construction and ownership of backend application services."""

from __future__ import annotations

import os
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pandrator.runtime import DataPaths

from .accounts.audit import AuditService
from .accounts.auth import AuthService, BootstrapTokenStore, LoginThrottle
from .accounts.automation_enrollment import AutomationEnrollmentService
from .artifacts.artifacts import ArtifactService
from .artifacts.uploads import ChunkUploadService
from .credentials.credentials import SecretRedactor
from .credentials.manager_proxy import LocalManagerProxy
from .db.database import BACKGROUND_CHECKPOINT_SECONDS, Database
from .db.models import SessionRecord, WorkspaceSetting
from .dispatch.dispatch import DispatchRunService
from .dispatch.media_edit_dispatch import MediaEditDispatchRunService
from .dispatch.source_cleaning_dispatch import SourceCleaningDispatchRunService
from .dispatch.speech_optimization_dispatch import SpeechOptimizationDispatchRunService
from .exports.output_assembly import OutputAssemblyService
from .generation.generation_service import GenerationService
from .http.change_feed import ChangeFeed
from .http.idempotency import IdempotencyService
from .identity import ApplicationIdentityService
from .jobs.agent_run_commands import AgentRunCommands
from .jobs.jobs import JobQueue, noop_handler
from .jobs.work import WorkService
from .legacy_migration import import_legacy_data
from .library.tasks import LibraryTasks
from .media_edit.media_edit import MediaEditService
from .ownership.settings_identity import settings_workspace_id, workspace_setting_in_workspace
from .providers.capabilities import CapabilityService, crispasr_install_preferences
from .providers.tts_catalogue_service import TtsCatalogueService
from .providers.tts_providers import TtsProviderRegistry
from .repair.repair_admission import TimingRepairService
from .sessions.session_forks import SessionForkService
from .sessions.sessions import SessionService
from .settings.global_settings import GlobalSettingsService
from .settings.outcome_plans import OutcomePlanService
from .settings.workspace_settings import WorkspaceSettingsService
from .sounds.sound_mix_service import SoundMixService
from .sounds.sound_project_service import ProjectSoundService
from .sounds.sound_registration import register_sound_jobs
from .sounds.sound_resolution_service import SoundResolutionService
from .sounds.sound_service import SoundService
from .sources.source_library import SourceLibraryService
from .startup import StartupMaintenance
from .subtitles.subtitle_evidence import SubtitleEvidenceService
from .subtitles.subtitle_review import SubtitleReviewService
from .subtitles.subtitle_review_mutations import SubtitleReviewMutationService
from .transcription.quick_transcription import QuickTranscriptionService
from .voices.pronunciations import PronunciationLibrary
from .voices.remembered_voices import RememberedVoices
from .workflow.running_work import RunningWork
from .workflow.workflow_handlers import WorkflowHandlers
from .workflow.workflow_plans import WorkflowExecutionPlanService
from .workflow.workflows import WorkflowService


@dataclass(slots=True)
class ApplicationServices:
    """The explicitly constructed dependency graph for one Flask application."""

    paths: DataPaths
    migration: dict[str, Any]
    database: Database
    auth: AuthService
    automation_enrollment: AutomationEnrollmentService
    login_throttle: LoginThrottle
    account_login_throttle: LoginThrottle
    remote_mode: bool
    capabilities: CapabilityService
    redactor: SecretRedactor
    audit: AuditService
    idempotency: IdempotencyService
    jobs: JobQueue
    quick_transcriptions: QuickTranscriptionService
    work: WorkService
    changes: ChangeFeed
    remembered_voices: RememberedVoices
    identity: ApplicationIdentityService
    sessions: SessionService
    session_forks: SessionForkService
    artifacts: ArtifactService
    sounds: SoundService
    project_sounds: ProjectSoundService
    sound_mixes: SoundMixService
    sound_resolution: SoundResolutionService
    global_settings: GlobalSettingsService
    agent_runs: AgentRunCommands
    subtitle_mutations: SubtitleReviewMutationService
    workflows: WorkflowService
    workflow_plans: WorkflowExecutionPlanService
    workflow_handlers: WorkflowHandlers
    manager_bridge: LocalManagerProxy
    tts_providers: TtsProviderRegistry
    tts_catalogue: TtsCatalogueService
    workspace_settings: WorkspaceSettingsService
    outcome_plans: OutcomePlanService
    source_library: SourceLibraryService
    generation: GenerationService
    assemblies: OutputAssemblyService
    timing_repairs: TimingRepairService
    pronunciations: PronunciationLibrary
    chunk_uploads: ChunkUploadService
    startup_maintenance: StartupMaintenance
    library_tasks: LibraryTasks
    running_work: RunningWork
    subtitle_review: SubtitleReviewService
    subtitle_evidence: SubtitleEvidenceService
    dispatch: DispatchRunService
    source_cleaning_dispatch: SourceCleaningDispatchRunService
    speech_optimization_dispatch: SpeechOptimizationDispatchRunService
    media_edit_dispatch: MediaEditDispatchRunService
    media_edit: MediaEditService
    bootstrap: BootstrapTokenStore
    session_directory: Callable[[str], Path]

    @classmethod
    def build(
        cls,
        *,
        data_root: str | os.PathLike[str] | None = None,
        bootstrap_tokens: BootstrapTokenStore | None = None,
        capability_ttl_seconds: int | None = None,
        public_origin: str | None = None,
        remote_mode: bool = False,
        background_checkpoints: bool = False,
    ) -> ApplicationServices:
        """Build services once, in dependency order, without Flask request state."""

        paths = DataPaths.from_value(data_root).ensure()
        migration = import_legacy_data(paths)
        with ExitStack() as cleanup:
            database = Database(
                paths.database,
                checkpoint_interval=(
                    BACKGROUND_CHECKPOINT_SECONDS if background_checkpoints else None
                ),
            )
            cleanup.callback(database.dispose)

            stt_preferences = crispasr_install_preferences(paths)
            if stt_preferences["configured"]:
                with database.immediate_session() as settings_session:
                    workspace_id = settings_workspace_id(settings_session)
                    if (
                        workspace_setting_in_workspace(
                            settings_session, workspace_id, "defaults.stt"
                        )
                        is None
                    ):
                        settings_session.add(
                            WorkspaceSetting(
                                workspace_id=workspace_id,
                                key="defaults.stt",
                                value_json={
                                    "stt_engine": "auto",
                                    "stt_model_quantization": stt_preferences["quantization"],
                                },
                            )
                        )

            auth = AuthService(database)
            automation_enrollment = AutomationEnrollmentService(database, auth)
            login_throttle = LoginThrottle()
            account_login_throttle = LoginThrottle(max_attempts=20, initial_block_seconds=30)
            capabilities = CapabilityService(
                paths,
                ttl_seconds=capability_ttl_seconds,
            )
            redactor = SecretRedactor(database, paths)
            audit = AuditService(database, redactor)
            idempotency = IdempotencyService(database, redactor)
            jobs = JobQueue(database, secret_redactor=redactor)
            quick_transcriptions = QuickTranscriptionService(database, paths, jobs)
            work = WorkService(jobs, redactor)
            identity = ApplicationIdentityService(
                database,
                public_origin=public_origin,
            )
            sessions = SessionService(database)
            artifacts = ArtifactService(database, paths)
            sounds = SoundService(database, paths, artifacts, jobs)
            project_sounds = ProjectSoundService(database, artifacts)
            session_forks = SessionForkService(database, paths, artifacts)
            manager_bridge = LocalManagerProxy()
            cleanup.callback(manager_bridge.close)
            workflows = WorkflowService(database, jobs, manager_bridge)
            workspace_settings = WorkspaceSettingsService(database)
            sound_mixes = SoundMixService(database, paths, artifacts, jobs, project_sounds)
            sound_resolution = SoundResolutionService(
                database, paths, artifacts, jobs, workspace_settings, project_sounds
            )

            def session_directory(session_id: str) -> Path:
                with database.session() as db_session:
                    record = db_session.get(SessionRecord, session_id)
                    if record is None:
                        raise KeyError(session_id)
                    destination = paths.sessions / record.storage_key
                destination.mkdir(parents=True, exist_ok=True)
                return destination

            media_edit = MediaEditService(database, artifacts, session_directory)
            subtitle_evidence = SubtitleEvidenceService(
                database,
                artifacts,
                jobs,
                workspace_settings,
                session_directory,
                paths,
            )
            tts_providers = TtsProviderRegistry()
            cleanup.callback(tts_providers.close)
            workflow_handlers = WorkflowHandlers(
                database,
                paths,
                tts_providers=tts_providers,
                manager_bridge=manager_bridge,
                jobs=jobs,
                subtitle_evidence=subtitle_evidence,
                sound_mixes=sound_mixes,
                audit=audit,
            )
            register_sound_jobs(
                workflow_handlers.handler_registry, sounds, sound_mixes, sound_resolution
            )
            workflow_handlers.handler_registry.register("noop", noop_handler, domain="system")
            workflow_plans = WorkflowExecutionPlanService(
                database,
                workflows,
                jobs,
                work,
                idempotency,
                handlers=workflow_handlers,
            )
            tts_catalogue = TtsCatalogueService(
                database,
                paths,
                tts_providers,
                manager_bridge=manager_bridge,
            )
            outcome_plans = OutcomePlanService(database)
            source_library = SourceLibraryService(database, artifacts)
            generation = GenerationService(
                database,
                jobs,
                workspace_settings,
                artifacts,
                plan_refresher=workflow_handlers.refresh_generation_plan,
                manager_bridge=manager_bridge,
            )
            pronunciations = PronunciationLibrary(database)
            chunk_uploads = ChunkUploadService(
                database,
                paths,
                artifacts,
                source_library,
            )
            library_tasks = LibraryTasks(database, paths)
            startup_maintenance = StartupMaintenance(
                database,
                paths,
                chunk_uploads,
                automation_enrollment,
            )

            subtitle_review = SubtitleReviewService(
                database,
                artifacts,
                session_directory,
            )
            dispatch = DispatchRunService(
                database,
                artifacts,
                session_directory,
            )
            source_cleaning_dispatch = SourceCleaningDispatchRunService(
                database,
                artifacts,
                session_directory,
                jobs=jobs,
                workspace_settings=workspace_settings,
            )
            speech_optimization_dispatch = SpeechOptimizationDispatchRunService(
                database,
                artifacts,
                session_directory,
            )
            media_edit_dispatch = MediaEditDispatchRunService(database, media_edit)
            services = cls(
                paths=paths,
                migration=migration,
                database=database,
                auth=auth,
                automation_enrollment=automation_enrollment,
                login_throttle=login_throttle,
                account_login_throttle=account_login_throttle,
                remote_mode=remote_mode,
                capabilities=capabilities,
                redactor=redactor,
                audit=audit,
                idempotency=idempotency,
                jobs=jobs,
                work=work,
                changes=ChangeFeed(),
                remembered_voices=RememberedVoices(looks_again=background_checkpoints),
                quick_transcriptions=quick_transcriptions,
                identity=identity,
                sessions=sessions,
                session_forks=session_forks,
                artifacts=artifacts,
                sounds=sounds,
                project_sounds=project_sounds,
                sound_mixes=sound_mixes,
                sound_resolution=sound_resolution,
                global_settings=GlobalSettingsService(database, paths),
                agent_runs=AgentRunCommands(database, jobs, artifacts),
                subtitle_mutations=SubtitleReviewMutationService(
                    database, idempotency, subtitle_review
                ),
                workflows=workflows,
                workflow_plans=workflow_plans,
                workflow_handlers=workflow_handlers,
                manager_bridge=manager_bridge,
                tts_providers=tts_providers,
                tts_catalogue=tts_catalogue,
                workspace_settings=workspace_settings,
                outcome_plans=outcome_plans,
                source_library=source_library,
                generation=generation,
                assemblies=OutputAssemblyService(database, jobs, workspace_settings, artifacts),
                timing_repairs=TimingRepairService(database, jobs, workspace_settings, artifacts),
                pronunciations=pronunciations,
                chunk_uploads=chunk_uploads,
                startup_maintenance=startup_maintenance,
                library_tasks=library_tasks,
                running_work=RunningWork(database, jobs, generation, library_tasks),
                subtitle_review=subtitle_review,
                subtitle_evidence=subtitle_evidence,
                dispatch=dispatch,
                source_cleaning_dispatch=source_cleaning_dispatch,
                speech_optimization_dispatch=speech_optimization_dispatch,
                media_edit_dispatch=media_edit_dispatch,
                media_edit=media_edit,
                bootstrap=bootstrap_tokens or BootstrapTokenStore(),
                session_directory=session_directory,
            )
            cleanup.pop_all()
            return services

    def close(self) -> None:
        """Retire application resources only after both maintenance services finish."""

        try:
            self.library_tasks.close(timeout=0)
            self.startup_maintenance.stop(timeout=0)
        finally:
            self.quick_transcriptions.stop_maintenance(timeout=0)
        try:
            library_complete = self.library_tasks.close(timeout=None)
            startup_complete = self.startup_maintenance.stop(timeout=None)
        finally:
            quick_complete = self.quick_transcriptions.stop_maintenance(timeout=None)
        if not library_complete or not startup_complete or not quick_complete:
            raise RuntimeError(
                "Cannot retire application resources while maintenance is still active."
            )
        try:
            self.remembered_voices.close()
            self.tts_catalogue.close()
            self.tts_providers.close()
        finally:
            try:
                self.manager_bridge.close()
            finally:
                self.database.dispose()

    def extension_mapping(self) -> dict[str, Any]:
        """Return the stable test/plugin surface exposed through Flask."""

        return {
            "paths": self.paths,
            "database": self.database,
            "auth": self.auth,
            "automation_enrollment": self.automation_enrollment,
            "login_throttle": self.login_throttle,
            "account_login_throttle": self.account_login_throttle,
            "remote_mode": self.remote_mode,
            "capabilities": self.capabilities,
            "redactor": self.redactor,
            "audit": self.audit,
            "idempotency": self.idempotency,
            "jobs": self.jobs,
            "quick_transcriptions": self.quick_transcriptions,
            "work": self.work,
            "identity": self.identity,
            "sessions": self.sessions,
            "session_forks": self.session_forks,
            "artifacts": self.artifacts,
            "sounds": self.sounds,
            "project_sounds": self.project_sounds,
            "sound_mixes": self.sound_mixes,
            "sound_resolution": self.sound_resolution,
            "workflows": self.workflows,
            "workflow_plans": self.workflow_plans,
            "workflow_handlers": self.workflow_handlers,
            "manager_bridge": self.manager_bridge,
            "tts_providers": self.tts_providers,
            "tts_catalogue": self.tts_catalogue,
            "workspace_settings": self.workspace_settings,
            "outcome_plans": self.outcome_plans,
            "source_library": self.source_library,
            "generation": self.generation,
            "assemblies": self.assemblies,
            "timing_repairs": self.timing_repairs,
            "pronunciations": self.pronunciations,
            "chunk_uploads": self.chunk_uploads,
            "startup_maintenance": self.startup_maintenance,
            "library_tasks": self.library_tasks,
            "subtitle_review": self.subtitle_review,
            "subtitle_evidence": self.subtitle_evidence,
            "dispatch": self.dispatch,
            "source_cleaning_dispatch": self.source_cleaning_dispatch,
            "speech_optimization_dispatch": self.speech_optimization_dispatch,
            "media_edit_dispatch": self.media_edit_dispatch,
            "media_edit": self.media_edit,
            "bootstrap": self.bootstrap,
            "migration": self.migration,
            "services": self,
        }
