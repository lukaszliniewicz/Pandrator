"""Which graphics cards this computer has, and how much memory they carry.

Standard library only. ``pandrator/logic/graphics_card.py`` and
``pandrator_manager/components/graphics_card.py`` are the same file, byte for
byte, because neither package imports the other; a test compares them.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

GPU_VENDORS = {
    "0x1002": "AMD",
    "0x10de": "NVIDIA",
    "0x8086": "Intel",
    "0x106b": "Apple",
}


def _normalized_hex(value: object) -> str:
    raw = str(value or "").strip().lower()
    if not raw:
        return ""
    try:
        return f"0x{int(raw, 0):04x}"
    except ValueError:
        return raw


def _vendor_name(vendor_id: object = "", *labels: object) -> str:
    normalized_id = _normalized_hex(vendor_id)
    if normalized_id in GPU_VENDORS:
        return GPU_VENDORS[normalized_id]
    joined = " ".join(str(label or "") for label in labels).lower()
    if "nvidia" in joined:
        return "NVIDIA"
    if (
        "amd" in joined
        or "advanced micro devices" in joined
        or "ati" in joined
        or "radeon" in joined
    ):
        return "AMD"
    if "intel" in joined:
        return "Intel"
    if "apple" in joined:
        return "Apple"
    return "Unknown"


def _normalized_pci_bus_id(value: object) -> str:
    raw = str(value or "").strip().lower()
    match = re.fullmatch(r"([0-9a-f]+):([0-9a-f]{2}):([0-9a-f]{2})\.([0-7])", raw)
    if not match:
        return ""
    domain, bus, slot, function = match.groups()
    return f"{int(domain, 16):04x}:{bus}:{slot}.{function}"


def _pci_device_id(value: object) -> str:
    raw = str(value or "").strip()
    try:
        number = int(raw, 0)
    except ValueError:
        return _normalized_hex(raw)
    # nvidia-smi writes the vendor in the low 16 bits of pci.device_id.
    if number > 0xFFFF:
        number >>= 16
    return f"0x{number & 0xFFFF:04x}"


def _device(
    name: object,
    *,
    vendor_id: object = "",
    device_id: object = "",
    vram_mb: int | float | str | None = 0,
    source: str,
    apis: list[str] | None = None,
    bus_id: object = "",
) -> dict[str, Any]:
    normalized_vendor_id = _normalized_hex(vendor_id)
    normalized_device_id = _normalized_hex(device_id)
    try:
        normalized_vram = max(0, int(vram_mb or 0))
    except (TypeError, ValueError):
        normalized_vram = 0
    normalized_name = str(name or "GPU").strip() or "GPU"
    device = {
        "name": normalized_name,
        "vendor": _vendor_name(normalized_vendor_id, normalized_name),
        "vendor_id": normalized_vendor_id,
        "device_id": normalized_device_id,
        "vram_mb": normalized_vram,
        "sources": [source],
        "apis": sorted(set(apis or [])),
    }
    normalized_bus_id = _normalized_pci_bus_id(bus_id)
    if normalized_bus_id:
        device["_bus_id"] = normalized_bus_id
    return device


def _same_card(item: dict[str, Any], candidate: dict[str, Any]) -> bool:
    # One probe's rows are one card each, so two rows of it never merge.
    if set(item.get("sources", [])) & set(candidate.get("sources", [])):
        return False
    item_bus_id = str(item.get("_bus_id") or "")
    candidate_bus_id = str(candidate.get("_bus_id") or "")
    if item_bus_id and candidate_bus_id:
        return item_bus_id == candidate_bus_id
    if (
        candidate.get("vendor_id")
        and candidate.get("device_id")
        and item.get("vendor_id") == candidate.get("vendor_id")
        and item.get("device_id") == candidate.get("device_id")
    ):
        return True
    return str(item.get("name") or "").casefold() == str(candidate.get("name") or "").casefold()


def _merge_gpu_devices(devices: list[dict[str, Any]], candidates: list[dict[str, Any]]) -> None:
    for candidate in candidates:
        matching = next((item for item in devices if _same_card(item, candidate)), None)
        if matching is None:
            devices.append(candidate)
            continue
        if "vulkan" in candidate.get("sources", []):
            matching["name"] = candidate["name"]
        matching["vendor"] = (
            matching.get("vendor")
            if matching.get("vendor") != "Unknown"
            else candidate.get("vendor")
        )
        matching["vendor_id"] = matching.get("vendor_id") or candidate.get("vendor_id")
        matching["device_id"] = matching.get("device_id") or candidate.get("device_id")
        matching["vram_mb"] = max(
            int(matching.get("vram_mb") or 0), int(candidate.get("vram_mb") or 0)
        )
        matching["sources"] = sorted(
            set(matching.get("sources", [])) | set(candidate.get("sources", []))
        )
        matching["apis"] = sorted(set(matching.get("apis", [])) | set(candidate.get("apis", [])))
        if candidate.get("_bus_id") and not matching.get("_bus_id"):
            matching["_bus_id"] = candidate["_bus_id"]


def _probe_nvidia_smi(environment: Mapping[str, str] | None = None) -> list[dict[str, Any]]:
    executable = shutil.which("nvidia-smi")
    if not executable:
        return []
    try:
        result = subprocess.run(
            [
                executable,
                "--query-gpu=name,memory.total,pci.bus_id,pci.device_id",
                "--format=csv,noheader,nounits",
            ],
            env=environment,
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        )
        devices = []
        for line in result.stdout.splitlines():
            fields = [field.strip() for field in line.rsplit(",", 3)]
            if len(fields) != 4:
                continue
            name, memory, bus_id, device_id = fields
            devices.append(
                _device(
                    name,
                    vendor_id="0x10de",
                    device_id=_pci_device_id(device_id),
                    vram_mb=memory,
                    source="nvidia-smi",
                    apis=["cuda"],
                    bus_id=bus_id,
                )
            )
        return devices
    except (OSError, ValueError, subprocess.SubprocessError):
        return []


def _linux_pci_name(card: Path, environment: Mapping[str, str] | None = None) -> str:
    executable = shutil.which("lspci")
    if not executable:
        return ""
    try:
        slot = (card / "device").resolve().name
        result = subprocess.run(
            [executable, "-s", slot],
            env=environment,
            capture_output=True,
            text=True,
            timeout=3,
            check=True,
        )
        match = re.search(
            r"(?:VGA compatible controller|3D controller|Display controller):\s*(.+?)(?:\s+\(rev [^)]+\))?$",
            result.stdout.strip(),
        )
        return match.group(1).strip() if match else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _probe_linux_drm(
    root: Path | None = None, environment: Mapping[str, str] | None = None
) -> list[dict[str, Any]]:
    if not sys.platform.startswith("linux"):
        return []
    root = root or Path("/sys/class/drm")
    if not root.is_dir():
        return []
    devices: list[dict[str, Any]] = []
    for card in sorted(root.glob("card[0-9]*")):
        if not card.name.removeprefix("card").isdigit():
            continue
        try:
            vendor_id = (card / "device" / "vendor").read_text(encoding="ascii").strip()
            device_id = (card / "device" / "device").read_text(encoding="ascii").strip()
        except OSError:
            continue
        try:
            vram_bytes = int(
                (card / "device" / "mem_info_vram_total").read_text(encoding="ascii").strip()
            )
        except (OSError, ValueError):
            vram_bytes = 0
        vendor = _vendor_name(vendor_id)
        name = _linux_pci_name(card, environment) or f"{vendor} GPU ({_normalized_hex(device_id)})"
        devices.append(
            _device(
                name,
                vendor_id=vendor_id,
                device_id=device_id,
                vram_mb=vram_bytes // (1024 * 1024),
                source="linux-drm",
                bus_id=(card / "device").resolve().name,
            )
        )
    return devices


_WINDOWS_DISPLAY_CLASS_KEY = (
    r"System\CurrentControlSet\Control\Class"
    r"\{4d36e968-e325-11ce-bfc1-08002be10318}"
)
_WINDOWS_DISPLAY_SKIP_MARKERS = (
    "virtual",
    "remote display",
    "basic display",
    "indirect display",
)


def _windows_display_name_skipped(name: str) -> bool:
    folded = name.casefold()
    return any(marker in folded for marker in _WINDOWS_DISPLAY_SKIP_MARKERS)


def _windows_display_guid(device_key: object) -> str:
    match = re.search(r"\{[^{}]+\}", str(device_key or ""))
    return match.group(0).casefold() if match else ""


def _windows_vram_value_bytes(value: object) -> int:
    if isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value)
        return int.from_bytes(raw, "little") if len(raw) == 8 else 0
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float, str)):
        try:
            return max(0, int(value))
        except (TypeError, ValueError):
            return 0
    return 0


def _windows_vram_mb(value: object) -> int:
    return _windows_vram_value_bytes(value) // (1024 * 1024)


def _windows_registry_vram_mb(device_key: object) -> int:
    key_path = str(device_key or "").strip()
    if not key_path:
        return 0
    try:
        import winreg
    except ImportError:
        return 0
    subkey = re.sub(r"^\\Registry\\Machine\\", "", key_path, flags=re.IGNORECASE)
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, subkey) as key:
            value, _kind = winreg.QueryValueEx(key, "HardwareInformation.qwMemorySize")
    except (OSError, TypeError, ValueError):
        return 0
    return _windows_vram_mb(value)


def _probe_windows_display_devices() -> list[dict[str, Any]]:
    if os.name != "nt":
        return []
    try:
        import ctypes
        from ctypes import wintypes

        class DisplayDevice(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("DeviceName", wintypes.WCHAR * 32),
                ("DeviceString", wintypes.WCHAR * 128),
                ("StateFlags", wintypes.DWORD),
                ("DeviceID", wintypes.WCHAR * 128),
                ("DeviceKey", wintypes.WCHAR * 128),
            ]

        enum_display_devices = ctypes.windll.user32.EnumDisplayDevicesW
    except (AttributeError, ImportError, OSError):
        return []
    devices: list[dict[str, Any]] = []
    seen_guids: set[str] = set()
    index = 0
    while True:
        display = DisplayDevice()
        display.cb = ctypes.sizeof(DisplayDevice)
        if not enum_display_devices(None, index, ctypes.byref(display), 0):
            break
        index += 1
        name = str(display.DeviceString or "").strip()
        if not name or display.StateFlags & 0x00000008 or _windows_display_name_skipped(name):
            continue
        device_key = str(display.DeviceKey or "")
        guid = _windows_display_guid(device_key)
        if guid and guid in seen_guids:
            continue
        if guid:
            seen_guids.add(guid)
        pnp_id = str(display.DeviceID or "")
        vendor_match = re.search(r"VEN_([0-9A-F]{4})", pnp_id, re.IGNORECASE)
        device_match = re.search(r"DEV_([0-9A-F]{4})", pnp_id, re.IGNORECASE)
        devices.append(
            _device(
                name,
                vendor_id=f"0x{vendor_match.group(1)}" if vendor_match else "",
                device_id=f"0x{device_match.group(1)}" if device_match else "",
                vram_mb=_windows_registry_vram_mb(device_key),
                source="windows-display-api",
            )
        )
    return devices


def _probe_windows_registry_display_devices() -> list[dict[str, Any]]:
    if os.name != "nt":
        return []
    try:
        import winreg
    except ImportError:
        return []
    try:
        class_key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _WINDOWS_DISPLAY_CLASS_KEY)
    except (OSError, TypeError, ValueError):
        return []
    devices: list[dict[str, Any]] = []
    with class_key:
        index = 0
        while True:
            try:
                subkey_name = winreg.EnumKey(class_key, index)
            except (OSError, TypeError, ValueError):
                break
            index += 1
            subkey = f"{_WINDOWS_DISPLAY_CLASS_KEY}\\{subkey_name}"
            try:
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, subkey) as key:
                    description, _ = winreg.QueryValueEx(key, "DriverDesc")
                    matching_id, _ = winreg.QueryValueEx(key, "MatchingDeviceId")
                    try:
                        memory, _ = winreg.QueryValueEx(key, "HardwareInformation.qwMemorySize")
                    except (OSError, TypeError, ValueError):
                        memory = 0
            except (OSError, TypeError, ValueError):
                continue
            name = str(description or "").strip()
            pci_id = str(matching_id or "").strip()
            if (
                not name
                or _windows_display_name_skipped(name)
                or not pci_id.upper().startswith("PCI\\")
            ):
                continue
            vendor_match = re.search(r"VEN_([0-9A-F]{4})", pci_id, re.IGNORECASE)
            device_match = re.search(r"DEV_([0-9A-F]{4})", pci_id, re.IGNORECASE)
            if not vendor_match or not device_match:
                continue
            devices.append(
                _device(
                    name,
                    vendor_id=f"0x{vendor_match.group(1)}",
                    device_id=f"0x{device_match.group(1)}",
                    vram_mb=_windows_vram_mb(memory),
                    source="windows-display-registry",
                )
            )
    return devices


def _probe_windows_video_controllers() -> list[dict[str, Any]]:
    if os.name != "nt":
        return []
    devices = _probe_windows_display_devices()
    if devices:
        return devices
    return _probe_windows_registry_display_devices()


def _memory_label_mb(value: object) -> int:
    match = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*(GB|MB)", str(value or ""), re.IGNORECASE)
    if not match:
        return 0
    amount = float(match.group(1))
    return int(amount * 1024) if match.group(2).upper() == "GB" else int(amount)


def _probe_macos_displays(environment: Mapping[str, str] | None = None) -> list[dict[str, Any]]:
    if sys.platform != "darwin":
        return []
    executable = shutil.which("system_profiler")
    if not executable:
        return []
    try:
        result = subprocess.run(
            [executable, "SPDisplaysDataType", "-json"],
            env=environment,
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        payload = json.loads(result.stdout or "{}")
    except (OSError, ValueError, json.JSONDecodeError, subprocess.SubprocessError):
        return []
    devices: list[dict[str, Any]] = []
    for row in payload.get("SPDisplaysDataType", []):
        if not isinstance(row, dict):
            continue
        name = str(row.get("sppci_model") or row.get("_name") or "").strip()
        if not name:
            continue
        devices.append(
            _device(
                name,
                vendor_id="0x106b"
                if "apple" in f"{name} {row.get('spdisplays_vendor', '')}".casefold()
                else "",
                device_id=row.get("spdisplays_device-id"),
                vram_mb=_memory_label_mb(
                    row.get("spdisplays_vram") or row.get("spdisplays_vram_shared")
                ),
                source="macos-system-profiler",
                apis=["metal"],
            )
        )
    return devices


def _probe_vulkan(environment: Mapping[str, str] | None = None) -> list[dict[str, Any]]:
    executable = shutil.which("vulkaninfo")
    if not executable:
        return []
    try:
        result = subprocess.run(
            [executable, "--summary"],
            env=environment,
            capture_output=True,
            text=True,
            timeout=8,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    devices: list[dict[str, Any]] = []
    for block in re.split(r"(?m)^GPU\d+:\s*$", result.stdout)[1:]:
        values = dict(
            re.findall(r"(?m)^\s*(deviceName|deviceType|vendorID|deviceID)\s*=\s*(.+?)\s*$", block)
        )
        name = str(values.get("deviceName") or "").strip()
        device_type = str(values.get("deviceType") or "").strip()
        if not name or "CPU" in device_type or "llvmpipe" in name.casefold():
            continue
        devices.append(
            _device(
                name,
                vendor_id=values.get("vendorID"),
                device_id=values.get("deviceID"),
                source="vulkan",
                apis=["vulkan"],
            )
        )
    return devices


def probe_gpu(environment: Mapping[str, str] | None = None) -> dict[str, Any]:
    """The cards, as the system's own programs and folders name them.

    ``environment`` is for those programs; a packaged Manager has to give them
    one without its own libraries.
    """

    devices: list[dict[str, Any]] = []
    for candidates in (
        _probe_nvidia_smi(environment),
        _probe_linux_drm(environment=environment),
        _probe_windows_video_controllers(),
        _probe_macos_displays(environment),
    ):
        _merge_gpu_devices(devices, candidates)
    # Linux DRM has reliable memory data while Vulkan usually provides the
    # friendlier marketing name. On Windows/macOS the native display APIs are
    # sufficient and avoid making every capability refresh wait on vulkaninfo.
    if sys.platform.startswith("linux") or not devices:
        _merge_gpu_devices(devices, _probe_vulkan(environment))

    for device in devices:
        device.pop("_bus_id", None)
        device["integrated"] = is_integrated(device)
    maximum = max((int(item.get("vram_mb") or 0) for item in devices), default=0)
    if not devices:
        guidance = "No hardware GPU was found through NVIDIA, operating-system display APIs, Linux DRM, or Vulkan."
    elif maximum >= 24_000:
        guidance = "Larger local models are practical, but reserve VRAM for speech services used at the same time."
    elif maximum >= 12_000:
        guidance = "Prefer a medium quantized local model and leave headroom for concurrent speech services."
    elif maximum >= 6_000:
        guidance = "Prefer compact quantized local models and conservative context lengths."
    elif maximum:
        guidance = "Use very compact local models, CPU offload, or a remote provider."
    else:
        guidance = "GPU memory could not be read; choose models using the serving endpoint's own memory report."
    if devices and any(item.get("vendor") != "NVIDIA" for item in devices):
        guidance += " Detection confirms hardware presence; each service still needs a compatible Vulkan, ROCm, DirectML, VA-API, or vendor backend."
    return {"available": bool(devices), "devices": devices, "guidance": guidance}


# AMD names that mean the graphics share the processor's chip.
_AMD_PROCESSOR_GRAPHICS = re.compile(
    r"vega \d+ (?:mobile )?graphics|\(tm\) graphics|radeon graphics$|\b[6-8]\d0m\b"
    r"|raven ridge|picasso|renoir|lucienne|cezanne|barcelo|rembrandt|raphael|phoenix"
    r"|hawk ?point|mendocino|granite ridge|strix|van ?gogh",
    re.IGNORECASE,
)
_AMD_CARD = re.compile(r"\bRX\b|radeon pro\b|radeon vii|firepro|instinct|navi ?\d", re.IGNORECASE)
_ARC_CARD = re.compile(r"\barc\b.*\b[AB]\d{3}|\bDG2\b|battlemage", re.IGNORECASE)


def is_integrated(device: dict[str, Any]) -> bool | None:
    """Whether the graphics are part of the processor, or None if it cannot be told."""

    vendor = device.get("vendor")
    name = str(device.get("name") or "")
    if vendor == "NVIDIA":
        return False
    if vendor == "Apple":
        return True
    if "GPU (0x" in name:
        # Only the numbers are known.
        return None
    if vendor == "Intel":
        return not _ARC_CARD.search(name)
    if vendor == "AMD":
        if _AMD_PROCESSOR_GRAPHICS.search(name):
            return True
        if _AMD_CARD.search(name):
            return False
    return None
