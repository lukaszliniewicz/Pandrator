"""Who may set the settings fields that reach beyond a workspace.

Two tiers, both checked when a value is stored or carried inline into a run:

* A connection field configures where Pandrator connects or which host
  credential it reads. Connection settings need the workspace manage role:
  only an actor holding ``app.credentials.write`` who may manage the workspace
  whose settings and credentials the value would be used with may set one, in
  every namespace including the owner's original workspace. Selecting
  an existing connection, provider, service, model or voice is not configuring
  one.
* A host field names an executable, directory or file that Pandrator runs or
  opens on its own host (``HOST_FIELD_KEYS``). Only the instance's
  administrator, in the original workspace, may set one; inline run settings
  may not carry one at all. ``host_field_trust`` refuses, at run time, a host
  field that did not come from a trusted layer.

A value counts only when it is new or changed: equal, types included, to what
the same session already resolves for that path. This module only classifies;
the callers own the database reads.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any

from ..logic.audio_cpp_parameters import host_path_option_names
from .accounts.execution_actor import UserActor, current_execution_actor

CREDENTIALS_SCOPE = "app.credentials.write"

CONNECTION_FIELD_KEYS = frozenset(
    {
        "provider_configs",
        "llm_provider_configs",
        "service_configs",
        "openai_audio_endpoints_json",
        "secret_ref",
        "credential_ref",
        "credential_reference",
        "api_key_env",
        "api_base",
        "api_base_url",
        "base_url",
        "external_server_url",
        "endpoint",
        "external_path",
        "command",
        "audio_cpp_reference_audio_path",
    }
)
# Matched only for a string, mapping or list value: a boolean or number under
# a key such as ``*_path`` is a flag or a count, not a location.
CONNECTION_FIELD_SUFFIXES = (
    "_secret_ref",
    "_credential_ref",
    "_api_key_env",
    "_api_base",
    "_api_base_url",
    "_base_url",
    "_server_url",
    "_endpoint",
    "_executable",
    "_cache_dir",
    "_model_path",
    "_path",
    "_command",
)
# Settings keys whose value Pandrator runs or opens on its own host:
#   audio_cpp_executable     logic/audio_cpp_assets.py:288-290 (resolve_executable)
#   audio_cpp_cache_dir      logic/audio_cpp_assets.py:322-323 (cache_root; also
#                            logic/audio_cpp_yue2_adapter.py:46-48)
#   crispasr_executable      logic/dubbing/qwen_asr.py:357-358; crispasr.resolve_executable
#                            via logic/book_timing.py:265,400 and
#                            web/sound_resolution_audio.py:85,169
#   crispasr_cache_dir       logic/dubbing/crispasr.py:433;
#                            logic/dubbing/crispasr_qwen_assets.py:67-69
#   qwen_aligner_executable  logic/dubbing/qwen_alignment.py:103-105; logic/book_timing.py:258
#   qwen_aligner_cache_dir   logic/dubbing/qwen_alignment.py:142-143
#   qwen_aligner_model_path  logic/dubbing/qwen_alignment.py:224;
#                            logic/book_timing.py:259; transcription_readiness.py:266
#   ffmpeg_executable        web/sound_resolution_audio.py:70;
#                            web/workflow_media_edit_render.py:294-296; logic/book_timing.py:349
#   ffprobe_executable       web/workflow_media_edit_render.py:313-315
#   book_font_path           logic/book_video.py:75-80
# Connection catalogues are never searched for them: their ``*_path`` keys
# are API URL paths such as ``/v1/audio/speech``.
HOST_FIELD_KEYS = frozenset(
    {
        "audio_cpp_executable",
        "audio_cpp_cache_dir",
        "crispasr_executable",
        "crispasr_cache_dir",
        "qwen_aligner_executable",
        "qwen_aligner_cache_dir",
        "qwen_aligner_model_path",
        "ffmpeg_executable",
        "ffprobe_executable",
        "book_font_path",
    }
)
# STT model selections that name a model Pandrator knows or a model file on
# this host. A named selection stays a selection; any other value is a host
# path CrispASR opens (logic/dubbing/crispasr.py, the VAD and CTC aligner
# prefetch and command construction), so it is a host field.
HOST_MODEL_SELECTION_KEYS = frozenset(
    {"crispasr_vad_model", "moss_ctc_aligner_model", "caption_alignment_ctc_model"}
)
# Raw speech option bags. audio.cpp reads or writes a path given in one of them
# when the inventory types that option as a path (host_path_option_names), so
# such a name is a host field wherever it sits under one of these keys.
SPEECH_OPTION_BAG_KEYS = frozenset({"audio_cpp_options", "options", "audio_cpp_model_settings"})
HOST_REFERENCE_PREFIXES = ("env:", "keyring:", "file-path:")
VOICE_REFERENCE_KEYS = frozenset(
    {
        "voice_ref",
        "audio_cpp_voice_ref",
        "ref_audio",
        "reference_audio",
        "speaker_wav",
        "audio_sample",
    }
)
# A saved custom OpenAI-compatible endpoint is selected by its catalogue ID.
_ENDPOINT_SELECTOR_KEY = "openai_audio_endpoint"
_MANAGED_VOICE_KEYS = frozenset({"kind", "voice_id", "service_id", "model", "voice"})
_INLINE_AUDIO_KEYS = frozenset({"type", "data"})
_REPORTED_FIELDS = 50
_MISSING = object()

FieldPath = tuple[str | int, ...]


class ConnectionScopeDenied(Exception):
    """A connection field was set without ``app.credentials.write``.

    Not a ``PermissionError``: that is an ``OSError``, which file-handling
    routes catch and report as unavailable storage.
    """

    message = (
        "Connections, host credential references and endpoints can only be set with "
        "app.credentials.write. Select an existing workspace connection instead."
    )

    def __init__(self, fields: tuple[str, ...], *, where: str) -> None:
        super().__init__(self.message)
        self.fields = fields
        self.where = where

    def details(self) -> dict[str, Any]:
        return {
            "required_scope": CREDENTIALS_SCOPE,
            "required_scopes": [CREDENTIALS_SCOPE],
            "fields": list(self.fields[:_REPORTED_FIELDS]),
        }


class WorkspaceManagerRequired(ConnectionScopeDenied):
    """A connection field was set by an actor who may not manage the workspace."""

    message = (
        "Connection fields can be set only by a workspace manager holding "
        "app.credentials.write. Select an existing workspace connection instead."
    )

    def details(self) -> dict[str, Any]:
        return {
            "required_scope": CREDENTIALS_SCOPE,
            "required_scopes": [CREDENTIALS_SCOPE],
            "required": "workspace_manager",
            "fields": list(self.fields[:_REPORTED_FIELDS]),
        }


class HostFieldDenied(ConnectionScopeDenied):
    """A host executable or file path was set by someone who may not set one."""

    message = (
        "Host executables and file paths can be set only by the instance's "
        "administrator, in the original workspace's settings."
    )

    def details(self) -> dict[str, Any]:
        return {
            "required": "instance_administrator_in_original_workspace",
            "fields": list(self.fields[:_REPORTED_FIELDS]),
        }


class HostFieldRefused(HostFieldDenied):
    """A run would use a host field that did not come from a trusted layer."""

    def __init__(self, fields: tuple[str, ...], *, where: str) -> None:
        super().__init__(fields, where=where)
        self.args = (
            "Host executables and file paths are used only from the original "
            "workspace's settings, set by the instance's administrator. Clear "
            f"{', '.join(fields[:_REPORTED_FIELDS])} to use the installed defaults.",
        )


@dataclass(frozen=True)
class ReachFields:
    """New or changed fields, by the tier that may set them."""

    connection: tuple[str, ...] = ()
    host: tuple[str, ...] = ()

    def __bool__(self) -> bool:
        return bool(self.connection or self.host)


def _normalized(key: object) -> str:
    return str(key).strip().lower().replace("-", "_")


def _unset(value: Any) -> bool:
    """An empty value clears a field; clearing never adds reach."""
    if isinstance(value, str):
        return not value.strip()
    return value is None or value is False or value == {} or value == []


def _host_reference(value: Any) -> bool:
    return isinstance(value, str) and value.strip().casefold().startswith(HOST_REFERENCE_PREFIXES)


def _voice_selection(value: str) -> bool:
    text = value.strip()
    if text.startswith(("managed:", "provider:")):
        return True
    try:
        uuid.UUID(text)
    except ValueError:
        return False
    return True


def _inline_audio(value: Mapping[Any, Any]) -> bool:
    """The one reference form Pandrator writes: base64 audio as a data URI."""
    data = value.get("data")
    return (
        str(value.get("type") or "").strip().casefold() == "base64"
        and {str(key) for key in value} <= _INLINE_AUDIO_KEYS
        and isinstance(data, str)
        and data.strip().casefold().startswith("data:audio/")
    )


def _voice_reference(value: Any) -> bool:
    """True when a voice reference points at audio outside Pandrator's own forms."""
    if _unset(value):
        return False
    if isinstance(value, str):
        return not _voice_selection(value)
    if not isinstance(value, Mapping):
        return True
    if _inline_audio(value):
        return False
    keys = {str(key) for key in value}
    kind = value.get("kind")
    if "type" not in keys and isinstance(kind, str) and kind in {"managed", "provider"}:
        # A voice catalogue selection (VoiceReference), not audio.
        return not keys <= _MANAGED_VOICE_KEYS
    return True


def _named_model_selection(key: str, value: Any) -> bool:
    """True when an STT model selection names a model rather than a file."""
    # Imported here: the dubbing modules are not needed to classify anything else.
    from pandrator.logic.dubbing import crispasr, qwen_alignment
    from pandrator.logic.dubbing.transcription_readiness import is_named_vad_selection

    if not isinstance(value, str):
        return False
    if key == "crispasr_vad_model":
        return is_named_vad_selection(value)
    text = value.strip().lower()
    return text in qwen_alignment.ALIASES or text in {
        "auto",
        "canary-ctc-aligner",
        crispasr.DEFAULT_CTC_ALIGNER_ARTIFACT.filename,
    }


def _host_field(normalized: str, value: Any, in_bag: bool = False) -> bool:
    if normalized in HOST_FIELD_KEYS:
        return True
    if in_bag and normalized in host_path_option_names():
        return True
    return normalized in HOST_MODEL_SELECTION_KEYS and not _named_model_selection(normalized, value)


def _key_is_connection(normalized: str, value: Any) -> bool:
    if normalized == _ENDPOINT_SELECTOR_KEY:
        return type(value) is not str or "://" in value or value.strip().startswith(("/", "\\"))
    if normalized in VOICE_REFERENCE_KEYS:
        return _voice_reference(value)
    if normalized in CONNECTION_FIELD_KEYS:
        return True
    return normalized.endswith(CONNECTION_FIELD_SUFFIXES) and isinstance(
        value, (str, Mapping, list, tuple)
    )


def _walk_host(
    value: Any, path: FieldPath, in_bag: bool = False
) -> Iterator[tuple[FieldPath, bool]]:
    """Yield every host field inside a connection subtree.

    Host fields are matched by exact key, so a catalogue's API paths such as
    ``speech_path`` are never mistaken for one; a provider record's own
    ``settings`` can still carry an executable a run would use.
    """
    if isinstance(value, Mapping):
        for key, item in value.items():
            child = (*path, str(key))
            if _unset(item):
                continue
            normalized = _normalized(key)
            bag = in_bag or normalized in SPEECH_OPTION_BAG_KEYS
            if _host_field(normalized, item, bag):
                yield child, True
            else:
                yield from _walk_host(item, child, bag)
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            yield from _walk_host(item, (*path, index), in_bag)


def _walk(
    value: Any, path: FieldPath, in_bag: bool = False
) -> Iterator[tuple[FieldPath, bool]]:
    """Yield ``(path, is_host_field)`` for every set field of either tier.

    A connection subtree is reported once and searched only for host fields,
    so a connection catalogue's own keys are never classified one by one.
    """
    if isinstance(value, Mapping):
        for key, item in value.items():
            child = (*path, str(key))
            if _unset(item):
                continue
            normalized = _normalized(key)
            bag = in_bag or normalized in SPEECH_OPTION_BAG_KEYS
            if _host_field(normalized, item, bag):
                yield child, True
            elif _key_is_connection(normalized, item):
                yield child, False
                yield from _walk_host(item, child, bag)
            else:
                yield from _walk(item, child, bag)
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            yield from _walk(item, (*path, index), in_bag)
    elif _host_reference(value):
        yield path, False


def _format(path: FieldPath) -> str:
    text = ""
    for part in path:
        if isinstance(part, int):
            text += f"[{part}]"
        else:
            text += f".{part}" if text else part
    return text or "value"


def lookup(value: Any, path: FieldPath) -> Any:
    """The value at ``path``, or a private sentinel when it is absent."""
    for part in path:
        if isinstance(part, int):
            if not isinstance(value, (list, tuple)) or part >= len(value):
                return _MISSING
            value = value[part]
        else:
            if not isinstance(value, Mapping) or part not in value:
                return _MISSING
            value = value[part]
    return value


def same_value(left: Any, right: Any) -> bool:
    """Exact equality, types included: ``"1"`` is not ``1`` and ``True`` is not ``1``."""
    if type(left) is not type(right):
        return False
    if isinstance(left, Mapping):
        return left.keys() == right.keys() and all(same_value(left[k], right[k]) for k in left)
    if isinstance(left, (list, tuple)):
        return len(left) == len(right) and all(map(same_value, left, right))
    return bool(left == right)


def reach_fields(new: Any, baseline: Any = _MISSING) -> ReachFields:
    """Fields of either tier in ``new`` that ``baseline`` does not already resolve to.

    Without a baseline every set field counts.
    """
    connection: list[str] = []
    host: list[str] = []
    for path, is_host in _walk(new, ()):
        if baseline is not _MISSING and same_value(lookup(new, path), lookup(baseline, path)):
            continue
        (host if is_host else connection).append(_format(path))
    return ReachFields(tuple(connection), tuple(host))


def inherited_connection_paths(new: Any, resolved: Any, stored: Any) -> tuple[FieldPath, ...]:
    """Connection fields in ``new`` that repeat ``resolved`` exactly and ``stored`` does not hold.

    Structured paths, so that a key holding a dot is never confused with a
    nested one.
    """
    return tuple(
        path
        for path, is_host in _walk(new, ())
        if not is_host
        and same_value(lookup(new, path), lookup(resolved, path))
        and lookup(stored, path) is _MISSING
    )


def connection_field_paths(value: Any) -> tuple[str, ...]:
    """Dotted paths of every field of either tier set in a JSON-like value."""
    found = reach_fields(value)
    return found.connection + found.host


def actor_may_configure_connections() -> bool:
    """Host and internal callers are trusted; a user or token needs the scope."""
    actor = current_execution_actor.get()
    return type(actor) is not UserActor or CREDENTIALS_SCOPE in actor.scopes


def actor_is_trusted() -> bool:
    """The host CLI and internal callers act for the instance itself."""
    return type(current_execution_actor.get()) is not UserActor


def require_stored_reach(
    found: ReachFields,
    *,
    host_workspace_trusted: Callable[[], bool],
    manages_workspace: Callable[[], bool],
    where: str,
) -> None:
    """Refuse new or changed fields a stored settings layer may not take.

    ``host_workspace_trusted`` is called only when a host field changed and
    the actor holds the credentials scope; it answers whether the layer's
    workspace is the instance administrator's original one.
    ``manages_workspace`` is called only when a connection field changed and
    the actor holds the credentials scope; it answers whether the actor may
    manage the workspace the layer belongs to.
    """
    if not found or actor_is_trusted():
        return
    if found.host and not (actor_may_configure_connections() and host_workspace_trusted()):
        raise HostFieldDenied(found.host, where=where)
    if found.connection:
        if not actor_may_configure_connections():
            raise ConnectionScopeDenied(found.connection, where=where)
        if not manages_workspace():
            raise WorkspaceManagerRequired(found.connection, where=where)


def require_inline_reach(
    found: ReachFields, *, manages_workspace: Callable[[], bool], where: str
) -> None:
    """Refuse new or changed fields carried inline into a run.

    A host field is refused for everyone: a run uses one only from a trusted
    stored layer. A connection field needs the credentials scope and the
    workspace manage role. ``manages_workspace`` is called only for a user
    actor holding the credentials scope; it answers whether the actor may
    manage the workspace the run would use the value with.
    """
    if found.host:
        raise HostFieldDenied(found.host, where=where)
    if found.connection and not actor_is_trusted():
        if not actor_may_configure_connections():
            raise ConnectionScopeDenied(found.connection, where=where)
        if not manages_workspace():
            raise WorkspaceManagerRequired(found.connection, where=where)


__all__ = [
    "CONNECTION_FIELD_KEYS",
    "CONNECTION_FIELD_SUFFIXES",
    "CREDENTIALS_SCOPE",
    "HOST_FIELD_KEYS",
    "HOST_MODEL_SELECTION_KEYS",
    "HOST_REFERENCE_PREFIXES",
    "VOICE_REFERENCE_KEYS",
    "ConnectionScopeDenied",
    "HostFieldDenied",
    "HostFieldRefused",
    "ReachFields",
    "WorkspaceManagerRequired",
    "actor_is_trusted",
    "actor_may_configure_connections",
    "connection_field_paths",
    "lookup",
    "reach_fields",
    "require_inline_reach",
    "require_stored_reach",
    "same_value",
]
