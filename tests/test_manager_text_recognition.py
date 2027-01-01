"""Installing "Text recognition": what is planned, fetched, tried and put in place."""

import json
import os
import re
import sys
import uuid

import pytest

from pandrator.logic.source_cleaning import ocr_worker
from pandrator_manager import control_files
from pandrator_manager.application import create_application
from pandrator_manager.components import text_recognition
from pandrator_manager.context import CancellationToken
from pandrator_manager.errors import CancellationRequested
from pandrator_manager.models import DesiredComponentState, OperationKind
from pandrator_manager.operations import recognition_tasks
from pandrator_manager.operations.contracts import OperationTaskContext
from pandrator_manager.operations.handlers import FilesystemTaskHandler
from pandrator_manager.text_recognition import worker
from pandrator_manager.updates import _component_newer
from tests.recognition_test_support import STAND_IN, calls


class Installation:
    """The real Manager; the downloads and the packages are played."""

    def __init__(self, root, monkeypatch):
        self.root = root
        self.application = create_application(root)
        self.downloads = []
        self.commands = []
        self.plan_for_pages = "read"
        self.on_download = lambda name: None
        installation = self

        class Downloader:
            def __init__(self, *, cancellation, environment, on_progress):
                self.on_progress = on_progress

            def download(self, artifact, destination):
                installation.on_download(artifact.filename)
                installation.downloads.append(artifact.filename)
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(b"PostProcess:\n  character_dict: [a, b]\n")
                self.on_progress(artifact.size_bytes, artifact.size_bytes)
                return destination

        def install_packages(execution, command, progress, name):
            installation.commands.append(command)
            progress(None)
            slot = command.cwd
            (slot / "rapidocr.py").write_text(STAND_IN, encoding="utf-8")
            (slot / "cv2.py").write_text(
                "FONT_HERSHEY_SIMPLEX = 0\ndef putText(*_): pass\n", encoding="utf-8"
            )
            (slot / "plan.txt").write_text(installation.plan_for_pages, encoding="utf-8")

        monkeypatch.setattr(recognition_tasks, "ArtifactDownloader", Downloader)
        monkeypatch.setattr(FilesystemTaskHandler, "_run_download", staticmethod(install_packages))
        # The packages would bring their own Python; an absolute path stays what it is.
        monkeypatch.setattr(recognition_tasks, "environment_python", lambda _system: sys.executable)

    def plan(self, kind=OperationKind.INSTALL):
        return self.application.plan(
            kind=kind, desired={text_recognition.COMPONENT_ID: DesiredComponentState()}
        )

    def execution(self, kind=OperationKind.INSTALL):
        plan = self.plan(kind)
        operation, _created = self.application.submit_operation(
            plan_id=plan.id,
            plan_digest=plan.digest,
            accepted_confirmations=tuple(item.key for item in plan.confirmations),
            idempotency_key=str(uuid.uuid4()),
        )
        self.progress = []
        return OperationTaskContext(
            context=self.application.context,
            store=self.application.store,
            registry=self.application.registry,
            supervisor=None,
            operation=operation,
            plan=plan,
            prior_results={},
            cancellation=CancellationToken(),
            report_progress=lambda share, detail: self.progress.append((share, detail)),
        )

    def run(self, execution, *kinds):
        handler = FilesystemTaskHandler()
        for task in execution.plan.tasks:
            if task.component_id == text_recognition.COMPONENT_ID and (
                not kinds or task.kind in kinds
            ):
                execution.prior_results[task.id] = handler.execute(execution, task)
        return execution.prior_results


@pytest.fixture
def installation(tmp_path, monkeypatch):
    return Installation(tmp_path / "workspace", monkeypatch)


def test_the_plan_fetches_tries_and_activates_it(installation):
    plan = installation.plan()
    assert [task.kind for task in plan.tasks if task.component_id] == [
        "stage_text_recognition",
        "verify_component",
        "activate_component",
    ]
    assert "runtime:pixi" in {task.id for task in plan.tasks}
    stage = next(task for task in plan.tasks if task.kind == "stage_text_recognition")
    assert "runtime:pixi" in stage.dependencies
    sizes = text_recognition.package_sizes(installation.application.context.system)
    models = text_recognition.model_bytes()
    assert stage.estimated_download_bytes == sizes.download_bytes + models
    assert stage.estimated_disk_bytes == sizes.installed_bytes + models
    assert "tls.ca_bundle" in {check.code for check in plan.preflight}


def test_it_is_in_the_list_of_components(installation):
    item = next(
        item
        for item in installation.application.list_components()
        if item["definition"]["id"] == "text_recognition"
    )
    definition = item["definition"]
    assert definition["label"] == "Text recognition"
    presentation = json.dumps(definition)
    whole = text_recognition.PACKAGE_SIZES["linux"].installed_bytes + text_recognition.model_bytes()
    assert f"Reads scanned PDFs. Needs about {round(whole / 1e7) * 10} MB." in presentation


def test_a_folder_that_windows_still_holds_is_put_in_place_a_moment_later(
    installation, monkeypatch
):
    """Seen once in thirteen repairs: the trial's program had only just ended."""
    replace, refusals = control_files.os.replace, []

    def held_at_first(source, destination):
        if os.path.isdir(source) and len(refusals) < 2:
            refusals.append(source)
            raise PermissionError(13, "Access is denied", str(source))
        replace(source, destination)

    monkeypatch.setattr(control_files.os, "replace", held_at_first)
    monkeypatch.setattr(control_files, "held_by_another_program", lambda _error: True)
    monkeypatch.setattr(control_files.time, "sleep", lambda _seconds: None)

    installation.run(installation.execution())

    assert len(refusals) == 2
    monkeypatch.setenv("PANDRATOR_WORKSPACE", str(installation.root))
    assert ocr_worker.component_folder() is not None


def test_what_the_manager_installs_pandrator_finds_and_reads_with(installation, monkeypatch):
    execution = installation.execution()
    results = installation.run(execution)

    assert installation.downloads == [item.filename for item in text_recognition.model_artifacts()]
    (command,) = installation.commands
    assert "--locked" in command.argv and command.env["SSL_CERT_FILE"]
    shares = [share for share, _detail in installation.progress]
    assert shares == sorted(shares) and shares[-1] == 1.0

    monkeypatch.setenv("PANDRATOR_WORKSPACE", str(installation.root))
    slot = ocr_worker.component_folder()
    assert str(slot) == results["text_recognition:activate"]["active_path"]
    assert json.loads((slot / "install.json").read_text())["revision"] == slot.name
    assert [call[1] for call in calls(slot)] == ["PP-OCRv6_rec_small"]
    # Reading a book writes nothing into the folder any more.
    before = sorted(path.name for path in (slot / "models").iterdir())
    assert "korean_PP-OCRv5_mobile_rec.txt" in before
    reader = ocr_worker.TextRecognitionWorker(slot)
    try:
        answer = reader.read(page=7, width=4, height=2, picture=bytes(24), language="ko")
    finally:
        reader.close()
    assert answer["page"] == 7 and answer["lines"][0]["text"].startswith("Pandrator")
    assert answer["model"] == "korean_PP-OCRv5_mobile_rec"
    assert sorted(path.name for path in (slot / "models").iterdir()) == before


def test_an_interrupted_installation_starts_again_and_a_whole_one_is_kept(installation):
    execution = installation.execution()
    stage = "stage_text_recognition"

    def stop(name):
        execution.cancellation.request()

    installation.on_download = stop
    with pytest.raises(CancellationRequested):
        installation.run(execution, stage)
    assert len(installation.downloads) == 1 and installation.commands == []

    installation.on_download = lambda name: None
    execution.cancellation = CancellationToken()
    first = installation.run(execution, stage)["text_recognition:stage"]
    assert first["reused"] is False
    second = installation.run(execution, stage)["text_recognition:stage"]
    assert second == {**first, "reused": True}
    assert len(installation.commands) == 1


def test_one_that_cannot_read_is_not_put_in_place(installation, monkeypatch):
    installation.plan_for_pages = "nothing"
    execution = installation.execution()
    with pytest.raises(Exception, match="could not read a test line"):
        installation.run(execution)
    monkeypatch.setenv("PANDRATOR_WORKSPACE", str(installation.root))
    assert ocr_worker.component_folder() is None


def test_another_model_or_package_is_an_update(installation, monkeypatch):
    installation.run(installation.execution())

    def newer():
        item = next(
            item
            for item in installation.application.list_components()
            if item["definition"]["id"] == "text_recognition"
        )
        return _component_newer(installation.application.context, item)

    assert newer() is False
    monkeypatch.setattr("pandrator_manager.updates.component_revision", lambda: "ocr-another")
    assert newer() is True


def test_everything_that_is_fetched_is_pinned():
    for artifact in text_recognition.model_artifacts():
        assert re.fullmatch(r"[0-9a-f]{64}", artifact.sha256)
        assert re.match(
            r"https://huggingface\.co/PaddlePaddle/\w[\w.-]+/resolve/[0-9a-f]{40}/", artifact.url
        )
        assert artifact.size_bytes > 0
    lock = text_recognition.component_files()["pixi.lock"].decode("utf-8")
    packages = re.split(r"\n- (?=conda:|pypi:)", lock.partition("\npackages:")[2])[1:]
    assert len(packages) > 50
    assert all(re.search(r"\n  sha256: [0-9a-f]{64}", package) for package in packages)
    for name in ("rapidocr-3.10.1", "onnxruntime-1.32.0"):
        assert name in lock
    for system in ("win_amd64", "manylinux"):
        assert any("onnxruntime" in package and system in package for package in packages)


def test_manager_program_and_pandrator_speak_of_the_same_answers():
    assert text_recognition.PROTOCOL == worker.PROTOCOL == ocr_worker.PROTOCOL
    assert text_recognition.COMPONENT_ID == ocr_worker.COMPONENT
