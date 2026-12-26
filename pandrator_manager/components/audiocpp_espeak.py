"""The eSpeak NG library and data audio.cpp's phonemizer loads.

Upstream's portable builds leave eSpeak out (it is GPL-3.0) and expect an
installed one, which Windows never has. Kokoro, ZipVoice, sanoTTS, Inflect,
KittenTTS, Kale and Piper turn text into phonemes with it. Every audio.cpp slot
therefore gets its own copy, taken from a pinned PyPI wheel; the Python loader
in that wheel is not used.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import stat
import zipfile
from dataclasses import dataclass
from importlib.resources import files as package_files
from pathlib import Path, PurePosixPath
from typing import Callable

from ..artifacts.download import ArtifactDownloader, ArtifactSpec

ESPEAK_NG_VERSION = "1.52.0"
RESOURCE_DIRECTORY = "espeak-ng"
DATA_DIRECTORY = "espeak-ng-data"
MANIFEST_NAME = "install.json"
_LINUX_DATA = f"/proc/self/cwd/{RESOURCE_DIRECTORY}/{DATA_DIRECTORY}"
# Kokoro reads the environment; these take session options only.
SESSION_OPTION_FAMILIES = frozenset(
    {"inflect_v2", "kale_tts", "kitten_tts", "piper_tts", "sanotts", "zipvoice"}
)
_WHEEL_DATA = f"espeakng_loader/{DATA_DIRECTORY}/"
_MAXIMUM_DATA_BYTES = 64 * 1024**2
# Over every data file's name and content, the same in all of the wheels.
DATA_SHA256 = "a72edde56a41f81e02b4f5d7a509f56fecebc2f8c0fec0b3f7f13179afe43697"


@dataclass(frozen=True, slots=True)
class EspeakAsset:
    artifact: ArtifactSpec
    member: str
    library_sha256: str
    filename: str


ESPEAK_ASSETS = {
    "linux": EspeakAsset(
        ArtifactSpec(
            url="https://files.pythonhosted.org/packages/de/1e/25ec5ab07528c0fbb215a61800a38eca05c8a99445515a02d7fa5debcb32/espeakng_loader-0.2.4-py3-none-manylinux_2_17_x86_64.manylinux2014_x86_64.whl",
            sha256="08721baf27d13d461f6be6eed9a65277e70d68234ff484fd8b9897b222cdcb6d",
            size_bytes=10_078_484,
            filename="espeakng_loader-0.2.4-py3-none-manylinux_2_17_x86_64.manylinux2014_x86_64.whl",
        ),
        "espeakng_loader/libespeak-ng.so",
        "b15ce0803b26254e8a0d088c6b9281a2637b2b02613147cc320cfdefaf2c3ccf",
        "libespeak-ng.so.1",
    ),
    "windows": EspeakAsset(
        ArtifactSpec(
            url="https://files.pythonhosted.org/packages/9d/ed/a3d872fbad4f3a3f3db0e8c31768ab14e77cd77306de16b8b20b1e1df7ea/espeakng_loader-0.2.4-py3-none-win_amd64.whl",
            sha256="41f1e08ac9deda2efd1ea9de0b81dab9f5ae3c4b24284f76533d0a7b1dd7abd7",
            size_bytes=9_437_292,
            filename="espeakng_loader-0.2.4-py3-none-win_amd64.whl",
        ),
        "espeakng_loader/espeak-ng.dll",
        "646d387acbc7ac2aa45e3625aa00a6835ae5d446ff8b0748298c3900b4dde258",
        "espeak-ng.dll",
    ),
}


def espeak_environment(root: Path, system: str) -> dict[str, str]:
    """Name the slot's own copy; a slot from an older Manager has none.

    The paths are relative to the slot, which is the server's working folder.
    audio.cpp makes the one it is given for the data absolute, and eSpeak cannot
    open every absolute path: at most 160 bytes on Linux, so there the working
    folder goes by its short name, and on Windows none with letters outside the
    system's code page (`C:\\Users\\Łukasz`), so there eSpeak's own variable
    names the data.
    """
    asset = ESPEAK_ASSETS.get(system.casefold())
    if asset is None:
        return {}
    support = root / RESOURCE_DIRECTORY
    if not (support / asset.filename).is_file() or not (support / DATA_DIRECTORY).is_dir():
        return {}
    library = {"AUDIOCPP_ESPEAK_LIBRARY": f"{RESOURCE_DIRECTORY}/{asset.filename}"}
    if system.casefold() == "windows":
        return {**library, "ESPEAK_DATA_PATH": RESOURCE_DIRECTORY}
    return {**library, "AUDIOCPP_ESPEAK_DATA": _LINUX_DATA}


def espeak_session_options(family: str, system: str) -> dict[str, str]:
    """What server.json tells a model that does not read the environment."""
    asset = ESPEAK_ASSETS.get(system.casefold())
    if asset is None or family not in SESSION_OPTION_FAMILIES:
        return {}
    options = {f"{family}.espeak_library_path": f"{RESOURCE_DIRECTORY}/{asset.filename}"}
    if system.casefold() != "windows":
        options[f"{family}.espeak_data_path"] = _LINUX_DATA
    return options


def _data_digest(data: Path) -> str:
    digest = hashlib.sha256()
    for name, path in sorted(
        (_WHEEL_DATA + path.relative_to(data).as_posix(), path)
        for path in data.rglob("*")
        if path.is_file()
    ):
        digest.update(name.encode() + b"\0" + path.read_bytes())
    return digest.hexdigest()


def _recipe(asset: EspeakAsset) -> dict[str, str]:
    return {
        "version": ESPEAK_NG_VERSION,
        "wheel_sha256": asset.artifact.sha256,
        "library_sha256": asset.library_sha256,
        "data_sha256": DATA_SHA256,
    }


def espeak_ready(slot: Path, system: str) -> bool:
    asset = ESPEAK_ASSETS.get(system.casefold())
    if asset is None:
        return True
    support = slot / RESOURCE_DIRECTORY
    try:
        return (
            json.loads((support / MANIFEST_NAME).read_text(encoding="utf-8")) == _recipe(asset)
            and hashlib.sha256((support / asset.filename).read_bytes()).hexdigest()
            == asset.library_sha256
            and _data_digest(support / DATA_DIRECTORY) == DATA_SHA256
        )
    except (OSError, ValueError):
        return False


def _data_members(archive: zipfile.ZipFile) -> list[tuple[zipfile.ZipInfo, PurePosixPath]]:
    members: list[tuple[zipfile.ZipInfo, PurePosixPath]] = []
    for info in archive.infolist():
        if not info.filename.startswith(_WHEEL_DATA) or info.is_dir():
            continue
        relative = PurePosixPath(info.filename.removeprefix(_WHEEL_DATA))
        if (
            relative.is_absolute()
            or ".." in relative.parts
            or "\\" in info.filename
            or stat.S_ISLNK(info.external_attr >> 16)
        ):
            raise ValueError("The eSpeak NG archive contains an unsafe path.")
        members.append((info, relative))
    if not members or sum(info.file_size for info, _ in members) > _MAXIMUM_DATA_BYTES:
        raise ValueError("The eSpeak NG archive does not contain the expected data.")
    return members


def espeak_download_bytes(system: str) -> int:
    asset = ESPEAK_ASSETS.get(system.casefold())
    return int(asset.artifact.size_bytes or 0) if asset else 0


def prepare_espeak(
    slot: Path,
    *,
    system: str,
    cache_root: Path,
    downloader: ArtifactDownloader,
    check_cancelled: Callable[[], None],
) -> dict[str, str]:
    """Put the pinned library, its data and its licence into the slot."""
    asset = ESPEAK_ASSETS.get(system.casefold())
    if asset is None:
        return {}
    check_cancelled()
    wheel = downloader.download(asset.artifact, cache_root / str(asset.artifact.filename))
    support = slot / RESOURCE_DIRECTORY
    if support.exists():
        shutil.rmtree(support)
    data = support / DATA_DIRECTORY
    data.mkdir(parents=True)
    with zipfile.ZipFile(wheel) as archive:
        (support / asset.filename).write_bytes(archive.read(asset.member))
        for info, relative in _data_members(archive):
            check_cancelled()
            target = data.joinpath(*relative.parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(archive.read(info))
    (support / "NOTICE.txt").write_bytes(
        package_files("pandrator_manager").joinpath("espeak-ng-NOTICE.txt").read_bytes()
    )
    recipe = _recipe(asset)
    (support / MANIFEST_NAME).write_text(
        json.dumps(recipe, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    if not espeak_ready(slot, system):
        raise ValueError("The eSpeak NG files failed SHA-256 verification.")
    return recipe
