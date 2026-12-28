"""The graphics probe Pandrator and the Manager share."""

import ctypes
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

from pandrator.logic import graphics_card

ROOT = Path(__file__).resolve().parents[1]


def test_the_two_copies_are_the_same_byte_for_byte():
    assert (ROOT / "pandrator" / "logic" / "graphics_card.py").read_bytes() == (
        ROOT / "pandrator_manager" / "components" / "graphics_card.py"
    ).read_bytes()


@pytest.mark.parametrize(
    "vendor,name,integrated",
    [
        ("NVIDIA", "NVIDIA GeForce RTX 3060", False),
        ("Intel", "Intel(R) UHD Graphics 620", True),
        ("Intel", "Intel(R) Arc(TM) Graphics", True),
        ("Intel", "Intel(R) Arc(TM) A770 Graphics", False),
        ("Intel", "DG2 [Arc A380]", False),
        ("AMD", "AMD Radeon(TM) Graphics", True),
        ("AMD", "AMD Radeon RX Vega 11 Graphics", True),
        ("AMD", "Advanced Micro Devices, Inc. [AMD/ATI] Raphael", True),
        ("AMD", "AMD Radeon RX 6600", False),
        ("AMD", "AMD Radeon 780M Graphics", True),
        ("AMD", "AMD Radeon RX 6600M", False),
        ("AMD", "AMD GPU (0x67df)", None),
        ("AMD", "AMD Device", None),
        ("Apple", "Apple M2", True),
        ("Unknown", "Something", None),
    ],
)
def test_integrated_graphics_are_recognised_when_it_can_be_told(vendor, name, integrated):
    assert graphics_card.is_integrated({"vendor": vendor, "name": name}) is integrated


def _drm_root(directory: Path, cards):
    root = directory / "drm"
    root.mkdir()
    for index, (slot, vendor_id, device_id, vram_bytes) in enumerate(cards):
        target = directory / "devices" / slot
        target.mkdir(parents=True)
        (target / "vendor").write_text(f"{vendor_id}\n", encoding="ascii")
        (target / "device").write_text(f"{device_id}\n", encoding="ascii")
        if vram_bytes is not None:
            (target / "mem_info_vram_total").write_text(str(vram_bytes), encoding="ascii")
        card = root / f"card{index}"
        card.mkdir()
        (card / "device").symlink_to(target, target_is_directory=True)
    return root


def _probe_recorded(nvidia_output, lspci, vulkan_output, cards):
    with tempfile.TemporaryDirectory() as directory:
        root = _drm_root(Path(directory), cards)

        def fake_run(command, **kwargs):
            executable = str(command[0])
            if executable.endswith("nvidia-smi"):
                return subprocess.CompletedProcess(command, 0, nvidia_output, "")
            if executable.endswith("lspci"):
                slot = command[2]
                return subprocess.CompletedProcess(
                    command, 0, f"{slot} VGA compatible controller: {lspci[slot]}\n", ""
                )
            if executable.endswith("vulkaninfo"):
                return subprocess.CompletedProcess(command, 0, vulkan_output, "")
            raise AssertionError(command)

        real_drm = graphics_card._probe_linux_drm
        with mock.patch.object(graphics_card.sys, "platform", "linux"), mock.patch.object(
            graphics_card.shutil, "which", side_effect=lambda name: f"/usr/bin/{name}"
        ), mock.patch.object(graphics_card.subprocess, "run", side_effect=fake_run), mock.patch.object(
            graphics_card, "_probe_linux_drm", side_effect=lambda: real_drm(root)
        ):
            return graphics_card.probe_gpu()


VULKAN_3090 = """GPU0:
    vendorID           = 0x10de
    deviceID           = 0x2204
    deviceType         = PHYSICAL_DEVICE_TYPE_DISCRETE_GPU
    deviceName         = NVIDIA GeForce RTX 3090
"""


def test_nvidia_smi_and_linux_drm_merge_into_one_card_by_bus_address():
    result = _probe_recorded(
        "NVIDIA GeForce RTX 3090, 24576, 00000000:01:00.0, 0x220410DE\n",
        {"0000:01:00.0": "NVIDIA Corporation GA102 [GeForce RTX 3090] (rev a1)"},
        VULKAN_3090,
        [("0000:01:00.0", "0x10de", "0x2204", None)],
    )

    assert len(result["devices"]) == 1
    device = result["devices"][0]
    assert device["name"] == "NVIDIA GeForce RTX 3090"
    assert device["vendor"] == "NVIDIA"
    assert device["vendor_id"] == "0x10de"
    assert device["device_id"] == "0x2204"
    assert device["vram_mb"] == 24576
    assert device["sources"] == ["linux-drm", "nvidia-smi", "vulkan"]
    assert device["integrated"] is False
    assert "_bus_id" not in device


def test_two_equal_nvidia_cards_stay_two_cards():
    result = _probe_recorded(
        "NVIDIA GeForce RTX 3090, 24576, 00000000:01:00.0, 0x220410DE\n"
        "NVIDIA GeForce RTX 3090, 24576, 00000000:02:00.0, 0x220410DE\n",
        {
            "0000:01:00.0": "NVIDIA Corporation GA102 [GeForce RTX 3090] (rev a1)",
            "0000:02:00.0": "NVIDIA Corporation GA102 [GeForce RTX 3090] (rev a1)",
        },
        VULKAN_3090 + VULKAN_3090.replace("GPU0:", "GPU1:"),
        [
            ("0000:01:00.0", "0x10de", "0x2204", None),
            ("0000:02:00.0", "0x10de", "0x2204", None),
        ],
    )

    assert len(result["devices"]) == 2
    for device in result["devices"]:
        assert device["name"] == "NVIDIA GeForce RTX 3090"
        assert device["vram_mb"] == 24576
        assert device["sources"] == ["linux-drm", "nvidia-smi", "vulkan"]


def test_mixed_nvidia_and_amd_cards_keep_their_own_memory():
    result = _probe_recorded(
        "NVIDIA GeForce RTX 3090, 24576, 00000000:01:00.0, 0x220410DE\n",
        {
            "0000:01:00.0": "NVIDIA Corporation GA102 [GeForce RTX 3090] (rev a1)",
            "0000:03:00.0": "Advanced Micro Devices, Inc. [AMD/ATI] Navi 23 [Radeon RX 6600] (rev c7)",
        },
        VULKAN_3090
        + """GPU1:
    vendorID           = 0x1002
    deviceID           = 0x73ff
    deviceType         = PHYSICAL_DEVICE_TYPE_DISCRETE_GPU
    deviceName         = AMD Radeon RX 6600 (RADV NAVI23)
""",
        [
            ("0000:01:00.0", "0x10de", "0x2204", None),
            ("0000:03:00.0", "0x1002", "0x73ff", 8 * 1024 * 1024 * 1024),
        ],
    )

    assert len(result["devices"]) == 2
    by_vendor = {device["vendor"]: device for device in result["devices"]}
    assert by_vendor["NVIDIA"]["vram_mb"] == 24576
    assert by_vendor["NVIDIA"]["sources"] == ["linux-drm", "nvidia-smi", "vulkan"]
    assert by_vendor["AMD"]["name"] == "AMD Radeon RX 6600 (RADV NAVI23)"
    assert by_vendor["AMD"]["vram_mb"] == 8192
    assert by_vendor["AMD"]["sources"] == ["linux-drm", "vulkan"]


def test_windows_memory_is_read_from_qw_memory_size():
    class FakeKey:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    class FakeWinreg:
        HKEY_LOCAL_MACHINE = object()

        def OpenKey(self, hive, subkey):
            assert hive is self.HKEY_LOCAL_MACHINE
            assert subkey == r"System\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}\0000"
            return FakeKey()

        def QueryValueEx(self, key, name):
            assert name == "HardwareInformation.qwMemorySize"
            return 25769803776, 4

    with mock.patch.dict(sys.modules, {"winreg": FakeWinreg()}):
        memory = graphics_card._windows_registry_vram_mb(
            r"\Registry\Machine\System\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}\0000"
        )

    assert memory == 24576


def test_windows_display_probe_reads_registry_memory_and_skips_virtual_adapters():
    rows = [
        {
            "DeviceString": "AMD Radeon RX 480",
            "StateFlags": 0,
            "DeviceID": r"PCI\VEN_1002&DEV_67DF&SUBSYS_00000000&REV_C7",
            "DeviceKey": r"\Registry\Machine\System\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}\0000",
        },
        {
            "DeviceString": "Parsec Virtual Display Adapter",
            "StateFlags": 0,
            "DeviceID": r"ROOT\PARSEC",
            "DeviceKey": "",
        },
    ]

    def fake_enum(adapter, index, pointer, flags):
        if index >= len(rows):
            return 0
        for field, value in rows[index].items():
            setattr(pointer._obj, field, value)
        return 1

    fake_windll = SimpleNamespace(user32=SimpleNamespace(EnumDisplayDevicesW=fake_enum))
    with mock.patch.object(graphics_card.os, "name", "nt"), mock.patch.object(
        ctypes, "windll", fake_windll, create=True
    ), mock.patch.object(graphics_card, "_windows_registry_vram_mb", return_value=8192) as memory:
        devices = graphics_card._probe_windows_video_controllers()

    assert len(devices) == 1
    assert devices[0]["name"] == "AMD Radeon RX 480"
    assert devices[0]["vendor"] == "AMD"
    assert devices[0]["device_id"] == "0x67df"
    assert devices[0]["vram_mb"] == 8192
    assert devices[0]["sources"] == ["windows-display-api"]
    memory.assert_called_once_with(rows[0]["DeviceKey"])


def test_windows_probe_does_not_run_a_cim_query():
    device = graphics_card._device("AMD Radeon RX 480", vram_mb=8192, source="windows-display-api")
    with mock.patch.object(graphics_card.os, "name", "nt"), mock.patch.object(
        graphics_card, "_probe_windows_display_devices", return_value=[device]
    ), mock.patch.object(graphics_card.shutil, "which", return_value="powershell"), mock.patch.object(
        graphics_card.subprocess, "run", side_effect=AssertionError("CIM must not run")
    ):
        devices = graphics_card._probe_windows_video_controllers()

    assert devices == [device]
