"""Query counting and workflow benchmarks shared by efficiency tests."""

from __future__ import annotations

import json
import re
import shutil
import threading
import time
from collections import Counter
from typing import Any

from pydub import AudioSegment
from sqlalchemy import event, select
from sqlalchemy.orm import Session as OrmSession

from pandrator.runtime import DataPaths
from pandrator.web.artifacts.artifacts import ArtifactService
from pandrator.web.cast import plan_blocks
from pandrator.web.db.database import Database
from pandrator.web.db.models import (
    Artifact,
    AudioTake,
    GenerationRun,
    GenerationSegment,
    Job,
)
from pandrator.web.generation.generation_service import GenerationService
from pandrator.web.jobs.jobs import JobQueue
from pandrator.web.ownership.job_identity import job_creation_ownership
from pandrator.web.projects.artifact_identity import resolve_artifact_ownership
from pandrator.web.sessions.sessions import SessionService
from pandrator.web.settings.workspace_settings import WorkspaceSettingsService
from pandrator.web.workflow.workflow_handlers import WorkflowHandlers
from pandrator.web.workflow.workflows import WorkflowService
from tests.web_test_support import assemblies_of


def _round_ms(seconds: float) -> float:
    return round(seconds * 1000, 3)


def _normalize_sql(statement: str) -> str:
    return re.sub(r"\s+", " ", statement).strip()


class QueryCounter:
    def __init__(self, database: Database):
        self.database = database
        self.statements: list[str] = []
        self.orm_loads: Counter[str] = Counter()

    def _record(
        self,
        _connection,
        _cursor,
        statement: str,
        _parameters,
        _context,
        _executemany,
    ) -> None:
        if statement.lstrip().upper().startswith("SELECT"):
            self.statements.append(_normalize_sql(statement))

    def __enter__(self) -> "QueryCounter":
        event.listen(self.database.engine, "before_cursor_execute", self._record)
        event.listen(OrmSession, "loaded_as_persistent", self._record_orm_load)
        return self

    def __exit__(self, _exc_type, _exc_value, _traceback) -> None:
        event.remove(self.database.engine, "before_cursor_execute", self._record)
        event.remove(OrmSession, "loaded_as_persistent", self._record_orm_load)

    def _record_orm_load(self, _session: OrmSession, instance: object) -> None:
        self.orm_loads[type(instance).__name__] += 1

    def summary(self) -> dict[str, Any]:
        repeated = Counter(self.statements)
        return {
            "select_count": len(self.statements),
            "unique_select_shapes": len(repeated),
            "orm_objects_loaded": sum(self.orm_loads.values()),
            "orm_loads_by_type": dict(self.orm_loads.most_common()),
            "most_repeated": [
                {"count": count, "statement": statement[:320]}
                for statement, count in repeated.most_common(8)
            ],
        }


def benchmark_workflow_snapshot(
    database: Database,
    *,
    artifact_count: int,
    job_count: int,
) -> dict[str, Any]:
    record = SessionService(database).create("Phase 0 workflow baseline", workflow_kind="audiobook")
    roles = ("clean_text", "prepared_text", "tts_optimized", "export", "artifact")
    kinds = (
        "source.clean",
        "text.prepare",
        "text.optimize_tts",
        "workflow.continue",
        "export.create",
    )
    with database.session() as session:
        artifact_owner = resolve_artifact_ownership(session, session_id=record.id)
        job_owner = job_creation_ownership(session, session_id=record.id)
        session.add_all(
            [
                Artifact(
                    workspace_id=artifact_owner.workspace_id,
                    project_id=artifact_owner.project_id,
                    session_id=record.id,
                    kind="text",
                    role=roles[index % len(roles)],
                    relative_path=f"phase0/workflow/artifact-{index}.txt",
                    size_bytes=32,
                    state="current",
                )
                for index in range(artifact_count)
            ]
        )
        session.add_all(
            [
                Job(
                    workspace_id=job_owner.workspace_id,
                    project_id=job_owner.project_id,
                    session_id=record.id,
                    kind=kinds[index % len(kinds)],
                    status="succeeded",
                    payload_json={"fixture": index},
                    result_json={},
                )
                for index in range(job_count)
            ]
        )

    started = time.perf_counter()
    with QueryCounter(database) as queries:
        snapshot = WorkflowService(database, JobQueue(database)).snapshot(record.id)
    elapsed = time.perf_counter() - started
    return {
        "fixture": {
            "artifacts": artifact_count,
            "jobs": job_count,
            "visible_stages": len(snapshot.get("stages") or []),
        },
        **queries.summary(),
        "elapsed_ms": _round_ms(elapsed),
        "response_json_bytes": len(json.dumps(snapshot, default=str).encode("utf-8")),
    }


def benchmark_generation_assembly(
    paths: DataPaths,
    database: Database,
    *,
    segment_count: int,
    run_scoped: bool = False,
) -> dict[str, Any]:
    jobs = JobQueue(database)
    settings = WorkspaceSettingsService(database)
    generation = GenerationService(database, jobs, settings)
    record = SessionService(database).create("Phase 0 assembly baseline", workflow_kind="audiobook")
    session_directory = paths.sessions / record.storage_key
    session_directory.mkdir(parents=True, exist_ok=True)
    plan = generation.create_plan(
        record.id,
        source_revision_id=None,
        segments=[
            {
                "text": f"Segment {index + 1}",
                "silence_after_ms": 5,
                "node_kind": "paragraph",
            }
            for index in range(segment_count)
        ],
    )
    output = settings.get(record.id, "output")
    settings.update(record.id, "output", output["revision"], {"format": "wav"})

    template_audio = session_directory / "phase0-template.wav"
    exported = AudioSegment.silent(duration=20, frame_rate=16000).export(
        template_audio, format="wav"
    )
    exported.close()
    artifacts = ArtifactService(database, paths)
    with database.session() as session:
        segments = list(
            session.scalars(
                select(GenerationSegment)
                .where(GenerationSegment.plan_revision_id == plan["active_revision_id"])
                .order_by(GenerationSegment.ordinal)
            ).all()
        )
        generation_run_id = None
        if run_scoped:
            run = GenerationRun(
                session_id=record.id,
                plan_revision_id=plan["active_revision_id"],
                sequence_number=1,
                status="completed",
                settings_snapshot_json={},
            )
            session.add(run)
            session.flush()
            generation_run_id = run.id

    take_artifact_ids: list[str] = []
    for index in range(segment_count):
        path = session_directory / f"phase0-take-{index}.wav"
        shutil.copyfile(template_audio, path)
        artifact = artifacts.register(
            path,
            kind="audio",
            role="generation_take",
            session_id=record.id,
            calculate_hash=False,
        )
        take_artifact_ids.append(artifact.id)

    with database.session() as session:
        for segment, artifact_id in zip(segments, take_artifact_ids, strict=False):
            managed = plan_blocks.block_by_id(session, segment.id)
            managed.status = "completed"
            session.add(
                AudioTake(
                    generation_segment_id=segment.id,
                    generation_run_id=generation_run_id,
                    artifact_id=artifact_id,
                    kind="tts",
                    status="completed",
                    duration_ms=20,
                    is_active=True,
                )
            )

    assembly = assemblies_of(generation).create(
        record.id,
        generation_run_id=generation_run_id,
    )
    started = time.perf_counter()
    with QueryCounter(database) as queries:
        result = WorkflowHandlers(database, paths).assemble_generation_output(
            {"output_assembly_id": assembly["id"]},
            lambda *_args: None,
            threading.Event(),
        )
    elapsed = time.perf_counter() - started
    return {
        "fixture": {
            "segments": segment_count,
            "take_duration_ms": 20,
            "silence_after_ms": 5,
            "run_scoped": run_scoped,
        },
        **queries.summary(),
        "selects_per_segment": round(len(queries.statements) / max(1, segment_count), 3),
        "elapsed_ms": _round_ms(elapsed),
        "output_duration_ms": result.get("duration_ms"),
    }
