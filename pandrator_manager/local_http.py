"""HTTP clients for this computer's own services.

HTTP_PROXY and the system proxy settings must not carry a request to a service
on 127.0.0.1 out to a proxy. Behind a company proxy the request fails, and the
Manager's client secret in its Authorization header would go to that proxy in
clear text. Every local request goes through one of these two helpers.
"""

from __future__ import annotations

import urllib.request
from typing import Any

import requests

_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def local_session() -> requests.Session:
    """A requests session that ignores proxy variables and the system proxy."""

    session = requests.Session()
    session.trust_env = False
    return session


def local_urlopen(url: str, *, timeout: float) -> Any:
    """urllib's urlopen without any proxy."""

    return _NO_PROXY_OPENER.open(url, timeout=timeout)
