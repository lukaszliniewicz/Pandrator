"""What "Text recognition" is made of: a Python of its own, its models, and a small program.

The folder ``pandrator_manager/text_recognition`` holds all of it: the packages
(``pixi.toml`` and ``pixi.lock``, for Linux and Windows), the models with their
digests (``models.json``) and the program that Pandrator starts (``worker.py``).
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from functools import lru_cache
from importlib.resources import files as package_files
from typing import Any

from ..artifacts.download import ArtifactSpec

COMPONENT_ID = "text_recognition"
RECEIPT_NAME = "install.json"
WORKER_NAME = "worker.py"
MANIFEST_NAME = "pixi.toml"
_FILES = (MANIFEST_NAME, "pixi.lock", "models.json", WORKER_NAME)
# The first number of the answers worker.py gives; Pandrator reads no other.
PROTOCOL = 1


@dataclass(frozen=True, slots=True)
class PackageSizes:
    """The packages of the environment, without the models. Measured with this lock file."""

    download_bytes: int
    installed_bytes: int


PACKAGE_SIZES = {
    "linux": PackageSizes(193_235_597, 550_779_761),
    "windows": PackageSizes(149_737_153, 427_700_000),
}


def _read(name: str) -> bytes:
    content = package_files("pandrator_manager").joinpath("text_recognition", name).read_bytes()
    # A checkout on Windows may have changed the line ends.
    return content.replace(b"\r\n", b"\n")


@lru_cache(maxsize=1)
def component_files() -> dict[str, bytes]:
    """The files that go into the component's folder as they are."""

    return {name: _read(name) for name in _FILES}


@lru_cache(maxsize=1)
def model_artifacts() -> tuple[ArtifactSpec, ...]:
    catalogue: dict[str, Any] = json.loads(component_files()["models.json"])
    # The others lie in the wheel of RapidOCR, and pixi.lock names its digest.
    fetched = [item for item in catalogue["recognition"] if "url" in item]
    return tuple(
        ArtifactSpec(
            url=str(part["url"]),
            sha256=str(part["sha256"]),
            size_bytes=int(part["bytes"]),
            filename=str(part["file"]),
        )
        for item in fetched
        for part in (item, item["characters"])
    )


def model_bytes() -> int:
    return sum(int(item.size_bytes or 0) for item in model_artifacts())


def package_sizes(system: str) -> PackageSizes:
    return PACKAGE_SIZES["windows" if system.casefold() == "windows" else "linux"]


@lru_cache(maxsize=1)
def component_revision() -> str:
    """Another one whenever any of the files is another, and with them a package or a model."""

    digest = hashlib.sha256()
    for name, content in component_files().items():
        digest.update(name.encode("ascii") + b"\0" + content + b"\0")
    return f"ocr-{digest.hexdigest()[:12]}"


def environment_python(system: str) -> str:
    """Where the environment's Python is, in the component's folder."""

    program = "python.exe" if system.casefold() == "windows" else "bin/python"
    return f".pixi/envs/default/{program}"
