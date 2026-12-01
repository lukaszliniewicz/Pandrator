"""Report the oldest glibc each audio.cpp runtime archive needs.

Run this whenever the audio.cpp pin changes, before writing the new digests
into ``pandrator_manager/components/audiocpp.py``: its result is the
``minimum_glibc`` the Manager checks before it downloads anything. Each
archive's ELF members are handed to ``objdump -T`` and their highest
``GLIBC_<version>`` symbol version is the floor. Needs ``objdump`` (GNU
binutils) only when an archive holds an ELF file; Python standard library
only.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from collections.abc import Iterator
from pathlib import Path

_GLIBC_VERSION = re.compile(rb"\bGLIBC_(\d+(?:\.\d+)+)\b")
_ELF_MAGIC = b"\x7fELF"


def _elf_members(archive: Path) -> Iterator[bytes]:
    """Yield the bytes of every regular member that starts with the ELF magic."""

    if archive.name.endswith((".tar.gz", ".tgz")):
        with tarfile.open(archive, "r:gz") as opened:
            for member in opened.getmembers():
                if not member.isfile():
                    continue
                extracted = opened.extractfile(member)
                if extracted is None:
                    continue
                with extracted:
                    head = extracted.read(len(_ELF_MAGIC))
                    if head != _ELF_MAGIC:
                        continue
                    yield head + extracted.read()
        return
    if archive.name.endswith(".zip"):
        with zipfile.ZipFile(archive) as opened:
            for name in opened.namelist():
                if name.endswith("/"):
                    continue
                with opened.open(name) as member:
                    head = member.read(len(_ELF_MAGIC))
                    if head != _ELF_MAGIC:
                        continue
                    yield head + member.read()
        return
    raise SystemExit(f"{archive.name}: not a .tar.gz or .zip archive")


def _symbol_versions(objdump: str, executable: bytes) -> set[tuple[int, ...]]:
    with tempfile.NamedTemporaryFile(suffix=".elf") as temporary:
        temporary.write(executable)
        temporary.flush()
        result = subprocess.run(
            [objdump, "-T", temporary.name],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    if result.returncode:
        raise SystemExit("objdump could not read an archive member")
    return {
        tuple(int(part) for part in match.decode("ascii").split("."))
        for match in _GLIBC_VERSION.findall(result.stdout)
    }


def highest_glibc_version(archive: Path, objdump: str | None) -> str:
    """The highest GLIBC_ version any ELF member of the archive names."""

    highest: tuple[int, ...] | None = None
    for executable in _elf_members(archive):
        if objdump is None:
            print("objdump was not found; install GNU binutils.", file=sys.stderr)
            raise SystemExit(2)
        for version in _symbol_versions(objdump, executable):
            if highest is None or version > highest:
                highest = version
    if highest is None:
        return "none"
    return ".".join(str(part) for part in highest)


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    archives = [Path(item) for item in arguments]
    if not archives:
        print("usage: audio_cpp_glibc_floor.py ARCHIVE [ARCHIVE ...]", file=sys.stderr)
        return 2
    objdump = shutil.which("objdump")
    for archive in archives:
        if not archive.is_file():
            print(f"{archive.name}: no such file", file=sys.stderr)
            return 2
        print(f"{archive.name} {highest_glibc_version(archive, objdump)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
