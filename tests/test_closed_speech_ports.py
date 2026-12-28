"""No test reaches a speech service that happens to run on this computer."""

from __future__ import annotations

import errno
import re
import socket

import pytest

from scripts import closed_speech_ports
from scripts.closed_speech_ports import SPEECH_PORTS
from scripts.test_shards import REPO_ROOT


def test_the_default_ports_of_all_speech_services_are_closed() -> None:
    catalogue = REPO_ROOT / "pandrator" / "logic" / "tts_service_catalogue.py"
    addresses = re.findall(
        r'_API_BASE_URL = "http://127\.0\.0\.1:(\d+)"', catalogue.read_text(encoding="utf-8")
    )
    assert {int(port) for port in addresses} <= SPEECH_PORTS


def test_a_closed_port_is_refused_although_something_listens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with socket.create_server(("127.0.0.1", 0)) as server:
        address = server.getsockname()
        monkeypatch.setattr(closed_speech_ports, "SPEECH_PORTS", frozenset({address[1]}))
        with socket.socket() as probe:
            assert probe.connect_ex(address) == errno.ECONNREFUSED
            with pytest.raises(ConnectionRefusedError):
                probe.connect(address)


def test_other_local_ports_work() -> None:
    with socket.create_server(("127.0.0.1", 0)) as server:
        with socket.create_connection(server.getsockname(), timeout=5):
            pass
