"""Which network addresses the program may call on behalf of a workspace.

The owner's own workspace may call every address: speech services and language
models usually run on the same computer or in the home network. Another workspace
reaches public addresses, and those an administrator has allowed.

``requests`` and ``httpx`` each send every single request through one method, a
redirect included. The check sits there while such a workspace is being served,
so a call added later is covered as well. What opens a connection by other means
calls ``require_reachable`` itself.

Two things stay open: a name that leads elsewhere between the check and the
call, and what ``yt-dlp`` does with a redirect.
"""

from __future__ import annotations

import ipaddress
import socket
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
from threading import Lock
from typing import Any
from urllib.parse import SplitResult, urlsplit

_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_THIS_COMPUTER = frozenset({"localhost", "127.0.0.1", "::1"})


class AddressNotAllowed(ValueError):
    """The workspace may not use this address; asking again changes nothing."""


def _ip(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    """An address, or the IPv4 address that is written inside an IPv6 one."""
    ip = ipaddress.ip_address(value.partition("%")[0])
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return ip.ipv4_mapped
        if ip in _NAT64:
            return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        if ip.sixtofour is not None:
            return ip.sixtofour
    return ip


def is_public_address(value: str) -> bool:
    ip = _ip(value)
    # Python counts some multicast, reserved and old site-local addresses as global.
    return ip.is_global and not (
        ip.is_multicast or ip.is_reserved or getattr(ip, "is_site_local", False)
    )


def _old_ipv4(host: str) -> str | None:
    """The address behind a spelling such as 127.1 or 0x7f000001.

    The resolver of Windows does not know these, though other parts of a system may.
    """
    text = host.rstrip(".")
    # ``inet_aton`` of some systems passes over whatever follows a space.
    if not text.isascii() or any(character.isspace() for character in text):
        return None
    try:
        return socket.inet_ntoa(socket.inet_aton(text))
    except (OSError, ValueError):
        return None


def resolved_addresses(host: str, port: int) -> list[str]:
    """Every address the name leads to, as the call itself would find them."""
    literal = _old_ipv4(host)
    if literal is not None:
        return [literal]
    found: dict[str, None] = {}
    # A last dot belongs to the name for some clients and not for others.
    for name in dict.fromkeys((host, host.rstrip("."))):
        try:
            for item in socket.getaddrinfo(name, port, type=socket.SOCK_STREAM):
                sockaddr = item[4]
                address = str(sockaddr[0])
                # The zone of a link-local address comes apart from it.
                if len(sockaddr) == 4 and sockaddr[3] and "%" not in address:
                    address = f"{address}%{sockaddr[3]}"
                found[address] = None
        except (OSError, UnicodeError):
            continue
    return list(found)


def _host_and_port(url: str) -> tuple[str, int]:
    parsed = urlsplit(url)
    host = _written_host(parsed)
    if parsed.scheme not in {"http", "https", "ws", "wss"} or not host:
        raise ValueError("Give the address in full, for example http://192.168.1.20:11434.")
    return host, parsed.port or (443 if parsed.scheme in {"https", "wss"} else 80)


def _sent_name(host: str) -> str:
    """A name as ``requests`` and ``httpx`` send it; ``ValueError`` if they cannot."""
    if host.isascii():
        return host
    import idna

    return idna.encode(host, uts46=True).decode("ascii")


def _spelled(host: str, port: int) -> str:
    """A host and port in one form; the names of this computer are alike."""
    address, percent, zone = host.partition("%")
    address = address.lower().rstrip(".")
    address = _old_ipv4(address) or address
    try:
        address = str(_ip(address))
    except ValueError:
        pass
    if address in _THIS_COMPUTER:
        address, percent, zone = "localhost", "", ""
    host = f"{address}{percent}{zone}"
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def _written_host(parsed: SplitResult) -> str:
    """The host of a written address, with a zone as the call sends it.

    The sign before a zone is itself written as %25 in a URL. ``requests`` reads
    it so whenever something follows, a number too.
    """
    address, percent, zone = str(parsed.hostname or "").partition("%")
    if zone.startswith("25") and len(zone) > 2:
        zone = zone[2:]
    return f"{address}{percent}{zone}"


def _same_place(host: str, port: int) -> str:
    """One key for a host and port, however they were written."""
    address, percent, zone = host.partition("%")
    try:
        address = _sent_name(address)
    except ValueError:
        pass  # Such a name cannot be called either.
    if zone:
        try:
            zone = str(socket.if_nametoindex(zone))
        except (OSError, ValueError):
            pass  # Already a number, or no interface of this computer.
    return _spelled(f"{address}{percent}{zone}", port)


def normalize_allowed_address(value: object) -> str:
    """``host:port`` of an address an administrator allows, given with or without http."""
    text = str(value or "").strip()
    hint = f"'{text[:100]}' is not an address. Give host and port, for example 192.168.1.20:11434."
    try:
        parsed = urlsplit(text if "://" in text else f"//{text}")
        port = parsed.port
    except ValueError as error:
        raise ValueError(hint) from error
    host = _written_host(parsed)
    if port is None and parsed.scheme in {"http", "https"}:
        port = 443 if parsed.scheme == "https" else 80
    if (
        not host
        or not port
        or parsed.scheme not in {"", "http", "https"}
        or parsed.username is not None
        or any(character.isspace() or character in "*,;" for character in host)
    ):
        raise ValueError(hint)
    try:
        _sent_name(host.partition("%")[0].rstrip("."))
    except ValueError as error:
        raise ValueError(hint) from error
    # Stored as in a URL, sign before a zone and all: read again, it stays the same.
    return _spelled(host.replace("%", "%25"), port)


def _key_of(entry: str) -> str:
    """The key of a stored ``host:port``."""
    try:
        parsed = urlsplit(f"//{entry}")
        return _same_place(_written_host(parsed), parsed.port or 0)
    except ValueError:
        return entry


@dataclass(frozen=True)
class NetworkReach:
    """Public addresses, and single others (``host:port``) an administrator allowed."""

    allowed: frozenset[str] = frozenset()

    def require(self, host: str, port: int) -> None:
        """Refuse a host unless every address it leads to may be used.

        A name nobody can resolve is left to the call, which then fails in its
        usual way and is tried again where that makes sense.
        """
        allowed = {_key_of(entry) for entry in self.allowed}
        if _same_place(host, port) in allowed:
            return
        try:
            # Look up what the call will ask for, not another spelling of the name.
            name = _sent_name(host)
        except ValueError:
            name = host
        for address in resolved_addresses(name, port):
            if not is_public_address(address) and _same_place(address, port) not in allowed:
                raise AddressNotAllowed(
                    f"This workspace may not use {host}:{port}, because the address belongs to "
                    "the server or its own network. An administrator can allow it in "
                    "Application settings, under Collaboration."
                )

    def require_url(self, url: str) -> None:
        self.require(*_host_and_port(url))


_reach: ContextVar[NetworkReach | None] = ContextVar("network_reach", default=None)
_install_lock = Lock()
_installed = False


def require_reachable(url: str) -> None:
    """For a connection that neither ``requests`` nor ``httpx`` opens."""
    reach = _reach.get()
    if reach is not None:
        reach.require_url(url)


def _check_every_request() -> None:
    """Let ``requests`` and ``httpx`` ask before each request they send."""
    global _installed
    with _install_lock:
        if _installed:
            return
        import httpx
        from requests.adapters import HTTPAdapter

        send = HTTPAdapter.send
        handle_request = httpx.HTTPTransport.handle_request

        @wraps(send)
        def checked_send(self: Any, request: Any, *args: Any, **kwargs: Any) -> Any:
            reach = _reach.get()
            if reach is not None:
                # Decoded already: this is the host that it connects to as it stands.
                url = urlsplit(request.url)
                port = url.port or (443 if url.scheme == "https" else 80)
                reach.require(str(url.hostname or ""), port)
            return send(self, request, *args, **kwargs)

        @wraps(handle_request)
        def checked_handle_request(self: Any, request: Any) -> Any:
            reach = _reach.get()
            if reach is not None:
                url = request.url
                port = url.port or (443 if url.scheme == "https" else 80)
                reach.require(url.raw_host.decode("ascii").strip("[]"), port)
            return handle_request(self, request)

        HTTPAdapter.send = checked_send
        httpx.HTTPTransport.handle_request = checked_handle_request
        _installed = True


@contextmanager
def network_reach_scope(reach: NetworkReach | None) -> Iterator[None]:
    """Call only what ``reach`` permits; None is for the program's own services.

    A new thread starts without it: hand it over with ``copy_context``.
    """
    if reach is not None:
        _check_every_request()
    token = _reach.set(reach)
    try:
        yield
    finally:
        _reach.reset(token)
