"""The command-line program on Linux CUDA, refused model names and option updates."""

import json
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

from pandrator_manager.application import create_application
from pandrator_manager.components import audiocpp_server_options
from pandrator_manager.components.audiocpp import (
    ASSETS,
    MODEL_PACKAGES,
    server_config,
    tools_missing,
)
from pandrator_manager.context import CancellationToken
from pandrator_manager.models import (
    ComponentState,
    ComputeVariant,
    DesiredComponentState,
    OperationKind,
)
from pandrator_manager.operations.contracts import OperationTaskContext
from pandrator_manager.operations.handlers import FilesystemTaskHandler
from pandrator_manager.planning import PlannerValidationError

from .test_manager_audiocpp import _write_active_audio_cpp_slot

MODEL = "qwen3_tts_1_7b_base_q8_0"
GLIBC = "pandrator_manager.components.host.host_glibc_version"


@pytest.fixture
def application(tmp_path, monkeypatch):
    monkeypatch.setattr("pandrator_manager.components.audiocpp.compute_choices", lambda *_: [])
    monkeypatch.setattr(GLIBC, lambda: (2, 43))
    app = create_application(tmp_path / "workspace")
    if app.context.system.casefold() != "linux":
        pytest.skip("Linux slots only")
    return app


def _cuda_tasks(app):
    definition = app.registry.definition("audio_cpp")
    driver = app.registry.driver("audio_cpp")
    desired = DesiredComponentState(compute=ComputeVariant.CUDA, options={"models": [MODEL]})
    inspection = driver.inspect(app.context, definition, desired)
    return driver.plan_install(app.context, definition, desired, inspection)


def test_cuda_takes_the_program_from_the_vulkan_archive_and_counts_it(application, monkeypatch):
    stage = _cuda_tasks(application)[0]
    server, tools = stage.inputs["assets"]
    assert server["kind"] == "cuda_binary"
    assert tools["kind"] == "tools"
    assert "vulkan-portable" in tools["filename"]
    assert not stage.inputs["tools_skipped"]

    monkeypatch.setattr(GLIBC, lambda: (2, 36))
    without = _cuda_tasks(application)[0]
    assert [item["kind"] for item in without.inputs["assets"]] == ["cuda_binary"]
    assert without.inputs["tools_skipped"]
    asset = ASSETS[("linux", "x86_64", ComputeVariant.CUDA)][1]
    assert stage.estimated_download_bytes - without.estimated_download_bytes == asset.size_bytes
    assert stage.estimated_disk_bytes - without.estimated_disk_bytes == (
        asset.size_bytes + asset.installed_bytes
    )


def test_old_glibc_gets_a_note_and_keeps_the_servers_floor(application, monkeypatch):
    monkeypatch.setattr(GLIBC, lambda: (2, 36))
    stage = _cuda_tasks(application)[0]
    checks = application.planner.preflight.evaluate(
        desired={"audio_cpp": DesiredComponentState(compute=ComputeVariant.CUDA)},
        tasks=(stage,),
    )
    by_code = {check.code: check for check in checks}
    assert by_code["tools.audio_cpp"].status == "warning"
    assert "Music, voice separation and word timing" in by_code["tools.audio_cpp"].message
    assert by_code["glibc.audio_cpp"].status == "pass"
    assert by_code["glibc.audio_cpp"].details["minimum_glibc"] == "2.35"


def test_staging_keeps_the_tools_apart_from_the_server(application, tmp_path, monkeypatch):
    def prepare_espeak(*_, downloader, **__):
        downloader.on_progress(4_000_000, None)
        return {}

    monkeypatch.setattr("pandrator_manager.operations.staging_tasks.prepare_espeak", prepare_espeak)
    monkeypatch.setattr(
        "pandrator_manager.operations.staging_tasks.espeak_ready", lambda *a, **k: True
    )
    server = tmp_path / "server.zip"
    with zipfile.ZipFile(server, "w") as output:
        output.writestr("audiocpp_server", "cuda server")
        output.writestr("tools/model_manager_v2.py", "cuda tools")
        output.writestr(
            "model_specs/qwen3_tts.json",
            json.dumps({"family": "qwen3_tts", "packages": [{"id": MODEL, "download": {}}]}),
        )
    vulkan = tmp_path / "vulkan.zip"
    with zipfile.ZipFile(vulkan, "w") as output:
        for name in ("audiocpp_server", "audiocpp_cli", "libggml.so.0", "LICENSE"):
            output.writestr(name, f"vulkan {name}")
        output.writestr("tools/model_manager_v2.py", "vulkan tools")
    stage = _cuda_tasks(application)[0]
    plan = application.plan(
        kind=OperationKind.INSTALL,
        desired={
            "audio_cpp": DesiredComponentState(
                compute=ComputeVariant.CPU, options={"models": [MODEL]}
            )
        },
        persist=False,
    )
    reports = []
    execution = OperationTaskContext(
        context=application.context,
        store=application.store,
        registry=application.registry,
        supervisor=None,
        operation=SimpleNamespace(id="tools-test"),
        plan=plan,
        prior_results={},
        cancellation=CancellationToken(),
        report_progress=lambda fraction, detail: reports.append((fraction, detail)),
    )
    package = MODEL_PACKAGES[MODEL]

    def install_model(spec):
        models_root = Path(spec.argv[spec.argv.index("--models-root") + 1])
        for path in package.required_paths(models_root):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"model")

    def acquire(spec, destination, **_):
        return vulkan if "vulkan" in spec.filename else server

    with (
        mock.patch(
            "pandrator_manager.operations.handlers.ArtifactDownloader.download",
            side_effect=acquire,
        ),
        mock.patch(
            "pandrator_manager.operations.handlers.CommandRunner.run", side_effect=install_model
        ),
        mock.patch(
            "pandrator_manager.operations.staging_tasks._sha256_file",
            return_value=package.sha256[0],
        ),
    ):
        result = FilesystemTaskHandler().execute(execution, stage)

    slot = Path(result["staged_path"])
    assert (slot / "audiocpp_server").read_text() == "cuda server"
    assert (slot / "tools" / "model_manager_v2.py").read_text() == "cuda tools"
    assert (slot / "cli" / "audiocpp_cli").read_text() == "vulkan audiocpp_cli"
    assert (slot / "cli" / "audiocpp_cli").stat().st_mode & 0o111
    assert (slot / "cli" / "libggml.so.0").is_file()
    assert (slot / "cli" / "LICENSE").is_file()
    assert not (slot / "cli" / "audiocpp_server").exists()
    receipt = json.loads((slot / "install.json").read_text())
    assert receipt["tools"]["directory"] == "cli"
    assert MODEL in receipt["server_options"]
    assert receipt["server_settings"]["threads"] == 4
    assert not tools_missing(application.context, slot)

    details = [detail for _, detail in reports]
    assert any(detail.startswith("Downloading model 1 of 1: Qwen3") for detail in details)
    assert "Downloading the pronunciation files: 3.8 MB of 9.6 MB" in details
    fractions = [fraction for fraction, _ in reports]
    assert fractions == sorted(fractions)


def test_installed_cuda_slot_without_the_program_needs_an_update(application, monkeypatch):
    active = _write_active_audio_cpp_slot(application.context, {})
    for name in ("audiocpp_server", "tools/model_manager_v2.py", "server.json"):
        path = active / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"models": []}')
    (active / "install.json").write_text(json.dumps({"effective_backend": "cuda"}))
    definition = application.registry.definition("audio_cpp")
    driver = application.registry.driver("audio_cpp")

    inspection = driver.inspect(application.context, definition, None)
    assert inspection.state == ComponentState.PRESENT
    assert any("update is needed" in problem for problem in inspection.problems)

    monkeypatch.setattr(GLIBC, lambda: (2, 36))
    assert not driver.inspect(application.context, definition, None).problems
    monkeypatch.setattr(GLIBC, lambda: (2, 43))
    (active / "cli").mkdir()
    (active / "cli" / "audiocpp_cli").write_text("")
    assert not driver.inspect(application.context, definition, None).problems


def test_refused_model_name_comes_first_with_suggestions(application):
    with pytest.raises(PlannerValidationError) as refusal:
        application.plan(
            kind=OperationKind.INSTALL,
            desired={
                "audio_cpp": DesiredComponentState(
                    compute=ComputeVariant.CPU, options={"models": ["qwen3_tts_1_7b_base_q8"]}
                )
            },
        )
    message = str(refusal.value)
    assert message.startswith(
        "Unknown model: qwen3_tts_1_7b_base_q8. Did you mean qwen3_tts_1_7b_base_q8_0"
    )
    assert "pandrator-manager models" in message
    assert len(message) < 500

    definition = application.registry.definition("audio_cpp")
    with pytest.raises(ValueError, match="^Unknown model: nonsense."):
        application.registry.driver("audio_cpp").resolve(
            application.context,
            definition,
            DesiredComponentState(compute=ComputeVariant.CPU, options={"models": ["nonsense"]}),
        )


def _old_slot(tmp_path, models):
    config = server_config(ComputeVariant.CPU, models)
    for entry in config["models"]:
        entry.pop("session_options", None)
    (tmp_path / "server.json").write_text(json.dumps(config))
    (tmp_path / "install.json").write_text(json.dumps({"effective_backend": "cpu"}))


def test_server_options_keep_what_someone_saves_meanwhile(tmp_path, monkeypatch):
    monkeypatch.setattr(audiocpp_server_options, "espeak_ready", lambda *_: False)
    higgs, path = "higgs_audio_tts_4b_q8_0", tmp_path / "server.json"
    _old_slot(tmp_path, [higgs])
    current = audiocpp_server_options._current_options

    def saved_meanwhile(*arguments):
        config = json.loads(path.read_text())
        if config.get("threads") != 12:
            path.write_text(json.dumps({**config, "threads": 12}))
        return current(*arguments)

    monkeypatch.setattr(audiocpp_server_options, "_current_options", saved_meanwhile)
    assert audiocpp_server_options.sync_server_options(tmp_path, "linux") == [higgs]
    written = json.loads(path.read_text())
    assert written["threads"] == 12 and written["models"][0]["session_options"]


def test_server_options_are_added_without_touching_the_users_own(tmp_path, monkeypatch):
    monkeypatch.setattr(audiocpp_server_options, "espeak_ready", lambda *_: False)
    higgs, drama = "higgs_audio_tts_4b_q8_0", "dramabox_q8_0"
    _old_slot(tmp_path, [higgs, drama])
    config = json.loads((tmp_path / "server.json").read_text())
    config["threads"] = 12
    config["models"][1]["session_options"] = {"dramabox.mem_saver": "false", "mine": "1"}
    (tmp_path / "server.json").write_text(json.dumps(config))

    assert audiocpp_server_options.sync_server_options(tmp_path, "linux") == [higgs]
    written = json.loads((tmp_path / "server.json").read_text())
    assert written["threads"] == 12
    assert written["models"][0]["session_options"] == {
        "higgs_audio_tts.reference_prefill_mode": "exact"
    }
    assert written["models"][1]["session_options"] == {
        "dramabox.mem_saver": "false",
        "mine": "1",
    }
    assert audiocpp_server_options.sync_server_options(tmp_path, "linux") == []

    # A later Manager changes its own value; an untouched one follows.
    monkeypatch.setattr(
        "pandrator_manager.components.audiocpp.FAMILY_SESSION_OPTIONS",
        {
            "higgs_audio_tts": {"higgs_audio_tts.reference_prefill_mode": "full"},
            "dramabox": {"dramabox.mem_saver": "maybe"},
        },
    )
    assert audiocpp_server_options.sync_server_options(tmp_path, "linux") == [higgs]
    written = json.loads((tmp_path / "server.json").read_text())
    assert written["models"][0]["session_options"] == {
        "higgs_audio_tts.reference_prefill_mode": "full"
    }
    assert written["models"][1]["session_options"]["dramabox.mem_saver"] == "false"


def test_a_broken_server_json_does_not_stop_the_service(tmp_path, caplog):
    from pandrator_manager.supervisor.runtime import ProcessSupervisor

    (tmp_path / "server.json").write_text("{not json")
    supervisor = SimpleNamespace(context=SimpleNamespace(system="Linux"))
    spec = SimpleNamespace(service_id="tts.audio_cpp", cwd=str(tmp_path))
    ProcessSupervisor._update_server_options(supervisor, spec)
    assert "server.json" in caplog.text
    assert (tmp_path / "server.json").read_text() == "{not json"


def _slot_with(tmp_path, config, receipt):
    (tmp_path / "server.json").write_text(json.dumps(config))
    (tmp_path / "install.json").write_text(json.dumps(receipt))


def test_another_choice_of_models_keeps_what_the_user_changed(tmp_path):
    higgs, dots = "higgs_audio_tts_4b_q8_0", "dramabox_q8_0"
    old = server_config(ComputeVariant.CPU, [higgs, dots])
    old["models"][0]["session_options"]["written_by_an_older_manager"] = "1"
    receipt = {
        "server_options": audiocpp_server_options.written_options(old["models"]),
        "server_settings": {**audiocpp_server_options.written_settings(old), "ui": True},
    }
    old.update(threads=12, ui=True, port=9000, device=1)
    old["models"][0]["session_options"]["mine"] = "2"
    old["models"][1]["session_options"]["dramabox.mem_saver"] = "false"
    old["models"][1]["path"] = "elsewhere.gguf"
    _slot_with(tmp_path, old, receipt)

    config = server_config(ComputeVariant.CPU, [higgs, dots, MODEL])
    fresh = json.loads(json.dumps(config))
    audiocpp_server_options.keep_user_settings(config, tmp_path, "linux")
    assert (config["threads"], config["device"]) == (12, 1)
    # Its own port and an old default of the Manager do not come along.
    assert (config["port"], config["ui"]) == (fresh["port"], False)
    assert config["models"][0]["session_options"] == {
        **fresh["models"][0]["session_options"],
        "mine": "2",
    }
    assert config["models"][1]["session_options"]["dramabox.mem_saver"] == "false"
    assert config["models"][1]["path"] == fresh["models"][1]["path"]
    assert config["models"][2] == fresh["models"][2]

    # The number of a graphics card means nothing to another backend.
    config = server_config(ComputeVariant.VULKAN, [higgs])
    audiocpp_server_options.keep_user_settings(config, tmp_path, "linux")
    assert (config["threads"], config["device"]) == (12, 0)


def test_an_installation_without_notes_keeps_only_what_the_manager_cannot_have_written(
    tmp_path, monkeypatch
):
    drama = "fish_drama3_q4_experts_q8_backbone"
    old = server_config(ComputeVariant.CUDA, [drama], drama3_memory="disk")
    old["models"][0]["session_options"]["mine"] = "1"
    _slot_with(tmp_path, old, {"effective_backend": "cuda"})
    config = server_config(ComputeVariant.CUDA, [drama])
    expected = {**config["models"][0].get("session_options", {}), "mine": "1"}
    audiocpp_server_options.keep_user_settings(config, tmp_path, "linux")
    assert config["models"][0]["session_options"] == expected

    # A start in between notes the options as the Manager's, not as the user's.
    monkeypatch.setattr(audiocpp_server_options, "espeak_ready", lambda *_: False)
    assert audiocpp_server_options.sync_server_options(tmp_path, "linux") == []
    noted = json.loads((tmp_path / "install.json").read_text())["server_options"][drama]
    disk = server_config(ComputeVariant.CUDA, [drama], drama3_memory="disk")["models"][0]
    assert noted["session_options"] == disk["session_options"]
    config = server_config(ComputeVariant.CUDA, [drama])
    audiocpp_server_options.keep_user_settings(config, tmp_path, "linux")
    assert config["models"][0]["session_options"] == expected

    (tmp_path / "server.json").write_text("not json")
    fresh = json.loads(json.dumps(config))
    audiocpp_server_options.keep_user_settings(config, tmp_path, "linux")
    assert config == fresh


def test_a_saved_choice_survives_a_model_that_is_no_longer_offered(application):
    longcat = "longcat_audiodit2_nar_3_5b_dmdr"
    saved = {
        "audio_cpp": DesiredComponentState(
            compute=ComputeVariant.CPU,
            options={"models": [f"{longcat}_f16", "chotu_tts_v0_3_f32", MODEL]},
        )
    }

    def models(options, persisted=saved):
        plan = application.planner.create_plan(
            kind=OperationKind.INSTALL,
            desired={
                "audio_cpp": DesiredComponentState(compute=ComputeVariant.CPU, options=options)
            },
            expected_revision=1,
            actual_revision=1,
            persisted_desired=persisted,
        )
        return plan.desired["audio_cpp"].options["models"]

    assert models({"add_models": ["supertonic_3_q8_0"]}) == [
        f"{longcat}_q8_0",
        MODEL,
        "supertonic_3_q8_0",
    ]
    assert models(saved["audio_cpp"].options) == [f"{longcat}_q8_0", MODEL]
    with pytest.raises(PlannerValidationError, match="IDs are invalid"):
        models({"models": [f"{longcat}_f16", {}]})
    # Asked for by name, it is refused.
    with pytest.raises(PlannerValidationError, match="Unknown model"):
        models({"models": [f"{longcat}_f16"]}, None)
