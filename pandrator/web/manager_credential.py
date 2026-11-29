"""The check of Pandrator Manager's loopback launch credential.

The app's handoff routes and the holding application ``serve`` answers with
while its database is prepared both accept the Manager's credential, so the
rule lives here, apart from either.
"""

from __future__ import annotations

import ipaddress
import os
import secrets
from pathlib import Path


def is_loopback_address(value: object) -> bool:
    candidate = str(value or "").split("%", 1)[0]
    try:
        address = ipaddress.ip_address(candidate)
    except ValueError:
        return False
    mapped = getattr(address, "ipv4_mapped", None)
    return bool(address.is_loopback or (mapped and mapped.is_loopback))


def manager_credential_refusal(
    remote_addr: object, authorization: str
) -> tuple[str, str, int] | None:
    """Why a request does not carry the Manager's credential, or nothing.

    The answer is the error code, message and HTTP status the API returns.
    """

    invalid = (
        "manager_authentication_failed",
        "The manager launch credential is invalid.",
        401,
    )
    if not is_loopback_address(remote_addr):
        return invalid
    credential_value = str(os.environ.get("PANDRATOR_MANAGER_CREDENTIAL") or "").strip()
    if not credential_value:
        return (
            "manager_not_configured",
            "This Pandrator process was not started by Pandrator Manager.",
            503,
        )
    try:
        credential_path = Path(credential_value).expanduser().resolve(strict=True)
        if credential_path.stat().st_size > 4096:
            raise OSError("Manager credential file is unexpectedly large.")
        expected = credential_path.read_text(encoding="utf-8").strip()
    except OSError:
        return (
            "manager_credential_unavailable",
            "The manager launch credential is unavailable.",
            503,
        )
    supplied = authorization[7:].strip() if authorization.startswith("Bearer ") else ""
    if not supplied or not expected or not secrets.compare_digest(supplied, expected):
        return invalid
    return None
