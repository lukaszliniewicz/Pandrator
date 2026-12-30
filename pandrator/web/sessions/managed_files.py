"""Files of the library by their stored paths, found and removed without following links."""

from __future__ import annotations

import os
import stat
from pathlib import Path

_JUNCTION = 0xA0000003  # IO_REPARSE_TAG_MOUNT_POINT, which Python names on Windows only


class ManagedFiles:
    """Managed files by their stored paths. A folder is checked once, not for each file in it."""

    def __init__(self, root: Path):
        self.root = root.resolve(strict=True)
        self._folders: dict[tuple[str, ...], Path] = {(): self.root}

    def _folder(self, parts: tuple[str, ...], relative: str) -> Path:
        known = self._folders.get(parts)
        if known is not None:
            return known
        path = self._folder(parts[:-1], relative) / parts[-1]
        try:
            info = path.lstat()
        except FileNotFoundError:
            pass
        else:
            if stat.S_ISLNK(info.st_mode):
                raise ValueError(f"Symlink in managed path: {relative}")
            # A junction of Windows leads elsewhere as well.
            if getattr(info, "st_reparse_tag", 0) == _JUNCTION:
                raise ValueError(f"Path escapes managed root: {relative}")
        self._folders[parts] = path
        return path

    @staticmethod
    def parts(relative: str) -> tuple[str, ...]:
        """The path as stored, without "./" and doubled separators; never one that climbs."""
        candidate = Path(relative)
        if candidate.is_absolute() or not candidate.parts or ".." in candidate.parts:
            raise ValueError(f"Unsafe managed path: {relative}")
        return candidate.parts

    def find(self, relative: str) -> tuple[Path, os.stat_result | None]:
        """The file and what the disk says about it, or None for one that is not there.

        Refuses traversal, symlinks at every step, and what is not a regular file.
        """
        parts = self.parts(relative)
        path = self._folder(parts[:-1], relative) / parts[-1]
        try:
            info = path.lstat()
        except FileNotFoundError:
            return path, None
        if stat.S_ISLNK(info.st_mode):
            raise ValueError(f"Symlink in managed path: {relative}")
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"Managed path is not a regular file: {relative}")
        return path, info

    def canonical(self, relative: str) -> str:
        self.find(relative)
        return "/".join(self.parts(relative))


def remove_managed_entry(root: Path, relative: str, *, directory: bool = False) -> None:
    """Remove through no-follow directory descriptors where supported."""
    path = root / relative
    if (
        os.open not in os.supports_dir_fd
        or (os.rmdir if directory else os.unlink) not in os.supports_dir_fd
    ):
        if directory:
            path.rmdir()
        else:
            path.unlink(missing_ok=True)
        return
    parts = Path(relative).parts
    descriptors: list[int] = []
    try:
        flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0)
        parent_fd = os.open(root, flags)
        descriptors.append(parent_fd)
        for part in parts[:-1]:
            parent_fd = os.open(part, flags, dir_fd=parent_fd)
            descriptors.append(parent_fd)
        name = parts[-1]
        if directory:
            os.rmdir(name, dir_fd=parent_fd)
        else:
            try:
                mode = os.stat(name, dir_fd=parent_fd, follow_symlinks=False).st_mode
            except FileNotFoundError:
                return
            if not stat.S_ISREG(mode):
                raise ValueError(f"Managed path is no longer a regular file: {relative}")
            os.unlink(name, dir_fd=parent_fd)
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)
