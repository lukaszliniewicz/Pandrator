"""An approved translation comes in as a file and leaves an export unchanged."""

from __future__ import annotations

import threading
import uuid
from copy import deepcopy
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from pandrator.logic.dubbing.srt_utils import compose_srt, parse_srt
from pandrator.web import models as m
from pandrator.web.api import create_app
from pandrator.web.auth import BootstrapTokenStore
from pandrator.web.jobs import JobQueue
from pandrator.web.workflows import WorkflowService
from pandrator_mcp.errors import PandratorMcpError
from pandrator_mcp.schemas import ImportSubtitlesInput
from pandrator_mcp.tools.sessions import import_subtitles
from tests.web_test_support import prepare_web_test_data_root

SOURCE = """1
00:00:00,000 --> 00:00:03,000
The first thing we should say today.

2
00:00:03,200 --> 00:00:09,500
The second caption runs for quite a long while
and it has two lines of its own.

3
00:00:10,000 --> 00:00:12,000
A third one.

4
00:00:20,000 --> 00:00:22,000
Nobody translated this one.
"""

# Too long for one line, longer than 7 s, and shorter than the minimum: each
# would be changed by finalisation.
APPROVED = """1
00:00:00,000 --> 00:00:03,000
To pierwsza rzecz, którą powinniśmy dzisiaj powiedzieć wszystkim zebranym na sali.

2
00:00:03,200 --> 00:00:12,000
Drugi napis
trwa dość długo
i ma trzy wiersze.

3
00:00:12,000 --> 00:00:12,300
Trzeci.

4
00:00:30,000 --> 00:00:31,000
Tego nie ma w oryginale.
"""


class Application:
    """The MCP tool's client, answered by the real application."""

    def __init__(self, client, headers):
        self.client, self.headers = client, headers

    def list_artifacts(self, **query):
        return self.client.get("/api/v1/artifacts", query_string=query).get_json()

    def save_subtitle_review(self, session_id, stage, *, idempotency_key, **body):
        response = self.client.post(
            f"/api/v1/sessions/{session_id}/subtitles/{stage}/review",
            json=body,
            headers={**self.headers, "Idempotency-Key": idempotency_key},
        )
        if response.status_code >= 400:
            raise PandratorMcpError("validation_error", response.get_json()["error"]["message"])
        return response.get_json()


@pytest.fixture
def flow(tmp_path, request):
    data = tmp_path / "data"
    prepare_web_test_data_root(data)
    bootstrap = BootstrapTokenStore()
    app = create_app(data_root=data, testing=True, bootstrap_tokens=bootstrap)
    services = app.extensions["pandrator"]["services"]
    request.addfinalizer(services.close)
    client = app.test_client()
    csrf = client.post(
        "/api/v1/auth/bootstrap", json={"token": bootstrap.issue()}
    ).get_json()["csrf_token"]
    record = services.sessions.create(
        "Talk",
        workflow_kind="voiceover",
        source_language="en",
        target_language="pl",
        included_stages=["correct", "translate", "export"],
    )
    directory = services.paths.sessions / record.storage_key
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "corrected.srt"
    path.write_text(SOURCE, encoding="utf-8")
    correction = services.artifacts.register(
        path, kind="srt", role="correction", session_id=record.id,
        metadata={"language": "en"},
    )
    services.workflow_handlers._store_srt_document(
        record.id, correction, "correction", language="en"
    )
    files = tmp_path / "files"
    files.mkdir()
    runtime = SimpleNamespace(
        require_application=lambda: Application(client, {"X-CSRF-Token": csrf}),
        profile=SimpleNamespace(
            workspace=str(files), local_output_root=None, local_source_roots=[]
        ),
    )
    return SimpleNamespace(
        services=services, client=client, headers={"X-CSRF-Token": csrf},
        sid=record.id, correction_id=correction.id, files=files, runtime=runtime,
    )


def _import(flow, content, name="approved.srt", revision=0, **arguments):
    (flow.files / name).write_text(content, encoding="utf-8")
    return import_subtitles(
        flow.runtime,
        ImportSubtitlesInput(
            session_id=flow.sid, stage="translation", expected_revision=revision,
            filename=name, idempotency_key=uuid.uuid4().hex, **arguments,
        ),
    ).result


def _captions(content):
    return [
        (cue.index, cue.start_ms, cue.end_ms, cue.text)
        for cue in parse_srt(content, infer_speakers=False)
    ]


def _export(flow):
    queue = JobQueue(flow.services.database)
    job = WorkflowService(flow.services.database, queue).run_stage(
        flow.sid, "export",
        {"export_mode": "subtitles", "subtitle_selection": "translation"},
    )
    result = flow.services.workflow_handlers.export(
        deepcopy(queue.get(job.id).payload_json), lambda *_: None, threading.Event()
    )
    with flow.services.database.session() as session:
        exported = [
            artifact
            for artifact in (session.get(m.Artifact, item) for item in result["artifact_ids"])
            if artifact.role.startswith("export_subtitle")
        ]
        assert len(exported) == 1
        path = flow.services.artifacts.paths.managed_path(exported[0].relative_path)
        return path.read_text(encoding="utf-8")


def test_approved_translation_is_linked_planned_and_exported_unchanged(flow):
    result = _import(flow, APPROVED)

    assert result["translation_of_artifact_id"] == flow.correction_id
    assert result["mismatches"] == {
        "captions_without_source": {"count": 2, "first_numbers": [3, 4]},
        "source_captions_without_translation": {"count": 1, "first_numbers": [4]},
    }
    with flow.services.database.session() as session:
        artifact = session.get(m.Artifact, result["artifact_id"])
        metadata = artifact.metadata_json
        assert artifact.role == "translation"
        assert metadata["source_artifact_id"] == flow.correction_id
        assert metadata["language"] == "pl"
        assert metadata["logical_passages"]["source_artifact_id"] == flow.correction_id
        document = session.get(m.Document, metadata["document_id"])
        assert (document.stage, document.language) == ("translation", "pl")
        assert metadata["source_revision_id"]
        assert session.scalar(
            select(m.ArtifactEdge).where(
                m.ArtifactEdge.parent_artifact_id == flow.correction_id,
                m.ArtifactEdge.child_artifact_id == artifact.id,
            )
        )
        children = list(
            session.scalars(
                select(m.Segment.id).where(m.Segment.revision_id == metadata["revision_id"])
            )
        )
        relations = set(
            session.scalars(
                select(m.SegmentLineage.relation).where(
                    m.SegmentLineage.child_segment_id.in_(children)
                )
            )
        )
        assert relations == {"temporal_overlap"}

    state = flow.client.get(f"/api/v1/sessions/{flow.sid}/generation-plan/status").get_json()
    assert state["current_input"]["artifact_id"] == result["artifact_id"]
    prepared = flow.client.post(
        f"/api/v1/sessions/{flow.sid}/generation-plan/prepare",
        json={
            "expected_revision": state["session_revision"],
            "expected_plan_revision_id": state["selected_revision_id"],
            "source_artifact_id": result["artifact_id"],
        },
        headers={**flow.headers, "Idempotency-Key": uuid.uuid4().hex},
    )
    assert prepared.status_code == 200, prepared.get_json()

    assert _captions(_export(flow)) == _captions(APPROVED)


def test_second_import_follows_the_revision_and_keeps_vtt_text(flow):
    first = _import(flow, APPROVED)
    with pytest.raises(PandratorMcpError, match="revision"):
        _import(flow, APPROVED, revision=0)
    vtt = "WEBVTT\n\n00:00.000 --> 00:03.000 line:0\nRaz\ndwa\n"
    second = _import(flow, vtt, name="approved.vtt", revision=first["revision"])
    assert second["revision"] == 2
    with flow.services.database.session() as session:
        artifact = session.get(m.Artifact, second["artifact_id"])
        path = flow.services.artifacts.paths.managed_path(artifact.relative_path)
        assert path.read_text(encoding="utf-8") == compose_srt(
            parse_srt("1\n00:00:00,000 --> 00:00:03,000\nRaz\ndwa\n")
        )


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("1\n00:00:01,000 --> 00:00:01,000\nRaz.\n", "Caption 1 does not end after"),
        (
            "1\n00:00:00,000 --> 00:00:01,000\nRaz\n\ndwa\n",
            "Caption 2 has no readable timing",
        ),
        ("1\n01:00:00,000 --> 01:00:01,000\nRaz.\n", "No caption in the file"),
    ],
)
def test_a_file_that_cannot_be_kept_exactly_is_refused(flow, content, message):
    with pytest.raises(PandratorMcpError, match=message):
        _import(flow, content)
    with flow.services.database.session() as session:
        assert not session.scalar(
            select(m.Artifact.id).where(m.Artifact.role == "translation")
        )


def test_oversized_and_outside_files_are_refused(flow, tmp_path):
    with pytest.raises(PandratorMcpError, match="20 MB"):
        _import(flow, "x" * (20 * 1024 * 1024 + 1))
    outside = tmp_path / "outside.srt"
    outside.write_text(APPROVED, encoding="utf-8")
    (flow.files / "link.srt").symlink_to(outside)
    with pytest.raises(PandratorMcpError, match="not found"):
        import_subtitles(
            flow.runtime,
            ImportSubtitlesInput(
                session_id=flow.sid, stage="translation", expected_revision=0,
                filename="link.srt", idempotency_key="outside:1",
            ),
        )
