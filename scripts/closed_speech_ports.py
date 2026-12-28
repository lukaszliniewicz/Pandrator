"""Keep tests away from speech services that run on a developer's computer."""

from __future__ import annotations

import errno
import socket
from typing import Any

# The default ports of the speech and voice conversion services. On the machines of the
# checks nothing listens there; elsewhere a real service may be at work.
SPEECH_PORTS = frozenset({8000, 8001, 8020, 8030, 8040, 8042, 8050, 8060, 8880})
_LOCAL = frozenset({"127.0.0.1", "localhost", "::1"})
_connect = socket.socket.connect
_connect_ex = socket.socket.connect_ex


def _closed(address: Any) -> bool:
    return isinstance(address, tuple) and address[0] in _LOCAL and address[1] in SPEECH_PORTS


def close_speech_ports() -> None:
    """Answer a connection to one of these ports as if nothing listened there."""

    def connect(self: socket.socket, address: Any) -> None:
        if _closed(address):
            raise ConnectionRefusedError(errno.ECONNREFUSED, "Tests may not use this port")
        _connect(self, address)

    def connect_ex(self: socket.socket, address: Any) -> int:
        return errno.ECONNREFUSED if _closed(address) else _connect_ex(self, address)

    socket.socket.connect = connect
    socket.socket.connect_ex = connect_ex
