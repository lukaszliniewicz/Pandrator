"""Pinned audio.cpp runtime assets and model package metadata."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from functools import lru_cache
from typing import TYPE_CHECKING, Any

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
from ..models import ComputeVariant
from .host import compute_choices, normalized_architecture, resolve_auto_compute

AUDIO_CPP_VERSION = "0.9.7"
AUDIO_CPP_RELEASE_BASE = (
    f"https://github.com/0xShug0/audio.cpp/releases/download/v{AUDIO_CPP_VERSION}"
)
AUDIO_CPP_MAX_REQUEST_BODY_BYTES = 8 * 1024 * 1024
AUDIO_CPP_DEFAULT_MODEL = "qwen3_tts_1_7b_base_q8_0"
AUDIO_CPP_PORT = 8060
# Soprano only exposes its splitter size at session creation. Pandrator's
# narration UI caps authored segments at 8192 characters; allow compiled text
# and normalization to grow without a second native sentence-splitting pass.
AUDIO_CPP_SINGLE_SEGMENT_SESSION_CHARACTERS = 65536


@dataclass(frozen=True, slots=True)
class AudioCppAsset:
    """One digest-verified native runtime archive."""

    name: str
    sha256: str
    runtime_variant: ComputeVariant
    kind: str = "runtime"
    release_base: str = AUDIO_CPP_RELEASE_BASE
    # Some platforms intentionally retain a separately pinned older runtime.
    # Never label that archive with the newest global catalogue version.
    version: str = AUDIO_CPP_VERSION
    # Oldest glibc a Linux archive runs against. None for non-Linux archives.
    minimum_glibc: str | None = None

    @property
    def url(self) -> str:
        return f"{self.release_base}/{self.name}"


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


_MANUAL_MODEL_PACKAGES: dict[str, AudioCppModelPackage] = {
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
        sha256=("af814486a0bc9513fb36afabd9b1155ad14fb2c36a107ac6ffe62ea9adafb662",),
        task="tts",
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


_MODEL_PACKAGES: dict[str, AudioCppModelPackage] = {}


@lru_cache(maxsize=1)
def _ensure_model_packages_loaded() -> tuple[dict[str, AudioCppModelPackage], tuple[str, ...]]:
    try:
        from ..audio_cpp_inventory import load_audio_cpp_packages

        inventory_packages = load_audio_cpp_packages()
    except (ImportError, OSError, ValueError):
        # The manager remains usable with its reviewed built-in packages when a
        # mirrored inventory is absent from a source checkout or an older wheel.
        inventory_packages = ()
    packages = dict(_MANUAL_MODEL_PACKAGES)
    for package in inventory_packages:
        if package.id not in packages:
            packages[package.id] = package
    # Populate the persistent dict in place so callers holding a reference to
    # MODEL_PACKAGES stay aligned across cache reloads.
    _MODEL_PACKAGES.clear()
    _MODEL_PACKAGES.update(packages)
    supported = MANUAL_MODEL_IDS + tuple(
        package.id
        for package in inventory_packages
        if package.role == "model" and package.id not in MANUAL_MODEL_IDS
    )
    return _MODEL_PACKAGES, supported


def model_packages() -> dict[str, AudioCppModelPackage]:
    """Return all reviewed and inventory-backed audio.cpp model packages lazily."""

    packages, _ = _ensure_model_packages_loaded()
    return packages


def supported_model_ids() -> tuple[str, ...]:
    """Return all installable audio.cpp model package IDs lazily."""

    _, supported = _ensure_model_packages_loaded()
    return supported


if TYPE_CHECKING:
    MODEL_PACKAGES: dict[str, AudioCppModelPackage]
    SUPPORTED_MODEL_IDS: tuple[str, ...]


def __getattr__(name: str) -> Any:
    if name == "MODEL_PACKAGES":
        return model_packages()
    if name == "SUPPORTED_MODEL_IDS":
        return supported_model_ids()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

# Public alias matching the naming used by the other native driver.
# Digests: upstream v0.9.7 release assets, published 2026-11-30 from commit
# b913f2e4cfc731eb97712af5545d80f3dbd68cad. Portable CPU
# and Vulkan builds avoid the release runner's CPU instruction set. Windows CUDA
# stays on the 12.4 binary/runtime pair for driver compatibility.
ASSETS: dict[tuple[str, str, ComputeVariant], tuple[AudioCppAsset, ...]] = {
    ("linux", "x86_64", ComputeVariant.CPU): (
        AudioCppAsset(
            "audio-v0.9.7-bin-ubuntu-x64-cpu-portable.tar.gz",
            "32b0e038296de3ebc4aff83d8b24d8cea4f620c9a7420cfacf1914895d7027f5",
            ComputeVariant.CPU,
            minimum_glibc="2.38",
        ),
    ),
    ("linux", "x86_64", ComputeVariant.VULKAN): (
        AudioCppAsset(
            "audio-v0.9.7-bin-ubuntu-x64-vulkan-portable.tar.gz",
            "31b238ae41289fd72829fd0bf83c0813eef9e4ba99dcb407baf64161875eb91a",
            ComputeVariant.VULKAN,
            minimum_glibc="2.38",
        ),
    ),
    # Best-effort Linux CUDA: upstream publishes only the
    # cuda12.8-colab-tagged server binary. Its optional cudart archive is not
    # installed here; it needs a compatible CUDA 12 runtime/driver plus NCCL 2 and has not
    # been tested on local NVIDIA hardware. Staging fails closed when the
    # archive layout differs from the expected archive-root files.
    ("linux", "x86_64", ComputeVariant.CUDA): (
        AudioCppAsset(
            "audio-v0.9.7-bin-ubuntu-x64-cuda12.8-colab.tar.gz",
            "c4f4467c43f1b08c946eb9b9fa51bbe89b10e86f91df1fe44c662ff200b6b7d0",
            ComputeVariant.CUDA,
            kind="cuda_binary",
            minimum_glibc="2.35",
        ),
    ),
    ("windows", "x86_64", ComputeVariant.CPU): (
        AudioCppAsset(
            "audio-v0.9.7-bin-windows-x64-cpu-portable.zip",
            "d6eb194ad9e009d962ac0274825bb042e12d9db82976ca992d6c27cbc6bd078f",
            ComputeVariant.CPU,
        ),
    ),
    ("windows", "x86_64", ComputeVariant.VULKAN): (
        AudioCppAsset(
            "audio-v0.9.7-bin-windows-x64-vulkan-portable.zip",
            "8adbafdc9156f6ed5b5e2d15c9e4ece773f5b21a532ff3e28f106b5e5222ae36",
            ComputeVariant.VULKAN,
        ),
    ),
    ("windows", "x86_64", ComputeVariant.CUDA): (
        AudioCppAsset(
            "audio-v0.9.7-bin-windows-x64-cuda12.4.zip",
            "441597172ea58ce1ff8d0b78e30e65dbc71897cb8d2abd6df0bc717e64120cce",
            ComputeVariant.CUDA,
            kind="cuda_binary",
        ),
        AudioCppAsset(
            "audio-v0.9.7-cudart-windows-x64-cuda12.4.zip",
            "4a4118d416c211671709c2237cd0ea3b8be4783f02ad894dff8571fabf4cc99a",
            ComputeVariant.CUDA,
            kind="cuda_runtime",
        ),
    ),
}


def model_package(package_id: str) -> AudioCppModelPackage:
    try:
        return model_packages()[package_id]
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


def resolve_asset(
    context: ManagerContext,
    requested: ComputeVariant,
    definition,
) -> tuple[tuple[AudioCppAsset, ...], ComputeVariant]:
    """Backward-compatible singular helper returning all required archives."""

    return resolve_assets(context, requested, definition)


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
