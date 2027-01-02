"""Pinned audio.cpp runtime assets and model package metadata."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..audio_cpp_inventory import load_audio_cpp_packages
from ..audio_cpp_packages import (
    AUDIO_CPP_MODEL_REPOSITORY as AUDIO_CPP_MODEL_REPOSITORY,
)
from ..audio_cpp_packages import (
    AUDIO_CPP_MODEL_REVISION as AUDIO_CPP_MODEL_REVISION,
)
from ..audio_cpp_packages import (
    AudioCppModelPackage as AudioCppModelPackage,
)
from ..context import ManagerContext
from ..desktop import host_process_environment
from ..models import ComputeVariant
from ..sizes import unpacked_archive_bytes
from .host import (
    compute_choices,
    host_meets_glibc,
    normalized_architecture,
    resolve_auto_compute,
)

AUDIO_CPP_VERSION = "0.9.9"
AUDIO_CPP_RELEASE_BASE = (
    f"https://github.com/0xShug0/audio.cpp/releases/download/v{AUDIO_CPP_VERSION}"
)
AUDIO_CPP_MAX_REQUEST_BODY_BYTES = 8 * 1024 * 1024
AUDIO_CPP_PORT = 8060
# Soprano only exposes its splitter size at session creation. Pandrator's
# narration UI caps authored segments at 8192 characters; allow compiled text
# and normalization to grow without a second native sentence-splitting pass.
AUDIO_CPP_SINGLE_SEGMENT_SESSION_CHARACTERS = 65536
TOOLS_KIND = "tools"
# The folder of a slot that holds the command-line program from the tools archive.
TOOLS_DIRECTORY = "cli"
# Session options every installed model of a family is given. Both values are
# still being measured on real hardware; keep this table small and say why.
FAMILY_SESSION_OPTIONS: dict[str, dict[str, str]] = {
    # DramaBox used 23.2 GB of a 24 GB card and then failed for want of more;
    # this releases each part's memory after its step.
    "dramabox": {"dramabox.mem_saver": "true"},
    # With a copied voice Higgs could reach its step limit on every attempt at
    # one passage; upstream names this setting for that fault.
    "higgs_audio_tts": {"higgs_audio_tts.reference_prefill_mode": "exact"},
}


@dataclass(frozen=True, slots=True)
class AudioCppAsset:
    """One digest-verified native runtime archive."""

    name: str
    sha256: str
    runtime_variant: ComputeVariant
    # "tools" is a second archive of which only the command-line program and its
    # libraries are taken, into their own folder inside the slot.
    kind: str = "runtime"
    release_base: str = AUDIO_CPP_RELEASE_BASE
    # Some platforms intentionally retain a separately pinned older runtime.
    # Never label that archive with the newest global catalogue version.
    version: str = AUDIO_CPP_VERSION
    # Oldest glibc a Linux archive runs against. None for non-Linux archives.
    minimum_glibc: str | None = None
    # Published download size; for estimates and progress, not verification.
    size_bytes: int = 0
    # Bytes this archive adds to the slot when only part of it is installed.
    installed_bytes: int = 0

    @property
    def url(self) -> str:
        return f"{self.release_base}/{self.name}"

    @property
    def unpacked_bytes(self) -> int:
        return unpacked_archive_bytes(self.size_bytes, self.installed_bytes)


MANUAL_MODEL_IDS = (
    "qwen3_tts_1_7b_base_q8_0",
    "qwen3_tts_1_7b_customvoice_q8_0",
    "qwen3_tts_1_7b_voicedesign_q8_0",
    "fish_audio_s2_pro_q8_0",
    "voxcpm2_q8_0",
    "magpie_tts_q8_0",
    "chatterbox_q8_0",
    "omnivoice_q8_0",
    "pocket_tts_english_q8_0",
    "fireredtts3_base_q8_0",
    "breeze_tts_2_q8_0",
    "qwen3_tts_0_6b_base_q8_0",
    "chatterbox_turbo_q8_0",
    "supertonic_3_q8_0",
    "fireredtts3_instruct_q8_0",
)


MODEL_PACKAGES: dict[str, AudioCppModelPackage] = {
    "qwen3_tts_1_7b_base_q8_0": AudioCppModelPackage(
        id="qwen3_tts_1_7b_base_q8_0",
        family="qwen3_tts",
        target_directory="Qwen3-TTS-12Hz-1.7B-Base-GGUF",
        files=("qwen3-tts-12hz-1.7b-base-q8_0_v2.gguf",),
        sha256=("b55e06c7890d43c208d15aed8b4ed3f18215f295e47d5960e061b15bff338ab0",),
        task="tts",
    ),
    "qwen3_tts_1_7b_customvoice_q8_0": AudioCppModelPackage(
        id="qwen3_tts_1_7b_customvoice_q8_0",
        family="qwen3_tts",
        target_directory="Qwen3-TTS-12Hz-1.7B-CustomVoice-GGUF",
        files=("qwen3-tts-12hz-1.7b-customvoice-q8_0.gguf",),
        sha256=("3cfaac8e9f13554f6daea3c5e0c53fede71ef5500cbaae7445e5fc3a5bb12e72",),
        task="tts",
    ),
    "qwen3_tts_1_7b_voicedesign_q8_0": AudioCppModelPackage(
        id="qwen3_tts_1_7b_voicedesign_q8_0",
        family="qwen3_tts",
        target_directory="Qwen3-TTS-12Hz-1.7B-VoiceDesign-GGUF",
        files=("qwen3-tts-12hz-1.7b-voicedesign-q8_0.gguf",),
        sha256=("1bcef9a8c021072fca40e00498e00af9091fbe6d3ae4f87567cfee885d6c7554",),
        task="vdes",
    ),
    "fish_audio_s2_pro_q8_0": AudioCppModelPackage(
        id="fish_audio_s2_pro_q8_0",
        family="fish_audio",
        target_directory="Fish-Audio-S2-Pro-GGUF",
        files=("fish-audio-s2-pro-q8_0.gguf",),
        sha256=("4ffc169447b7a26df8bf49e8637adb4000bfa763a22c018b6c03968564259d0b",),
        task="tts",
    ),
    "voxcpm2_q8_0": AudioCppModelPackage(
        id="voxcpm2_q8_0",
        family="voxcpm2",
        target_directory="VoxCPM2-GGUF",
        files=("voxcpm2-q8_0.gguf",),
        sha256=("c8e01ab4416011e12a28f24ede298a1aa5ce64b43f8e8aaad53b1e2fe7c96432",),
        task="tts",
    ),
    "magpie_tts_q8_0": AudioCppModelPackage(
        id="magpie_tts_q8_0",
        family="magpie_tts",
        target_directory="MagpieTTS-Multilingual-357M-GGUF",
        files=("magpie-tts-multilingual-357m-q8_0.gguf",),
        sha256=("c762503a80f9af75db33379763b923c5c8a00ca79374e1e0d4051e6d68151377",),
        task="tts",
    ),
    "chatterbox_q8_0": AudioCppModelPackage(
        id="chatterbox_q8_0",
        family="chatterbox",
        target_directory="Chatterbox-GGUF",
        files=("chatterbox-q8_0.gguf",),
        sha256=("d586dd1aa59613cab8046176fb7ca5ba191c02a9b10ffa5b0d892ed22b470656",),
        task="clon",
    ),
    "omnivoice_q8_0": AudioCppModelPackage(
        id="omnivoice_q8_0",
        family="omnivoice",
        target_directory="OmniVoice-GGUF",
        files=("omnivoice-q8_0.gguf",),
        sha256=("2f4be637278043c6842de5b85d681532030e9eb6ffe0f8b0e320f68238e3da8b",),
        task="tts",
    ),
    "pocket_tts_english_q8_0": AudioCppModelPackage(
        id="pocket_tts_english_q8_0",
        family="pocket_tts",
        target_directory="PocketTTS-GGUF/english",
        files=("pocket-tts-english-q8_0.gguf", "embeddings/alba.safetensors"),
        sha256=(
            "0315406421d515d9ffbde49ed998832ff2962562ef8abde440c85fa0a27d8b2a",
            "69c32db63ca56843d994f81f343f62e0bf2d73f7e4c9bc73e44bb1110b1d8845",
        ),
        task="tts",
        load_options={"language": "english"},
        session_options={"language": "english"},
    ),
    "fireredtts3_base_q8_0": AudioCppModelPackage(
        id="fireredtts3_base_q8_0",
        family="fireredtts3",
        target_directory="FireRedTTS3-Base-GGUF",
        files=("fireredtts3-base-q8_0.gguf",),
        sha256=("68acd5bce0d87a53bb5b88255c65e19df4cbc6017b4bab0824e96f1e2351c3a7",),
        task="clon",
    ),
    "breeze_tts_2_q8_0": AudioCppModelPackage(
        id="breeze_tts_2_q8_0",
        family="breeze_tts",
        target_directory="Breeze-TTS-2-GGUF",
        files=("breeze-tts-2-q8_0.gguf",),
        sha256=("0de52d61560f9f6b2dfeca79f9100f8fce0c2b17c52ec30622e23e150df1ad88",),
        task="tts",
    ),
    "qwen3_tts_0_6b_base_q8_0": AudioCppModelPackage(
        id="qwen3_tts_0_6b_base_q8_0",
        family="qwen3_tts",
        target_directory="Qwen3-TTS-12Hz-0.6B-Base-GGUF",
        files=("qwen3-tts-12hz-0.6b-base-q8_0.gguf",),
        sha256=("771420bd20ff5f35407b4fa9cf9c5461e153800d3d772ef51c9febc0a520855d",),
        task="clon",
    ),
    "chatterbox_turbo_q8_0": AudioCppModelPackage(
        id="chatterbox_turbo_q8_0",
        family="chatterbox_turbo",
        target_directory="Chatterbox-Turbo-GGUF",
        files=("chatterbox-turbo-q8_0.gguf",),
        sha256=("6eed51ff0b2993fec67db6211dca92de5819d83ac50513ba7c065c467eb75910",),
        task="tts",
    ),
    "supertonic_3_q8_0": AudioCppModelPackage(
        id="supertonic_3_q8_0",
        family="supertonic",
        target_directory="Supertonic-3-GGUF",
        files=("supertonic-3-q8_0.gguf",),
        # The September file was not quantised (454 MB); this one is, and only
        # 0.9.9 reads it. Everything else above keeps its weights: upstream has
        # refreshed no more than the specification stored inside those files.
        sha256=("9afe45ae82a5ffa0a4f0ec4d375ad280a7a2c126e8e1d0699d90514eabc7b918",),
        task="tts",
        revision="b0cc520b36ebcf0434a97184224a670677379895",
    ),
    "fireredtts3_instruct_q8_0": AudioCppModelPackage(
        id="fireredtts3_instruct_q8_0",
        family="fireredtts3",
        target_directory="FireRedTTS3-Instruct-GGUF",
        files=("fireredtts3-instruct-q8_0.gguf",),
        sha256=("04cd0ff6624bbfdc6b39e2dd1a0068f9e9769d1c217bf7343e28f3415eb2859e",),
        task="tts",
    ),
}


_INVENTORY_PACKAGES = load_audio_cpp_packages()

for _package in _INVENTORY_PACKAGES:
    if _package.id not in MODEL_PACKAGES:
        MODEL_PACKAGES[_package.id] = _package

SUPPORTED_MODEL_IDS = MANUAL_MODEL_IDS + tuple(
    package.id
    for package in _INVENTORY_PACKAGES
    if package.role == "model" and package.id not in MANUAL_MODEL_IDS
)

# Public alias matching the naming used by the other native driver.
# Digests: upstream v0.9.9 release assets, published 2026-12-21 from commit
# 488cdc6f4b2e16ce01f000c5d93e717e70c0ff76. Portable CPU
# and Vulkan builds avoid the release runner's CPU instruction set. Windows CUDA
# stays on the 12.4 binary/runtime pair for driver compatibility.
ASSETS: dict[tuple[str, str, ComputeVariant], tuple[AudioCppAsset, ...]] = {
    ("linux", "x86_64", ComputeVariant.CPU): (
        AudioCppAsset(
            "audio-v0.9.9-bin-ubuntu-x64-cpu-portable.tar.gz",
            "a5bd44b4b24f59fd2ad04f9ae9910c53ed6212cfda90ccdf045bad4fc2ad388f",
            ComputeVariant.CPU,
            minimum_glibc="2.38",
            size_bytes=81_688_095,
        ),
    ),
    ("linux", "x86_64", ComputeVariant.VULKAN): (
        AudioCppAsset(
            "audio-v0.9.9-bin-ubuntu-x64-vulkan-portable.tar.gz",
            "6c01ed5f6a6a6add1d15978ed91f4e229f0f10bbaa7f4a7eb1dd98f7ad8a4564",
            ComputeVariant.VULKAN,
            minimum_glibc="2.38",
            size_bytes=95_517_504,
            installed_bytes=249_133_077,
        ),
    ),
    # Best-effort Linux CUDA: upstream publishes only the
    # cuda12.8-colab-tagged server binary. Its optional cudart archive is not
    # installed here; it needs a compatible CUDA 12 runtime/driver plus NCCL 2 and has not
    # been tested on local NVIDIA hardware. Staging fails closed when the
    # archive layout differs from the expected archive-root files.
    ("linux", "x86_64", ComputeVariant.CUDA): (
        AudioCppAsset(
            "audio-v0.9.9-bin-ubuntu-x64-cuda12.8-colab.tar.gz",
            "75d16b23bbfa6deca87ce5c9ca3933cf97831f0bbd7b6ea8738feb8b5e078312",
            ComputeVariant.CUDA,
            kind="cuda_binary",
            minimum_glibc="2.35",
            size_bytes=238_870_287,
        ),
        # The CUDA archive holds only the server. The command-line program that
        # music, voice separation and word timing use comes from the portable
        # Vulkan build (it can also run on the processor). It needs a newer C
        # library than the server, so older systems do without it.
        AudioCppAsset(
            "audio-v0.9.9-bin-ubuntu-x64-vulkan-portable.tar.gz",
            "6c01ed5f6a6a6add1d15978ed91f4e229f0f10bbaa7f4a7eb1dd98f7ad8a4564",
            ComputeVariant.CUDA,
            kind=TOOLS_KIND,
            minimum_glibc="2.38",
            size_bytes=95_517_504,
            installed_bytes=137_428_288,
        ),
    ),
    ("windows", "x86_64", ComputeVariant.CPU): (
        AudioCppAsset(
            "audio-v0.9.9-bin-windows-x64-cpu-portable.zip",
            "ff5bd6f59d5ab11b765f0b1253df74da63b4edf153845d68064ddfa2decc410f",
            ComputeVariant.CPU,
            size_bytes=42_075_187,
        ),
    ),
    ("windows", "x86_64", ComputeVariant.VULKAN): (
        AudioCppAsset(
            "audio-v0.9.9-bin-windows-x64-vulkan-portable.zip",
            "99e8a05111441e504b9c3df7a4f8c4a3d79abc3fd2c4ea14e50d09e11718295f",
            ComputeVariant.VULKAN,
            size_bytes=59_411_087,
        ),
    ),
    ("windows", "x86_64", ComputeVariant.CUDA): (
        AudioCppAsset(
            "audio-v0.9.9-bin-windows-x64-cuda12.4.zip",
            "76410953f6097e766d4d2c7898839da9de444da4ce47e0853f9caeca9c512645",
            ComputeVariant.CUDA,
            kind="cuda_binary",
            size_bytes=479_185_945,
        ),
        AudioCppAsset(
            "audio-v0.9.9-cudart-windows-x64-cuda12.4.zip",
            "e395a4bbbb25222abc8af420d5cc29f8dedd0795a23ee3bd675c737572338dc4",
            ComputeVariant.CUDA,
            kind="cuda_runtime",
            size_bytes=607_273_675,
        ),
    ),
}


# Long enough for a device probe on a slow graphics driver, short enough not
# to hold an installation.
DEVICE_LIST_TIMEOUT_SECONDS = 30.0


def list_devices(
    executable: Path,
    cwd: Path,
    environment: Mapping[str, str] | None = None,
    *,
    timeout: float = DEVICE_LIST_TIMEOUT_SECONDS,
) -> dict[str, Any] | None:
    """Ask audio.cpp which backend devices this computer offers.

    Returns None when the probe could not run or gave no usable answer, so a
    caller can leave the usual start-time check to report the failure.
    """

    try:
        completed = subprocess.run(
            [str(executable), "--list-devices", "--json"],
            cwd=str(cwd),
            env=host_process_environment(environment),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=timeout,
            check=False,
            shell=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if completed.returncode != 0:
        return None
    text = (completed.stdout or "").strip()
    payload: object = None
    try:
        payload = json.loads(text)
    except ValueError:
        for line in reversed(text.splitlines()):
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                payload = json.loads(line)
            except ValueError:
                continue
            break
    return payload if isinstance(payload, dict) else None


def backend_has_device(payload: Mapping[str, Any] | None, backend: str) -> bool:
    if not isinstance(payload, Mapping):
        return False
    devices = payload.get("devices")
    if not isinstance(devices, list):
        return False
    wanted = str(backend or "").strip().casefold()
    return any(
        isinstance(item, Mapping) and str(item.get("backend") or "").strip().casefold() == wanted
        for item in devices
    )


def model_package(package_id: str) -> AudioCppModelPackage:
    try:
        return MODEL_PACKAGES[package_id]
    except KeyError:
        raise ValueError(f"audio.cpp does not support model package {package_id!r}.") from None


# Components a model family cannot run without, each with the session option
# that points the server at it. They are installed with the model and leave
# with it. MioTTS decodes through MioCodec: the default path in its GGUF is
# the converter's scratch folder, and a 0.9.6 server reads only the
# family-prefixed option (the plain spelling is ignored).
MODEL_COMPONENTS: dict[str, tuple[tuple[str, str], ...]] = {
    "miotts": (("miocodec_q8_0", "miotts.codec_model_path"),),
}


def component_packages(model_ids: Iterable[str]) -> tuple[AudioCppModelPackage, ...]:
    """Return the components the given model packages need, each once."""

    found: dict[str, AudioCppModelPackage] = {}
    for model_id in model_ids:
        for component_id, _option in MODEL_COMPONENTS.get(model_package(model_id).family, ()):
            found.setdefault(component_id, model_package(component_id))
    return tuple(found.values())


def component_download_bytes(component_id: str) -> int:
    """Return a component's download size from the pinned inventory, if known."""

    try:
        from ..audio_cpp_inventory import inventory
    except ImportError:
        return 0
    for row in inventory().get("packages", []):
        if isinstance(row, dict) and row.get("id") == component_id:
            files = row.get("weight_manifest", {}).get("files", [])
            return sum(int(item.get("size") or 0) for item in files if isinstance(item, dict))
    return 0


def _platform_error(system: str, architecture: str, compute: ComputeVariant) -> ValueError:
    return ValueError(
        f"audio.cpp has no pinned v{AUDIO_CPP_VERSION} runtime artifact for "
        f"{system}/{architecture}/{compute.value}; supported targets are "
        "Windows and Linux x86_64 with CPU, Vulkan, or CUDA."
    )


def resolve_assets(
    context: ManagerContext,
    requested: ComputeVariant,
    definition,
) -> tuple[tuple[AudioCppAsset, ...], ComputeVariant]:
    """Resolve AUTO using host policy and fail closed for unpinned targets."""

    system = context.system.strip().lower()
    architecture = normalized_architecture(context.architecture)
    effective = (
        resolve_auto_compute(context, definition) if requested == ComputeVariant.AUTO else requested
    )
    assets = ASSETS.get((system, architecture, effective))
    if assets is None:
        raise _platform_error(system, architecture, effective)
    availability = {item["value"]: item for item in compute_choices(context, definition)}
    selected = availability.get(effective.value)
    if selected is not None and not selected["available"]:
        raise ValueError(f"audio.cpp cannot use {effective.value.upper()}: {selected['reason']}")
    return assets, effective


def host_runs_tools(asset: AudioCppAsset) -> bool:
    """Whether this computer's C library is new enough for the tools archive."""

    return host_meets_glibc(asset.minimum_glibc)


def tools_missing(context: ManagerContext, active: Path) -> bool:
    """Whether an installed slot lacks the command-line program it could have."""

    if context.system.strip().lower() != "linux":
        return False
    try:
        receipt = json.loads((active / "install.json").read_text(encoding="utf-8"))
        compute = ComputeVariant(receipt["effective_backend"])
    except (OSError, ValueError, KeyError, TypeError):
        return False
    key = ("linux", normalized_architecture(context.architecture), compute)
    tools = [asset for asset in ASSETS.get(key, ()) if asset.kind == TOOLS_KIND]
    if not tools or not all(host_runs_tools(asset) for asset in tools):
        return False
    return not any(
        (folder / "audiocpp_cli").is_file() for folder in (active, active / TOOLS_DIRECTORY)
    )


def source_markers_for(system: str) -> tuple[str, ...]:
    """Return platform-specific marker paths used by inspection and verify."""

    suffix = ".exe" if str(system).strip().lower() == "windows" else ""
    return (f"audiocpp_server{suffix}", "tools/model_manager_v2.py", "server.json")


def server_config(
    backend: ComputeVariant | str,
    model_ids: tuple[str, ...] | list[str],
    *,
    drama3_memory: str = "native",
) -> dict:
    """Build the locked-down local audio.cpp server configuration."""

    if not isinstance(drama3_memory, str) or drama3_memory not in {"native", "disk"}:
        raise ValueError("audio.cpp drama3_memory must be 'native' or 'disk'.")
    selected = tuple(model_ids)
    if not selected:
        raise ValueError("audio.cpp requires at least one model package.")
    if len(selected) != len(set(selected)):
        raise ValueError("audio.cpp model packages must be unique.")
    selected_backend = str(backend.value if isinstance(backend, ComputeVariant) else backend)
    if selected_backend not in {"cpu", "vulkan", "cuda"}:
        raise ValueError(f"audio.cpp does not support backend {selected_backend!r}.")
    if "minimax_h3_q4_k_int8_dit" in selected and selected_backend != "cuda":
        raise ValueError("MiniMax-H3 int8-DiT requires the CUDA backend.")
    models: list[dict] = []
    for package_id in selected:
        package = model_package(package_id)
        if package.role == "component":
            raise ValueError(f"audio.cpp package {package_id!r} is a component, not a model.")
        entry: dict[str, object] = {
            "id": package.id,
            "family": package.family,
            "path": package.config_path,
            "task": package.task,
            "mode": package.mode,
        }
        if package.load_options:
            entry["load_options"] = dict(package.load_options)
        session_options: dict[str, object] = dict(package.session_options or {})
        session_options.update(FAMILY_SESSION_OPTIONS.get(package.family, {}))
        if package.family == "fish_drama3" and drama3_memory == "disk":
            session_options.update(
                {
                    "fish_drama3.disk_experts": True,
                    "fish_drama3.expert_cache_size": 8,
                    "fish_drama3.cpu_expert_layers": 0,
                }
            )
        for component_id, option in MODEL_COMPONENTS.get(package.family, ()):
            session_options[option] = model_package(component_id).config_path
        if session_options:
            entry["session_options"] = session_options
        if package.family == "soprano_tts":
            entry["session_options"] = {
                **dict(package.session_options or {}),
                "text_chunk_size": AUDIO_CPP_SINGLE_SEGMENT_SESSION_CHARACTERS,
            }
        models.append(entry)
    return {
        "host": "127.0.0.1",
        "port": AUDIO_CPP_PORT,
        "backend": selected_backend,
        "device": 0,
        "threads": 4,
        "ui": False,
        "ui_management": False,
        "lazy_load": True,
        "max_loaded_models": 1,
        "idle_unload_ms": 0,
        "log_request_body": False,
        "max_request_body_bytes": AUDIO_CPP_MAX_REQUEST_BODY_BYTES,
        "models": models,
    }
