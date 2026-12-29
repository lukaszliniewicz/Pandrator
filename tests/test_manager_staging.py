"""Exercise archive/model staging with native verification and subprocesses."""

import errno
import hashlib
import json
import os
import shutil
import socket
import tempfile
import threading
import time
import unittest
import uuid
import zipfile
from dataclasses import replace
from pathlib import Path
from unittest import mock

from dulwich import porcelain

from pandrator_manager import tls, updates
from pandrator_manager.application import create_application
from pandrator_manager.artifacts import ArtifactDownloader
from pandrator_manager.components import ComponentRegistry
from pandrator_manager.components.audiocpp import (
    ASSETS,
    MODEL_PACKAGES,
    AudioCppAsset,
    AudioCppModelPackage,
    resolve_assets,
)
from pandrator_manager.components.audiocpp_reuse import reuse_verified_package
from pandrator_manager.components.builtin import (
    BUILTIN_COMPONENTS,
    SENTENCE_MODEL_DOWNLOAD_BYTES,
    MarkerComponentDriver,
    builtin_registry,
)
from pandrator_manager.components.crispasr import ASSETS as CRISPASR_ASSETS
from pandrator_manager.components.crispasr import (
    resolve_asset as resolve_crispasr_asset,
)
from pandrator_manager.context import CancellationToken
from pandrator_manager.environments import bootstrap
from pandrator_manager.errors import ManagerError
from pandrator_manager.models import (
    ComponentInspection,
    ComponentState,
    ComputeVariant,
    DesiredComponentState,
    OperationKind,
)
from pandrator_manager.operations import source_tasks
from pandrator_manager.operations.contracts import OperationTaskContext
from pandrator_manager.operations.handlers import FilesystemTaskHandler


class NativeModelStagingTests(unittest.TestCase):
    def _fixture(self, *, corrupt_output: bool = False):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name)
        application = create_application(base / "workspace")
        definition = application.registry.definition("audio_cpp")
        original_assets, _ = resolve_assets(application.context, ComputeVariant.CPU, definition)
        key = next(key for key, value in ASSETS.items() if value is original_assets)
        contents = b"native subprocess fixture model\n"
        original_package = MODEL_PACKAGES["qwen3_tts_1_7b_base_q8_0"]
        package = replace(
            original_package,
            target_directory="fixture-model",
            files=("fixture.gguf",),
            sha256=(hashlib.sha256(contents).hexdigest(),),
        )
        package_patch = mock.patch.dict(MODEL_PACKAGES, {package.id: package})
        package_patch.start()
        self.addCleanup(package_patch.stop)
        output_bytes = b"corrupt model" if corrupt_output else contents
        script = (
            "import json, os, sys\n"
            "from pathlib import Path\n"
            f"assert sys.argv[1:3] == ['install', {package.id!r}]\n"
            "spec = json.loads(next(Path('model_specs').glob('*.json')).read_text())\n"
            "download = spec['packages'][0]['download']\n"
            f"assert download['repo'] == {package.repository!r}\n"
            f"assert download['revision'] == {package.revision!r}\n"
            "root = Path(sys.argv[sys.argv.index('--models-root') + 1])\n"
            f"target = root / {package.target_directory!r}\n"
            "target.mkdir(parents=True, exist_ok=True)\n"
            f"(target / 'fixture.gguf').write_bytes({output_bytes!r})\n"
            f"(target / {package.marker_path(Path('models')).name!r}).write_text("
            "json.dumps({'fixture_installer': True}))\n"
            "log = Path('fixture-invocations.json')\n"
            "entries = json.loads(log.read_text()) if log.exists() else []\n"
            "entries.append({'argv': sys.argv[1:], 'ca': os.environ['SSL_CERT_FILE'], "
            "'download': download})\n"
            "log.write_text(json.dumps(entries))\n"
        )
        archive = base / "fixture-audiocpp.zip"
        server = "audiocpp_server.exe" if os.name == "nt" else "audiocpp_server"
        with zipfile.ZipFile(archive, "w") as output:
            output.writestr(server, "fixture server: not executed")
            output.writestr("tools/model_manager_v2.py", script)
            output.writestr(
                f"model_specs/{package.family}.json",
                json.dumps({"packages": [{"id": package.id, "download": {"revision": "main"}}]}),
            )
        archive_bytes = archive.read_bytes()
        asset = AudioCppAsset(
            archive.name, hashlib.sha256(archive_bytes).hexdigest(), ComputeVariant.CPU
        )
        assets_patch = mock.patch.dict(ASSETS, {key: (asset,)})
        assets_patch.start()
        self.addCleanup(assets_patch.stop)
        cache = application.context.layout.cache / "artifacts" / "audio_cpp" / asset.name
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_bytes(archive_bytes)
        network_patch = mock.patch.object(
            ArtifactDownloader, "_open_https", side_effect=AssertionError("Unexpected network")
        )
        network = network_patch.start()
        for name, result in (("prepare_espeak", {}), ("espeak_ready", True)):
            patcher = mock.patch(
                f"pandrator_manager.operations.staging_tasks.{name}", return_value=result
            )
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(network_patch.stop)
        plan = application.plan(
            kind=OperationKind.INSTALL,
            desired={
                "audio_cpp": DesiredComponentState(
                    compute=ComputeVariant.CPU, options={"models": [package.id]}
                )
            },
        )
        operation, created = application.submit_operation(
            plan_id=plan.id,
            plan_digest=plan.digest,
            accepted_confirmations=tuple(item.key for item in plan.confirmations),
            idempotency_key=str(uuid.uuid4()),
        )
        self.assertTrue(created)
        execution = OperationTaskContext(
            context=application.context,
            store=application.store,
            registry=application.registry,
            supervisor=None,
            operation=operation,
            plan=plan,
            prior_results={},
            cancellation=CancellationToken(),
        )
        task = next(task for task in plan.tasks if task.kind == "stage_audio_cpp")
        return execution, task, package, network

    def test_native_model_install_rechecks_digests_and_repairs_staging(self) -> None:
        execution, task, package, network = self._fixture()
        handler = FilesystemTaskHandler()
        first = handler.execute(execution, task)
        target = Path(first["staged_path"])
        self.assertFalse(first["reused"])
        log = target / "fixture-invocations.json"
        invocation = json.loads(log.read_text())
        self.assertEqual(1, len(invocation))
        self.assertTrue(Path(invocation[0]["ca"]).is_file())
        self.assertEqual(package.revision, invocation[0]["download"]["revision"])
        model = package.required_paths(target / "models")[0]
        self.assertEqual(package.sha256[0], hashlib.sha256(model.read_bytes()).hexdigest())
        metadata = json.loads(package.marker_path(target / "models").read_text())
        self.assertTrue(metadata["fixture_installer"])
        self.assertTrue(metadata["provenance"]["digest_verified"])
        self.assertEqual(package.revision, metadata["provenance"]["requested_revision"])
        installation = json.loads((target / "install.json").read_text())
        self.assertEqual({package.id: package.revision}, installation["model_revisions"])
        repeated = handler.execute(execution, task)
        self.assertTrue(repeated["reused"])
        self.assertEqual(first["revision"], repeated["revision"])
        self.assertEqual(invocation, json.loads(log.read_text()))
        model.write_bytes(b"tampered after staging")
        repaired = handler.execute(execution, task)
        self.assertFalse(repaired["reused"])
        self.assertEqual(package.sha256[0], hashlib.sha256(model.read_bytes()).hexdigest())
        self.assertEqual(1, len(json.loads(log.read_text())))
        network.assert_not_called()

    def test_reused_audio_cpp_takes_its_backend_and_revision_from_install_json(self) -> None:
        execution, task, _package, _network = self._fixture()
        handler = FilesystemTaskHandler()
        first = handler.execute(execution, task)
        target = Path(first["staged_path"])
        receipt = target / "install.json"
        written = json.loads(receipt.read_text(encoding="utf-8"))
        written["effective_backend"] = "vulkan"
        receipt.write_text(json.dumps(written), encoding="utf-8")

        repeated = handler.execute(execution, task)
        self.assertTrue(repeated["reused"])
        self.assertIn("-vulkan-", repeated["revision"])

        receipt.unlink()
        restaged = handler.execute(execution, task)
        self.assertFalse(restaged["reused"])
        self.assertIn("-cpu-", restaged["revision"])

    def test_native_installer_corrupt_output_is_rejected_before_completion(self) -> None:
        execution, task, _package, network = self._fixture(corrupt_output=True)
        with self.assertRaisesRegex(RuntimeError, "failed SHA-256 verification"):
            FilesystemTaskHandler().execute(execution, task)
        target = execution.context.layout.staging / execution.operation.id / "audio_cpp" / "source"
        self.assertFalse((target / "install.json").exists())
        self.assertFalse((target / "server.json").exists())
        network.assert_not_called()


_AUTHOR = b"Pandrator tests <tests@example.invalid>"


def _release_commit(repository: Path, content: str) -> str:
    (repository / "marker.txt").write_text(content, encoding="utf-8")
    porcelain.add(str(repository), paths=["marker.txt"])
    commit = porcelain.commit(
        str(repository),
        message=f"version {content}".encode(),
        author=_AUTHOR,
        committer=_AUTHOR,
    )
    return commit.decode()


class ReleasedSourceTests(unittest.TestCase):
    """Install, update and repair take the released tag, not the newest commit of main."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.repository = self.base / "origin"
        porcelain.init(str(self.repository))
        self.released = _release_commit(self.repository, "released")
        porcelain.tag_create(
            str(self.repository),
            b"v.0.21.0",
            author=_AUTHOR,
            message=b"Pandrator 0.21.0",
            annotated=True,
            objectish=self.released.encode(),
        )
        self.unreleased = _release_commit(self.repository, "unreleased")
        builtin = next(
            definition for definition in BUILTIN_COMPONENTS if definition.id == "pandrator"
        )
        self.definition = builtin.model_copy(
            update={
                "repo_url": str(self.repository),
                "markers": (),
                "source_markers": ("marker.txt",),
                "owned_paths": ("app",),
                "required_runtime_tools": (),
            }
        )
        self.application = create_application(
            self.base / "workspace",
            registry=ComponentRegistry((self.definition,), (MarkerComponentDriver(),)),
        )
        self.driver = MarkerComponentDriver()

    def _inspection(self, state, *, version, revision):
        return ComponentInspection(
            component_id="pandrator",
            state=state,
            installed_version=version,
            installed_revision=revision,
        )

    def _submit(self, plan):
        operation, _created = self.application.submit_operation(
            plan_id=plan.id,
            plan_digest=plan.digest,
            accepted_confirmations=tuple(
                confirmation.key for confirmation in plan.confirmations
            ),
            idempotency_key=str(uuid.uuid4()),
        )
        return operation

    def _execute(self, plan, stage, operation=None):
        operation = operation or self._submit(plan)
        execution = OperationTaskContext(
            context=self.application.context,
            store=self.application.store,
            registry=self.application.registry,
            supervisor=None,
            operation=operation,
            plan=plan,
            prior_results={},
            cancellation=CancellationToken(),
        )
        return operation, FilesystemTaskHandler().execute(execution, stage)

    @staticmethod
    def _stage_task(tasks):
        return next(task for task in tasks if task.kind == "stage_component")

    def test_install_stages_the_released_tag_and_not_main(self):
        plan = self.application.plan(
            kind=OperationKind.INSTALL,
            desired={"pandrator": DesiredComponentState()},
        )
        stage = self._stage_task(plan.tasks)
        self.assertEqual(stage.inputs["release_tag"], "v.0.21.0")
        _operation, result = self._execute(plan, stage)
        self.assertEqual(result["revision"], self.released)
        self.assertEqual((Path(result["staged_path"]) / "marker.txt").read_text(), "released")

    def _stage_for(self, change, *, version, revision, state=ComponentState.DEGRADED):
        tasks = change(
            self.application.context,
            self.definition,
            DesiredComponentState(),
            self._inspection(state, version=version, revision=revision),
        )
        return self._stage_task(tasks)

    def _plan_and_stage(self, change, **installed):
        stage = self._stage_for(change, **installed)
        plan = self.application.plan(
            kind=OperationKind.INSTALL,
            desired={"pandrator": DesiredComponentState()},
        )
        _operation, result = self._execute(plan, stage)
        return stage, result

    def test_update_takes_the_newest_release(self):
        stage, result = self._plan_and_stage(
            self.driver.plan_update,
            version="0.20.8",
            revision="1" * 40,
            state=ComponentState.PRESENT,
        )
        self.assertEqual(stage.inputs["release_tag"], "v.0.21.0")
        self.assertEqual(result["revision"], self.released)

    def test_update_without_a_newer_release_keeps_the_installed_commit(self):
        installed = {"revision": self.unreleased, "state": ComponentState.PRESENT}
        for version in ("0.21.0", "0.22.0"):
            stage = self._stage_for(self.driver.plan_update, version=version, **installed)
            self.assertEqual(stage.inputs["keep_installed_revision"], self.unreleased)

        _stage, result = self._plan_and_stage(
            self.driver.plan_update, version="0.21.0", **installed
        )
        self.assertEqual(result["revision"], self.unreleased)

    def test_repair_takes_the_tag_of_an_installed_release(self):
        tasks = self.driver.plan_repair(
            self.application.context,
            self.definition,
            DesiredComponentState(),
            self._inspection(ComponentState.DEGRADED, version="0.21.0", revision=self.released),
        )
        stage = self._stage_task(tasks)
        self.assertEqual(stage.inputs["release_tag"], "v.0.21.0")
        plan = self.application.plan(
            kind=OperationKind.INSTALL,
            desired={"pandrator": DesiredComponentState()},
        )
        _operation, result = self._execute(plan, stage)
        self.assertEqual(result["revision"], self.released)

    def _assert_repair_brings_back_the_commit(self, version):
        _stage, result = self._plan_and_stage(
            self.driver.plan_repair, version=version, revision=self.unreleased[:12]
        )
        self.assertEqual(result["revision"], self.unreleased)
        marker = Path(result["staged_path"]) / "marker.txt"
        self.assertEqual(marker.read_text(), "unreleased")
        self.assertFalse(marker.parent.with_name("source.partial").exists())

    def test_repair_brings_back_the_installed_commit_between_two_releases(self):
        self._assert_repair_brings_back_the_commit("0.21.0")

    def test_repair_of_an_unreleased_version_brings_back_its_commit(self):
        self._assert_repair_brings_back_the_commit("0.22.0")

    def test_repair_without_a_readable_version_brings_back_its_commit(self):
        self._assert_repair_brings_back_the_commit(None)

    def test_repair_of_a_checkout_from_before_the_manager_keeps_its_commit(self):
        checkout = self.application.context.layout.root / "Pandrator"
        checkout.parent.mkdir(parents=True, exist_ok=True)
        porcelain.clone(str(self.repository), str(checkout), checkout=True).close()
        stage = self._stage_for(self.driver.plan_repair, version="0.21.0", revision=None)
        self.assertEqual(stage.inputs["keep_installed_revision"], self.unreleased)

    def test_repair_needs_no_release_when_the_history_has_the_commit(self):
        porcelain.tag_delete(str(self.repository), b"v.0.21.0")
        plan_task = self._stage_for(
            self.driver.plan_repair, version="0.21.0", revision=self.unreleased
        )
        self.assertIsNone(plan_task.inputs["release_tag"])
        self.assertEqual(plan_task.inputs["keep_installed_revision"], self.unreleased)

    def test_a_release_published_again_after_planning_is_not_installed(self):
        plan = self.application.plan(
            kind=OperationKind.INSTALL,
            desired={"pandrator": DesiredComponentState()},
        )
        porcelain.tag_delete(str(self.repository), b"v.0.21.0")
        porcelain.tag_create(
            str(self.repository),
            b"v.0.21.0",
            author=_AUTHOR,
            message=b"Pandrator 0.21.0 once more",
            annotated=True,
            objectish=self.unreleased.encode(),
        )
        with self.assertRaises(ManagerError) as caught:
            self._execute(plan, self._stage_task(plan.tasks))
        self.assertEqual(caught.exception.code, "release_changed")
        self.assertEqual(list(self.application.context.layout.staging.rglob("marker.txt")), [])

    def test_repair_refuses_when_the_installed_commit_is_gone(self):
        with self.assertRaises(ManagerError) as caught:
            self._plan_and_stage(self.driver.plan_repair, version="0.21.0", revision="1" * 40)
        self.assertEqual(caught.exception.code, "installed_not_released")
        self.assertEqual(list(self.application.context.layout.staging.rglob("marker.txt")), [])

    def test_repair_of_an_unknown_version_without_a_commit_is_refused_at_planning(self):
        with self.assertRaises(ManagerError) as caught:
            self.driver.plan_repair(
                self.application.context,
                self.definition,
                DesiredComponentState(),
                self._inspection(ComponentState.DEGRADED, version="0.22.0", revision=None),
            )
        self.assertEqual(caught.exception.code, "no_release_for_installed")

    def test_a_folder_in_use_for_a_moment_is_renamed_when_it_is_free(self):
        source, target = self.base / "source.partial", self.base / "source"
        source.mkdir()
        rename, refusals = Path.rename, [PermissionError("in use"), PermissionError("in use")]

        def busy(path, destination):
            if refusals:
                raise refusals.pop()
            return rename(path, destination)

        with mock.patch.object(Path, "rename", busy), mock.patch.object(source_tasks.time, "sleep"):
            source_tasks._rename_when_free(source, target)
        self.assertTrue(target.is_dir())
        with (
            mock.patch.object(Path, "rename", side_effect=PermissionError("in use")),
            mock.patch.object(source_tasks, "_RENAME_SECONDS", 0),
            self.assertRaises(PermissionError),
        ):
            source_tasks._rename_when_free(target, source)

    def test_folder_from_unreleased_main_is_not_reused_for_a_release(self):
        plan = self.application.plan(
            kind=OperationKind.INSTALL,
            desired={"pandrator": DesiredComponentState()},
        )
        stage = self._stage_task(plan.tasks)
        operation = self._submit(plan)
        # A folder an earlier Manager left under this operation: a full clone of main.
        target = self.application.context.layout.staging / operation.id / "pandrator" / "source"
        target.parent.mkdir(parents=True)
        porcelain.clone(str(self.repository), str(target), checkout=True).close()
        self.assertEqual((target / "marker.txt").read_text(), "unreleased")

        _operation, result = self._execute(plan, stage, operation)

        self.assertFalse(result["reused"])
        self.assertEqual(result["revision"], self.released)
        self.assertEqual((target / "marker.txt").read_text(), "released")

    def test_clone_cut_off_half_way_is_not_taken_for_complete(self):
        plan = self.application.plan(
            kind=OperationKind.INSTALL,
            desired={"pandrator": DesiredComponentState()},
        )
        stage = self._stage_task(plan.tasks)
        real_clone = porcelain.clone

        def cut_off(source, target, **kwargs):
            Path(target).mkdir(parents=True)
            (Path(target) / "marker.txt").write_text("half", encoding="utf-8")
            raise OSError("connection cut off")

        operation = self._submit(plan)
        with mock.patch.object(porcelain, "clone", side_effect=cut_off):
            with self.assertRaises(ManagerError):
                self._execute(plan, stage, operation)
        staging = self.application.context.layout.staging
        self.assertEqual(list(staging.rglob("source")), [])
        self.assertIs(porcelain.clone, real_clone)

        _operation, result = self._execute(plan, stage, operation)
        self.assertFalse(result["reused"])
        self.assertEqual((Path(result["staged_path"]) / "marker.txt").read_text(), "released")

    def test_silent_server_ends_the_tag_lookup(self):
        silent = socket.socket()
        self.addCleanup(silent.close)
        silent.bind(("127.0.0.1", 0))
        silent.listen(1)
        url = f"http://127.0.0.1:{silent.getsockname()[1]}/Pandrator.git"
        outcome: dict[str, object] = {}

        def lookup():
            try:
                outcome["result"] = updates.newest_tag(self.application.context, url)
            except Exception as error:  # the lookup must end, however it ends
                outcome["error"] = error

        with mock.patch.object(tls, "HTTP_TIMEOUT_SECONDS", 1):
            worker = threading.Thread(target=lookup, daemon=True)
            worker.start()
            worker.join(20)
        self.assertFalse(worker.is_alive())
        self.assertIn("error", outcome)

    def test_update_check_does_not_wait_again_for_a_stalled_lookup(self):
        stalled = threading.Event()

        def end_the_lookup():
            stalled.set()
            for thread in threading.enumerate():
                if thread in started_here:
                    thread.join(20)

        self.addCleanup(end_the_lookup)

        def hang():
            started_here.add(threading.current_thread())
            stalled.wait(60)
            return None

        started_here: set[threading.Thread] = set()

        check = updates.UpdateCheck(
            self.application.context,
            components=lambda: [],
            manager_release=lambda: None,
            pandrator_release=hang,
        )
        with mock.patch.object(updates, "_ASK_SECONDS", 0.2):
            check.read(refresh=True)
            time.sleep(0.3)
            started = time.monotonic()
            check.read(refresh=True)
            self.assertLess(time.monotonic() - started, 0.2)

    def test_http_timeout_is_set_for_git_transfers(self):
        config, _selection = tls.dulwich_config_with_ca({})
        self.assertEqual(config.get(b"http", b"timeout"), str(tls.HTTP_TIMEOUT_SECONDS).encode())

    def test_plan_names_the_sentence_model_and_the_first_start_downloads_it(self):
        plan = self.application.plan(
            kind=OperationKind.INSTALL,
            desired={
                "pandrator": DesiredComponentState(
                    options={"start_after_install": True}
                )
            },
        )
        self.assertEqual(
            [
                {
                    "id": "sentence-model",
                    "label": "Finding sentences in 85 languages",
                    "bytes": SENTENCE_MODEL_DOWNLOAD_BYTES,
                }
            ],
            plan.additional_downloads,
        )
        # A client of 0.9.41 refuses a plan with any other field.
        self.assertLessEqual(
            set(plan.model_dump(mode="json")),
            {
                "id",
                "api_version",
                "schema_version",
                "kind",
                "workspace",
                "expected_revision",
                "desired",
                "inspections",
                "tasks",
                "preflight",
                "confirmations",
                "warnings",
                "impacts",
                "estimated_download_bytes",
                "estimated_disk_bytes",
                "created_at",
                "expires_at",
                "digest",
            },
        )
        task = next(
            task for task in plan.tasks if task.kind == "download_sentence_model"
        )
        self.assertEqual("Download the model that finds sentences", task.label)
        self.assertEqual(("pandrator:start",), task.dependencies)
        self.assertGreaterEqual(
            plan.estimated_download_bytes, SENTENCE_MODEL_DOWNLOAD_BYTES
        )
        self.assertGreaterEqual(
            plan.estimated_disk_bytes, SENTENCE_MODEL_DOWNLOAD_BYTES
        )
        without_start = self.application.plan(
            kind=OperationKind.INSTALL,
            desired={"pandrator": DesiredComponentState()},
        )
        self.assertEqual(plan.additional_downloads, without_start.additional_downloads)
        self.assertNotIn(
            "download_sentence_model",
            {task.kind for task in without_start.tasks},
        )
        self.assertGreaterEqual(
            without_start.estimated_download_bytes, SENTENCE_MODEL_DOWNLOAD_BYTES
        )

    def test_a_missing_sentence_model_fetch_does_not_fail_the_install(self):
        plan = self.application.plan(
            kind=OperationKind.INSTALL,
            desired={
                "pandrator": DesiredComponentState(
                    options={"start_after_install": True}
                )
            },
        )
        task = next(
            task for task in plan.tasks if task.kind == "download_sentence_model"
        )
        operation = self._submit(plan)
        execution = OperationTaskContext(
            context=self.application.context,
            store=self.application.store,
            registry=self.application.registry,
            supervisor=None,
            operation=operation,
            plan=plan,
            prior_results={},
            cancellation=CancellationToken(),
        )
        with mock.patch(
            "pandrator_manager.operations.staging_tasks.python_command",
            side_effect=RuntimeError("no python"),
        ):
            result = FilesystemTaskHandler().execute(execution, task)
        self.assertFalse(result["fetched"])
        self.assertEqual(
            "Pandrator fetches it with the first narration.",
            result["message"],
        )

    def test_a_cached_sentence_model_is_not_named_again(self):
        cache = (
            self.application.context.layout.cache
            / "huggingface"
            / "hub"
        )
        from pandrator_manager.components.builtin import SENTENCE_MODEL_FILES

        for repository, filename, revision, _size in SENTENCE_MODEL_FILES:
            path = (
                cache
                / ("models--" + repository.replace("/", "--"))
                / "snapshots"
                / revision
                / filename
            )
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"x")
        plan = self.application.plan(
            kind=OperationKind.INSTALL,
            desired={"pandrator": DesiredComponentState()},
        )
        self.assertEqual([], plan.additional_downloads)
        self.assertNotIn(
            "download_sentence_model",
            {task.kind for task in plan.tasks},
        )


class ArchiveSizeAndMoveTests(unittest.TestCase):
    def test_every_pinned_archive_has_its_size(self) -> None:
        expected_audio = {
            "audio-v0.9.9-bin-ubuntu-x64-cpu-portable.tar.gz": 81_688_095,
            "audio-v0.9.9-bin-ubuntu-x64-vulkan-portable.tar.gz": 95_517_504,
            "audio-v0.9.9-bin-ubuntu-x64-cuda12.8-colab.tar.gz": 238_870_287,
            "audio-v0.9.9-bin-windows-x64-cpu-portable.zip": 42_075_187,
            "audio-v0.9.9-bin-windows-x64-vulkan-portable.zip": 59_411_087,
            "audio-v0.9.9-bin-windows-x64-cuda12.4.zip": 479_185_945,
            "audio-v0.9.9-cudart-windows-x64-cuda12.4.zip": 607_273_675,
        }
        audio = {
            asset.name: asset.size_bytes
            for assets in ASSETS.values()
            for asset in assets
        }
        self.assertEqual(expected_audio, audio)
        self.assertTrue(all(size > 0 for size in audio.values()))

        expected_crispasr = {
            "crispasr-windows-x86_64-cpu.zip": 8_864_328,
            "crispasr-windows-x86_64-cuda.zip": 726_799_695,
            "crispasr-windows-x86_64-vulkan.zip": 37_857_390,
            "crispasr-linux-x86_64.tar.gz": 41_270_856,
            "crispasr-linux-x86_64-cuda.tar.gz": 166_080_468,
            "crispasr-linux-x86_64-vulkan.tar.gz": 75_195_621,
            "crispasr-linux-arm64.tar.gz": 34_470_343,
            "crispasr-macos.tar.gz": 17_162_396,
        }
        crispasr = {
            asset.name: asset.size_bytes
            for asset in CRISPASR_ASSETS.values()
        }
        self.assertEqual(expected_crispasr, crispasr)

        pixi = {
            asset.filename: asset.size_bytes
            for asset in bootstrap._PIXI_ASSETS.values()
        }
        self.assertEqual(
            {
                "pixi-x86_64-pc-windows-msvc.zip": 35_460_068,
                "pixi-x86_64-unknown-linux-musl.tar.gz": 34_366_042,
                "pixi-aarch64-unknown-linux-musl.tar.gz": 37_295_076,
            },
            pixi,
        )
        from pandrator.logic.sentence_segmenter_assets import (
            SENTENCE_SEGMENTER_DOWNLOAD_BYTES,
        )

        self.assertEqual(
            SENTENCE_SEGMENTER_DOWNLOAD_BYTES,
            SENTENCE_MODEL_DOWNLOAD_BYTES,
        )

    def test_a_switch_from_the_processor_to_cuda_plans_the_chosen_archives(self) -> None:
        model_id = "qwen3_tts_1_7b_base_q8_0"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            application = create_application(root / "workspace")
            registry = builtin_registry()
            definition = registry.definition("audio_cpp")
            driver = registry.driver("audio_cpp")
            active = (
                application.context.layout.services
                / "audio_cpp"
                / "versions"
                / "v1"
            )
            package = MODEL_PACKAGES[model_id]
            for path in package.required_paths(active / "models"):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"x")
            package.marker_path(active / "models").write_text(
                json.dumps(
                    {
                        "package_id": model_id,
                        "provenance": {
                            "digest_verified": True,
                            "sha256": dict(
                                zip(package.files, package.sha256, strict=True)
                            ),
                        },
                    }
                ),
                encoding="utf-8",
            )
            (active / "server.json").write_text(
                json.dumps({"backend": "cpu", "models": [{"id": model_id}]}),
                encoding="utf-8",
            )
            (active / "install.json").write_text(
                json.dumps({"effective_backend": "cpu"}),
                encoding="utf-8",
            )
            (active / "audiocpp_server").write_text("", encoding="utf-8")
            (active / "tools").mkdir()
            (active / "tools" / "model_manager_v2.py").write_text(
                "", encoding="utf-8"
            )
            pointer = (
                application.context.layout.services
                / "audio_cpp"
                / "current.json"
            )
            pointer.parent.mkdir(parents=True, exist_ok=True)
            pointer.write_text(
                json.dumps(
                    {
                        "component_id": "audio_cpp",
                        "path": str(active),
                        "revision": "audio-cpp-0.9.9-cpu-v1",
                        "version": "0.9.9",
                    }
                ),
                encoding="utf-8",
            )
            desired = DesiredComponentState(
                compute=ComputeVariant.CUDA,
                options={"models": [model_id]},
            )
            with (
                mock.patch(
                    "pandrator_manager.components.host.host_glibc_version",
                    return_value=(2, 43),
                ),
                mock.patch(
                    "pandrator_manager.components.audiocpp.compute_choices",
                    return_value=[],
                ),
            ):
                inspection = driver.inspect(
                    application.context, definition, desired
                )
                tasks = driver.plan_update(
                    application.context,
                    definition,
                    desired,
                    inspection,
                )
                assets, effective = resolve_assets(
                    application.context,
                    ComputeVariant.CUDA,
                    definition,
                )
            stage = next(task for task in tasks if task.kind == "stage_audio_cpp")
            self.assertEqual("cuda", effective.value)
            expected_download = sum(asset.size_bytes for asset in assets)
            expected_disk = sum(
                asset.size_bytes + asset.unpacked_bytes for asset in assets
            )
            self.assertEqual(expected_download, stage.estimated_download_bytes)
            self.assertEqual(expected_disk, stage.estimated_disk_bytes)
            self.assertGreater(stage.estimated_download_bytes, 0)
            self.assertLessEqual(
                stage.estimated_disk_bytes,
                2 * sum(asset.unpacked_bytes for asset in assets),
            )

    def test_the_crispasr_plan_uses_the_chosen_archive_size(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            application = create_application(Path(directory) / "workspace")
            plan = application.plan(
                kind=OperationKind.INSTALL,
                desired={
                    "crispasr": DesiredComponentState(compute=ComputeVariant.CPU)
                },
                persist=False,
            )
            definition = application.registry.definition("crispasr")
            asset, _effective = resolve_crispasr_asset(
                application.context,
                ComputeVariant.CPU,
                definition,
            )
        stage = next(task for task in plan.tasks if task.kind == "stage_crispasr")
        self.assertEqual(asset.size_bytes, stage.estimated_download_bytes)
        self.assertEqual(
            asset.size_bytes + asset.unpacked_bytes,
            stage.estimated_disk_bytes,
        )

    def test_a_link_that_fails_with_einval_gives_a_copy(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            package = AudioCppModelPackage(
                id="x",
                family="qwen3_tts",
                target_directory="X",
                files=("m.gguf",),
                sha256=(hashlib.sha256(b"x").hexdigest(),),
                task="tts",
            )
            (root / "active/models/X").mkdir(parents=True)
            (root / "active/models/X/m.gguf").write_bytes(b"x")
            with mock.patch(
                "os.link",
                side_effect=OSError(errno.EINVAL, "Incorrect function"),
            ):
                mode = reuse_verified_package(
                    root / "active",
                    root / "staged/models",
                    package,
                    lambda path: hashlib.sha256(path.read_bytes()).hexdigest(),
                    lambda: None,
                )
            self.assertEqual("copy", mode)
            self.assertEqual(
                b"x",
                (root / "staged/models/X/m.gguf").read_bytes(),
            )
            self.assertTrue((root / "active/models/X/m.gguf").is_file())

    def test_staging_moves_unpacked_files_instead_of_copying(self) -> None:
        fixture = NativeModelStagingTests()
        execution, task, _package, _network = fixture._fixture()
        self.addCleanup(fixture.doCleanups)
        with (
            mock.patch.object(
                shutil,
                "copytree",
                side_effect=AssertionError("unpacked files were copied"),
            ),
            mock.patch.object(
                shutil,
                "copy2",
                side_effect=AssertionError("unpacked files were copied"),
            ),
        ):
            result = FilesystemTaskHandler().execute(execution, task)
        self.assertTrue(Path(result["staged_path"]).is_dir())
