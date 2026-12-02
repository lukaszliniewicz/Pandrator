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


def test_upstream_runtime_assets_use_verified_0_9_7_pins():
    assert AUDIO_CPP_VERSION == "0.9.7"
    for assets in ASSETS.values():
        for asset in assets:
            assert asset.version == "0.9.7"
            assert "v0.9.7" in asset.name
            assert "/v0.9.7/" in asset.url
            assert asset.release_base == AUDIO_CPP_RELEASE_BASE
            assert len(asset.sha256) == 64
            assert all(character in "0123456789abcdef" for character in asset.sha256)


def test_linux_portable_assets_are_pinned():
    cpu = ASSETS[("linux", "x86_64", ComputeVariant.CPU)][0]
    vulkan = ASSETS[("linux", "x86_64", ComputeVariant.VULKAN)][0]
    _assert_release_pin(
        cpu,
        "audio-v0.9.7-bin-ubuntu-x64-cpu-portable.tar.gz",
        "32b0e038296de3ebc4aff83d8b24d8cea4f620c9a7420cfacf1914895d7027f5",
    )
    _assert_release_pin(
        vulkan,
        "audio-v0.9.7-bin-ubuntu-x64-vulkan-portable.tar.gz",
        "31b238ae41289fd72829fd0bf83c0813eef9e4ba99dcb407baf64161875eb91a",
    )


def test_windows_assets_use_verified_0_9_7_pins():
    cpu = ASSETS[("windows", "x86_64", ComputeVariant.CPU)][0]
    vulkan = ASSETS[("windows", "x86_64", ComputeVariant.VULKAN)][0]
    cuda_binary, cuda_runtime = ASSETS[("windows", "x86_64", ComputeVariant.CUDA)]
    _assert_release_pin(
        cpu,
        "audio-v0.9.7-bin-windows-x64-cpu-portable.zip",
        "d6eb194ad9e009d962ac0274825bb042e12d9db82976ca992d6c27cbc6bd078f",
    )
    _assert_release_pin(
        vulkan,
        "audio-v0.9.7-bin-windows-x64-vulkan-portable.zip",
        "8adbafdc9156f6ed5b5e2d15c9e4ece773f5b21a532ff3e28f106b5e5222ae36",
    )
    _assert_release_pin(
        cuda_binary,
        "audio-v0.9.7-bin-windows-x64-cuda12.4.zip",
        "441597172ea58ce1ff8d0b78e30e65dbc71897cb8d2abd6df0bc717e64120cce",
    )
    _assert_release_pin(
        cuda_runtime,
        "audio-v0.9.7-cudart-windows-x64-cuda12.4.zip",
        "4a4118d416c211671709c2237cd0ea3b8be4783f02ad894dff8571fabf4cc99a",
    )


def _assert_release_pin(asset, name: str, sha256: str) -> None:
    assert asset.name == name
    assert asset.sha256 == sha256
    assert asset.version == "0.9.7"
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


def test_linux_cuda_uses_upstream_0_9_7_colab_asset_best_effort():
    # Upstream v0.9.7 publishes only the cuda12.8-colab-tagged Linux binary.
    # It is pinned best-effort: untested on local NVIDIA hardware, with the
    # CUDA runtime supplied by the host. Staging fails closed on layout mismatch.
    asset, = ASSETS[("linux", "x86_64", ComputeVariant.CUDA)]
    _assert_release_pin(
        asset,
        "audio-v0.9.7-bin-ubuntu-x64-cuda12.8-colab.tar.gz",
        "c4f4467c43f1b08c946eb9b9fa51bbe89b10e86f91df1fe44c662ff200b6b7d0",
    )
    assert asset.kind == "cuda_binary"


def test_linux_cuda_does_not_require_a_pandrator_build_workflow():
    workflow = Path(__file__).resolve().parents[1] / ".github/workflows/audio-cpp-linux-cuda.yml"
    assert not workflow.exists()
