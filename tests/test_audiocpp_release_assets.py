"""Release pins must describe the binary actually installed on each platform."""

from pathlib import Path

from pandrator_manager.components.audiocpp import (
    ASSETS,
    AUDIO_CPP_MODEL_REVISION,
    AUDIO_CPP_RELEASE_BASE,
    AUDIO_CPP_VERSION,
)
from pandrator_manager.models import ComputeVariant


def test_upstream_runtime_assets_use_verified_0_9_6_pins():
    assert AUDIO_CPP_VERSION == "0.9.6"
    for assets in ASSETS.values():
        for asset in assets:
            assert asset.version == "0.9.6"
            assert "v0.9.6" in asset.name
            assert "/v0.9.6/" in asset.url
            assert asset.release_base == AUDIO_CPP_RELEASE_BASE
            assert len(asset.sha256) == 64
            assert all(character in "0123456789abcdef" for character in asset.sha256)


def test_linux_portable_assets_are_pinned():
    cpu = ASSETS[("linux", "x86_64", ComputeVariant.CPU)][0]
    vulkan = ASSETS[("linux", "x86_64", ComputeVariant.VULKAN)][0]
    _assert_release_pin(
        cpu,
        "audio-v0.9.6-bin-ubuntu-x64-cpu-portable.tar.gz",
        "7e447eb6b6c5dffbde9c972c11ff6f4b70442d2301ada2e10e1d9c5ec9c8ac8c",
    )
    _assert_release_pin(
        vulkan,
        "audio-v0.9.6-bin-ubuntu-x64-vulkan-portable.tar.gz",
        "9effac5d30a24b86a5de9a9ec37a5b2db77695590cb96ae5e6a580f5588be361",
    )


def test_windows_assets_use_verified_0_9_6_pins():
    cpu = ASSETS[("windows", "x86_64", ComputeVariant.CPU)][0]
    vulkan = ASSETS[("windows", "x86_64", ComputeVariant.VULKAN)][0]
    cuda_binary, cuda_runtime = ASSETS[("windows", "x86_64", ComputeVariant.CUDA)]
    _assert_release_pin(
        cpu,
        "audio-v0.9.6-bin-windows-x64-cpu-portable.zip",
        "5d2e7fe24dbec0f8267db00ab2c6ccdd24799d916cb7beef3168eb66a53a4077",
    )
    _assert_release_pin(
        vulkan,
        "audio-v0.9.6-bin-windows-x64-vulkan-portable.zip",
        "8cfbd5a3a3c655dbb752972e548424d761cbd598ad7ea0903b77dbba0f202c3e",
    )
    _assert_release_pin(
        cuda_binary,
        "audio-v0.9.6-bin-windows-x64-cuda12.4.zip",
        "ff7783e29b02e9006fa4304b9cdeffa030cd5a184998090f769f0a1d221b2698",
    )
    _assert_release_pin(
        cuda_runtime,
        "audio-v0.9.6-cudart-windows-x64-cuda12.4.zip",
        "283fbf6927021b8e73cd22e6c3c300c2d12adb66361bc1d392401e1ca2759297",
    )


def _assert_release_pin(asset, name: str, sha256: str) -> None:
    assert asset.name == name
    assert asset.sha256 == sha256
    assert asset.version == "0.9.6"
    assert asset.release_base == AUDIO_CPP_RELEASE_BASE
    assert asset.url == f"{AUDIO_CPP_RELEASE_BASE}/{name}"


def test_asset_names_versions_digests_and_urls_are_consistent():
    seen_names: set[str] = set()
    for assets in ASSETS.values():
        for asset in assets:
            assert asset.url == f"{asset.release_base}/{asset.name}"
            assert f"v{asset.version}" in asset.name
            assert f"/v{asset.version}/" in asset.url
            assert len(asset.sha256) == 64
            assert all(character in "0123456789abcdef" for character in asset.sha256)
            assert asset.name not in seen_names
            seen_names.add(asset.name)
    assert AUDIO_CPP_MODEL_REVISION == "dc6fecccc2b0c6bdda0a8b2f38fa61394fee0b9c"


def test_linux_cuda_uses_upstream_0_9_6_colab_asset_best_effort():
    # Upstream v0.9.6 publishes only the cuda12.8-colab-tagged Linux binary.
    # It is pinned best-effort: untested on local NVIDIA hardware, with the
    # CUDA runtime supplied by the host. Staging fails closed on layout mismatch.
    asset, = ASSETS[("linux", "x86_64", ComputeVariant.CUDA)]
    _assert_release_pin(
        asset,
        "audio-v0.9.6-bin-ubuntu-x64-cuda12.8-colab.tar.gz",
        "0cd6629b4e328a21bcf4a2359fe7ed615e1dc562073d01c8723c45cb7b724ffe",
    )
    assert asset.kind == "cuda_binary"


def test_linux_cuda_does_not_require_a_pandrator_build_workflow():
    workflow = Path(__file__).resolve().parents[1] / ".github/workflows/audio-cpp-linux-cuda.yml"
    assert not workflow.exists()
