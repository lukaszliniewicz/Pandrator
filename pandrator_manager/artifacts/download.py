"""HTTPS-only, size-bounded, digest-verified downloads."""

from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import re
import socket
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Callable, Mapping
from urllib.parse import urljoin, urlparse

import requests

from ..context import CancellationSignal, CancellationToken
from ..errors import CancellationRequested
from ..failures import RETRY_DELAYS, IncompleteDownload, is_transient, name_download
from ..file_lock import FileLock
from ..tls import select_ca_bundle

logger = logging.getLogger(__name__)

# A line that writes nothing for half a minute ends this attempt, so the next
# one can go on from the bytes already kept.
READ_TIMEOUT_SECONDS = 30
# A fault that adds less than this to the kept part still counts as an attempt.
_PROGRESS_BYTES = 64 * 1024
# How long a finished file waits for a virus scanner or a second download.
_BUSY_FILE_DELAYS = (0.1, 0.3, 1, 2, 5)
# Never wait longer than five minutes on a server that asks for a rate limit.
MAXIMUM_RETRY_AFTER_SECONDS = 5 * 60
RATE_LIMIT_RETRIES = 2


def _write_part_data(
    handle,
    digest,
    data: bytes,
    *,
    total_written: int,
    whole_size: int | None,
    maximum_bytes: int,
    on_progress: Callable[[int, int | None], None] | None,
) -> None:
    if total_written > maximum_bytes:
        raise ValueError("Artifact exceeds the configured maximum size.")
    digest.update(data)
    handle.write(data)
    if on_progress is not None:
        on_progress(total_written, whole_size)


def _is_broken_stream(error: BaseException) -> bool:
    names: set[str] = set()
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        names.add(type(current).__name__)
        current = current.__cause__ or current.__context__
    if names.intersection(
        {
            "IncompleteRead",
            "ProtocolError",
            "ChunkedEncodingError",
            "ConnectionResetError",
            "ConnectionAbortedError",
            "BrokenPipeError",
            "ReadTimeoutError",
        }
    ):
        return True
    return isinstance(error, (requests.RequestException, ConnectionError, TimeoutError))


def _is_read_timeout(error: BaseException) -> bool:
    current: BaseException | None = error
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if type(current).__name__ in {"ReadTimeout", "ReadTimeoutError"}:
            return True
        current = current.__cause__ or current.__context__
    return False


def _retry_after_seconds(value: str | None) -> float | None:
    if not value:
        return None
    text = value.strip()
    try:
        return min(max(0.0, float(text)), MAXIMUM_RETRY_AFTER_SECONDS)
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return min(
        max(0.0, (when - datetime.now(timezone.utc)).total_seconds()),
        MAXIMUM_RETRY_AFTER_SECONDS,
    )


@dataclass(frozen=True, slots=True)
class ArtifactSpec:
    url: str
    sha256: str
    size_bytes: int | None = None
    filename: str | None = None

    def __post_init__(self) -> None:
        if urlparse(self.url).scheme.lower() != "https":
            raise ValueError("Artifact downloads require HTTPS.")
        digest = self.sha256.strip().lower()
        if len(digest) != 64 or any(value not in "0123456789abcdef" for value in digest):
            raise ValueError("Artifact SHA-256 must be a 64-character hexadecimal digest.")
        if self.size_bytes is not None and self.size_bytes < 0:
            raise ValueError("Artifact size cannot be negative.")


@dataclass(frozen=True, slots=True)
class ArtifactDownloadResult:
    """Verified artifact path and the acquisition decision that produced it."""

    path: Path
    cache_reused: bool


def _wake_reader(response) -> None:
    """End a read of ``response`` that waits in another thread."""

    if os.name == "nt":
        # Windows wakes a waiting read only when the connection is closed.
        # Taking it out of its owner keeps that one from closing it again.
        shutdown = getattr(response.raw, "_sock_shutdown", None)
        connection = getattr(shutdown, "__self__", None)
        if isinstance(connection, socket.socket):
            socket.close(connection.detach())
            return
    response.raw.shutdown()


class ArtifactDownloader:
    def __init__(
        self,
        *,
        cancellation: CancellationSignal | None = None,
        session: requests.Session | None = None,
        environment: Mapping[str, str] | None = None,
        maximum_bytes: int = 32 * 1024 * 1024 * 1024,
        maximum_redirects: int = 10,
        on_progress: Callable[[int, int | None], None] | None = None,
        on_resume: Callable[[int, int | None], None] | None = None,
        retry_delays: tuple[float, ...] | None = None,
    ) -> None:
        # Called with the bytes written and the size the server declared.
        self.on_progress = on_progress
        self.on_resume = on_resume
        self.retry_delays = RETRY_DELAYS if retry_delays is None else retry_delays
        self.cancellation = cancellation or CancellationToken()
        self.session = session or requests.Session()
        self.environment = dict(os.environ if environment is None else environment)
        self.maximum_bytes = int(maximum_bytes)
        self.maximum_redirects = max(0, int(maximum_redirects))
        self.verify = str(select_ca_bundle(self.environment).path)

    @staticmethod
    def matches(path: Path, spec: ArtifactSpec) -> bool:
        try:
            size = path.stat().st_size
        except OSError:
            return False
        if spec.size_bytes is not None and size != spec.size_bytes:
            return False
        digest = hashlib.sha256()
        try:
            with path.open("rb") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(chunk)
        except OSError:
            return False
        return digest.hexdigest().lower() == spec.sha256.lower()

    def download(
        self,
        spec: ArtifactSpec,
        destination: Path,
        *,
        offline: bool = False,
    ) -> Path:
        return self.download_with_result(spec, destination, offline=offline).path

    def download_with_result(
        self,
        spec: ArtifactSpec,
        destination: Path,
        *,
        offline: bool = False,
    ) -> ArtifactDownloadResult:
        destination = destination.expanduser().resolve(strict=False)
        destination.parent.mkdir(parents=True, exist_ok=True)
        if spec.size_bytes is not None and spec.size_bytes > self.maximum_bytes:
            raise ValueError("Artifact exceeds the configured maximum size.")
        if destination.is_file() and self.matches(destination, spec):
            return ArtifactDownloadResult(destination, True)
        if offline:
            raise FileNotFoundError(
                "The verified artifact is not available in the local cache."
            )
        self._cleanup_stale_parts(destination)
        delays = (*self.retry_delays, None)
        index = 0
        longest = 0
        part = self._part_path(spec, destination)
        while True:
            try:
                self._fetch(spec, destination)
                break
            except Exception as error:
                if not is_transient(error):
                    raise
                # A fault after the kept part grew by real progress restarts
                # the delays; a retry that stays at the same place does not.
                try:
                    size = part.stat().st_size
                except OSError:
                    size = 0
                reached_end = (
                    spec.size_bytes is not None and size >= spec.size_bytes
                )
                advanced = size >= longest + _PROGRESS_BYTES or reached_end
                longest = max(longest, size)
                if advanced:
                    index = 0
                delay = delays[min(index, len(delays) - 1)]
                if delay is None:
                    name_download(error, spec.filename or destination.name)
                    raise
                self._wait(delay)
                index += 1
        return ArtifactDownloadResult(destination, False)

    def _wait(self, seconds: float) -> None:
        deadline = time.monotonic() + seconds
        while True:
            self.cancellation.raise_if_requested()
            left = deadline - time.monotonic()
            if left <= 0:
                return
            time.sleep(min(0.2, left))

    @staticmethod
    def _part_path(spec: ArtifactSpec, destination: Path) -> Path:
        return destination.parent / (
            f".{destination.name}.{spec.sha256.lower()[:16]}.part"
        )

    @staticmethod
    def _cleanup_stale_parts(destination: Path) -> None:
        cutoff = time.time() - 14 * 24 * 60 * 60
        try:
            candidates = list(destination.parent.glob(".*.part"))
        except OSError:
            return
        for candidate in candidates:
            # A download that runs writes to its part and holds the lock on it.
            lock = FileLock(candidate.with_name(candidate.name + ".lock"))
            try:
                if candidate.stat().st_mtime >= cutoff or not lock.acquire():
                    continue
                if candidate.stat().st_mtime < cutoff:
                    ArtifactDownloader._discard_part(candidate)
            except OSError:
                continue
            finally:
                lock.release()

    @staticmethod
    def _etag_path(part: Path) -> Path:
        return part.with_name(part.name + ".etag")

    @classmethod
    def _discard_part(cls, part: Path) -> None:
        part.unlink(missing_ok=True)
        cls._etag_path(part).unlink(missing_ok=True)

    def _read_etag(self, part: Path) -> str | None:
        try:
            value = self._etag_path(part).read_text(encoding="utf-8").strip()
        except OSError:
            return None
        return value or None

    @classmethod
    def _write_etag(cls, part: Path, response) -> None:
        raw = response.headers.get("ETag")
        # A weak ETag cannot guard a Range: servers answer 200 every time.
        etag = raw.strip() if raw and not raw.strip().startswith("W/") else None
        path = cls._etag_path(part)
        if etag:
            path.write_text(etag + "\n", encoding="utf-8")
        else:
            path.unlink(missing_ok=True)

    def _hash_part(self, part: Path) -> tuple[int, hashlib._Hash]:
        digest = hashlib.sha256()
        size = 0
        with part.open("rb") as handle:
            while True:
                self.cancellation.raise_if_requested()
                chunk = handle.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                digest.update(chunk)
        return size, digest

    @staticmethod
    def _response_chunks(response):
        raw = getattr(response, "raw", None)
        if raw is not None and hasattr(raw, "read1"):
            try:
                while True:
                    chunk = raw.read1(1024 * 1024, decode_content=True)
                    if not chunk:
                        return
                    yield chunk
            except TypeError:
                pass
        yield from response.iter_content(chunk_size=1024 * 1024)

    @staticmethod
    def _parse_content_range(value: str | None) -> tuple[int, int, int] | None:
        if not value:
            return None
        match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", value.strip())
        if match is None:
            return None
        start, end, total = (int(group) for group in match.groups())
        if start > end or end >= total:
            return None
        return start, end, total

    def _fetch(self, spec: ArtifactSpec, destination: Path) -> None:
        deterministic = self._part_path(spec, destination)
        lock = FileLock(deterministic.with_name(deterministic.name + ".lock"))
        try:
            locked = lock.acquire()
        except OSError:
            locked = False
        if locked:
            part = deterministic
        else:
            descriptor, random_name = tempfile.mkstemp(
                prefix=f".{destination.name}.",
                suffix=".part",
                dir=destination.parent,
            )
            os.close(descriptor)
            part = Path(random_name)
            lock = FileLock(part.with_name(part.name + ".lock"))
            with contextlib.suppress(OSError):
                lock.acquire()
        try:
            self._fetch_part(spec, destination, part, resume=locked)
        finally:
            try:
                if not locked:
                    self._when_free(lambda: part.unlink(missing_ok=True))
            except PermissionError:
                logger.warning("Another program holds %s; a later download clears it away.", part)
            finally:
                lock.release()

    def _fetch_part(
        self,
        spec: ArtifactSpec,
        destination: Path,
        part: Path,
        *,
        resume: bool,
    ) -> None:
        n = 0
        digest = hashlib.sha256()
        if resume and part.is_file():
            n, digest = self._hash_part(part)
            if spec.size_bytes is not None and n >= spec.size_bytes:
                if (
                    n == spec.size_bytes
                    and digest.hexdigest().lower() == spec.sha256.lower()
                ):
                    self._put_in_place(part, destination, spec)
                    return
                self._discard_part(part)
                n = 0
                digest = hashlib.sha256()
            elif n > self.maximum_bytes:
                self._discard_part(part)
                raise ValueError("Artifact exceeds the configured maximum size.")
        range_restart_used = False
        digest_restart_used = False
        rate_limit_retries = RATE_LIMIT_RETRIES
        while True:
            headers = {"Accept-Encoding": "identity"}
            if n > 0:
                headers["Range"] = f"bytes={n}-"
                etag = self._read_etag(part)
                if etag and not etag.startswith("W/"):
                    headers["If-Range"] = etag
            with self._open_https(spec.url, headers=headers) as response:
                status = response.status_code
                if status == 429 and rate_limit_retries > 0:
                    wait = _retry_after_seconds(response.headers.get("Retry-After"))
                    if wait is not None:
                        rate_limit_retries -= 1
                        response.close()
                        self._wait(wait)
                        continue
                if status == 416 and n > 0 and not range_restart_used:
                    self._discard_part(part)
                    n = 0
                    digest = hashlib.sha256()
                    range_restart_used = True
                    continue
                if status not in {200, 206}:
                    response.raise_for_status()
                if resume:
                    self._write_etag(part, response)
                final_scheme = urlparse(response.url).scheme.lower()
                if final_scheme != "https":
                    raise ValueError("Artifact redirect left HTTPS.")
                if status == 206:
                    parsed = self._parse_content_range(
                        response.headers.get("Content-Range")
                    )
                    fits = False
                    start = end = total = None
                    if parsed is not None:
                        start, end, total = parsed
                        content_length = response.headers.get("Content-Length")
                        length_ok = True
                        if content_length is not None:
                            try:
                                length_ok = (
                                    int(content_length) == end - start + 1
                                )
                            except ValueError:
                                length_ok = False
                        metadata_ok = (
                            spec.size_bytes is None or total == spec.size_bytes
                        )
                        fits = (
                            start == n
                            and length_ok
                            and metadata_ok
                            and total <= self.maximum_bytes
                        )
                        if start == n and metadata_ok and total > self.maximum_bytes:
                            raise ValueError(
                                "Artifact exceeds the configured maximum size."
                            )
                    if not fits or start is None or end is None or total is None:
                        if range_restart_used:
                            raise ValueError(
                                "Artifact Content-Range does not fit the download."
                            )
                        self._discard_part(part)
                        n = 0
                        digest = hashlib.sha256()
                        range_restart_used = True
                        continue
                    whole_size = total
                    expected_response = end - start + 1
                    response_declared = expected_response
                    received_start = n
                    continued = n > 0
                    mode = "ab" if n > 0 else "wb"
                    if continued:
                        if self.on_resume is not None:
                            self.on_resume(n, whole_size)
                        elif self.on_progress is not None:
                            self.on_progress(n, whole_size)
                else:
                    if n > 0:
                        n = 0
                        digest = hashlib.sha256()
                    encoding = response.headers.get("Content-Encoding", "identity")
                    declared_header = (
                        response.headers.get("Content-Length")
                        if encoding == "identity"
                        else None
                    )
                    declared_size = None
                    if declared_header:
                        declared_size = int(declared_header)
                        if declared_size > self.maximum_bytes:
                            raise ValueError(
                                "Artifact exceeds the configured maximum size."
                            )
                        if (
                            spec.size_bytes is not None
                            and declared_size != spec.size_bytes
                        ):
                            raise ValueError(
                                "Artifact Content-Length does not match signed metadata."
                            )
                    whole_size = (
                        declared_size if declared_size is not None else spec.size_bytes
                    )
                    response_declared = declared_size
                    expected_response = declared_size
                    received_start = 0
                    continued = False
                    mode = "wb"
                received = 0
                pending = bytearray()
                with part.open(mode) as handle:
                    iterator = self._response_chunks(response)
                    while True:
                        if self.cancellation.requested and pending:
                            data = bytes(pending)
                            pending.clear()
                            received += len(data)
                            _write_part_data(
                                handle,
                                digest,
                                data,
                                total_written=received_start + received,
                                whole_size=whole_size,
                                maximum_bytes=self.maximum_bytes,
                                on_progress=self.on_progress,
                            )
                        self.cancellation.raise_if_requested()
                        try:
                            chunk = next(iterator)
                        except StopIteration:
                            break
                        except Exception as error:
                            if pending:
                                data = bytes(pending)
                                pending.clear()
                                received += len(data)
                                _write_part_data(
                                    handle,
                                    digest,
                                    data,
                                    total_written=received_start + received,
                                    whole_size=whole_size,
                                    maximum_bytes=self.maximum_bytes,
                                    on_progress=self.on_progress,
                                )
                            if self.cancellation.requested:
                                raise CancellationRequested() from error
                            if not _is_broken_stream(error):
                                raise
                            if _is_read_timeout(error):
                                raise IncompleteDownload(
                                    "Artifact download went quiet for "
                                    f"{READ_TIMEOUT_SECONDS:g} seconds: "
                                    f"{received_start + received} of "
                                    f"{whole_size or 'an unknown number of'} bytes."
                                ) from error
                            raise IncompleteDownload(
                                "Artifact download ended early: "
                                f"{received_start + received} of "
                                f"{whole_size or 'an unknown number of'} bytes."
                            ) from error
                        if not chunk:
                            continue
                        pending.extend(chunk)
                        if len(pending) >= 1024 * 1024:
                            data = bytes(pending)
                            pending.clear()
                            received += len(data)
                            _write_part_data(
                                handle,
                                digest,
                                data,
                                total_written=received_start + received,
                                whole_size=whole_size,
                                maximum_bytes=self.maximum_bytes,
                                on_progress=self.on_progress,
                            )
                    if pending:
                        data = bytes(pending)
                        pending.clear()
                        received += len(data)
                        _write_part_data(
                            handle,
                            digest,
                            data,
                            total_written=received_start + received,
                            whole_size=whole_size,
                            maximum_bytes=self.maximum_bytes,
                            on_progress=self.on_progress,
                        )
                    handle.flush()
                    os.fsync(handle.fileno())
            total_written = received_start + received
            if status == 206:
                if (
                    expected_response is not None
                    and received < expected_response
                ) or total_written < int(whole_size or 0):
                    raise IncompleteDownload(
                        f"Artifact download ended early: {total_written} of {whole_size} bytes."
                    )
            elif response_declared is not None and received < response_declared:
                raise IncompleteDownload(
                    f"Artifact download ended early: {received} of {response_declared} bytes."
                )
            if spec.size_bytes is not None and total_written != spec.size_bytes:
                self._discard_part(part)
                if continued and not digest_restart_used:
                    digest_restart_used = True
                    n = 0
                    digest = hashlib.sha256()
                    continue
                raise ValueError(
                    f"Artifact size mismatch: expected {spec.size_bytes}, received {total_written}."
                )
            if digest.hexdigest().lower() != spec.sha256.lower():
                self._discard_part(part)
                if continued and not digest_restart_used:
                    digest_restart_used = True
                    n = 0
                    digest = hashlib.sha256()
                    continue
                raise ValueError("Artifact SHA-256 verification failed.")
            self._put_in_place(part, destination, spec)
            return

    def _put_in_place(self, part: Path, destination: Path, spec: ArtifactSpec) -> None:
        """Give a verified part its name.

        On Windows a virus scanner or a second download of the same file can
        hold either of the two for a moment, and the move is refused.
        """

        def move() -> None:
            try:
                os.replace(part, destination)
            except PermissionError:
                # The other download was first: only this part is left over.
                if not self.matches(destination, spec):
                    raise

        self._when_free(move)
        # The file is there. What is left of the part does no harm if another
        # program still holds it.
        with contextlib.suppress(PermissionError):
            self._when_free(lambda: self._discard_part(part))

    def _when_free(self, action: Callable[[], None]) -> None:
        """Try again for a while as long as another program holds the file."""
        for delay in _BUSY_FILE_DELAYS:
            try:
                return action()
            except PermissionError:
                self._wait(delay)
        action()

    def _close_on_cancel(self, response) -> None:
        """End a silent read within a second of a cancellation request."""

        def watch() -> None:
            while not self.cancellation.requested:
                time.sleep(0.2)
                if response.raw.closed:
                    return
            try:
                _wake_reader(response)
            except (OSError, ValueError, RuntimeError):
                pass

        threading.Thread(target=watch, daemon=True).start()

    def _open_https(self, url: str, headers: Mapping[str, str] | None = None):
        current = url
        redirect_statuses = {301, 302, 303, 307, 308}
        for redirect_count in range(self.maximum_redirects + 1):
            self.cancellation.raise_if_requested()
            if urlparse(current).scheme.lower() != "https":
                raise ValueError("Artifact redirect left HTTPS.")
            options = {
                "stream": True,
                "timeout": (30, READ_TIMEOUT_SECONDS),
                "allow_redirects": False,
                "verify": self.verify,
            }
            if headers is not None:
                options["headers"] = dict(headers)
            response = self.session.get(current, **options)
            if response.status_code not in redirect_statuses:
                self._close_on_cancel(response)
                return response
            location = response.headers.get("Location")
            response.close()
            if not location:
                raise ValueError("Artifact redirect did not include a location.")
            if redirect_count >= self.maximum_redirects:
                raise ValueError("Artifact download exceeded the redirect limit.")
            current = urljoin(current, location)
        raise ValueError("Artifact download exceeded the redirect limit.")
