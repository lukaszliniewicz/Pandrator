"""Pinned, verified CrispASR native-runtime assets used by the manager driver."""

from __future__ import annotations

from dataclasses import dataclass

from ..context import ManagerContext
from ..models import ComputeVariant, DesiredComponentState
from ..sizes import unpacked_archive_bytes
from .host import compute_choices, normalized_architecture, resolve_auto_compute

CRISPASR_VERSION = "0.8.40"
CRISPASR_RELEASE_BASE = (
    f"https://github.com/CrispStrobe/CrispASR/releases/download/v{CRISPASR_VERSION}"
)


def transcription_defaults(desired: DesiredComponentState | None) -> dict[str, str]:
    """What was chosen when CrispASR was installed, for the programs that transcribe."""

    if desired is None or not desired.present:
        return {}
    engine = str(desired.options.get("engine") or "").strip()
    quantization = str(desired.quantization or desired.options.get("quantization") or "").strip()
    chosen = {
        "CRISPASR_DEFAULT_ENGINE": engine,
        "CRISPASR_DEFAULT_QUANTIZATION": quantization,
    }
    return {name: value for name, value in chosen.items() if value}


@dataclass(frozen=True, slots=True)
class CrispASRAsset:
    name: str
    sha256: str
    runtime_variant: ComputeVariant
    compiled_backends: tuple[str, ...]
    size_bytes: int = 0
    # Measured unpacked size where an archive was readable; otherwise 0 and
    # the shared factor gives the estimate.
    installed_bytes: int = 0

    @property
    def url(self) -> str:
        return f"{CRISPASR_RELEASE_BASE}/{self.name}"

    @property
    def unpacked_bytes(self) -> int:
        return unpacked_archive_bytes(self.size_bytes, self.installed_bytes)


ASSETS: dict[tuple[str, str, ComputeVariant], CrispASRAsset] = {
    ("windows", "x86_64", ComputeVariant.CPU): CrispASRAsset(
        "crispasr-windows-x86_64-cpu.zip",
        "86b67ec6483aebf73cc79f4d3ee6dcf19ff1a3ce5d3097a1bce95b78fc24f8c2",
        ComputeVariant.CPU,
        ("cpu",),
        size_bytes=8_864_328,
    ),
    ("windows", "x86_64", ComputeVariant.CUDA): CrispASRAsset(
        "crispasr-windows-x86_64-cuda.zip",
        "5bca3b6095f6167b43d81491201d1365b93b8dccc772e4823e80c26bdd7f6ec8",
        ComputeVariant.CUDA,
        ("cuda", "cpu"),
        size_bytes=726_799_695,
    ),
    ("windows", "x86_64", ComputeVariant.VULKAN): CrispASRAsset(
        "crispasr-windows-x86_64-vulkan.zip",
        "d78135b46d7881aec909aa398def315427ad784a268979accd18fa569a3b5ce9",
        ComputeVariant.VULKAN,
        ("vulkan", "cpu"),
        size_bytes=37_857_390,
    ),
    ("linux", "x86_64", ComputeVariant.CPU): CrispASRAsset(
        "crispasr-linux-x86_64.tar.gz",
        "dcb322648516fe3de9695e5d264b0ee79a43ee6b0d80f739eddbf6aff132aace",
        ComputeVariant.CPU,
        ("cpu",),
        size_bytes=41_270_856,
    ),
    ("linux", "x86_64", ComputeVariant.CUDA): CrispASRAsset(
        "crispasr-linux-x86_64-cuda.tar.gz",
        "5eab290968dd2cd6dfbd3b3adba47fe9ec9ca24ee1fcef9f6e5069c96b6db182",
        ComputeVariant.CUDA,
        ("cuda", "cpu"),
        size_bytes=166_080_468,
    ),
    ("linux", "x86_64", ComputeVariant.VULKAN): CrispASRAsset(
        "crispasr-linux-x86_64-vulkan.tar.gz",
        "062273658d9dd8a38ffb355c4d18ae682e28a5090cf73fd911e6472283421483",
        ComputeVariant.VULKAN,
        ("vulkan", "cpu"),
        size_bytes=75_195_621,
        installed_bytes=225_604_424,
    ),
    ("linux", "aarch64", ComputeVariant.CPU): CrispASRAsset(
        "crispasr-linux-arm64.tar.gz",
        "8b555f1e2fff44848ebdcf2c17caef46d24888e0f744fea5245860f703471efa",
        ComputeVariant.CPU,
        ("cpu",),
        size_bytes=34_470_343,
    ),
    ("darwin", "aarch64", ComputeVariant.METAL): CrispASRAsset(
        "crispasr-macos.tar.gz",
        "dc1d656585efbe65c0026e735f44c9d32f32113b64f7c1d198ad85862feaf0e2",
        ComputeVariant.METAL,
        ("metal", "cpu"),
        size_bytes=17_162_396,
    ),
    ("darwin", "aarch64", ComputeVariant.CPU): CrispASRAsset(
        "crispasr-macos.tar.gz",
        "dc1d656585efbe65c0026e735f44c9d32f32113b64f7c1d198ad85862feaf0e2",
        ComputeVariant.METAL,
        ("metal", "cpu"),
        size_bytes=17_162_396,
    ),
}


def resolve_asset(
    context: ManagerContext,
    requested: ComputeVariant,
    definition,
) -> tuple[CrispASRAsset, ComputeVariant]:
    system = context.system.strip().lower()
    architecture = normalized_architecture(context.architecture)
    effective = (
        resolve_auto_compute(context, definition) if requested == ComputeVariant.AUTO else requested
    )
    availability = {item["value"]: item for item in compute_choices(context, definition)}
    selected = availability.get(effective.value)
    if selected is not None and not selected["available"]:
        raise ValueError(f"CrispASR cannot use {effective.value.upper()}: {selected['reason']}")
    asset = ASSETS.get((system, architecture, effective))
    if asset is None:
        raise ValueError(f"CrispASR has no {effective.value} release for {system}/{architecture}.")
    return asset, effective
