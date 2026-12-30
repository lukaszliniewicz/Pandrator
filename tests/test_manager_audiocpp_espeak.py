"""audio.cpp gets its own eSpeak NG, which Windows never has."""

from __future__ import annotations

import hashlib
import json
import shutil
import zipfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

from pandrator_manager.application import create_application
from pandrator_manager.artifacts.download import ArtifactSpec
from pandrator_manager.components import audiocpp_espeak as espeak
from pandrator_manager.components.audiocpp import MODEL_PACKAGES
from pandrator_manager.context import CancellationToken
from pandrator_manager.models import ComputeVariant, DesiredComponentState, OperationKind
from pandrator_manager.operations.contracts import OperationTaskContext
from pandrator_manager.operations.handlers import FilesystemTaskHandler

DATA = {"phontab": b"phonemes", "voices/!v/anika": b"voice", "en_dict": b"dictionary"}


def _digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


@pytest.fixture(params=["linux", "windows"])
def system(request) -> str:
    return request.param


@pytest.fixture
def downloader(tmp_path, monkeypatch, system):
    """A small wheel laid out as the pinned ones are."""
    library = b"native library for " + system.encode()
    pinned = espeak.ESPEAK_ASSETS[system]
    wheel = tmp_path / "espeak.whl"
    with zipfile.ZipFile(wheel, "w") as output:
        output.writestr("espeakng_loader/__init__.py", "not used")
        output.writestr(pinned.member, library)
        for name, content in DATA.items():
            output.writestr("espeakng_loader/espeak-ng-data/" + name, content)
    data = hashlib.sha256()
    for name in sorted("espeakng_loader/espeak-ng-data/" + name for name in DATA):
        data.update(
            name.encode() + b"\0" + DATA[name.removeprefix("espeakng_loader/espeak-ng-data/")]
        )
    monkeypatch.setattr(espeak, "DATA_SHA256", data.hexdigest())
    monkeypatch.setitem(
        espeak.ESPEAK_ASSETS,
        system,
        espeak.EspeakAsset(
            ArtifactSpec(
                "https://example.test/espeak.whl",
                _digest(wheel.read_bytes()),
                filename="espeak.whl",
            ),
            pinned.member,
            _digest(library),
            pinned.filename,
        ),
    )

    def acquire(_spec, destination: Path) -> Path:
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(wheel, destination)
        return destination

    return mock.Mock(download=mock.Mock(side_effect=acquire))


def _prepare(slot: Path, system: str, downloader) -> dict[str, str]:
    return espeak.prepare_espeak(
        slot,
        system=system,
        cache_root=slot.parent / "cache",
        downloader=downloader,
        check_cancelled=lambda: None,
    )


def test_the_slot_gets_the_library_its_data_and_its_notice(tmp_path, system, downloader):
    slot = tmp_path / "slot"
    recipe = _prepare(slot, system, downloader)

    support = slot / "espeak-ng"
    assert recipe["version"] == "1.52.0"
    assert (support / espeak.ESPEAK_ASSETS[system].filename).is_file()
    assert (support / "espeak-ng-data" / "voices" / "!v" / "anika").read_bytes() == b"voice"
    assert "GNU General Public License" in (support / "NOTICE.txt").read_text(encoding="utf-8")
    assert not list(support.rglob("__init__.py"))
    assert espeak.espeak_ready(slot, system)


@pytest.mark.parametrize("damaged", ["library", "data", "missing", "nothing"])
def test_a_damaged_copy_is_not_reused(tmp_path, system, downloader, damaged):
    slot = tmp_path / "slot"
    if damaged != "nothing":
        _prepare(slot, system, downloader)
        support = slot / "espeak-ng"
        if damaged == "library":
            (support / espeak.ESPEAK_ASSETS[system].filename).write_bytes(b"another library")
        elif damaged == "data":
            (support / "espeak-ng-data" / "phontab").write_bytes(b"cut")
        else:
            (support / "espeak-ng-data" / "en_dict").unlink()
    assert not espeak.espeak_ready(slot, system)


def test_an_unexpected_library_stops_the_installation(tmp_path, system, downloader, monkeypatch):
    monkeypatch.setattr(espeak, "DATA_SHA256", "0" * 64)
    with pytest.raises(ValueError, match="failed SHA-256"):
        _prepare(tmp_path / "slot", system, downloader)


def test_no_path_depends_on_where_the_slot_is(tmp_path, downloader, system):
    # Both tried with the real 0.9.9 server on 25 December 2026: eSpeak cannot
    # open C:\Users\Łukasz\... on Windows, nor more than 160 bytes on Linux.
    # The server's working folder is the slot.
    slot = tmp_path / "Łukasz Ωж"
    _prepare(slot, system, downloader)
    environment = espeak.espeak_environment(slot, system)
    options = espeak.espeak_session_options("sanotts", system)
    for value in (*environment.values(), *options.values()):
        relative = value.removeprefix("/proc/self/cwd/")
        assert not Path(relative).is_absolute() and value.isascii() and len(value) < 60
        assert (slot / relative).exists()
    # audio.cpp makes a relative data path absolute.
    assert ("ESPEAK_DATA_PATH" in environment) == (system == "windows")
    data = [environment.get("AUDIOCPP_ESPEAK_DATA"), options.get("sanotts.espeak_data_path")]
    expected = None if system == "windows" else "/proc/self/cwd/espeak-ng/espeak-ng-data"
    assert data == [expected, expected]


def test_a_slot_from_an_older_manager_keeps_its_environment(tmp_path, system):
    assert espeak.espeak_environment(tmp_path, system) == {}


def test_only_models_that_ignore_the_environment_get_options(system):
    assert espeak.espeak_session_options("kokoro_tts", system) == {}
    assert espeak.espeak_session_options("qwen3_tts", system) == {}
    assert "zipvoice.espeak_library_path" in espeak.espeak_session_options("zipvoice", system)


def test_installing_audio_cpp_brings_espeak_and_tells_the_server(
    tmp_path, system, downloader, monkeypatch
):
    monkeypatch.setattr("pandrator_manager.components.host.host_glibc_version", lambda: (2, 43))
    app = create_application(tmp_path / "workspace")
    if app.context.system.casefold() != system:
        pytest.skip("staging runs for the system it is on")
    packages = [MODEL_PACKAGES["sanotts_de_orig"], MODEL_PACKAGES["kokoro_82m_q8_0"]]
    packages = [replace(item, sha256=(_digest(b"model"),) * len(item.sha256)) for item in packages]
    for package in packages:
        monkeypatch.setitem(MODEL_PACKAGES, package.id, package)
    desired = DesiredComponentState(
        compute=ComputeVariant.CPU, options={"models": [package.id for package in packages]}
    )
    plan = app.plan(kind=OperationKind.INSTALL, desired={"audio_cpp": desired}, persist=False)
    stage = next(task for task in plan.tasks if task.kind == "stage_audio_cpp")
    archive = tmp_path / "runtime.zip"
    with zipfile.ZipFile(archive, "w") as output:
        output.writestr(
            "audiocpp_server.exe" if system == "windows" else "audiocpp_server", "server"
        )
        output.writestr("tools/model_manager_v2.py", "installer")
        for package in packages:
            output.writestr(
                f"model_specs/{package.family}.json",
                json.dumps({"packages": [{"id": package.id, "download": {}}]}),
            )
    execution = OperationTaskContext(
        context=app.context,
        store=app.store,
        registry=app.registry,
        supervisor=None,
        operation=SimpleNamespace(id="espeak-test"),
        plan=plan,
        prior_results={},
        cancellation=CancellationToken(),
    )

    def acquire(spec, destination, **_):
        espeak_wheel = spec == espeak.ESPEAK_ASSETS[system].artifact
        return downloader.download(spec, destination) if espeak_wheel else archive

    def install_model(spec):
        argv = list(spec.argv)
        for path in MODEL_PACKAGES[argv[3]].required_paths(
            Path(argv[argv.index("--models-root") + 1])
        ):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"model")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    handler = FilesystemTaskHandler()
    staging = "pandrator_manager.operations.staging_tasks."
    with (
        mock.patch(staging + "ArtifactDownloader.download", side_effect=acquire),
        mock.patch(staging + "CommandRunner.run", side_effect=install_model),
    ):
        slot = Path(handler.execute(execution, stage)["staged_path"])
        models = {
            entry["id"]: entry
            for entry in json.loads((slot / "server.json").read_text(encoding="utf-8"))["models"]
        }
        assert (
            models["sanotts_de_orig"]["session_options"].items()
            >= espeak.espeak_session_options("sanotts", system).items()
        )
        assert "session_options" not in models["kokoro_82m_q8_0"]
        assert (
            json.loads((slot / "install.json").read_text(encoding="utf-8"))["espeak_ng"]["version"]
            == "1.52.0"
        )
        assert handler.execute(execution, stage)["reused"] is True
        (slot / "espeak-ng" / "espeak-ng-data" / "phontab").unlink()
        assert handler.execute(execution, stage)["reused"] is False
        assert espeak.espeak_ready(slot, system)
