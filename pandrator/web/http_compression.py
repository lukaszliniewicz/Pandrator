"""Stdlib gzip response compression for eligible JSON API and static text assets."""

from __future__ import annotations

import gzip
import math

from flask import Flask, Response, request

MIN_COMPRESS_BYTES = 512
GZIP_COMPRESS_LEVEL = 6

_COMPRESSIBLE_EXACT_MIMES = frozenset(
    {
        "application/json",
        "application/javascript",
        "image/svg+xml",
        "application/xml",
    }
)


def is_compressible_mimetype(mimetype: str | None) -> bool:
    """Return True when the MIME type is eligible for HTTP gzip compression."""

    if not mimetype:
        return False
    mime = mimetype.split(";", 1)[0].strip().lower()
    if mime == "text/event-stream":
        return False
    if mime.startswith("text/"):
        return True
    return mime in _COMPRESSIBLE_EXACT_MIMES or mime.endswith(("+json", "+xml"))


def accepts_gzip(header_value: str | None) -> bool:
    """Return True when Accept-Encoding permits gzip, honoring q-values (RFC 9110)."""

    if not header_value:
        return False
    gzip_q: float | None = None
    wildcard_q: float | None = None
    for item in header_value.split(","):
        parts = [part.strip() for part in item.split(";")]
        coding = parts[0].lower()
        if not coding:
            continue
        q = 1.0
        valid = True
        for param in parts[1:]:
            if not param:
                continue
            key, sep, raw_val = param.partition("=")
            if sep and key.strip().lower() == "q":
                try:
                    parsed = float(raw_val.strip())
                except ValueError:
                    valid = False
                    break
                if not math.isfinite(parsed) or parsed < 0.0 or parsed > 1.0:
                    valid = False
                    break
                q = parsed
        if not valid:
            continue
        if coding in {"gzip", "x-gzip"}:
            gzip_q = q if gzip_q is None else max(gzip_q, q)
        elif coding == "*":
            wildcard_q = q if wildcard_q is None else max(wildcard_q, q)
    if gzip_q is not None:
        return gzip_q > 0.0
    if wildcard_q is not None:
        return wildcard_q > 0.0
    return False


def _is_compression_exempt_request(response: Response) -> bool:
    endpoint = (request.endpoint or "").rsplit(".", 1)[-1]
    if endpoint == "artifact_content":
        return True
    path = request.path
    if path.startswith("/api/v1/artifacts/") and path.endswith("/content"):
        return True
    # Avoid BREACH length-oracle exposure on auth, credential, and token endpoints.
    if (
        path.startswith("/api/v1/auth/")
        or path.endswith("/password-reset")
        or (path.startswith("/api/v1/public-links/") and path.endswith("/redeem"))
        or endpoint == "project_links_post"
        or (
            request.method == "POST"
            and path.startswith("/api/v1/projects/")
            and path.endswith("/links")
        )
    ):
        return True
    # Preserve strong ETag bytes on strict-If-Match knowledge ledger mutations.
    if path.startswith("/api/v1/knowledge/") and "ETag" in response.headers:
        return True
    return False


def compress_response(response: Response) -> Response:
    """Gzip-compress eligible 200 OK text/JSON/JS responses without third-party deps."""

    if _is_compression_exempt_request(response):
        return response
    if not is_compressible_mimetype(response.mimetype):
        return response
    if "Content-Encoding" in response.headers:
        return response
    if response.is_streamed and not response.direct_passthrough:
        return response

    if response.status_code in {200, 304}:
        response.vary.add("Accept-Encoding")

    if request.method == "HEAD":
        return response
    if response.status_code != 200:
        return response
    if "Range" in request.headers or "Content-Range" in response.headers:
        return response
    if not accepts_gzip(request.headers.get("Accept-Encoding")):
        return response

    content_length = response.content_length
    if content_length is not None and content_length < MIN_COMPRESS_BYTES:
        return response

    if response.direct_passthrough:
        original_body = response.response
        response.direct_passthrough = False
        try:
            raw_body = response.get_data()
        finally:
            close_body = getattr(original_body, "close", None)
            if callable(close_body):
                close_body()
    else:
        raw_body = response.get_data()

    if len(raw_body) < MIN_COMPRESS_BYTES:
        return response

    compressed = gzip.compress(raw_body, compresslevel=GZIP_COMPRESS_LEVEL)
    response.set_data(compressed)
    response.headers["Content-Encoding"] = "gzip"
    response.headers.pop("Accept-Ranges", None)
    etag, is_weak = response.get_etag()
    if etag is not None and not is_weak:
        response.set_etag(etag, weak=True)
    return response


def register_http_compression(app: Flask) -> None:
    """Register gzip compression as an after_request hook on the Flask app."""

    app.after_request(compress_response)
