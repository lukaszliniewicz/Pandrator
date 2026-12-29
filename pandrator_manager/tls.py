"""Shared CA-bundle selection for frozen and source Manager runtimes."""

from __future__ import annotations

import logging
import os
import ssl
import tempfile
import time
import warnings
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TypedDict, cast

import certifi
from dulwich.config import Config, ConfigDict, StackedConfig

from .errors import ManagerError

CA_ENVIRONMENT_KEYS = (
    "PANDRATOR_CA_BUNDLE",
    "REQUESTS_CA_BUNDLE",
    "SSL_CERT_FILE",
    "CURL_CA_BUNDLE",
)

SYSTEM_CA_BUNDLES = (
    Path("/etc/pki/tls/cert.pem"),
    Path("/etc/ssl/certs/ca-certificates.crt"),
    Path("/etc/ssl/cert.pem"),
    Path("/etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem"),
)

SERVER_AUTHENTICATION_OID = "1.3.6.1.5.5.7.3.1"
MANAGER_CA_FILENAME = "ca-bundle.pem"
STORE_RENEWAL_SECONDS = 24 * 60 * 60
_WINDOWS = os.name == "nt"
logger = logging.getLogger(__name__)
_MERGED_CA_BUNDLE: Path | None = None


# Longest silence allowed on one network read. Git's own default is none, so a
# server that accepts a connection and stays quiet would hold a lookup forever.
HTTP_TIMEOUT_SECONDS = 30


class CABundleDiagnostic(TypedDict):
    path: str
    source: str
    readable: bool


@dataclass(frozen=True, slots=True)
class CABundleSelection:
    path: Path
    source: str

    def diagnostic_payload(self) -> CABundleDiagnostic:
        return {
            "path": str(self.path),
            "source": self.source,
            "readable": True,
        }


def _validated_ca_bundle(path: Path) -> Path:
    selected = path.expanduser().resolve(strict=False)
    if not selected.is_file():
        raise FileNotFoundError(str(selected))
    # Validate the payload with the same OpenSSL parser used by HTTPS clients.
    ssl.create_default_context(cafile=str(selected))
    return selected


def _configured_ca_keys(values: Mapping[str, str]) -> set[str]:
    return {
        key for key in CA_ENVIRONMENT_KEYS if str(values.get(key) or "").strip()
    }


def _windows_store_pem(
    enum_certificates: Callable[[str], Sequence[tuple[bytes, str, object]]]
    | None = None,
) -> str:
    """Trusted, unexpired server-authentication certificates as PEM."""

    from cryptography import x509
    from cryptography.hazmat.primitives import serialization

    listing = enum_certificates or getattr(ssl, "enum_certificates", None)
    if listing is None:
        raise RuntimeError("Windows certificate store is not available")
    now = datetime.now(timezone.utc)
    seen: set[bytes] = set()
    blocks: list[str] = []
    for store_name in ("ROOT", "CA"):
        try:
            entries = listing(store_name)
        except (OSError, ValueError, RuntimeError) as error:
            logger.warning(
                "Could not read the Windows %s certificate store: %s",
                store_name,
                error,
            )
            raise
        for der, certificate_type, trust in entries:
            if certificate_type != "x509_asn":
                continue
            trusted = trust is True or (
                isinstance(trust, (list, tuple, set, frozenset))
                and SERVER_AUTHENTICATION_OID in trust
            )
            if not trusted or der in seen:
                continue
            try:
                with warnings.catch_warnings():
                    # Old roots that Windows still trusts break a rule or two.
                    warnings.simplefilter("ignore")
                    certificate = x509.load_der_x509_certificate(der)
            except Exception:
                continue
            if (
                certificate.not_valid_before_utc > now
                or certificate.not_valid_after_utc < now
            ):
                continue
            seen.add(der)
            blocks.append(
                certificate.public_bytes(serialization.Encoding.PEM).decode("ascii")
            )
    return "".join(blocks)


def _atomic_write_bundle(target: Path, payload: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(
        prefix=".ca-bundle.", suffix=".tmp", dir=target.parent
    )
    try:
        with os.fdopen(descriptor, "w", encoding="ascii", newline="\n") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        # Let OpenSSL reject the bundle before it replaces an existing one.
        _validated_ca_bundle(Path(temporary))
        os.replace(temporary, target)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def refresh_ca_bundle(
    state: Path,
    *,
    environment: Mapping[str, str] | None = None,
    force: bool = False,
    now: float | None = None,
    enum_certificates: Callable[[str], Sequence[tuple[bytes, str, object]]]
    | None = None,
) -> CABundleSelection | None:
    """Merge the Windows trust store with certifi into one file in ``state``.

    Never raises: a full disk, a certificate OpenSSL refuses or a locked file
    leaves the Manager working with certifi and one line in the log.
    """

    global _MERGED_CA_BUNDLE
    if not _WINDOWS:
        return None
    values = os.environ if environment is None else environment
    if _configured_ca_keys(values):
        _MERGED_CA_BUNDLE = None
        return None
    target = state.expanduser() / MANAGER_CA_FILENAME
    moment = time.time() if now is None else now
    if not force:
        try:
            resolved = target.resolve(strict=False)
            fresh = (
                resolved.is_file()
                and moment - resolved.stat().st_mtime < STORE_RENEWAL_SECONDS
            )
            cached = _validated_ca_bundle(resolved) if fresh else None
        except (OSError, ssl.SSLError):
            cached = None
        if cached is not None:
            _MERGED_CA_BUNDLE = cached
            return CABundleSelection(path=cached, source="windows-store")
    try:
        target = target.resolve(strict=False)
        store_pem = _windows_store_pem(enum_certificates)
        if not store_pem:
            raise ValueError("no trusted server certificates")
        certifi_pem = Path(certifi.where()).read_text(encoding="utf-8")
        payload = store_pem.rstrip() + "\n\n" + certifi_pem.lstrip()
        _atomic_write_bundle(target, payload)
        path = _validated_ca_bundle(target)
    except Exception as error:
        logger.warning(
            "Windows certificate store unavailable; keeping the previous "
            "bundle or using certifi (%s).",
            type(error).__name__,
        )
        try:
            # Running programs still hold the exported path, whatever its age.
            path = _validated_ca_bundle(target)
        except (OSError, ssl.SSLError):
            _MERGED_CA_BUNDLE = None
            return None
        _MERGED_CA_BUNDLE = path
        return CABundleSelection(path=path, source="windows-store")
    _MERGED_CA_BUNDLE = path
    return CABundleSelection(path=path, source="windows-store")


def ca_bundle_environment(
    environment: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Settings that hand the Windows bundle to programs Pandrator starts."""

    if not _WINDOWS:
        return {}
    values = os.environ if environment is None else environment
    selection = select_ca_bundle(values)
    if selection.source != "windows-store" and not selection.source.startswith(
        "environment:"
    ):
        return {}
    configured = _configured_ca_keys(values)
    return {
        key: str(selection.path)
        for key in ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE")
        if key not in configured
    }


def select_ca_bundle(
    environment: Mapping[str, str] | None = None,
    *,
    system_candidates: Sequence[Path] = SYSTEM_CA_BUNDLES,
) -> CABundleSelection:
    """Select a verified trust bundle without ever disabling TLS validation."""

    values = os.environ if environment is None else environment
    for key in CA_ENVIRONMENT_KEYS:
        configured = str(values.get(key) or "").strip()
        if not configured:
            continue
        try:
            path = _validated_ca_bundle(Path(configured))
        except (OSError, ssl.SSLError) as error:
            raise ManagerError(
                "invalid_ca_bundle",
                f"{key} does not point to a readable, valid CA bundle.",
                {
                    "environment_key": key,
                    "path": str(
                        Path(configured).expanduser().resolve(strict=False)
                    ),
                    "error_type": type(error).__name__,
                },
                409,
            ) from error
        return CABundleSelection(path=path, source=f"environment:{key}")

    if _WINDOWS:
        if _MERGED_CA_BUNDLE is not None:
            try:
                path = _validated_ca_bundle(_MERGED_CA_BUNDLE)
            except (OSError, ssl.SSLError):
                pass
            else:
                return CABundleSelection(path=path, source="windows-store")
    else:
        for candidate in system_candidates:
            try:
                path = _validated_ca_bundle(candidate)
            except (OSError, ssl.SSLError):
                continue
            return CABundleSelection(path=path, source="system")

    try:
        bundled = _validated_ca_bundle(Path(certifi.where()))
    except (OSError, ssl.SSLError) as error:
        raise ManagerError(
            "ca_bundle_unavailable",
            "No readable system or packaged CA bundle is available for secure downloads.",
            {"error_type": type(error).__name__},
            500,
        ) from error
    return CABundleSelection(path=bundled, source="certifi")


def dulwich_config_with_ca(
    environment: Mapping[str, str] | None = None,
) -> tuple[Config, CABundleSelection]:
    """Overlay a CA bundle while retaining the user's normal Git configuration."""

    selection = select_ca_bundle(environment)
    override = ConfigDict()
    override.set(b"http", b"sslCAInfo", str(selection.path).encode("utf-8"))
    override.set(b"http", b"timeout", str(HTTP_TIMEOUT_SECONDS).encode("ascii"))
    stacked_config = cast(Callable[[list[Config]], StackedConfig], StackedConfig)
    return (
        stacked_config([override, *StackedConfig.default_backends()]),
        selection,
    )
