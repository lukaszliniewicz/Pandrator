"""Redact credentials and private paths out of logs and diagnostics."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

_URL_PATTERN = re.compile(r"https?://[^\s<>'\"]+", re.IGNORECASE)
_PARAMETERS_BLOCK = re.compile(r"\[parameters: [^\n]*(?:\]|$)", re.MULTILINE)
_HEADER_SECRET = re.compile(
    r"""(?ix)
    (?P<key>["']?(?:proxy-)?authorization["']?|["']?(?:set-)?cookie["']?)
    (?P<separator>\s*[:=]\s*)
    (?P<value>"(?:[^"\\\r\n]|\\.)*"|'(?:[^'\\\r\n]|\\.)*'|[^\r\n]*)
    """
)
# Every length is bounded and a key starts where a word starts, so that a line
# of a hundred thousand letters takes no longer than any other. A KeyError
# names the key that was missing, and a number of tokens is no token.
_SECRET_ASSIGNMENT = re.compile(
    r"""(?ix)
    (?<![A-Za-z0-9_.-])
    (?P<key>
      ["']?
      (?!KeyError\b)
      (?![A-Za-z0-9_.-]{0,60}tokens["']?\s{0,4}[:=]\s{0,4}\d{1,7}\b)
      (?=[A-Za-z0-9_.-]{0,60}?
        (?:token|secret|password|passwd|key|authorization|cookie|credential|csrf))
      [A-Za-z0-9_.-]{1,120}
      ["']?
    )
    (?P<separator>[ \t]{0,64}[:=][ \t]{0,64})
    (?P<value>"(?:[^"\\\r\n]|\\.)*"|'(?:[^'\\\r\n]|\\.)*'|[^\s,"'}\])]+)
    """
)
_BEARER = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")
_SECRET_TOKEN = re.compile(r"(?i)\b(?:sk-[A-Za-z0-9_-]{8,}|hf_[A-Za-z0-9_-]{8,})")
_SECRET_KEY_MARKERS = (
    "authorization",
    "cookie",
    "credential",
    "password",
    "passwd",
    "secret",
    "token",
    "csrf",
    "key",
)
# Folders and files of the data folder that are named by Pandrator.
_OWN_DATA_FOLDERS = frozenset({"backups", "cache", "logs", "models"})
_OWN_DATA_FILES = (".sqlite3", ".sqlite3-shm", ".sqlite3-wal", ".log")
_LOOPBACK_OR_WILDCARD = frozenset({"0.0.0.0", "::", "127.0.0.1", "::1"})


class DiagnosticRedactor:
    def __init__(self, workspace: Path) -> None:
        self.workspace = workspace.expanduser().resolve(strict=False)
        self.home = Path.home().expanduser().resolve(strict=False)
        replacements: list[tuple[str, str]] = [
            (str(self.workspace), "$WORKSPACE"),
            (str(self.home), "$HOME"),
        ]
        for path, replacement in tuple(replacements):
            for alternative in (
                path.replace("\\", "/"),
                path.replace("\\", "\\\\"),
            ):
                if alternative != path:
                    replacements.append((alternative, replacement))
        self.path_replacements = sorted(
            set(replacements),
            key=lambda item: len(item[0]),
            reverse=True,
        )
        self._data_path = self._build_data_path_pattern()

    def _build_data_path_pattern(self) -> re.Pattern[str]:
        tokens: set[str] = set()
        folders = (
            self.workspace / "data",
            self.workspace / "Pandrator" / "data",
            self.workspace / "Pandrator" / "Pandrator" / "data",
            self.home / ".local" / "share" / "pandrator",
            self.home / ".local" / "share" / "Pandrator",
            self.home / "AppData" / "Local" / "Pandrator",
            self.home / "Library" / "Application Support" / "Pandrator",
        )
        for folder in folders:
            raw = str(folder)
            tokens.add(raw)
            tokens.add(raw.replace("\\", "/"))
            tokens.add(raw.replace("\\", "\\\\"))
            for path, replacement in self.path_replacements:
                if os.name == "nt":
                    matched = raw.casefold().startswith(path.casefold())
                else:
                    matched = raw.startswith(path)
                if not matched:
                    continue
                replaced = replacement + raw[len(path):]
                tokens.add(replaced)
                tokens.add(replaced.replace("\\", "/"))
                tokens.add(replaced.replace("\\", "\\\\"))
                break
        alternatives = "|".join(
            re.escape(token) for token in sorted(tokens, key=len, reverse=True)
        )
        expression = (
            r"(?<![\w])(?P<prefix>"
            + alternatives
            # A name may contain spaces: up to the first ending such as .mp4,
            # and where there is none, up to the next space.
            + r")(?P<rest>(?:[\\/][^\r\n\"'<>|:]{0,300}?\.[A-Za-z0-9]{1,8}(?![\w./\\-])"
            + r"|[\\/][^\s\"'<>|,;:()\[\]{}]*)?)"
        )
        return re.compile(expression, re.IGNORECASE if os.name == "nt" else 0)

    @staticmethod
    def _redact_url(match: re.Match[str]) -> str:
        value = match.group(0)
        trailing = ""
        while value and value[-1] in ".,;)]}":
            trailing = value[-1] + trailing
            value = value[:-1]
        try:
            parsed = urlsplit(value)
            host = parsed.hostname or ""
            if ":" in host and not host.startswith("["):
                host = f"[{host}]"
            port = parsed.port
            netloc = f"{host}:{port}" if port is not None else host
            value = urlunsplit(
                (parsed.scheme, netloc, parsed.path, "", "")
            )
        except ValueError:
            value = "<redacted-url>"
        return value + trailing

    @staticmethod
    def _quoted_redaction(value: str) -> str:
        if len(value) >= 2 and value[0] in "\"'" and value[-1] == value[0]:
            return f"{value[0]}<redacted>{value[0]}"
        return "<redacted>"

    @classmethod
    def _redact_header_secret(cls, match: re.Match[str]) -> str:
        return (
            f"{match.group('key')}{match.group('separator')}"
            f"{cls._quoted_redaction(match.group('value'))}"
        )

    @classmethod
    def _redact_secret_assignment(cls, match: re.Match[str]) -> str:
        return (
            f"{match.group('key')}{match.group('separator')}"
            f"{cls._quoted_redaction(match.group('value'))}"
        )

    @staticmethod
    def _extension_only(name: str, *, terminal: bool = False) -> str:
        if not name or name in {".", ".."}:
            return name
        suffix = Path(name).suffix
        if not suffix or suffix == ".":
            return "<name>" if terminal else name
        return suffix

    def _redact_data_path(self, match: re.Match[str]) -> str:
        prefix = match.group("prefix")
        rest = match.group("rest") or ""
        if not rest:
            return prefix
        pieces = re.split(r"([\\/])", rest)
        names = pieces[2::2]
        if names[0].casefold() in _OWN_DATA_FOLDERS or (
            len(names) == 1 and names[0].casefold().endswith(_OWN_DATA_FILES)
        ):
            return prefix + rest
        last = len(pieces) - 1
        for index in range(2, len(pieces), 2):
            pieces[index] = self._extension_only(
                pieces[index],
                terminal=index == last,
            )
        return prefix + "".join(pieces)

    def text(self, value: str) -> str:
        redacted = str(value)
        for path, replacement in self.path_replacements:
            redacted = re.sub(
                re.escape(path),
                lambda _match, selected=replacement: selected,
                redacted,
                flags=re.IGNORECASE if os.name == "nt" else 0,
            )
        redacted = self._data_path.sub(self._redact_data_path, redacted)
        redacted = _PARAMETERS_BLOCK.sub("", redacted)
        redacted = _URL_PATTERN.sub(self._redact_url, redacted)
        redacted = _HEADER_SECRET.sub(self._redact_header_secret, redacted)
        redacted = _BEARER.sub("Bearer <redacted>", redacted)
        redacted = _SECRET_TOKEN.sub("<redacted>", redacted)
        redacted = _SECRET_ASSIGNMENT.sub(
            self._redact_secret_assignment,
            redacted,
        )
        return redacted

    def network(self, value: Any) -> Any:
        aliases: dict[str, str] = {}

        def alias(host: str) -> str:
            name = host.strip()
            if not name:
                return name
            key = name.casefold()
            if key not in aliases:
                aliases[key] = f"host-{len(aliases) + 1}"
            return aliases[key]

        def alias_url(url: str) -> str:
            try:
                parsed = urlsplit(url)
            except ValueError:
                return url
            hostname = parsed.hostname
            if not hostname:
                return url
            netloc = alias(hostname)
            try:
                port = parsed.port
            except ValueError:
                port = None
            if port is not None:
                netloc = f"{netloc}:{port}"
            return urlunsplit((parsed.scheme, netloc, parsed.path, "", ""))

        def transform(node: Any) -> Any:
            if isinstance(node, dict):
                redacted: dict[str, Any] = {}
                for key, item in node.items():
                    name = str(key)
                    if name == "trusted_hosts" and isinstance(item, (list, tuple)):
                        redacted[name] = [alias(str(host)) for host in item]
                    elif name == "public_url" and isinstance(item, str):
                        redacted[name] = alias_url(item)
                    elif name == "bind_host" and isinstance(item, str):
                        redacted[name] = (
                            item if item in _LOOPBACK_OR_WILDCARD else alias(item)
                        )
                    elif any(
                        marker in name.casefold() for marker in _SECRET_KEY_MARKERS
                    ):
                        redacted[name] = "<redacted>"
                    else:
                        redacted[name] = transform(item)
                return redacted
            if isinstance(node, (list, tuple)):
                return [transform(item) for item in node]
            if isinstance(node, str):
                return self.text(node)
            return node

        return transform(value)

    def value(self, value: Any) -> Any:
        if isinstance(value, dict):
            redacted: dict[str, Any] = {}
            for key, item in value.items():
                name = str(key)
                if any(
                    marker in name.casefold()
                    for marker in _SECRET_KEY_MARKERS
                ):
                    redacted[name] = "<redacted>"
                elif isinstance(item, dict) and (
                    name == "network"
                    or "trusted_hosts" in item
                    or "public_url" in item
                    or "bind_host" in item
                ):
                    redacted[name] = self.network(item)
                else:
                    redacted[name] = self.value(item)
            return redacted
        if isinstance(value, (list, tuple)):
            return [self.value(item) for item in value]
        if isinstance(value, str):
            return self.text(value)
        return value
