import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

from pandrator_manager import runtime_specs
from pandrator_manager.api import create_api
from pandrator_manager.application import create_application
from pandrator_manager.components import builtin_registry, host
from pandrator_manager.components.audiocpp import (
    AUDIO_CPP_MODEL_REVISION,
    AUDIO_CPP_PORT,
    AUDIO_CPP_RELEASE_BASE,
    AUDIO_CPP_VERSION,
    MODEL_PACKAGES,
    SUPPORTED_MODEL_IDS,
    component_download_bytes,
    resolve_assets,
    server_config,
)
from pandrator_manager.components.builtin import AudioCppComponentDriver
from pandrator_manager.components.catalog import PRESENTATIONS, presentation_for
from pandrator_manager.components.slots import (
    active_component_path,
    component_container,
    component_pointer,
)
from pandrator_manager.context import CancellationToken, ManagerContext, WorkspaceLayout
from pandrator_manager.errors import ManagerError
from pandrator_manager.models import (
    ComponentState,
    ComputeVariant,
    DesiredComponentState,
    HealthProbeSpec,
    ManagedProcessSpec,
    OperationKind,
    TaskSpec,
)
from pandrator_manager.operations.contracts import OperationTaskContext
from pandrator_manager.operations.handlers import FilesystemTaskHandler
from pandrator_manager.preflight import long_for_windows
from pandrator_manager.sizes import _approximate_size, _arrived_size
from pandrator_manager.supervisor import ProcessSupervisor
from pandrator_manager.tls import select_ca_bundle


def _write_audio_cpp_archive(
    archive: Path,
    system: str,
    package_ids: list[str],
) -> None:
    server_name = "audiocpp_server.exe" if system.casefold() == "windows" else "audiocpp_server"
    packages_by_family: dict[str, list[dict[str, object]]] = {}
    for package_id in package_ids:
        package = MODEL_PACKAGES[package_id]
        packages_by_family.setdefault(package.family, []).append(
            {"id": package.id, "download": {}}
        )
    with zipfile.ZipFile(archive, "w") as output:
        output.writestr(server_name, "#!/bin/sh\n")
        output.writestr(server_name.replace("server", "cli"), "#!/bin/sh\n")
        output.writestr("tools/model_manager_v2.py", "#!/usr/bin/env python3\n")
        for family, packages in packages_by_family.items():
            output.writestr(
                f"model_specs/{family}.json",
                json.dumps(
                    {
                        "family": family,
                        "package_defaults": {
                            "download": {
                                "kind": "huggingface_snapshot",
                                "repo": "audio-cpp/audio.cpp-gguf",
                                "revision": "main",
                            }
                        },
                        "packages": packages,
                    }
                ),
            )


def _current_model_receipt(package_id: str) -> dict[str, object]:
    package = MODEL_PACKAGES[package_id]
    return {
        "package_id": package.id,
        "provenance": {
            "digest_verified": True,
            "sha256": dict(zip(package.files, package.sha256, strict=True)),
        },
    }


def _write_active_audio_cpp_slot(
    context: ManagerContext,
    receipts: dict[str, dict[str, object] | str],
) -> Path:
    active = component_container(context.layout, "audio_cpp") / "versions" / "planning-fixture"
    active.mkdir(parents=True, exist_ok=True)
    pointer = component_pointer(context.layout, "audio_cpp")
    pointer.parent.mkdir(parents=True, exist_ok=True)
    pointer.write_text(
        json.dumps({"component_id": "audio_cpp", "path": str(active)}),
        encoding="utf-8",
    )
    for package_id, receipt in receipts.items():
        marker = MODEL_PACKAGES[package_id].marker_path(active / "models")
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(
            receipt if isinstance(receipt, str) else json.dumps(receipt),
            encoding="utf-8",
        )
    return active


def _present_audio_cpp_inspection(context: ManagerContext, model_ids: tuple[str, ...]):
    registry = builtin_registry()
    definition = registry.definition("audio_cpp")
    driver = registry.driver("audio_cpp")
    desired = DesiredComponentState(
        compute=ComputeVariant.CPU,
        options={"models": list(model_ids)},
    )
    inspection = driver.inspect(context, definition, desired).model_copy(
        update={
            "state": ComponentState.PRESENT,
            "installed_model_ids": model_ids,
            "installed_revision": f"audio-cpp-{AUDIO_CPP_VERSION}-cpu-existing",
        }
    )
    return definition, driver, inspection


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def _prepare_speech_slot(
    application,
    model_id: str,
    *,
    device: str = "cpu",
    changed_from: str | None = None,
) -> Path:
    active = (
        component_container(application.context.layout, "audio_cpp")
        / "versions"
        / "speech-fixture"
    )
    active.mkdir(parents=True, exist_ok=True)
    pointer = component_pointer(application.context.layout, "audio_cpp")
    pointer.parent.mkdir(parents=True, exist_ok=True)
    pointer.write_text(
        json.dumps({"component_id": "audio_cpp", "path": str(active)}),
        encoding="utf-8",
    )
    package = MODEL_PACKAGES[model_id]
    for path in package.required_paths(active / "models"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"model")
    (active / "server.json").write_text(
        json.dumps({"backend": device, "models": [{"id": model_id}]}),
        encoding="utf-8",
    )
    receipt: dict[str, object] = {
        "effective_backend": device,
        "models": [model_id],
    }
    if changed_from is not None:
        receipt["device_changed_from"] = changed_from
    (active / "install.json").write_text(json.dumps(receipt), encoding="utf-8")
    return active


_STANDIN_SERVER_SCRIPT = """\
import http.server
import json
import sys
import time
from pathlib import Path

port = int(sys.argv[1])
mode = sys.argv[2] if len(sys.argv) > 2 else "speak"
root = Path(__file__).parent


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/health":
            self.send_response(404)
            self.end_headers()
            return
        body = b'{"status":"ok"}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.path != "/v1/audio/speech":
            self.send_response(404)
            self.end_headers()
            return
        length = int(self.headers.get("Content-Length") or 0)
        payload = json.loads(self.rfile.read(length) or b"{}")
        (root / "speech-request.json").write_text(
            json.dumps(payload), encoding="utf-8"
        )
        if mode == "sleep":
            (root / "speech-started").write_text("1", encoding="utf-8")
            deadline = time.monotonic() + 10
            while not (root / "speech-release").exists() and time.monotonic() < deadline:
                time.sleep(0.05)
        if mode == "refuse":
            body = b'{"error":"no voice for this model"}'
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        body = b"RIFF" + b"0" * 40
        self.send_response(200)
        self.send_header("Content-Type", "audio/wav")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
"""


def _standin_speech_spec(
    active: Path,
    port: int,
    *,
    mode: str = "speak",
) -> ManagedProcessSpec:
    script = active / "standin-server.py"
    if not script.exists():
        script.write_text(_STANDIN_SERVER_SCRIPT, encoding="utf-8")
    return ManagedProcessSpec(
        service_id="tts.audio_cpp",
        component_id="audio_cpp",
        label="audio.cpp",
        executable=sys.executable,
        arguments=(str(script), str(port), mode),
        cwd=str(active),
        ports=(port,),
        readiness=HealthProbeSpec(
            kind="http",
            url=f"http://127.0.0.1:{port}/health",
            expected_json={"status": "ok"},
            timeout_seconds=1,
        ),
        startup_timeout_seconds=10,
        shutdown_timeout_seconds=1,
    )


def _speech_check_execution(application, supervisor, operation_id: str, model_id: str):
    updates: list[dict] = []
    operation = SimpleNamespace(id=operation_id, recovery={})
    store = SimpleNamespace(
        update_operation=lambda record: updates.append(record.recovery.get("speech_check"))
    )
    execution = OperationTaskContext(
        context=application.context,
        store=store,
        registry=application.registry,
        supervisor=supervisor,
        operation=operation,
        plan=SimpleNamespace(
            desired={
                "audio_cpp": DesiredComponentState(
                    options={"models": [model_id]}
                )
            }
        ),
        prior_results={},
        cancellation=CancellationToken(),
    )
    task = TaskSpec(
        id="audio_cpp:speech-check",
        kind="speech_check",
        label="Say a first sentence",
        component_id="audio_cpp",
        inputs={"interface_language": "en"},
    )
    return execution, task, operation, updates


class AudioCppManagerTests(unittest.TestCase):
    def setUp(self):
        # Staging runs the host preflight, whose glibc check would otherwise
        # read the machine running the tests: ubuntu-22.04 runners have 2.35,
        # below audio.cpp's Linux floor. The check has its own tests.
        patcher = mock.patch(
            "pandrator_manager.components.host.host_glibc_version",
            return_value=(2, 43),
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        # eSpeak NG comes with every slot; tests/test_manager_audiocpp_espeak.py
        # covers it. The archives here stand in for the runtime only.
        for name, result in (("prepare_espeak", {}), ("espeak_ready", True)):
            patcher = mock.patch(
                f"pandrator_manager.operations.staging_tasks.{name}", return_value=result
            )
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_qwen_voicedesign_package_is_pinned_as_vdes(self):
        package = MODEL_PACKAGES["qwen3_tts_1_7b_voicedesign_q8_0"]
        presentation = PRESENTATIONS["audio_cpp"]
        voicedesign = next(
            item
            for item in presentation.models
            if item.id == "qwen3_tts_1_7b_voicedesign_q8_0"
        )

        self.assertIn(package.id, SUPPORTED_MODEL_IDS)
        self.assertEqual("qwen3_tts", package.family)
        self.assertEqual(
            "Qwen3-TTS-12Hz-1.7B-VoiceDesign-GGUF", package.target_directory
        )
        self.assertEqual(
            ("qwen3-tts-12hz-1.7b-voicedesign-q8_0.gguf",), package.files
        )
        self.assertEqual("vdes", package.task)
        self.assertEqual(
            "1bcef9a8c021072fca40e00498e00af9091fbe6d3ae4f87567cfee885d6c7554",
            package.sha256[0],
        )
        self.assertEqual(2_816_988_960, voicedesign.estimated_download_bytes)
        self.assertEqual("Apache-2.0", voicedesign.license_name)
        self.assertIn("Qwen3-TTS-12Hz-1.7B-VoiceDesign", voicedesign.license_url)

        config = server_config(ComputeVariant.CPU, [package.id])
        self.assertEqual(
            {
                "id": package.id,
                "family": "qwen3_tts",
                "path": (
                    "models/Qwen3-TTS-12Hz-1.7B-VoiceDesign-GGUF/"
                    "qwen3-tts-12hz-1.7b-voicedesign-q8_0.gguf"
                ),
                "task": "vdes",
                "mode": "offline",
            },
            config["models"][0],
        )

    def test_breeze_package_is_pinned_and_discloses_noncommercial_terms(self):
        package = MODEL_PACKAGES["breeze_tts_2_q8_0"]
        presentation = PRESENTATIONS["audio_cpp"]
        breeze = next(
            item for item in presentation.models if item.id == "breeze_tts_2_q8_0"
        )

        self.assertIn(package.id, SUPPORTED_MODEL_IDS)
        self.assertEqual("breeze_tts", package.family)
        self.assertEqual("tts", package.task)
        self.assertEqual(
            "0de52d61560f9f6b2dfeca79f9100f8fce0c2b17c52ec30622e23e150df1ad88",
            package.sha256[0],
        )
        self.assertEqual(5_079_668_352, breeze.estimated_download_bytes)
        self.assertIn("Non-Commercial", breeze.license_name)
        self.assertIn("commercial use requires", breeze.usage_note)

    def test_server_config_is_local_lazy_and_covers_every_supported_package(self):
        config = server_config(ComputeVariant.CUDA, list(SUPPORTED_MODEL_IDS))

        self.assertEqual("127.0.0.1", config["host"])
        self.assertEqual(AUDIO_CPP_PORT, config["port"])
        self.assertEqual("cuda", config["backend"])
        self.assertEqual(0, config["device"])
        self.assertEqual(4, config["threads"])
        self.assertFalse(config["ui"])
        self.assertFalse(config["ui_management"])
        self.assertTrue(config["lazy_load"])
        self.assertEqual(1, config["max_loaded_models"])
        self.assertEqual(
            list(SUPPORTED_MODEL_IDS), [item["id"] for item in config["models"]]
        )
        pocket = next(
            item for item in config["models"] if item["id"].startswith("pocket_tts")
        )
        self.assertEqual("english", pocket["load_options"]["language"])
        firered = next(
            item for item in config["models"] if item["id"].startswith("fireredtts3")
        )
        self.assertEqual("clon", firered["task"])
        breeze = next(
            item for item in config["models"] if item["id"].startswith("breeze_tts")
        )
        self.assertEqual("breeze_tts", breeze["family"])
        self.assertEqual("tts", breeze["task"])

    def test_server_config_vulkan_excludes_cuda_only_package(self):
        cuda_only_id = "minimax_h3_q4_k_int8_dit"
        self.assertIn(cuda_only_id, SUPPORTED_MODEL_IDS)
        vulkan_model_ids = [
            package_id for package_id in SUPPORTED_MODEL_IDS if package_id != cuda_only_id
        ]

        config = server_config(ComputeVariant.VULKAN, vulkan_model_ids)

        self.assertEqual("vulkan", config["backend"])
        self.assertEqual(vulkan_model_ids, [item["id"] for item in config["models"]])

        for backend in (ComputeVariant.CPU, ComputeVariant.VULKAN):
            with self.subTest(backend=backend):
                with self.assertRaisesRegex(ValueError, "requires the CUDA backend"):
                    server_config(backend, [cuda_only_id])

    def test_linux_cuda_resolves_to_the_upstream_colab_asset_best_effort(self):
        with tempfile.TemporaryDirectory() as directory:
            context = ManagerContext(
                layout=WorkspaceLayout.from_value(directory),
                system="Linux",
                architecture="x86_64",
                environment={"CUDA_HOME": directory},
            )
            definition = builtin_registry().definition("audio_cpp")
            assets, effective = resolve_assets(context, ComputeVariant.CUDA, definition)

        self.assertEqual(ComputeVariant.CUDA, effective)
        self.assertEqual(["cuda_binary", "tools"], [asset.kind for asset in assets])
        self.assertEqual(
            "audio-v0.9.9-bin-ubuntu-x64-cuda12.8-colab.tar.gz",
            assets[0].name,
        )
        self.assertEqual(
            "75d16b23bbfa6deca87ce5c9ca3933cf97831f0bbd7b6ea8738feb8b5e078312",
            assets[0].sha256,
        )
        self.assertEqual("0.9.9", assets[0].version)
        self.assertEqual(AUDIO_CPP_RELEASE_BASE, assets[0].release_base)
        self.assertEqual(
            f"{assets[0].release_base}/{assets[0].name}", assets[0].url
        )

    def test_plan_requires_model_selection(self):
        with tempfile.TemporaryDirectory() as directory:
            application = create_application(directory)
            with self.assertRaisesRegex(
                ValueError, r"audio_cpp: audio\.cpp needs a model selection.*options\.models"
            ):
                application.plan(
                    kind=OperationKind.INSTALL,
                    desired={
                        "audio_cpp": DesiredComponentState(compute=ComputeVariant.CPU)
                    },
                    persist=False,
                )

    def test_plan_sizes_only_selected_models(self):
        with tempfile.TemporaryDirectory() as directory:
            application = create_application(directory)
            plan = application.plan(
                kind=OperationKind.INSTALL,
                desired={
                    "audio_cpp": DesiredComponentState(
                        compute=ComputeVariant.CPU,
                        options={"models": ["qwen3_tts_1_7b_base_q8_0"]},
                    )
                },
                persist=False,
            )

        stage = next(task for task in plan.tasks if task.kind == "stage_audio_cpp")
        self.assertEqual(["qwen3_tts_1_7b_base_q8_0"], stage.inputs["models"])
        self.assertEqual("cpu", stage.inputs["effective_compute"])
        self.assertLess(stage.estimated_download_bytes, 4 * 1024**3)
        self.assertNotIn("runtime:pixi", {task.id for task in plan.tasks})

    def test_update_estimates_only_added_models_and_records_combined_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            application = create_application(directory)
            registry = builtin_registry()
            definition = registry.definition("audio_cpp")
            driver = registry.driver("audio_cpp")
            old_desired = DesiredComponentState(
                compute=ComputeVariant.CPU,
                options={
                    "models": [
                        "qwen3_tts_1_7b_base_q8_0",
                        "voxcpm2_q8_0",
                    ]
                },
            )
            inspection = driver.inspect(
                application.context,
                definition,
                old_desired,
            ).model_copy(
                update={
                    "state": ComponentState.PRESENT,
                    "installed_model_ids": (
                        "qwen3_tts_1_7b_base_q8_0",
                        "voxcpm2_q8_0",
                    ),
                    "installed_revision": f"audio-cpp-{AUDIO_CPP_VERSION}-cpu-existing",
                }
            )
            new_desired = DesiredComponentState(
                compute=ComputeVariant.CPU,
                options={
                    "models": [
                        "voxcpm2_q8_0",
                        "breeze_tts_2_q8_0",
                    ]
                },
            )
            _write_active_audio_cpp_slot(
                application.context,
                {
                    model_id: _current_model_receipt(model_id)
                    for model_id in (
                        "qwen3_tts_1_7b_base_q8_0",
                        "voxcpm2_q8_0",
                    )
                },
            )

            tasks = driver.plan_update(
                application.context,
                definition,
                new_desired,
                inspection,
            )

        stage = next(task for task in tasks if task.kind == "stage_audio_cpp")
        breeze = next(
            model
            for model in presentation_for("audio_cpp").models
            if model.id == "breeze_tts_2_q8_0"
        )
        expected_bytes = int(breeze.estimated_download_bytes or 0)
        self.assertEqual(expected_bytes, stage.estimated_download_bytes)
        self.assertEqual(int(expected_bytes * 1.25), stage.estimated_disk_bytes)
        self.assertEqual(
            {
                "add": ["breeze_tts_2_q8_0"],
                "remove": ["qwen3_tts_1_7b_base_q8_0"],
                "retain": ["voxcpm2_q8_0"],
            },
            stage.inputs["model_changes"],
        )
        self.assertEqual([], stage.inputs["model_refreshes"])

    def test_update_removing_model_requires_no_additional_model_storage(self):
        with tempfile.TemporaryDirectory() as directory:
            application = create_application(directory)
            registry = builtin_registry()
            definition = registry.definition("audio_cpp")
            driver = registry.driver("audio_cpp")
            old_desired = DesiredComponentState(
                compute=ComputeVariant.CPU,
                options={
                    "models": [
                        "qwen3_tts_1_7b_base_q8_0",
                        "voxcpm2_q8_0",
                    ]
                },
            )
            inspection = driver.inspect(
                application.context,
                definition,
                old_desired,
            ).model_copy(
                update={
                    "state": ComponentState.PRESENT,
                    "installed_model_ids": (
                        "qwen3_tts_1_7b_base_q8_0",
                        "voxcpm2_q8_0",
                    ),
                    "installed_revision": f"audio-cpp-{AUDIO_CPP_VERSION}-cpu-existing",
                }
            )
            new_desired = DesiredComponentState(
                compute=ComputeVariant.CPU,
                options={"models": ["qwen3_tts_1_7b_base_q8_0"]},
            )
            _write_active_audio_cpp_slot(
                application.context,
                {
                    model_id: _current_model_receipt(model_id)
                    for model_id in (
                        "qwen3_tts_1_7b_base_q8_0",
                        "voxcpm2_q8_0",
                    )
                },
            )

            tasks = driver.plan_update(
                application.context,
                definition,
                new_desired,
                inspection,
            )

        stage = next(task for task in tasks if task.kind == "stage_audio_cpp")
        self.assertEqual(0, stage.estimated_download_bytes)
        self.assertEqual(0, stage.estimated_disk_bytes)
        self.assertEqual(
            {
                "add": [],
                "remove": ["voxcpm2_q8_0"],
                "retain": ["qwen3_tts_1_7b_base_q8_0"],
            },
            stage.inputs["model_changes"],
        )
        self.assertEqual([], stage.inputs["model_refreshes"])

    def test_update_budgets_retained_model_when_pinned_sha_changes_without_reading_weights(self):
        model_id = "qwen3_tts_1_7b_base_q8_0"
        package = MODEL_PACKAGES[model_id]
        with tempfile.TemporaryDirectory() as directory:
            application = create_application(directory)
            definition, driver, inspection = _present_audio_cpp_inspection(
                application.context,
                (model_id,),
            )
            old_receipt = {
                "package_id": package.id,
                "provenance": {
                    "digest_verified": True,
                    "sha256": {filename: "0" * 64 for filename in package.files},
                },
            }
            active = _write_active_audio_cpp_slot(
                application.context,
                {model_id: old_receipt},
            )
            model_path = package.required_paths(active / "models")[0]
            model_path.parent.mkdir(parents=True, exist_ok=True)
            model_path.write_bytes(b"old slot model payload")
            server_config_path = active / "server.json"
            server_config_path.write_text("old server configuration", encoding="utf-8")
            marker = package.marker_path(active / "models")
            old_payload = model_path.read_bytes()
            old_config = server_config_path.read_bytes()
            old_marker = marker.read_bytes()
            opened_paths: list[Path] = []
            original_open = Path.open

            def record_open(path: Path, *args, **kwargs):
                opened_paths.append(path)
                return original_open(path, *args, **kwargs)

            with (
                mock.patch.object(Path, "open", new=record_open),
                mock.patch("pandrator_manager.operations.staging_tasks._sha256_file") as hash_file,
            ):
                tasks = driver.plan_update(
                    application.context,
                    definition,
                    DesiredComponentState(
                        compute=ComputeVariant.CPU,
                        options={"models": [model_id]},
                    ),
                    inspection,
                )

            stage = next(task for task in tasks if task.kind == "stage_audio_cpp")
            expected_bytes = next(
                int(model.estimated_download_bytes or 0)
                for model in presentation_for("audio_cpp").models
                if model.id == model_id
            )
            self.assertEqual([model_id], stage.inputs["model_refreshes"])
            self.assertEqual(
                {"add": [], "remove": [], "retain": [model_id]},
                stage.inputs["model_changes"],
            )
            self.assertEqual(expected_bytes, stage.estimated_download_bytes)
            self.assertEqual(int(expected_bytes * 1.25), stage.estimated_disk_bytes)
            self.assertNotIn(model_path, opened_paths)
            hash_file.assert_not_called()
            self.assertEqual(old_payload, model_path.read_bytes())
            self.assertEqual(old_config, server_config_path.read_bytes())
            self.assertEqual(old_marker, marker.read_bytes())
            self.assertEqual(active, active_component_path(application.context.layout, "audio_cpp"))

    def test_update_budgets_retained_model_when_receipt_is_missing_invalid_or_nonobject(self):
        model_id = "qwen3_tts_1_7b_base_q8_0"
        for receipt_case in ("missing", "malformed", "nonobject"):
            with self.subTest(receipt_case=receipt_case), tempfile.TemporaryDirectory() as directory:
                application = create_application(directory)
                definition, driver, inspection = _present_audio_cpp_inspection(
                    application.context,
                    (model_id,),
                )
                receipts = {
                    "missing": {},
                    "malformed": {model_id: "{"},
                    "nonobject": {model_id: "[]"},
                }[receipt_case]
                _write_active_audio_cpp_slot(application.context, receipts)

                tasks = driver.plan_update(
                    application.context,
                    definition,
                    DesiredComponentState(
                        compute=ComputeVariant.CPU,
                        options={"models": [model_id]},
                    ),
                    inspection,
                )

            stage = next(task for task in tasks if task.kind == "stage_audio_cpp")
            expected_bytes = next(
                int(model.estimated_download_bytes or 0)
                for model in presentation_for("audio_cpp").models
                if model.id == model_id
            )
            self.assertEqual([model_id], stage.inputs["model_refreshes"])
            self.assertEqual(expected_bytes, stage.estimated_download_bytes)
            self.assertEqual(int(expected_bytes * 1.25), stage.estimated_disk_bytes)

    def test_update_does_not_refresh_retained_model_with_matching_sha_receipt(self):
        model_id = "qwen3_tts_1_7b_base_q8_0"
        package = MODEL_PACKAGES[model_id]
        receipt = _current_model_receipt(model_id)
        provenance = receipt["provenance"]
        assert isinstance(provenance, dict)
        provenance["revision"] = "older-source-revision"
        provenance["requested_revision"] = "older-source-revision"
        with tempfile.TemporaryDirectory() as directory:
            application = create_application(directory)
            definition, driver, inspection = _present_audio_cpp_inspection(
                application.context,
                (model_id,),
            )
            _write_active_audio_cpp_slot(application.context, {model_id: receipt})
            tasks = driver.plan_update(
                application.context,
                definition,
                DesiredComponentState(
                    compute=ComputeVariant.CPU,
                    options={"models": [model_id]},
                ),
                inspection,
            )

        stage = next(task for task in tasks if task.kind == "stage_audio_cpp")
        self.assertEqual([], stage.inputs["model_refreshes"])
        self.assertEqual(0, stage.estimated_download_bytes)
        self.assertEqual(0, stage.estimated_disk_bytes)
        self.assertEqual(
            {"add": [], "remove": [], "retain": [package.id]},
            stage.inputs["model_changes"],
        )

    def test_update_budgets_retained_model_for_oversized_receipt(self):
        model_id = "qwen3_tts_1_7b_base_q8_0"
        with tempfile.TemporaryDirectory() as directory:
            application = create_application(directory)
            definition, driver, inspection = _present_audio_cpp_inspection(
                application.context,
                (model_id,),
            )
            _write_active_audio_cpp_slot(
                application.context,
                {model_id: " " * (64 * 1024 + 1)},
            )
            tasks = driver.plan_update(
                application.context,
                definition,
                DesiredComponentState(
                    compute=ComputeVariant.CPU,
                    options={"models": [model_id]},
                ),
                inspection,
            )

        stage = next(task for task in tasks if task.kind == "stage_audio_cpp")
        expected_bytes = next(
            int(model.estimated_download_bytes or 0)
            for model in presentation_for("audio_cpp").models
            if model.id == model_id
        )
        self.assertEqual([model_id], stage.inputs["model_refreshes"])
        self.assertEqual(expected_bytes, stage.estimated_download_bytes)
        self.assertEqual(int(expected_bytes * 1.25), stage.estimated_disk_bytes)

    def _refresh_plan(self, application, inspection, model_id: str):
        with mock.patch.object(
            type(application.planner),
            "inspect",
            return_value=inspection,
        ):
            return application.plan(
                kind=OperationKind.UPDATE,
                desired={
                    "audio_cpp": DesiredComponentState(
                        compute=ComputeVariant.CPU,
                        options={"models": [model_id]},
                    )
                },
                persist=False,
            )

    def test_update_plan_asks_before_downloading_installed_models_again(self):
        model_id = "qwen3_tts_1_7b_base_q8_0"
        package = MODEL_PACKAGES[model_id]
        with tempfile.TemporaryDirectory() as directory:
            application = create_application(directory)
            definition, _driver, inspection = _present_audio_cpp_inspection(
                application.context,
                (model_id,),
            )
            _write_active_audio_cpp_slot(
                application.context,
                {
                    model_id: {
                        "package_id": package.id,
                        "provenance": {
                            "digest_verified": True,
                            "sha256": {
                                filename: "0" * 64 for filename in package.files
                            },
                        },
                    }
                },
            )
            plan = self._refresh_plan(application, inspection, model_id)

        downloads = [
            confirmation
            for confirmation in plan.confirmations
            if confirmation.kind == "download"
        ]
        self.assertEqual(1, len(downloads))
        self.assertEqual("refresh-models:audio_cpp", downloads[0].key)
        model = next(
            item
            for item in presentation_for("audio_cpp").models
            if item.id == model_id
        )
        size = _approximate_size(int(model.estimated_download_bytes or 0))
        self.assertIn(
            f"Download again 1 installed {definition.label} model whose files "
            "differ from, or cannot be checked against, the versions this "
            "Manager pins",
            downloads[0].message,
        )
        self.assertIn(f"about {size}", downloads[0].message)
        self.assertIn(model.label, downloads[0].message)

    def test_update_plan_with_matching_receipt_does_not_ask_to_download_again(self):
        model_id = "qwen3_tts_1_7b_base_q8_0"
        with tempfile.TemporaryDirectory() as directory:
            application = create_application(directory)
            _definition, _driver, inspection = _present_audio_cpp_inspection(
                application.context,
                (model_id,),
            )
            _write_active_audio_cpp_slot(
                application.context,
                {model_id: _current_model_receipt(model_id)},
            )
            plan = self._refresh_plan(application, inspection, model_id)

        self.assertEqual(
            [],
            [
                confirmation
                for confirmation in plan.confirmations
                if confirmation.kind == "download"
            ],
        )

    def test_offline_plan_fails_before_model_manager_can_use_network(self):
        with tempfile.TemporaryDirectory() as directory:
            application = create_application(directory)
            with self.assertRaises(ManagerError) as raised:
                application.plan(
                    kind=OperationKind.INSTALL,
                    desired={
                        "audio_cpp": DesiredComponentState(
                            compute=ComputeVariant.CPU,
                            options={
                                "models": ["qwen3_tts_1_7b_base_q8_0"],
                                "offline": True,
                            },
                        )
                    },
                    persist=False,
                )

        self.assertEqual("preflight_failed", raised.exception.code)
        offline = next(
            check
            for check in raised.exception.details["checks"]
            if check["code"] == "offline.audio_cpp"
        )
        self.assertFalse(offline["details"]["model_cache_supported"])

    def test_staging_extracts_runtime_installs_models_and_rechecks_model_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            application = create_application(root / "workspace")
            plan = application.plan(
                kind=OperationKind.INSTALL,
                desired={
                    "audio_cpp": DesiredComponentState(
                        compute=ComputeVariant.CPU,
                        options={"models": ["qwen3_tts_1_7b_base_q8_0"]},
                    )
                },
                persist=False,
            )
            stage = next(task for task in plan.tasks if task.kind == "stage_audio_cpp")
            archive = root / "audio-cpp-runtime.zip"
            server_name = (
                "audiocpp_server.exe"
                if application.context.system.casefold() == "windows"
                else "audiocpp_server"
            )
            with zipfile.ZipFile(archive, "w") as output:
                output.writestr(server_name, "#!/bin/sh\n")
                output.writestr(server_name.replace("server", "cli"), "#!/bin/sh\n")
                output.writestr("tools/model_manager_v2.py", "#!/usr/bin/env python3\n")
                output.writestr(
                    "model_specs/qwen3_tts.json",
                    json.dumps(
                        {
                            "family": "qwen3_tts",
                            "package_defaults": {
                                "download": {
                                    "kind": "huggingface_snapshot",
                                    "repo": "audio-cpp/audio.cpp-gguf",
                                    "revision": "main",
                                }
                            },
                            "packages": [
                                {
                                    "id": "qwen3_tts_1_7b_base_q8_0",
                                    "download": {},
                                }
                            ],
                        }
                    ),
                )

            execution = OperationTaskContext(
                context=application.context,
                store=application.store,
                registry=application.registry,
                supervisor=None,
                operation=SimpleNamespace(id="audio-cpp-test"),
                plan=plan,
                prior_results={},
                cancellation=CancellationToken(),
            )

            def install_model(spec):
                argv = list(spec.argv)
                package = MODEL_PACKAGES[argv[3]]
                models_root = Path(argv[argv.index("--models-root") + 1])
                for path in package.required_paths(models_root):
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(b"model")
                package.marker_path(models_root).write_text(
                    json.dumps(
                        {
                            "schema_version": 1,
                            "resolved_revision": "fixture-revision",
                            "files": {package.files[0]: {"etag": "fixture"}},
                        }
                    ),
                    encoding="utf-8",
                )
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            handler = FilesystemTaskHandler()
            with (
                mock.patch(
                    "pandrator_manager.operations.handlers.ArtifactDownloader.download",
                    return_value=archive,
                ),
                mock.patch(
                    "pandrator_manager.operations.handlers.CommandRunner.run",
                    side_effect=install_model,
                ) as run,
                mock.patch(
                    "pandrator_manager.operations.staging_tasks._sha256_file",
                    return_value=MODEL_PACKAGES["qwen3_tts_1_7b_base_q8_0"].sha256[0],
                ),
            ):
                result = handler.execute(execution, stage)
                self.assertEqual(
                    f"audio-cpp-{AUDIO_CPP_VERSION}-cpu-audio-cpp-test",
                    result["revision"],
                )
                target = Path(result["staged_path"])
                cli = target / server_name.replace("server", "cli")
                self.assertTrue(cli.is_file())
                if application.context.system.casefold() != "windows":
                    self.assertTrue(cli.stat().st_mode & 0o111)
                config = json.loads(
                    (target / "server.json").read_text(encoding="utf-8")
                )
                marker = MODEL_PACKAGES["qwen3_tts_1_7b_base_q8_0"].marker_path(
                    target / "models"
                )
                provenance = json.loads(marker.read_text(encoding="utf-8"))[
                    "provenance"
                ]
                self.assertEqual("qwen3_tts_1_7b_base_q8_0", config["models"][0]["id"])
                self.assertTrue(provenance["digest_verified"])
                self.assertEqual(
                    AUDIO_CPP_MODEL_REVISION, provenance["requested_revision"]
                )
                staged_spec = json.loads(
                    (target / "model_specs" / "qwen3_tts.json").read_text(
                        encoding="utf-8"
                    )
                )
                self.assertEqual(
                    AUDIO_CPP_MODEL_REVISION,
                    staged_spec["packages"][0]["download"]["revision"],
                )
                self.assertEqual(1, run.call_count)
                model_install = run.call_args.args[0]
                self.assertEqual(
                    str(select_ca_bundle(application.context.environment).path),
                    model_install.env["SSL_CERT_FILE"],
                )

                required = MODEL_PACKAGES["qwen3_tts_1_7b_base_q8_0"].required_paths(
                    target / "models"
                )[0]
                required.unlink()
                retried = handler.execute(execution, stage)

            self.assertFalse(retried["reused"])
            self.assertEqual(result["revision"], retried["revision"])
            self.assertEqual(2, run.call_count)

    def test_miotts_installs_with_its_codec_and_the_server_is_pointed_at_it(self):
        # A 0.9.6 server looked for MioCodec in the converter's scratch folder
        # without the family-prefixed session option.
        model, codec = MODEL_PACKAGES["miotts_1_7b_q8_0"], MODEL_PACKAGES["miocodec_q8_0"]
        self.assertEqual("component", codec.role)
        self.assertNotIn(codec.id, SUPPORTED_MODEL_IDS)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            application = create_application(root / "workspace")
            plan = application.plan(
                kind=OperationKind.INSTALL,
                desired={
                    "audio_cpp": DesiredComponentState(
                        compute=ComputeVariant.CPU, options={"models": [model.id]}
                    )
                },
                persist=False,
            )
            stage = next(task for task in plan.tasks if task.kind == "stage_audio_cpp")
            self.assertEqual([model.id], stage.inputs["models"])
            definition = application.registry.definition("audio_cpp")
            runtime_assets, _effective = resolve_assets(
                application.context, ComputeVariant.CPU, definition
            )
            runtime_download = sum(asset.size_bytes for asset in runtime_assets)
            self.assertEqual(
                component_download_bytes(model.id)
                + component_download_bytes(codec.id)
                + runtime_download,
                stage.estimated_download_bytes,
            )
            archive = root / "audio-cpp-runtime.zip"
            _write_audio_cpp_archive(archive, application.context.system, [model.id, codec.id])
            execution = OperationTaskContext(
                context=application.context,
                store=application.store,
                registry=application.registry,
                supervisor=None,
                operation=SimpleNamespace(id="audio-cpp-miotts"),
                plan=plan,
                prior_results={},
                cancellation=CancellationToken(),
            )
            digests = {}

            def install_model(spec):
                argv = list(spec.argv)
                package = MODEL_PACKAGES[argv[3]]
                models_root = Path(argv[argv.index("--models-root") + 1])
                for path, sha256 in zip(
                    package.required_paths(models_root), package.sha256, strict=True
                ):
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(package.id.encode())
                    digests[path] = sha256
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            with (
                mock.patch(
                    "pandrator_manager.operations.handlers.ArtifactDownloader.download",
                    return_value=archive,
                ),
                mock.patch(
                    "pandrator_manager.operations.handlers.CommandRunner.run",
                    side_effect=install_model,
                ) as run,
                mock.patch(
                    "pandrator_manager.operations.staging_tasks._sha256_file",
                    side_effect=lambda path: digests[path],
                ),
            ):
                result = FilesystemTaskHandler().execute(execution, stage)

            self.assertEqual(
                [model.id, codec.id], [call.args[0].argv[3] for call in run.call_args_list]
            )
            target = Path(result["staged_path"])
            self.assertEqual([model.id], result["models"])
            self.assertEqual([codec.id], result["components"])
            config = json.loads((target / "server.json").read_text(encoding="utf-8"))
            self.assertEqual([model.id], [entry["id"] for entry in config["models"]])
            self.assertEqual(
                {
                    "miotts.codec_model_path":
                        "models/MioCodec-25Hz-44.1kHz-v2-GGUF/miocodec-25hz-44khz-v2-q8_0.gguf"
                },
                config["models"][0]["session_options"],
            )
            self.assertTrue((target / config["models"][0]["session_options"]["miotts.codec_model_path"]).is_file())
            install = json.loads((target / "install.json").read_text(encoding="utf-8"))
            self.assertEqual(([model.id], [codec.id]), (install["models"], install["components"]))
            receipt = json.loads(codec.marker_path(target / "models").read_text(encoding="utf-8"))
            self.assertTrue(receipt["provenance"]["digest_verified"])

            # Without its codec the model is not installed, so the next plan adds it back.
            self.assertEqual((model.id,), AudioCppComponentDriver.installed_model_ids(target))
            codec.required_paths(target / "models")[0].unlink()
            self.assertEqual((), AudioCppComponentDriver.installed_model_ids(target))

    def test_audio_cpp_stage_revision_is_stable_for_reuse_and_scoped_to_operation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            application = create_application(root / "workspace")
            plan = application.plan(
                kind=OperationKind.INSTALL,
                desired={
                    "audio_cpp": DesiredComponentState(
                        compute=ComputeVariant.CPU,
                        options={"models": ["qwen3_tts_1_7b_base_q8_0"]},
                    )
                },
                persist=False,
            )
            stage = next(task for task in plan.tasks if task.kind == "stage_audio_cpp")
            archive = root / "audio-cpp-runtime.zip"
            _write_audio_cpp_archive(
                archive,
                application.context.system,
                ["qwen3_tts_1_7b_base_q8_0"],
            )

            def install_model(spec):
                argv = list(spec.argv)
                package = MODEL_PACKAGES[argv[3]]
                models_root = Path(argv[argv.index("--models-root") + 1])
                for path in package.required_paths(models_root):
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(b"model")
                package.marker_path(models_root).write_text(
                    json.dumps(
                        {
                            "schema_version": 1,
                            "resolved_revision": "fixture-revision",
                            "files": {
                                filename: {"etag": "fixture"}
                                for filename in package.files
                            },
                        }
                    ),
                    encoding="utf-8",
                )
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            handler = FilesystemTaskHandler()
            first_execution = OperationTaskContext(
                context=application.context,
                store=application.store,
                registry=application.registry,
                supervisor=None,
                operation=SimpleNamespace(id="audio-cpp-first"),
                plan=plan,
                prior_results={},
                cancellation=CancellationToken(),
            )
            expected_sha256 = MODEL_PACKAGES[
                "qwen3_tts_1_7b_base_q8_0"
            ].sha256[0]
            with (
                mock.patch(
                    "pandrator_manager.operations.handlers.ArtifactDownloader.download",
                    return_value=archive,
                ) as download,
                mock.patch(
                    "pandrator_manager.operations.handlers.CommandRunner.run",
                    side_effect=install_model,
                ),
                mock.patch(
                    "pandrator_manager.operations.staging_tasks._sha256_file",
                    return_value=expected_sha256,
                ),
            ):
                fresh = handler.execute(first_execution, stage)
                reused = handler.execute(first_execution, stage)

            self.assertFalse(fresh["reused"])
            self.assertTrue(reused["reused"])
            self.assertEqual(fresh["revision"], reused["revision"])
            self.assertEqual(
                f"audio-cpp-{AUDIO_CPP_VERSION}-cpu-audio-cpp-first",
                fresh["revision"],
            )
            self.assertEqual(1, download.call_count)

            second_operation_id = "audio-cpp-second"
            second_target = (
                application.context.layout.staging
                / second_operation_id
                / "audio_cpp"
                / "source"
            )
            shutil.copytree(fresh["staged_path"], second_target)
            second_execution = OperationTaskContext(
                context=application.context,
                store=application.store,
                registry=application.registry,
                supervisor=None,
                operation=SimpleNamespace(id=second_operation_id),
                plan=plan,
                prior_results={},
                cancellation=CancellationToken(),
            )
            with (
                mock.patch(
                    "pandrator_manager.operations.handlers.ArtifactDownloader.download",
                    side_effect=AssertionError("reused staging must not download"),
                ),
                mock.patch(
                    "pandrator_manager.operations.staging_tasks._sha256_file",
                    return_value=expected_sha256,
                ),
            ):
                second = handler.execute(second_execution, stage)

            self.assertTrue(second["reused"])
            self.assertEqual(
                f"audio-cpp-{AUDIO_CPP_VERSION}-cpu-audio-cpp-second",
                second["revision"],
            )
            self.assertNotEqual(fresh["revision"], second["revision"])

    def test_audio_cpp_activation_uses_new_same_runtime_slot_and_rolls_back(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            application = create_application(root / "workspace")
            plan = application.plan(
                kind=OperationKind.INSTALL,
                desired={
                    "audio_cpp": DesiredComponentState(
                        compute=ComputeVariant.CPU,
                        options={
                            "models": [
                                "qwen3_tts_1_7b_base_q8_0",
                                "voxcpm2_q8_0",
                            ]
                        },
                    )
                },
                persist=False,
            )
            stage = next(task for task in plan.tasks if task.kind == "stage_audio_cpp")
            activate = next(task for task in plan.tasks if task.kind == "activate_component")
            package_ids = ["qwen3_tts_1_7b_base_q8_0", "voxcpm2_q8_0"]
            archive = root / "audio-cpp-runtime.zip"
            _write_audio_cpp_archive(
                archive,
                application.context.system,
                package_ids,
            )

            old_revision = f"audio-cpp-{AUDIO_CPP_VERSION}-cpu"
            container = component_container(application.context.layout, "audio_cpp")
            old_slot = container / "versions" / old_revision
            old_slot.mkdir(parents=True)
            server_name = (
                "audiocpp_server.exe"
                if application.context.system.casefold() == "windows"
                else "audiocpp_server"
            )
            (old_slot / server_name).write_text("old-runtime", encoding="utf-8")
            (old_slot / "tools").mkdir()
            (old_slot / "tools" / "model_manager_v2.py").write_text(
                "old-model-manager", encoding="utf-8"
            )
            old_config = server_config(
                ComputeVariant.CPU,
                ["qwen3_tts_1_7b_base_q8_0"],
            )
            (old_slot / "server.json").write_text(
                json.dumps(old_config),
                encoding="utf-8",
            )
            old_model = MODEL_PACKAGES["qwen3_tts_1_7b_base_q8_0"].required_paths(
                old_slot / "models"
            )[0]
            old_model.parent.mkdir(parents=True)
            old_model.write_bytes(b"old-qwen-model")
            old_pointer = {
                "component_id": "audio_cpp",
                "version": old_revision,
                "path": str(old_slot),
                "activated_by": "previous-operation",
            }
            component_pointer(application.context.layout, "audio_cpp").write_text(
                json.dumps(old_pointer),
                encoding="utf-8",
            )

            operation_id = "audio-cpp-qwen-voxcpm"
            execution = OperationTaskContext(
                context=application.context,
                store=application.store,
                registry=application.registry,
                supervisor=None,
                operation=SimpleNamespace(id=operation_id),
                plan=plan,
                prior_results={},
                cancellation=CancellationToken(),
            )

            def install_model(spec):
                argv = list(spec.argv)
                package = MODEL_PACKAGES[argv[3]]
                models_root = Path(argv[argv.index("--models-root") + 1])
                for path in package.required_paths(models_root):
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(b"new-model")
                package.marker_path(models_root).write_text(
                    json.dumps(
                        {
                            "schema_version": 1,
                            "resolved_revision": "fixture-revision",
                            "files": {
                                filename: {"etag": "fixture"}
                                for filename in package.files
                            },
                        }
                    ),
                    encoding="utf-8",
                )
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            def expected_digest(path: Path) -> str:
                for package_id in package_ids:
                    package = MODEL_PACKAGES[package_id]
                    for required, expected in zip(
                        package.required_paths(path.parents[1]),
                        package.sha256,
                        strict=True,
                    ):
                        if required == path:
                            return expected
                raise AssertionError(f"Unexpected digest path: {path}")

            handler = FilesystemTaskHandler()
            with (
                mock.patch(
                    "pandrator_manager.operations.handlers.ArtifactDownloader.download",
                    return_value=archive,
                ),
                mock.patch(
                    "pandrator_manager.operations.handlers.CommandRunner.run",
                    side_effect=install_model,
                ),
                mock.patch(
                    "pandrator_manager.operations.staging_tasks._sha256_file",
                    side_effect=expected_digest,
                ),
            ):
                staged = handler.execute(execution, stage)
                self.assertEqual(
                    {"qwen3_tts_1_7b_base_q8_0": "hardlink"},
                    staged["reused_models"],
                )
                self.assertEqual(
                    ["voxcpm2_q8_0"],
                    [command[3] for command in staged["model_manager"]],
                )
                execution.prior_results[stage.id] = staged
                activated = handler.execute(execution, activate)
                repeated = handler.execute(execution, activate)

            active = active_component_path(application.context.layout, "audio_cpp")
            self.assertIsNotNone(active)
            self.assertEqual(Path(activated["active_path"]), active)
            self.assertEqual(
                f"audio-cpp-{AUDIO_CPP_VERSION}-cpu-audio-cpp-qwen-voxcpm",
                activated["revision"],
            )
            config = json.loads((active / "server.json").read_text(encoding="utf-8"))
            self.assertEqual(package_ids, [item["id"] for item in config["models"]])
            self.assertTrue(old_model.samefile(
                MODEL_PACKAGES["qwen3_tts_1_7b_base_q8_0"].required_paths(active / "models")[0]
            ))
            for package_id in package_ids:
                for required in MODEL_PACKAGES[package_id].required_paths(active / "models"):
                    self.assertTrue(required.is_file())
            self.assertEqual(Path(activated["active_path"]), Path(repeated["active_path"]))
            self.assertEqual(activated["revision"], repeated["revision"])
            self.assertEqual(old_config, json.loads((old_slot / "server.json").read_text()))
            self.assertEqual(b"old-qwen-model", old_model.read_bytes())

            handler.rollback(execution, activate, repeated)
            self.assertEqual(old_slot, active_component_path(application.context.layout, "audio_cpp"))
            self.assertEqual(old_config, json.loads((old_slot / "server.json").read_text()))
            self.assertEqual(b"old-qwen-model", old_model.read_bytes())
            self.assertFalse(Path(activated["active_path"]).exists())

    def test_staging_uses_runtime_python_when_running_under_frozen_bootstrap(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            application = create_application(root / "workspace")
            plan = application.plan(
                kind=OperationKind.INSTALL,
                desired={
                    "audio_cpp": DesiredComponentState(
                        compute=ComputeVariant.CPU,
                        options={"models": ["qwen3_tts_1_7b_base_q8_0"]},
                    )
                },
                persist=False,
            )
            stage = next(task for task in plan.tasks if task.kind == "stage_audio_cpp")
            archive = root / "audio-cpp-runtime.zip"
            server_name = (
                "audiocpp_server.exe"
                if application.context.system.casefold() == "windows"
                else "audiocpp_server"
            )
            with zipfile.ZipFile(archive, "w") as output:
                output.writestr(server_name, "#!/bin/sh\n")
                output.writestr(server_name.replace("server", "cli"), "#!/bin/sh\n")
                output.writestr("tools/model_manager_v2.py", "#!/usr/bin/env python3\n")
                output.writestr(
                    "model_specs/qwen3_tts.json",
                    json.dumps(
                        {
                            "family": "qwen3_tts",
                            "package_defaults": {
                                "download": {
                                    "kind": "huggingface_snapshot",
                                    "repo": "audio-cpp/audio.cpp-gguf",
                                    "revision": "main",
                                }
                            },
                            "packages": [
                                {
                                    "id": "qwen3_tts_1_7b_base_q8_0",
                                    "download": {},
                                }
                            ],
                        }
                    ),
                )

            execution = OperationTaskContext(
                context=application.context,
                store=application.store,
                registry=application.registry,
                supervisor=None,
                operation=SimpleNamespace(id="audio-cpp-frozen-test"),
                plan=plan,
                prior_results={},
                cancellation=CancellationToken(),
            )

            executed_commands: list[list[str]] = []

            def record_command(spec):
                executed_commands.append(list(spec.argv))
                argv = list(spec.argv)
                package = MODEL_PACKAGES[argv[3]]
                models_root = Path(argv[argv.index("--models-root") + 1])
                for path in package.required_paths(models_root):
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(b"model")
                package.marker_path(models_root).write_text(
                    json.dumps(
                        {
                            "schema_version": 1,
                            "resolved_revision": "fixture-revision",
                            "files": {package.files[0]: {"etag": "fixture"}},
                        }
                    ),
                    encoding="utf-8",
                )
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            fake_launcher = "/opt/pandrator/bin/pandrator-manager"
            fake_runtime_python = root / "runtime" / "python"
            fake_runtime_python.parent.mkdir(parents=True, exist_ok=True)
            fake_runtime_python.write_text("#!/bin/sh\n")

            handler = FilesystemTaskHandler()
            with (
                mock.patch(
                    "pandrator_manager.operations.handlers.ArtifactDownloader.download",
                    return_value=archive,
                ),
                mock.patch(
                    "pandrator_manager.operations.handlers.CommandRunner.run",
                    side_effect=record_command,
                ),
                mock.patch(
                    "pandrator_manager.operations.staging_tasks._sha256_file",
                    return_value=MODEL_PACKAGES["qwen3_tts_1_7b_base_q8_0"].sha256[0],
                ),
                mock.patch("sys.executable", fake_launcher),
                mock.patch.object(
                    sys,
                    "frozen",
                    True,
                    create=True,
                ),
                mock.patch(
                    "pandrator_manager.runtime_specs.runtime_python",
                    return_value=fake_runtime_python,
                ),
            ):
                handler.execute(execution, stage)

            self.assertEqual(1, len(executed_commands))
            self.assertEqual(str(fake_runtime_python), executed_commands[0][0])
            self.assertNotEqual(fake_launcher, executed_commands[0][0])


def test_pandrator_is_installed_before_the_engines_that_need_its_python(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(host, "host_glibc_version", lambda *_args, **_kwargs: (2, 43))
    application = create_application(tmp_path / "workspace")
    wanted = {
        "audio_cpp": DesiredComponentState(
            compute=ComputeVariant.CPU, options={"models": ["kokoro_82m_q8_0"]}
        ),
        "kokoro": DesiredComponentState(compute=ComputeVariant.CPU),
        "pandrator": DesiredComponentState(),
    }
    plan = application.plan(kind=OperationKind.INSTALL, desired=wanted, persist=False)
    order = list(dict.fromkeys(task.component_id for task in plan.tasks if task.component_id))
    assert order == ["pandrator", "audio_cpp", "kokoro"]


def test_models_are_downloaded_before_pandrator_ever_started(tmp_path, monkeypatch):
    """A first installation, or an update of both: its Python is not there yet."""

    layout = create_application(tmp_path / "workspace").context.layout
    slot = tmp_path / "slot"
    slot.mkdir()
    store = r"C:\Users\jan\AppData\Local\Microsoft\WindowsApps\python3.EXE"
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(runtime_specs.shutil, "which", lambda _name: store)

    monkeypatch.setattr(runtime_specs, "active_component_path", lambda *_args: None)
    with pytest.raises(ManagerError, match="Install Pandrator first"):
        runtime_specs.python_command(layout)

    monkeypatch.setattr(runtime_specs, "active_component_path", lambda *_args: slot)
    (slot / "pixi.toml").touch()
    pixi = layout.bin / ("pixi.exe" if os.name == "nt" else "pixi")
    pixi.parent.mkdir(parents=True, exist_ok=True)
    pixi.touch()
    command = runtime_specs.python_command(layout)
    assert command[:2] == (str(pixi), "run")
    assert str(slot / "pixi.toml") in command
    assert command[-1] == "python"

    python = runtime_specs._environment_python(slot / ".pixi" / "envs" / "default")
    python.parent.mkdir(parents=True)
    python.touch()
    assert runtime_specs.python_command(layout) == (str(python),)


@pytest.mark.parametrize(
    ("folder", "long"),
    [
        (r"C:\Users\user\AppData\Local\Temp\pnd-0208\New folder\Pandrator", True),
        (r"D:\Installed Programs\New folder\Pandrator", False),
    ],
)
def test_a_folder_too_long_for_kokoro_on_windows_is_named(folder, long):
    # In the first one Windows did not load a library of Kokoro's.
    versions = folder + r"\services\kokoro\versions"
    assert long_for_windows(versions, own_python=True) is long
    assert not long_for_windows(versions, own_python=False)


class FirstSentenceTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch(
            "pandrator_manager.components.host.host_glibc_version",
            return_value=(2, 43),
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        for name, result in (("prepare_espeak", {}), ("espeak_ready", True)):
            patcher = mock.patch(
                f"pandrator_manager.operations.staging_tasks.{name}",
                return_value=result,
            )
            patcher.start()
            self.addCleanup(patcher.stop)

    def _supervisor(self, application):
        supervisor = ProcessSupervisor(
            application.context,
            application.store,
            manager_instance_id="speech-check-test",
        )
        self.addCleanup(supervisor.shutdown, stop_children=True)
        return supervisor

    def test_the_first_sentence_is_spoken_and_stored_for_the_page(self):
        model_id = "qwen3_tts_1_7b_customvoice_q8_0"
        with tempfile.TemporaryDirectory() as directory:
            application = create_application(Path(directory) / "workspace")
            active = _prepare_speech_slot(
                application,
                model_id,
                device="cpu",
                changed_from="vulkan",
            )
            supervisor = self._supervisor(application)
            port = _free_port()
            supervisor.register(_standin_speech_spec(active, port))
            execution, task, operation, updates = _speech_check_execution(
                application, supervisor, "speech-op", model_id
            )

            result = FilesystemTaskHandler().execute(execution, task)

            self.assertEqual("spoken", result["status"])
            self.assertEqual(model_id, result["model"])
            self.assertEqual("Aiden", result["voice"])
            self.assertEqual("en", result["language"])
            self.assertEqual("Hello! This is your new voice.", result["text"])
            self.assertEqual("cpu", result["device"])
            self.assertEqual("vulkan", result["device_changed_from"])
            self.assertEqual(
                "/v1/operations/speech-op/speech-check.wav",
                result["audio_url"],
            )
            self.assertEqual(result["status"], operation.recovery["speech_check"]["status"])
            self.assertEqual(result["status"], updates[-1]["status"])
            audio = (
                application.context.layout.state
                / "operations"
                / "speech-op"
                / "speech-check.wav"
            )
            self.assertTrue(audio.is_file())
            self.assertTrue(audio.read_bytes().startswith(b"RIFF"))
            request = json.loads(
                (active / "speech-request.json").read_text(encoding="utf-8")
            )
            self.assertEqual(model_id, request["model"])
            self.assertEqual("Aiden", request["voice"])
            self.assertEqual("Hello! This is your new voice.", request["input"])
            self.assertEqual("English", request["language"])
            service = next(
                item for item in supervisor.snapshot() if item.id == "tts.audio_cpp"
            )
            self.assertIsNone(service.process)

            secret = "s" * 43
            client = create_api(
                application,
                supervisor,
                client_secret=secret,
            ).test_client()
            self.assertEqual(401, client.get(result["audio_url"]).status_code)
            with mock.patch.object(
                application.store,
                "get_operation",
                return_value=operation,
            ):
                response = client.get(
                    result["audio_url"],
                    headers={"Authorization": f"Bearer {secret}"},
                )
            self.assertEqual(200, response.status_code)
            self.assertEqual("audio/wav", response.mimetype)
            self.assertTrue(response.data.startswith(b"RIFF"))
            response.close()

    def test_a_server_that_refuses_to_speak_keeps_the_installation(self):
        model_id = "qwen3_tts_1_7b_customvoice_q8_0"
        with tempfile.TemporaryDirectory() as directory:
            application = create_application(Path(directory) / "workspace")
            active = _prepare_speech_slot(application, model_id)
            supervisor = self._supervisor(application)
            supervisor.register(_standin_speech_spec(active, _free_port(), mode="refuse"))
            execution, task, operation, _updates = _speech_check_execution(
                application, supervisor, "refused-op", model_id
            )

            result = FilesystemTaskHandler().execute(execution, task)

            self.assertEqual("failed", result["status"])
            self.assertIn("HTTP 400", result["reason"])
            self.assertIn("no voice for this model", result["reason"])
            self.assertIn("Open Pandrator", result["reason"])
            self.assertIsNone(result["audio_url"])
            self.assertEqual(
                "failed", operation.recovery["speech_check"]["status"]
            )
            self.assertFalse(
                (
                    application.context.layout.state
                    / "operations"
                    / "refused-op"
                    / "speech-check.wav"
                ).exists()
            )

    def test_the_first_sentence_is_skipped_while_pandrator_is_working(self):
        import sqlite3

        model_id = "qwen3_tts_1_7b_customvoice_q8_0"
        with tempfile.TemporaryDirectory() as directory:
            application = create_application(Path(directory) / "workspace")
            active = _prepare_speech_slot(application, model_id)
            database = application.context.layout.data / "pandrator.sqlite3"
            database.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(database)) as connection, connection:
                connection.execute(
                    "CREATE TABLE jobs(id TEXT, kind TEXT, status TEXT, created_at REAL)"
                )
                connection.execute(
                    "CREATE TABLE generation_runs(id TEXT, status TEXT, created_at REAL)"
                )
                connection.execute(
                    "INSERT INTO generation_runs VALUES ('run', 'running', 1)"
                )
            supervisor = self._supervisor(application)
            supervisor.register(_standin_speech_spec(active, _free_port()))
            execution, task, operation, _updates = _speech_check_execution(
                application, supervisor, "busy-op", model_id
            )

            result = FilesystemTaskHandler().execute(execution, task)

            self.assertEqual("skipped", result["status"])
            self.assertIn("working on a job", result["reason"])
            self.assertEqual("skipped", operation.recovery["speech_check"]["status"])
            self.assertFalse((active / "speech-request.json").exists())

    def test_a_slow_first_sentence_times_out_as_skipped_with_the_reason(self):
        model_id = "qwen3_tts_1_7b_customvoice_q8_0"
        with tempfile.TemporaryDirectory() as directory:
            application = create_application(Path(directory) / "workspace")
            active = _prepare_speech_slot(application, model_id)
            supervisor = self._supervisor(application)
            supervisor.register(_standin_speech_spec(active, _free_port(), mode="sleep"))
            execution, task, operation, updates = _speech_check_execution(
                application, supervisor, "slow-op", model_id
            )
            said: list[tuple[float | None, str | None]] = []
            execution.report_progress = lambda fraction, detail: said.append(
                (fraction, detail)
            )
            with (
                mock.patch(
                    "pandrator_manager.operations.service_tasks.SPEECH_CHECK_LIMIT_SECONDS",
                    0.3,
                ),
                mock.patch(
                    "pandrator_manager.operations.service_tasks.SPEECH_CHECK_REPORT_SECONDS",
                    0.05,
                ),
            ):
                result = FilesystemTaskHandler().execute(execution, task)
            self.assertEqual("skipped", result["status"])
            self.assertEqual(
                "Loading the model takes longer than four minutes on this "
                "computer, so the new voice was not tried. The first narration "
                "will use it.",
                result["reason"],
            )
            self.assertIsNone(result["audio_url"])
            self.assertIn(
                (
                    None,
                    "Trying your new voice. A large model can take a few "
                    "minutes the first time",
                ),
                said,
            )
            self.assertEqual("skipped", operation.recovery["speech_check"]["status"])

    def test_the_first_sentence_can_be_cancelled_without_undoing_anything(self):
        model_id = "qwen3_tts_1_7b_customvoice_q8_0"
        with tempfile.TemporaryDirectory() as directory:
            application = create_application(Path(directory) / "workspace")
            active = _prepare_speech_slot(application, model_id)
            supervisor = self._supervisor(application)
            supervisor.register(_standin_speech_spec(active, _free_port(), mode="sleep"))
            execution, task, operation, _updates = _speech_check_execution(
                application, supervisor, "cancelled-op", model_id
            )
            answers: list[dict] = []

            def speak() -> None:
                try:
                    answers.append(FilesystemTaskHandler().execute(execution, task))
                except BaseException as error:
                    answers.append({"raised": error})

            thread = threading.Thread(target=speak, daemon=True)
            self.addCleanup(thread.join, 10)
            thread.start()
            deadline = time.monotonic() + 10
            while not (active / "speech-started").exists():
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.02)
            execution.cancellation.request()
            thread.join(10)
            (active / "speech-release").write_text("1", encoding="utf-8")

            self.assertFalse(thread.is_alive())
            result = answers[0]
            self.assertEqual("skipped", result["status"])
            self.assertIn("stopped", result["reason"])
            self.assertTrue(result["keep_installation"])
            self.assertEqual("skipped", operation.recovery["speech_check"]["status"])
            service = next(
                item for item in supervisor.snapshot() if item.id == "tts.audio_cpp"
            )
            self.assertIsNone(service.process)

    def _stage_audio_cpp(self, *, compute: ComputeVariant, devices: dict):
        model_id = "qwen3_tts_1_7b_base_q8_0"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            application = create_application(root / "workspace")
            definition = application.registry.definition("audio_cpp")
            driver = application.registry.driver("audio_cpp")
            desired = DesiredComponentState(
                compute=compute,
                options={"models": [model_id]},
            )
            with (
                mock.patch(
                    "pandrator_manager.components.builtin.resolve_auto_compute",
                    return_value=ComputeVariant.VULKAN,
                ),
                mock.patch(
                    "pandrator_manager.components.audiocpp.resolve_auto_compute",
                    return_value=ComputeVariant.VULKAN,
                ),
                mock.patch(
                    "pandrator_manager.components.audiocpp.compute_choices",
                    return_value=[],
                ),
            ):
                inspection = driver.inspect(
                    application.context, definition, desired
                )
                tasks = driver.plan_install(
                    application.context, definition, desired, inspection
                )
            stage = next(task for task in tasks if task.kind == "stage_audio_cpp")
            archive = root / "audio-cpp-runtime.zip"
            _write_audio_cpp_archive(archive, application.context.system, [model_id])
            package = MODEL_PACKAGES[model_id]
            digests = dict(zip(package.files, package.sha256, strict=True))
            execution = OperationTaskContext(
                context=application.context,
                store=application.store,
                registry=application.registry,
                supervisor=None,
                operation=SimpleNamespace(id="device-op"),
                plan=SimpleNamespace(desired={"audio_cpp": desired}),
                prior_results={},
                cancellation=CancellationToken(),
            )

            def install_model(spec):
                argv = list(spec.argv)
                models_root = Path(argv[argv.index("--models-root") + 1])
                for path in package.required_paths(models_root):
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(b"model")
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            with (
                mock.patch(
                    "pandrator_manager.operations.handlers.ArtifactDownloader.download",
                    return_value=archive,
                ),
                mock.patch(
                    "pandrator_manager.operations.handlers.CommandRunner.run",
                    side_effect=install_model,
                ),
                mock.patch(
                    "pandrator_manager.operations.staging_tasks._sha256_file",
                    side_effect=lambda path: digests[path.name],
                ),
                mock.patch(
                    "pandrator_manager.operations.staging_tasks.list_devices",
                    return_value=devices,
                ),
            ):
                result = FilesystemTaskHandler().execute(execution, stage)
                target = Path(result["staged_path"])
                return (
                    result,
                    json.loads(
                        (target / "server.json").read_text(encoding="utf-8")
                    ),
                    json.loads(
                        (target / "install.json").read_text(encoding="utf-8")
                    ),
                )

    def test_a_backend_without_a_device_falls_back_to_the_processor(self):
        result, config, receipt = self._stage_audio_cpp(
            compute=ComputeVariant.AUTO,
            devices={"schema_version": 1, "devices": [{"backend": "cpu", "index": 0}]},
        )
        self.assertEqual("cpu", config["backend"])
        self.assertEqual("cpu", receipt["effective_backend"])
        self.assertEqual("vulkan", receipt["device_changed_from"])
        self.assertEqual("cpu", result["effective_compute"])
        self.assertEqual("vulkan", result["device_changed_from"])

    def test_a_chosen_backend_without_a_device_fails_in_words(self):
        with self.assertRaisesRegex(
            RuntimeError,
            r"audio\.cpp cannot use VULKAN: no VULKAN device was found",
        ):
            self._stage_audio_cpp(
                compute=ComputeVariant.VULKAN,
                devices={
                    "schema_version": 1,
                    "devices": [{"backend": "cpu", "index": 0}],
                },
            )



class ManagerPlanSizeFormattingTests(unittest.TestCase):
    def test_approximate_size_matches_the_manager_page_format(self):
        self.assertEqual("an unknown amount", _approximate_size(0))
        self.assertEqual("0 B of 539 MB", _arrived_size(0, 565_385_439))
        self.assertEqual("6.0 MB", _arrived_size(6 * 1024 * 1024, None))
        self.assertEqual("512 B", _approximate_size(512))
        self.assertEqual("1.5 KB", _approximate_size(1536))
        self.assertEqual("28 GB", _approximate_size(30_448_413_556))
        self.assertEqual("2.5 GB", _approximate_size(5 * 1024**3 // 2))


if __name__ == "__main__":
    unittest.main()
