"""Release pins must describe the binary actually installed on each platform."""

import re
from pathlib import Path

from pandrator_manager.components.audiocpp import (
    ASSETS,
    AUDIO_CPP_MODEL_REVISION,
    AUDIO_CPP_RELEASE_BASE,
    AUDIO_CPP_VERSION,
)
from pandrator_manager.models import ComputeVariant


def test_upstream_runtime_assets_use_verified_0_9_9_pins():
    assert AUDIO_CPP_VERSION == "0.9.9"
    for assets in ASSETS.values():
        for asset in assets:
            assert asset.version == "0.9.9"
            assert "v0.9.9" in asset.name
            assert "/v0.9.9/" in asset.url
            assert asset.release_base == AUDIO_CPP_RELEASE_BASE
            assert len(asset.sha256) == 64
            assert all(character in "0123456789abcdef" for character in asset.sha256)


def test_linux_portable_assets_are_pinned():
    cpu = ASSETS[("linux", "x86_64", ComputeVariant.CPU)][0]
    vulkan = ASSETS[("linux", "x86_64", ComputeVariant.VULKAN)][0]
    _assert_release_pin(
        cpu,
        "audio-v0.9.9-bin-ubuntu-x64-cpu-portable.tar.gz",
        "a5bd44b4b24f59fd2ad04f9ae9910c53ed6212cfda90ccdf045bad4fc2ad388f",
    )
    _assert_release_pin(
        vulkan,
        "audio-v0.9.9-bin-ubuntu-x64-vulkan-portable.tar.gz",
        "6c01ed5f6a6a6add1d15978ed91f4e229f0f10bbaa7f4a7eb1dd98f7ad8a4564",
    )


def test_windows_assets_use_verified_0_9_9_pins():
    cpu = ASSETS[("windows", "x86_64", ComputeVariant.CPU)][0]
    vulkan = ASSETS[("windows", "x86_64", ComputeVariant.VULKAN)][0]
    cuda_binary, cuda_runtime = ASSETS[("windows", "x86_64", ComputeVariant.CUDA)]
    _assert_release_pin(
        cpu,
        "audio-v0.9.9-bin-windows-x64-cpu-portable.zip",
        "ff5bd6f59d5ab11b765f0b1253df74da63b4edf153845d68064ddfa2decc410f",
    )
    _assert_release_pin(
        vulkan,
        "audio-v0.9.9-bin-windows-x64-vulkan-portable.zip",
        "99e8a05111441e504b9c3df7a4f8c4a3d79abc3fd2c4ea14e50d09e11718295f",
    )
    _assert_release_pin(
        cuda_binary,
        "audio-v0.9.9-bin-windows-x64-cuda12.4.zip",
        "76410953f6097e766d4d2c7898839da9de444da4ce47e0853f9caeca9c512645",
    )
    _assert_release_pin(
        cuda_runtime,
        "audio-v0.9.9-cudart-windows-x64-cuda12.4.zip",
        "e395a4bbbb25222abc8af420d5cc29f8dedd0795a23ee3bd675c737572338dc4",
    )


def _assert_release_pin(asset, name: str, sha256: str) -> None:
    assert asset.name == name
    assert asset.sha256 == sha256
    assert asset.version == "0.9.9"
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
            if asset.kind == "tools":
                # The Vulkan archive once more, for its command-line program.
                continue
            assert asset.name not in seen_names
            seen_names.add(asset.name)
    assert AUDIO_CPP_MODEL_REVISION == "dc6fecccc2b0c6bdda0a8b2f38fa61394fee0b9c"


def test_linux_assets_declare_a_minimum_glibc():
    # B1. The floor is what the Manager compares the host against before it
    # downloads anything; Windows archives run against the system C runtime.
    for key, assets in ASSETS.items():
        system = key[0]
        for asset in assets:
            if system == "linux":
                assert asset.minimum_glibc is not None
                assert re.fullmatch(r"\d+\.\d+", asset.minimum_glibc)
            else:
                assert asset.minimum_glibc is None


def test_linux_glibc_floors_match_measured_archives():
    assert ASSETS[("linux", "x86_64", ComputeVariant.CPU)][0].minimum_glibc == "2.38"
    assert ASSETS[("linux", "x86_64", ComputeVariant.VULKAN)][0].minimum_glibc == "2.38"
    assert ASSETS[("linux", "x86_64", ComputeVariant.CUDA)][0].minimum_glibc == "2.35"


def test_linux_cuda_uses_upstream_0_9_9_colab_asset_best_effort():
    # Upstream v0.9.9 publishes only the cuda12.8-colab-tagged Linux binary,
    # with the CUDA runtime supplied by the host. It lacks the command-line
    # program, which comes from the Vulkan archive.
    asset, tools = ASSETS[("linux", "x86_64", ComputeVariant.CUDA)]
    vulkan = ASSETS[("linux", "x86_64", ComputeVariant.VULKAN)][0]
    assert tools.kind == "tools"
    assert (tools.name, tools.sha256) == (vulkan.name, vulkan.sha256)
    _assert_release_pin(
        asset,
        "audio-v0.9.9-bin-ubuntu-x64-cuda12.8-colab.tar.gz",
        "75d16b23bbfa6deca87ce5c9ca3933cf97831f0bbd7b6ea8738feb8b5e078312",
    )
    assert asset.kind == "cuda_binary"


def test_linux_cuda_does_not_require_a_pandrator_build_workflow():
    workflow = Path(__file__).resolve().parents[1] / ".github/workflows/audio-cpp-linux-cuda.yml"
    assert not workflow.exists()
