"""Smaller answers for people who reach Pandrator over a network.

On the same computer compressing costs time and saves none, so loopback clients
get what they always got. A reverse proxy counts as its visitor when Pandrator
was started with ``--proxy-hops``.
"""

from __future__ import annotations

import gzip
import re
from functools import lru_cache
from pathlib import Path

from flask import Flask, Response, request

from .manager_credential import is_loopback_address

#: Below this an answer fits into one network packet either way.
SMALLEST_WORTH_IT = 1_400
_TEXT_FILES = {".css", ".js", ".mjs", ".svg"}
#: Someone who can put text into an answer and watch its compressed size can
#: guess what else is in it, so an answer that carries this secret stays plain.
_SECRET = re.compile(rb'"csrf_token":\s*"')


def _wanted() -> bool:
    return (
        request.method == "GET"
        and request.accept_encodings.quality("gzip") > 0
        and not is_loopback_address(request.remote_addr)
    )


@lru_cache(maxsize=1_024)
def _compressed_file(path: str, _modified_ns: int) -> bytes:
    return gzip.compress(Path(path).read_bytes(), 6, mtime=0)


def compress_file(response: Response, path: Path) -> Response:
    """The built script or style at ``path``, compressed where that helps."""
    if path.suffix.lower() not in _TEXT_FILES:
        return response
    response.vary.add("Accept-Encoding")
    if response.status_code != 200 or "Range" in request.headers or not _wanted():
        return response
    stat = path.stat()
    if stat.st_size < SMALLEST_WORTH_IT:
        return response
    tag, _weak = response.get_etag()
    compressed = Response(
        _compressed_file(str(path), stat.st_mtime_ns), headers=response.headers
    )
    response.close()
    compressed.headers["Content-Encoding"] = "gzip"
    compressed.content_length = len(compressed.get_data())
    # Another form of the file is another answer to "has it changed?".
    compressed.set_etag(f"{tag}-gzip")
    compressed.make_conditional(request)
    return compressed


def register_compression(app: Flask) -> None:
    """Compress JSON last: the steps registered later read and change the answer first."""

    @app.after_request
    def _compress_json(response: Response) -> Response:
        if (
            not response.is_json
            or response.is_streamed
            or response.direct_passthrough
            or not 200 <= response.status_code < 300
            or "Content-Encoding" in response.headers
            # The tags of the API are revision numbers that come back in
            # If-Match, so such an answer keeps the one form it has.
            or "ETag" in response.headers
        ):
            return response
        response.vary.add("Accept-Encoding")
        if not _wanted():
            return response
        body = response.get_data()
        if len(body) < SMALLEST_WORTH_IT or _SECRET.search(body):
            return response
        response.set_data(gzip.compress(body, 5, mtime=0))
        response.headers["Content-Encoding"] = "gzip"
        return response
