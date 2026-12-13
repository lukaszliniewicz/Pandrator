"""Construction and ownership of backend application services."""

from __future__ import annotations

import os
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pandrator.logic.http_session_pool import ThreadLocalSessionPool
from pandrator.runtime import DataPaths

from .agent_run_commands import AgentRunCommands
from .artifacts import ArtifactService
from .audit import AuditService
from .auth import AuthService, BootstrapTokenStore, LoginThrottle
from .automation_enrollment import AutomationEnrollmentService
from .capabilities import CapabilityService, crispasr_install_preferences
from .credentials import SecretRedactor
from .database import BACKGROUND_CHECKPOINT_SECONDS, Database
from .dispatch import DispatchRunService
from .event_broadcaster import EventBroadcaster
from .global_settings import GlobalSettingsService
from .idempotency import IdempotencyService
from .identity import ApplicationIdentityService
from .jobs import JobQueue, noop_handler
from .legacy_migration import import_legacy_data
from .manager_proxy import LocalManagerProxy
from .media_edit import MediaEditService
from .media_edit_dispatch import MediaEditDispatchRunService
from .models import SessionRecord, WorkspaceSetting
from .outcome_plans import OutcomePlanService
from .pronunciations import PronunciationLibrary
from .quick_transcription import QuickTranscriptionService
from .session_forks import SessionForkService
from .sessions import SessionService
from .settings_identity import settings_workspace_id, workspace_setting_in_workspace
from .sound_mix_service import SoundMixService
from .sound_project_service import ProjectSoundService
from .sound_registration import register_sound_jobs
from .sound_resolution_service import SoundResolutionService
from .sound_service import SoundService
from .source_cleaning_dispatch import SourceCleaningDispatchRunService
from .source_library import SourceLibraryService
from .speech_optimization_dispatch import SpeechOptimizationDispatchRunService
from .startup import StartupMaintenance
from .subtitle_evidence import SubtitleEvidenceService
from .subtitle_review import SubtitleReviewService
from .subtitle_review_mutations import SubtitleReviewMutationService
from .training_lifecycle import TrainingService
from .tts_catalogue_service import TtsCatalogueService
from .tts_providers import TtsProviderRegistry
from .uploads import ChunkUploadService
from .work import WorkService
from .workflow_handlers import WorkflowHandlers
from .workflow_plans import WorkflowExecutionPlanService
from .workflows import WorkflowService
from .workspace import GenerationService
from .workspace_settings import WorkspaceSettingsService


@dataclass(slots=True)
class ApplicationServices:
    """The explicitly constructed dependency graph for one Flask application."""

    paths: DataPaths
    migration: dict[str, Any]
    database: Database
    auth: AuthService
    automation_enrollment: AutomationEnrollmentService
    login_throttle: LoginThrottle
    capabilities: CapabilityService
    redactor: SecretRedactor
    audit: AuditService
    idempotency: IdempotencyService
    jobs: JobQueue
    quick_transcriptions: QuickTranscriptionService
    work: WorkService
    event_broadcaster: EventBroadcaster
    identity: ApplicationIdentityService
    sessions: SessionService
    session_forks: SessionForkService
    artifacts: ArtifactService
    training: TrainingService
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
    service_http_pool: ThreadLocalSessionPool
    tts_providers: TtsProviderRegistry
    tts_catalogue: TtsCatalogueService
    workspace_settings: WorkspaceSettingsService
    outcome_plans: OutcomePlanService
    source_library: SourceLibraryService
    generation: GenerationService
    pronunciations: PronunciationLibrary
    chunk_uploads: ChunkUploadService
    startup_maintenance: StartupMaintenance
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
                    if workspace_setting_in_workspace(settings_session, workspace_id, "defaults.stt") is None:
                        settings_session.add(
                            WorkspaceSetting(
                                workspace_id=workspace_id,
                                key="defaults.stt",
                                value_json={
                                    "stt_engine": "auto",
                                    "stt_model_quantization": stt_preferences[
                                        "quantization"
                                    ],
                                },
                            )
                        )

            auth = AuthService(database)
            automation_enrollment = AutomationEnrollmentService(database, auth)
            login_throttle = LoginThrottle()
            capabilities = CapabilityService(
                database,
                paths,
                ttl_seconds=capability_ttl_seconds,
            )
            redactor = SecretRedactor(database, paths)
            audit = AuditService(database, redactor)
            idempotency = IdempotencyService(database, redactor)
            jobs = JobQueue(database, secret_redactor=redactor)
            quick_transcriptions = QuickTranscriptionService(database, paths, jobs)
            work = WorkService(jobs, redactor)
            event_broadcaster = EventBroadcaster(database, work)
            jobs.on_event_committed = event_broadcaster.notify
            cleanup.callback(event_broadcaster.close)
            identity = ApplicationIdentityService(
                database,
                public_origin=public_origin,
            )
            sessions = SessionService(database)
            artifacts = ArtifactService(database, paths)
            training = TrainingService(database, paths, jobs)
            sounds = SoundService(database, paths, artifacts, jobs)
            project_sounds = ProjectSoundService(database, artifacts)
            session_forks = SessionForkService(database, paths, artifacts)
            workflows = WorkflowService(database, jobs)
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
            manager_bridge = LocalManagerProxy()
            cleanup.callback(manager_bridge.close)
            service_http_pool = ThreadLocalSessionPool()
            cleanup.callback(service_http_pool.close)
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
            )
            pronunciations = PronunciationLibrary(database)
            chunk_uploads = ChunkUploadService(
                database,
                paths,
                artifacts,
                source_library,
            )
            startup_maintenance = StartupMaintenance(
                database,
                paths,
                chunk_uploads,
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
                capabilities=capabilities,
                redactor=redactor,
                audit=audit,
                idempotency=idempotency,
                jobs=jobs,
                work=work,
                event_broadcaster=event_broadcaster,
                quick_transcriptions=quick_transcriptions,
                identity=identity,
                sessions=sessions,
                session_forks=session_forks,
                artifacts=artifacts,
                training=training,
                sounds=sounds,
                project_sounds=project_sounds,
                sound_mixes=sound_mixes,
                sound_resolution=sound_resolution,
                global_settings=GlobalSettingsService(database, paths),
                agent_runs=AgentRunCommands(database, jobs, artifacts),
                subtitle_mutations=SubtitleReviewMutationService(database, idempotency, subtitle_review),
                workflows=workflows,
                workflow_plans=workflow_plans,
                workflow_handlers=workflow_handlers,
                manager_bridge=manager_bridge,
                service_http_pool=service_http_pool,
                tts_providers=tts_providers,
                tts_catalogue=tts_catalogue,
                workspace_settings=workspace_settings,
                outcome_plans=outcome_plans,
                source_library=source_library,
                generation=generation,
                pronunciations=pronunciations,
                chunk_uploads=chunk_uploads,
                startup_maintenance=startup_maintenance,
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
            self.startup_maintenance.stop(timeout=0)
        finally:
            self.quick_transcriptions.stop_maintenance(timeout=0)
        try:
            startup_complete = self.startup_maintenance.stop(timeout=None)
        finally:
            quick_complete = self.quick_transcriptions.stop_maintenance(timeout=None)
        if not startup_complete or not quick_complete:
            raise RuntimeError(
                "Cannot retire application resources while maintenance is still active."
            )
        try:
            self.event_broadcaster.close()
        finally:
            try:
                self.tts_providers.close()
            finally:
                try:
                    self.service_http_pool.close()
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
            "capabilities": self.capabilities,
            "redactor": self.redactor,
            "audit": self.audit,
            "idempotency": self.idempotency,
            "jobs": self.jobs,
            "quick_transcriptions": self.quick_transcriptions,
            "work": self.work,
            "event_broadcaster": self.event_broadcaster,
            "identity": self.identity,
            "sessions": self.sessions,
            "session_forks": self.session_forks,
            "artifacts": self.artifacts,
            "training": self.training,
            "sounds": self.sounds,
            "project_sounds": self.project_sounds,
            "sound_mixes": self.sound_mixes,
            "sound_resolution": self.sound_resolution,
            "workflows": self.workflows,
            "workflow_plans": self.workflow_plans,
            "workflow_handlers": self.workflow_handlers,
            "manager_bridge": self.manager_bridge,
            "service_http_pool": self.service_http_pool,
            "tts_providers": self.tts_providers,
            "tts_catalogue": self.tts_catalogue,
            "workspace_settings": self.workspace_settings,
            "outcome_plans": self.outcome_plans,
            "source_library": self.source_library,
            "generation": self.generation,
            "pronunciations": self.pronunciations,
            "chunk_uploads": self.chunk_uploads,
            "startup_maintenance": self.startup_maintenance,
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
