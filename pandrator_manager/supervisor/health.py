"""Health probes for managed services, independent of the supervisor."""

from __future__ import annotations

import json
import socket
from http.client import HTTPException
from urllib.error import HTTPError, URLError

from ..local_http import local_urlopen
from ..models import HealthResult, HealthState, ManagedProcessSpec


def failure_kind(error: BaseException) -> str:
    """Name a failed probe: no answer in time, nobody listening, or a wrong answer."""

    if isinstance(error, HTTPError):
        return "invalid"
    reason = error.reason if isinstance(error, URLError) else error
    if isinstance(reason, TimeoutError):
        return "timeout"
    return "refused" if isinstance(reason, OSError) else "invalid"


def probe_health(spec: ManagedProcessSpec) -> HealthResult:
    probe = spec.readiness
    if probe.kind == "none":
        return HealthResult(
            state=HealthState.HEALTHY,
            service_id=spec.service_id,
        )
    if probe.kind == "tcp":
        # HealthProbeSpec validates the target for each probe kind.
        assert probe.port is not None
        try:
            with socket.create_connection(
                (probe.host, int(probe.port)),
                timeout=probe.timeout_seconds,
            ):
                pass
        except OSError as error:
            return HealthResult(
                state=HealthState.UNHEALTHY,
                service_id=spec.service_id,
                details={"failure": failure_kind(error)},
            )
        return HealthResult(state=HealthState.HEALTHY, service_id=spec.service_id)

    assert probe.url is not None
    try:
        with local_urlopen(probe.url, timeout=probe.timeout_seconds) as response:
            if not 200 <= int(response.status) < 300:
                raise ValueError("Health endpoint did not return success.")
            payload = json.loads(response.read().decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("Health payload must be a JSON object.")
        if (
            probe.expected_service
            and payload.get("service") != probe.expected_service
        ):
            raise ValueError("Health payload identifies another service.")
        protocol = payload.get("protocol_version") or payload.get("api_version")
        if probe.expected_protocol and protocol != probe.expected_protocol:
            raise ValueError("Health payload reports an incompatible protocol.")
        mismatches = {
            key: {"expected": expected, "actual": payload.get(key)}
            for key, expected in probe.expected_json.items()
            if payload.get(key) != expected
        }
        if mismatches:
            raise ValueError(
                "Health payload does not match the expected contract: "
                + ", ".join(sorted(mismatches))
            )
        return HealthResult(
            state=HealthState.HEALTHY,
            service_id=spec.service_id,
            protocol_version=str(protocol) if protocol is not None else None,
            details={
                key: payload[key]
                for key in (
                    "status",
                    "service",
                    "version",
                    "protocol_version",
                    *probe.expected_json,
                )
                if key in payload
            },
        )
    except (
        URLError,
        OSError,
        HTTPException,
        ValueError,
        TypeError,
        json.JSONDecodeError,
    ) as error:
        return HealthResult(
            state=HealthState.UNHEALTHY,
            service_id=spec.service_id,
            message=str(error),
            details={"failure": failure_kind(error)},
        )
