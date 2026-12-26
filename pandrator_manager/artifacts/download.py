"""HTTPS-only, size-bounded, digest-verified downloads."""

from __future__ import annotations

import hashlib
import os
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping
from urllib.parse import urljoin, urlparse

import requests

from ..context import CancellationSignal, CancellationToken
from ..failures import RETRY_DELAYS, IncompleteDownload, is_transient, name_download
from ..tls import select_ca_bundle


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
        retry_delays: tuple[float, ...] | None = None,
    ) -> None:
        # Called with the bytes written and the size the server declared.
        self.on_progress = on_progress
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

        for delay in (*self.retry_delays, None):
            try:
                self._fetch(spec, destination)
                break
            except Exception as error:
                if not is_transient(error):
                    raise
                if delay is None:
                    name_download(error, spec.filename or destination.name)
                    raise
                self._wait(delay)
        return ArtifactDownloadResult(destination, False)

    def _wait(self, seconds: float) -> None:
        deadline = time.monotonic() + seconds
        while True:
            self.cancellation.raise_if_requested()
            left = deadline - time.monotonic()
            if left <= 0:
                return
            time.sleep(min(0.2, left))

    def _fetch(self, spec: ArtifactSpec, destination: Path) -> None:
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{destination.name}.",
            suffix=".part",
            dir=destination.parent,
        )
        os.close(descriptor)
        temporary = Path(temporary_name)
        digest = hashlib.sha256()
        written = 0
        try:
            with self._open_https(spec.url) as response:
                response.raise_for_status()
                final_scheme = urlparse(response.url).scheme.lower()
                if final_scheme != "https":
                    raise ValueError("Artifact redirect left HTTPS.")
                declared = response.headers.get("Content-Length")
                if response.headers.get("Content-Encoding", "identity") != "identity":
                    # The length of the compressed answer, not of the file.
                    declared = None
                if declared:
                    declared_size = int(declared)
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
                with temporary.open("wb") as handle:
                    for chunk in response.iter_content(chunk_size=1024 * 1024):
                        self.cancellation.raise_if_requested()
                        if not chunk:
                            continue
                        written += len(chunk)
                        if written > self.maximum_bytes:
                            raise ValueError("Artifact exceeds the configured maximum size.")
                        digest.update(chunk)
                        handle.write(chunk)
                        if self.on_progress is not None:
                            self.on_progress(written, int(declared) if declared else spec.size_bytes)
                    handle.flush()
                    os.fsync(handle.fileno())
            if declared and written < int(declared):
                raise IncompleteDownload(
                    f"Artifact download ended early: {written} of {declared} bytes."
                )
            if spec.size_bytes is not None and written != spec.size_bytes:
                raise ValueError(
                    f"Artifact size mismatch: expected {spec.size_bytes}, received {written}."
                )
            if digest.hexdigest().lower() != spec.sha256.lower():
                raise ValueError("Artifact SHA-256 verification failed.")
            os.replace(temporary, destination)
        finally:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass

    def _open_https(self, url: str):
        current = url
        redirect_statuses = {301, 302, 303, 307, 308}
        for redirect_count in range(self.maximum_redirects + 1):
            self.cancellation.raise_if_requested()
            if urlparse(current).scheme.lower() != "https":
                raise ValueError("Artifact redirect left HTTPS.")
            response = self.session.get(
                current,
                stream=True,
                timeout=(30, 300),
                allow_redirects=False,
                verify=self.verify,
            )
            if response.status_code not in redirect_statuses:
                return response
            location = response.headers.get("Location")
            response.close()
            if not location:
                raise ValueError("Artifact redirect did not include a location.")
            if redirect_count >= self.maximum_redirects:
                raise ValueError("Artifact download exceeded the redirect limit.")
            current = urljoin(current, location)
        raise ValueError("Artifact download exceeded the redirect limit.")
