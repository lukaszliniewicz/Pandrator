"""The graphics probe Pandrator and the Manager share."""

import ctypes
import os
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
    if os.name == "nt":
        pytest.skip("Windows allows no colon in a name, and Linux names cards by their bus address")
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
        with (
            mock.patch.object(graphics_card.sys, "platform", "linux"),
            mock.patch.object(graphics_card, "_probe_windows_video_controllers", return_value=[]),
            mock.patch.object(
                graphics_card.shutil, "which", side_effect=lambda name: f"/usr/bin/{name}"
            ),
            mock.patch.object(graphics_card.subprocess, "run", side_effect=fake_run),
            mock.patch.object(
                graphics_card, "_probe_linux_drm", side_effect=lambda **_environment: real_drm(root)
            ),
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


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        (25769803776, 24576),
        ((1073741824).to_bytes(8, "little"), 1024),
        ((8 * 1024 * 1024 * 1024).to_bytes(8, "little"), 8192),
        (b"\x00\x00\x00\x00", 0),
    ],
)
def test_windows_memory_is_read_from_qw_memory_size(stored, expected):
    class FakeKey:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    class FakeWinreg:
        HKEY_LOCAL_MACHINE = object()

        def OpenKey(self, hive, subkey):
            assert hive is self.HKEY_LOCAL_MACHINE
            assert (
                subkey
                == r"System\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}\0000"
            )
            return FakeKey()

        def QueryValueEx(self, key, name):
            assert name == "HardwareInformation.qwMemorySize"
            return stored, 4

    with mock.patch.dict(sys.modules, {"winreg": FakeWinreg()}):
        memory = graphics_card._windows_registry_vram_mb(
            r"\Registry\Machine\System\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}\0000"
        )

    assert memory == expected


def _probe_display_rows(rows, *, memory=8192):
    def fake_enum(adapter, index, pointer, flags):
        if index >= len(rows):
            return 0
        for field, value in rows[index].items():
            setattr(pointer._obj, field, value)
        return 1

    fake_windll = SimpleNamespace(user32=SimpleNamespace(EnumDisplayDevicesW=fake_enum))
    with (
        mock.patch.object(graphics_card.os, "name", "nt"),
        mock.patch.object(ctypes, "windll", fake_windll, create=True),
        mock.patch.object(
            graphics_card, "_windows_registry_vram_mb", return_value=memory
        ) as registry_memory,
    ):
        devices = graphics_card._probe_windows_video_controllers()
    return devices, registry_memory


def _display_output(guid, output, **overrides):
    row = {
        "DeviceString": "NVIDIA GeForce RTX 3060",
        "StateFlags": 0,
        "DeviceID": r"PCI\VEN_10DE&DEV_2504&SUBSYS_00000000&REV_A1",
        "DeviceKey": rf"\Registry\Machine\System\CurrentControlSet\Control\Video\{{{guid}}}\{output}",
    }
    row.update(overrides)
    return row


def test_windows_outputs_of_one_card_are_kept_once_by_guid():
    guid = "11111111-2222-3333-4444-555555555555"
    rows = [_display_output(guid, output) for output in ("0000", "0001", "0002", "0003")]
    devices, memory = _probe_display_rows(rows, memory=12288)

    assert len(devices) == 1
    assert devices[0]["name"] == "NVIDIA GeForce RTX 3060"
    assert devices[0]["vendor_id"] == "0x10de"
    assert devices[0]["device_id"] == "0x2504"
    assert devices[0]["vram_mb"] == 12288
    assert devices[0]["sources"] == ["windows-display-api"]
    memory.assert_called_once_with(rows[0]["DeviceKey"])


def test_windows_equal_cards_with_several_outputs_stay_two_cards():
    first = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    second = "ffffffff-1111-2222-3333-444444444444"
    rows = [
        _display_output(first, "0000"),
        _display_output(first, "0001"),
        _display_output(second, "0000"),
        _display_output(second, "0001"),
    ]
    devices, memory = _probe_display_rows(rows, memory=12288)

    assert len(devices) == 2
    assert [device["name"] for device in devices] == [
        "NVIDIA GeForce RTX 3060",
        "NVIDIA GeForce RTX 3060",
    ]
    assert [device["vram_mb"] for device in devices] == [12288, 12288]
    assert memory.call_count == 2
    assert memory.call_args_list == [
        mock.call(rows[0]["DeviceKey"]),
        mock.call(rows[2]["DeviceKey"]),
    ]


class _FakeRegistryKey:
    def __init__(self, values=None, subkeys=()):
        self.values = dict(values or {})
        self.subkeys = list(subkeys)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _FakeDisplayClassWinreg:
    HKEY_LOCAL_MACHINE = object()

    def __init__(self, entries, *, unreadable=()):
        self.entries = entries
        self.unreadable = set(unreadable)
        self.class_key = graphics_card._WINDOWS_DISPLAY_CLASS_KEY

    def OpenKey(self, hive, subkey):
        assert hive is self.HKEY_LOCAL_MACHINE
        if subkey == self.class_key:
            return _FakeRegistryKey(subkeys=self.entries)
        if not subkey.startswith(self.class_key + "\\"):
            raise OSError(subkey)
        name = subkey[len(self.class_key) + 1 :]
        if name in self.unreadable or name not in self.entries:
            raise OSError(subkey)
        return _FakeRegistryKey(self.entries[name])

    def EnumKey(self, key, index):
        if index >= len(key.subkeys):
            raise OSError("no more subkeys")
        return key.subkeys[index]

    def QueryValueEx(self, key, name):
        if name not in key.values:
            raise OSError(name)
        return key.values[name], 4


def test_windows_registry_display_fallback_lists_cards_without_a_desktop():
    entries = {
        "Properties": {},
        "0000": {
            "DriverDesc": "AMD Radeon(TM) Vega 8 Graphics",
            "MatchingDeviceId": r"PCI\VEN_1002&DEV_15DD&SUBSYS_83D5103C&REV_D1",
            "HardwareInformation.qwMemorySize": 1073741824,
        },
        "0001": {
            "DriverDesc": "Microsoft Basic Display Adapter",
            "MatchingDeviceId": r"PCI\VEN_1414&DEV_008C&REV_00",
            "HardwareInformation.qwMemorySize": 1073741824,
        },
        "0002": {
            "DriverDesc": "Unknown non PCI adapter",
            "MatchingDeviceId": r"ROOT\UNKNOWN\0000",
            "HardwareInformation.qwMemorySize": 1073741824,
        },
        "0003": {
            "DriverDesc": "NVIDIA GeForce RTX 3060",
            "MatchingDeviceId": r"PCI\VEN_10DE&DEV_2504&SUBSYS_00000000&REV_A1",
            "HardwareInformation.qwMemorySize": (12 * 1024 * 1024 * 1024).to_bytes(8, "little"),
        },
        "0004": {
            "DriverDesc": "Parsec Virtual Display Adapter",
            "MatchingDeviceId": r"PCI\VEN_1002&DEV_15DD&REV_00",
            "HardwareInformation.qwMemorySize": 1073741824,
        },
    }
    fake_winreg = _FakeDisplayClassWinreg(entries, unreadable={"Properties"})
    with (
        mock.patch.object(graphics_card.os, "name", "nt"),
        mock.patch.object(graphics_card, "_probe_windows_display_devices", return_value=[]),
        mock.patch.dict(sys.modules, {"winreg": fake_winreg}),
    ):
        devices = graphics_card._probe_windows_video_controllers()

    assert len(devices) == 2
    by_name = {device["name"]: device for device in devices}
    assert set(by_name) == {
        "AMD Radeon(TM) Vega 8 Graphics",
        "NVIDIA GeForce RTX 3060",
    }
    amd = by_name["AMD Radeon(TM) Vega 8 Graphics"]
    assert amd["vendor"] == "AMD"
    assert amd["vendor_id"] == "0x1002"
    assert amd["device_id"] == "0x15dd"
    assert amd["vram_mb"] == 1024
    assert amd["sources"] == ["windows-display-registry"]
    nvidia = by_name["NVIDIA GeForce RTX 3060"]
    assert nvidia["vendor"] == "NVIDIA"
    assert nvidia["vendor_id"] == "0x10de"
    assert nvidia["device_id"] == "0x2504"
    assert nvidia["vram_mb"] == 12288
    assert nvidia["sources"] == ["windows-display-registry"]


def test_windows_display_rows_keep_registry_fallback_from_running():
    guid = "11111111-2222-3333-4444-555555555555"
    row = _display_output(guid, "0000")

    def fake_enum(adapter, index, pointer, flags):
        if index:
            return 0
        for field, value in row.items():
            setattr(pointer._obj, field, value)
        return 1

    fake_windll = SimpleNamespace(user32=SimpleNamespace(EnumDisplayDevicesW=fake_enum))
    with (
        mock.patch.object(graphics_card.os, "name", "nt"),
        mock.patch.object(ctypes, "windll", fake_windll, create=True),
        mock.patch.object(graphics_card, "_windows_registry_vram_mb", return_value=12288),
        mock.patch.object(
            graphics_card,
            "_probe_windows_registry_display_devices",
            side_effect=AssertionError("registry fallback must not run with display rows"),
        ),
    ):
        devices = graphics_card._probe_windows_video_controllers()

    assert len(devices) == 1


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
    with (
        mock.patch.object(graphics_card.os, "name", "nt"),
        mock.patch.object(ctypes, "windll", fake_windll, create=True),
        mock.patch.object(graphics_card, "_windows_registry_vram_mb", return_value=8192) as memory,
    ):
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
    with (
        mock.patch.object(graphics_card.os, "name", "nt"),
        mock.patch.object(graphics_card, "_probe_windows_display_devices", return_value=[device]),
        mock.patch.object(graphics_card.shutil, "which", return_value="powershell"),
        mock.patch.object(
            graphics_card.subprocess, "run", side_effect=AssertionError("CIM must not run")
        ),
    ):
        devices = graphics_card._probe_windows_video_controllers()

    assert devices == [device]
