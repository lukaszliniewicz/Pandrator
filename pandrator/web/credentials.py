"""Write-only credential references and storage for Pandrator integrations."""

from __future__ import annotations

import copy
import json
import os
import platform
import re
import secrets
import stat
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import delete, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from pandrator.logic.dubbing.cloud_stt import (
    CloudSTTConfigurationError,
    normalize_azure_speech_api_base,
)
from pandrator.logic.dubbing.stt_provider_profiles import (
    AZURE_MAI_TRANSCRIBE_V2_ENGINES,
    STT_ENGINE_AZURE_MAI_TRANSCRIBE_1_5,
    list_stt_provider_profiles,
)
from pandrator.logic.llm_handler import refused_request_options
from pandrator.logic.tts_service_catalogue import strip_stored_tts_service_fields
from pandrator.runtime import DataPaths

from .accounts.models import User, Workspace
from .credential_identity import CredentialNamespace, credential_namespace
from .database import Database
from .managed_services import (
    binding_for_provider,
    configured_tts_provider_ids,
    effective_tts_connection_mode,
)
from .models import (
    AppSetting,
    Provider,
    StoredCredential,
    WorkspaceSetting,
    WorkspaceSettingHistory,
    utcnow,
)
from .settings_identity import settings_workspace_id, workspace_setting_in_workspace

DATABASE_REFERENCE_PREFIX = "db:"
ENVIRONMENT_REFERENCE_PREFIX = "env:"
KEYRING_REFERENCE_PREFIX = "keyring:"
SECRET_FILE_REFERENCE_PREFIX = "file-path:"
LEGACY_FILE_REFERENCE_PREFIX = "file:"
KEYRING_SERVICE_NAME = "Pandrator"
AUXILIARY_REFERENCES_SETTING = "credentials.auxiliary_refs"
DEFAULT_PROVIDER_ENVS: dict[str, str] = {
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "groq": "GROQ_API_KEY",
    "mistral": "MISTRAL_API_KEY",
    "azure": "AZURE_API_KEY",
}
TTS_SERVICE_ENVS: dict[str, str] = {
    "openai": "OPENAI_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "voxcpm": "VOXCPM_API_KEY",
    "fishs2": "FISHS2_API_KEY",
    "voxtral": "VOXTRAL_API_KEY",
    "kokoro": "KOKORO_API_KEY",
    "kobold_qwen": "KOBOLD_QWEN_API_KEY",
    "elevenlabs": "ELEVENLABS_API_KEY",
}
STT_SERVICE_ENVS: dict[str, str] = {
    profile["id"]: profile["api_key_env"] for profile in list_stt_provider_profiles()
}
SHARED_PROVIDER_CREDENTIALS = {"openai", "gemini", "vertex_ai"}
AUXILIARY_CREDENTIALS: tuple[dict[str, str], ...] = (
    {
        "id": "jina",
        "label": "Jina Reader",
        "description": "Optional web search and page extraction for evidence-backed correction and translation.",
        "environment_variable": "JINA_API_KEY",
    },
    {
        "id": "deepl",
        "label": "DeepL",
        "description": "Used when subtitle translation selects the DeepL backend.",
        "environment_variable": "DEEPL_API_KEY",
    },
)

_SENSITIVE_FIELD = re.compile(r"(^|_)(api_key|password|secret|credential)s?$", re.IGNORECASE)
_ENVIRONMENT_VARIABLE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_TEXT_SECRET_ASSIGNMENT = re.compile(
    r"(?i)\b(api[_-]?key|access[_-]?token|refresh[_-]?token|authorization|password|secret)"
    r"(\s*[:=]\s*)([^\s,;]+)"
)
_REDACTION_PLACEHOLDER_VALUES = frozenset(
    {"sk-placeholder", "lm-studio", "ollama", "none", "test"}
)
_REDACTION_MIN_WORD_LENGTH = 4
_REDACTION_MIN_SUBSTRING_LENGTH = 8
_KEY_TOKEN_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{16,}\b"),
    re.compile(r"\bgsk_[A-Za-z0-9]{16,}\b"),
    re.compile(r"\bxai-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bhf_[A-Za-z0-9]{16,}\b"),
)
_SCOPED_REDACTION_VALUES: ContextVar[tuple[str, ...]] = ContextVar(
    "pandrator_scoped_redaction_values", default=()
)


@dataclass(frozen=True, slots=True)
class ResolvedCredential:
    value: str = field(default="", repr=False)
    environment_variable: str = ""
    source: str = "none"

    @property
    def configured(self) -> bool:
        return bool(
            self.value
            or (
                self.environment_variable
                and os.environ.get(self.environment_variable, "").strip()
            )
        )

    def resolved_value(self) -> str:
        if self.value:
            return self.value
        if self.environment_variable:
            return os.environ.get(self.environment_variable, "").strip()
        return ""


@dataclass(frozen=True, slots=True)
class CredentialConfiguration:
    reference: str | None
    backend: str
    previous_credential_retained: bool = False


@dataclass(frozen=True, slots=True)
class ScopedCredentialValues:
    workspace_id: str
    values: Mapping[str, str] = field(repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "values", MappingProxyType(dict(self.values)))


CredentialValues = Mapping[str, str] | ScopedCredentialValues
_HOST_CREDENTIAL_REQUIRED = (
    "This workspace requires a database credential. Host credential bindings are not configured."
)
_HOST_APPROVED_BINDING_REQUIRED = (
    "This provider requires a host-approved binding before it can be used in this workspace."
)
_CREDENTIAL_PRELOAD_SCOPE = "Credential preload does not belong to the selected workspace."


def _preloaded_values_for_namespace(
    namespace: CredentialNamespace,
    preloaded: CredentialValues | None,
) -> Mapping[str, str] | None:
    if preloaded is None:
        return None
    if isinstance(preloaded, ScopedCredentialValues):
        if preloaded.workspace_id != namespace.workspace_id:
            raise ValueError(_CREDENTIAL_PRELOAD_SCOPE)
        return preloaded.values
    if not namespace.legacy_host_access:
        raise ValueError(_CREDENTIAL_PRELOAD_SCOPE)
    return preloaded


def _revalidate_credential_namespace(
    session: Session,
    expected: CredentialNamespace,
) -> None:
    actual = credential_namespace(session, expected.workspace_id)
    if actual != expected:
        raise ValueError("The credential workspace changed during the operation.")


def _settings_credential_namespace(
    database: Database,
    *,
    session_id: str | None = None,
    workspace_id: str | None = None,
) -> CredentialNamespace:
    with database.snapshot_session() as session:
        actual_workspace_id = settings_workspace_id(
            session, session_id=session_id, workspace_id=workspace_id
        )
        return credential_namespace(session, actual_workspace_id)


def normalize_credential_id(value: object) -> str:
    normalized = re.sub(r"[^a-z0-9._-]+", "-", str(value or "").strip().lower()).strip(
        "-"
    )
    if not normalized:
        raise ValueError("Credential identifiers must include letters or numbers.")
    return normalized


def provider_credential_key(provider_id: object) -> str:
    return f"llm:{normalize_credential_id(provider_id)}"


def tts_credential_key(service_id: object) -> str:
    return f"tts:{normalize_credential_id(service_id).replace('-', '_')}"


def stt_credential_key(service_id: object) -> str:
    return f"stt:{normalize_credential_id(service_id).replace('-', '_')}"


def shared_provider_credential_key(provider_id: object) -> str:
    normalized = normalize_credential_id(provider_id).replace("-", "_")
    return f"shared:{normalized}"


# Where the key of each service may go. Azure and Bedrock are missing: their
# address belongs to the customer, so there is nothing to compare it with.
_SERVICE_HOSTS = {
    "anthropic": "api.anthropic.com",
    "gemini": "googleapis.com",
    "groq": "groq.com",
    "mistral": "mistral.ai",
    "openai": "api.openai.com",
    "openrouter": "openrouter.ai",
    "vertex_ai": "googleapis.com",
}


def is_own_endpoint(
    provider_key: object, options: Mapping[str, Any] | None, base_url: object
) -> bool:
    """Whether somebody's own server is meant, not the service the adapter is named after.

    It is marked as one when it is added on the page. One that was added in
    another way is known by its address.
    """
    metadata = options or {}
    profile_id = str(metadata.get("profile_id") or "").strip().lower()
    if metadata.get("is_custom") or profile_id in {"custom-openai", "lm-studio", "ollama"}:
        return True
    address = str(base_url or "").strip()
    service = _SERVICE_HOSTS.get(str(provider_key or "").strip().lower().replace("-", "_"))
    if not address or not service:
        return False
    try:
        host = (urlsplit(address if "://" in address else f"//{address}").hostname or "").lower()
    except ValueError:
        return True
    return host != service and not host.endswith(f".{service}")


def provider_environment_variable(
    provider_key: object, options: Mapping[str, Any] | None, base_url: object
) -> str:
    """Name the environment variable that may hold a language model provider's key.

    The usual one belongs to the service it is named after. Any other server
    gets a variable only when somebody named it for that server.
    """
    named = str((options or {}).get("api_key_env") or "").strip()
    if named or is_own_endpoint(provider_key, options, base_url):
        return named
    return DEFAULT_PROVIDER_ENVS.get(str(provider_key or "").strip().lower(), "")


def llm_provider_credential_key(
    provider_key: object,
    provider_id: object,
    options: dict[str, Any] | None = None,
    base_url: object = None,
) -> str:
    normalized = normalize_credential_id(provider_key).replace("-", "_")
    if normalized in SHARED_PROVIDER_CREDENTIALS and not is_own_endpoint(
        provider_key, options, base_url
    ):
        return shared_provider_credential_key(normalized)
    return provider_credential_key(provider_id)


def tts_service_credential_key(service_id: object) -> str:
    normalized = normalize_credential_id(service_id).replace("-", "_")
    if normalized in SHARED_PROVIDER_CREDENTIALS:
        return shared_provider_credential_key(normalized)
    return tts_credential_key(normalized)


def stt_service_credential_key(service_id: object) -> str:
    normalized = normalize_credential_id(service_id).replace("-", "_")
    if normalized in AZURE_MAI_TRANSCRIBE_V2_ENGINES:
        normalized = STT_ENGINE_AZURE_MAI_TRANSCRIBE_1_5
    return stt_credential_key(normalized)


def auxiliary_credential_key(credential_id: object) -> str:
    return f"aux:{normalize_credential_id(credential_id)}"


def database_reference(key: str) -> str:
    return f"{DATABASE_REFERENCE_PREFIX}{key}"


def reference_key(reference: object) -> str:
    value = str(reference or "").strip()
    return (
        value[len(DATABASE_REFERENCE_PREFIX) :].strip()
        if value.startswith(DATABASE_REFERENCE_PREFIX)
        else ""
    )


def credential_backend(reference: object) -> str:
    value = str(reference or "").strip()
    if value.startswith(DATABASE_REFERENCE_PREFIX) or not value:
        return "database"
    if value.startswith(ENVIRONMENT_REFERENCE_PREFIX):
        return "environment"
    if value.startswith(KEYRING_REFERENCE_PREFIX):
        return "keyring"
    if value.startswith((SECRET_FILE_REFERENCE_PREFIX, LEGACY_FILE_REFERENCE_PREFIX)):
        return "file"
    return "unavailable"


def _validate_workspace_provider_credential_references(
    settings: dict[str, Any], namespace: CredentialNamespace
) -> None:
    if namespace.host_credentials_allowed:
        return
    records = settings.get("provider_configs")
    if not isinstance(records, list):
        return
    if any(
        credential_backend(record.get("secret_ref")) in {"environment", "keyring", "file"}
        for record in records
        if isinstance(record, dict)
    ):
        raise ValueError(_HOST_CREDENTIAL_REQUIRED)


def credential_reference_input(reference: object) -> str:
    """Return the non-secret locator portion used by the structured UI."""

    value = str(reference or "").strip()
    if value.startswith(ENVIRONMENT_REFERENCE_PREFIX):
        return value[len(ENVIRONMENT_REFERENCE_PREFIX) :].strip()
    if value.startswith(SECRET_FILE_REFERENCE_PREFIX):
        return value[len(SECRET_FILE_REFERENCE_PREFIX) :].strip()
    if value.startswith(LEGACY_FILE_REFERENCE_PREFIX):
        return value[len(LEGACY_FILE_REFERENCE_PREFIX) :].strip()
    return ""


def _load_keyring():
    try:
        import keyring
    except ImportError as error:
        raise RuntimeError(
            "The optional keyring package is not installed. Install Pandrator's credential-stores extra first."
        ) from error
    backend = keyring.get_keyring()
    try:
        priority = float(getattr(backend, "priority", 0))
    except (TypeError, ValueError):
        priority = 0
    if priority <= 0:
        raise RuntimeError(
            "No usable operating-system credential store is available for this Pandrator process."
        )
    return keyring, backend


def keyring_reference(key: str) -> str:
    return f"{KEYRING_REFERENCE_PREFIX}{KEYRING_SERVICE_NAME}/{key}"


def environment_reference(variable: object) -> str:
    value = str(variable or "").strip()
    if not _ENVIRONMENT_VARIABLE.fullmatch(value):
        raise ValueError(
            "Environment variable names must start with a letter or underscore and contain only letters, numbers, and underscores."
        )
    return f"{ENVIRONMENT_REFERENCE_PREFIX}{value}"


def secret_file_reference(path: object) -> str:
    value = str(path or "").strip()
    if not value:
        raise ValueError("Choose an absolute secret-file path.")
    target = Path(value).expanduser()
    if not target.is_absolute():
        raise ValueError("Secret-file paths must be absolute.")
    return f"{SECRET_FILE_REFERENCE_PREFIX}{target.resolve(strict=False)}"


def _read_secret_file(path: Path) -> str:
    if not path.is_file():
        raise FileNotFoundError(
            "The configured secret file does not exist or is not a regular file."
        )
    metadata = path.stat()
    if metadata.st_size > 1024 * 1024:
        raise ValueError("Secret files must be no larger than 1 MiB.")
    if os.name != "nt":
        mode = stat.S_IMODE(metadata.st_mode)
        if mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise PermissionError(
                "The secret file must only be accessible by its owner (for example, chmod 600)."
            )
    value = path.read_text(encoding="utf-8").strip()
    if not value:
        raise ValueError("The secret file is empty.")
    if "\x00" in value:
        raise ValueError("The secret file must contain UTF-8 text without NUL bytes.")
    return value


def credential_backend_profiles() -> list[dict[str, Any]]:
    try:
        _keyring, backend = _load_keyring()
        keyring_available = True
        keyring_detail = type(backend).__name__
    except RuntimeError as error:
        keyring_available = False
        keyring_detail = str(error)
    system = platform.system() or "this operating system"
    return [
        {
            "id": "database",
            "label": "Pandrator database",
            "available": True,
            "default": True,
            "requires_secret": True,
            "requires_reference": False,
            "description": (
                "The easiest option. Enter the value here; it stays write-only in Pandrator's local database."
            ),
            "guidance": (
                "Database backups include this credential. Protect the data directory with normal account permissions "
                "and use full-disk encryption when local data theft is a concern."
            ),
        },
        {
            "id": "keyring",
            "label": "Operating-system credential store",
            "available": keyring_available,
            "default": False,
            "requires_secret": True,
            "requires_reference": False,
            "description": (
                "Store the value in Windows Credential Manager, macOS Keychain, or a Linux Secret Service backend."
            ),
            "guidance": (
                f"Detected backend on {system}: {keyring_detail}. Pandrator stores only its service/user reference."
            ),
        },
        {
            "id": "environment",
            "label": "Environment variable",
            "available": True,
            "default": False,
            "requires_secret": False,
            "requires_reference": True,
            "description": "Store only an environment-variable name; Pandrator reads its value at runtime.",
            "guidance": (
                "Set the variable for the account that launches Pandrator. Restart Pandrator after changing a "
                "persistent user or service environment."
            ),
        },
        {
            "id": "file",
            "label": "Secret file",
            "available": True,
            "default": False,
            "requires_secret": False,
            "requires_reference": True,
            "description": "Store only an absolute path to a UTF-8 file containing the secret value.",
            "guidance": (
                "Use an owner-only file (chmod 600 on macOS/Linux) or a managed/container secret mount. "
                "Pandrator validates readability without returning the contents."
            ),
        },
    ]


def upsert_credential(
    session: Session,
    key: str,
    label: str,
    secret_value: object,
    *,
    workspace_id: str | None = None,
) -> StoredCredential:
    try:
        value = str(secret_value or "").strip()
        if not value:
            raise ValueError("API keys cannot be blank.")
        namespace = credential_namespace(session, workspace_id)
        label_value = str(label or "")
        timestamp = utcnow()
        statement = sqlite_insert(StoredCredential).values(
            workspace_id=namespace.workspace_id,
            key=key,
            label=label_value or key,
            secret_value=value,
            revision=1,
            created_at=timestamp,
            updated_at=timestamp,
        )
        statement = statement.on_conflict_do_update(
            index_elements=[StoredCredential.workspace_id, StoredCredential.key],
            set_={
                "label": label_value or StoredCredential.label,
                "secret_value": value,
                "updated_at": timestamp,
                "revision": StoredCredential.revision + 1,
            },
        )
        session.execute(statement)
        _revalidate_credential_namespace(session, namespace)
        record = session.scalar(
            select(StoredCredential)
            .where(
                StoredCredential.workspace_id == namespace.workspace_id,
                StoredCredential.key == key,
            )
            .execution_options(populate_existing=True)
        )
        if record is None:
            raise RuntimeError("The credential could not be stored.")
        return record
    except Exception:
        session.rollback()
        raise


def delete_credential(
    session: Session,
    key: str,
    *,
    workspace_id: str | None = None,
) -> bool:
    try:
        namespace = credential_namespace(session, workspace_id)
        result = session.execute(
            delete(StoredCredential).where(
                StoredCredential.workspace_id == namespace.workspace_id,
                StoredCredential.key == key,
            )
        )
        _revalidate_credential_namespace(session, namespace)
        return bool(getattr(result, "rowcount", 0))
    except Exception:
        session.rollback()
        raise


def resolve_secret_reference(
    database: Database,
    paths: DataPaths,
    reference: object,
    *,
    fallback_environment_variable: str = "",
    preloaded_database_credentials: CredentialValues | None = None,
    workspace_id: str | None = None,
) -> ResolvedCredential:
    """Resolve a reference without exposing its value through an API response."""

    value = str(reference or "").strip()
    fallback = str(fallback_environment_variable or "").strip()
    with database.session() as session:
        namespace = credential_namespace(session, workspace_id)
        return _resolve_secret_reference_in_namespace(
            session,
            paths,
            value,
            fallback_environment_variable=fallback,
            preloaded_database_credentials=preloaded_database_credentials,
            namespace=namespace,
        )


def _resolve_secret_reference_in_namespace(
    session: Session,
    paths: DataPaths,
    reference: object,
    *,
    fallback_environment_variable: str = "",
    preloaded_database_credentials: CredentialValues | None = None,
    namespace: CredentialNamespace,
) -> ResolvedCredential:
    """Resolve one reference using a namespace validated by the caller."""

    value = str(reference or "").strip()
    fallback = str(fallback_environment_variable or "").strip()
    preloaded_values = _preloaded_values_for_namespace(
        namespace, preloaded_database_credentials
    )
    if not value:
        if namespace.host_credentials_allowed:
            return ResolvedCredential(
                environment_variable=fallback,
                source="environment" if fallback else "none",
            )
        return ResolvedCredential()
    if value.startswith(DATABASE_REFERENCE_PREFIX):
        key = reference_key(value)
        if key:
            if preloaded_values is not None:
                if key in preloaded_values:
                    return ResolvedCredential(
                        value=str(preloaded_values[key] or ""),
                        source="database",
                    )
            else:
                record = session.scalar(
                    select(StoredCredential).where(
                        StoredCredential.workspace_id == namespace.workspace_id,
                        StoredCredential.key == key,
                    )
                )
                if record is not None:
                    return ResolvedCredential(
                        value=str(record.secret_value or ""), source="database"
                    )
        if namespace.host_credentials_allowed:
            return ResolvedCredential(
                environment_variable=fallback,
                source="environment" if fallback else "none",
            )
        return ResolvedCredential()
    if (
        not namespace.host_credentials_allowed
        and credential_backend(value) in {"environment", "keyring", "file"}
    ):
        raise ValueError(_HOST_CREDENTIAL_REQUIRED)
    if value.startswith(ENVIRONMENT_REFERENCE_PREFIX):
        environment_variable = value[len(ENVIRONMENT_REFERENCE_PREFIX) :].strip()
        if environment_variable:
            environment_reference(environment_variable)
        return ResolvedCredential(
            environment_variable=environment_variable,
            source="environment" if environment_variable else "none",
        )
    if value.startswith(KEYRING_REFERENCE_PREFIX):
        target = value[len(KEYRING_REFERENCE_PREFIX) :].strip()
        service, separator, username = target.partition("/")
        if not separator or not service or not username:
            raise ValueError(
                "Keyring secret references must use keyring:<service>/<username>."
            )
        try:
            keyring, _backend = _load_keyring()
            secret_value = str(keyring.get_password(service, username) or "")
        except RuntimeError:
            raise
        except Exception as error:
            raise RuntimeError(
                "The operating-system credential store could not be read."
            ) from error
        return ResolvedCredential(value=secret_value, source="keyring")
    if value.startswith(SECRET_FILE_REFERENCE_PREFIX):
        configured_path = value[len(SECRET_FILE_REFERENCE_PREFIX) :].strip()
        if not configured_path:
            raise ValueError("Secret-file references must include an absolute path.")
        path = Path(configured_path).expanduser()
        if not path.is_absolute():
            raise ValueError("Secret-file references must use an absolute path.")
        return ResolvedCredential(value=_read_secret_file(path), source="file")
    if value.startswith(LEGACY_FILE_REFERENCE_PREFIX):
        key = value[len(LEGACY_FILE_REFERENCE_PREFIX) :].strip()
        if not key:
            raise ValueError("File secret references must use file:<key>.")
        if not paths.secrets_file.is_file():
            return ResolvedCredential(
                environment_variable=fallback,
                source="environment" if fallback else "none",
            )
        if os.name != "nt":
            mode = stat.S_IMODE(paths.secrets_file.stat().st_mode)
            if mode & (stat.S_IRWXG | stat.S_IRWXO):
                raise PermissionError(
                    "The headless secrets file must only be accessible by its owner."
                )
        payload = json.loads(paths.secrets_file.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("The headless secrets file must contain a JSON object.")
        return ResolvedCredential(value=str(payload.get(key) or ""), source="file")
    raise ValueError(
        "Secret references must use db:, env:, keyring:, file-path:, or legacy file:."
    )


def _delete_keyring_reference(reference: str) -> bool:
    target = reference[len(KEYRING_REFERENCE_PREFIX) :].strip()
    service, separator, username = target.partition("/")
    if not separator or not service or not username:
        return False
    keyring = None
    try:
        keyring, _backend = _load_keyring()
        keyring.delete_password(service, username)
    except RuntimeError:
        raise
    except Exception as error:
        # Missing entries are already in the desired state.  Backends expose
        # different exception types, so confirm absence before failing.
        try:
            if keyring is not None and not keyring.get_password(service, username):
                return True
        except Exception:
            pass
        raise RuntimeError(
            "The old operating-system credential could not be removed."
        ) from error
    return True


def delete_managed_reference(
    session: Session,
    reference: str,
    *,
    preserve_shared: bool = True,
    workspace_id: str | None = None,
) -> bool:
    """Delete an app-controlled value; environment variables/files remain external."""

    namespace = credential_namespace(session, workspace_id)
    if (
        not namespace.host_credentials_allowed
        and credential_backend(reference) in {"environment", "keyring", "file"}
    ):
        raise ValueError(_HOST_CREDENTIAL_REQUIRED)
    if reference.startswith(DATABASE_REFERENCE_PREFIX):
        key = reference_key(reference)
        if not key or (preserve_shared and key.startswith("shared:")):
            return False
        return delete_credential(session, key, workspace_id=namespace.workspace_id)
    if reference.startswith(KEYRING_REFERENCE_PREFIX):
        target = reference[len(KEYRING_REFERENCE_PREFIX) :].strip()
        _service, _separator, username = target.partition("/")
        if preserve_shared and username.startswith("shared:"):
            return False
        return _delete_keyring_reference(reference)
    return False


def check_credential_reference(
    session: Session,
    database: Database,
    paths: DataPaths,
    *,
    key: str,
    current_reference: object = "",
    backend: object = "database",
    locator: object = "",
    secret_value: object = "",
    delete_previous: bool = False,
    workspace_id: str | None = None,
    staged_in_batch: bool = False,
) -> None:
    """Refuse what ``configure_credential_reference`` would refuse, writing nothing.

    A batch of connections runs this for every record before any of them
    writes, so a later invalid record cannot leave an earlier one's keyring
    value behind when the database rolls back. Only the outcome of the write
    itself (the keyring's own verification) is left to configuration.
    ``staged_in_batch`` says an earlier record of the same batch writes this
    key to the keyring, so a kept reference to it is not checked against the
    store as it is now.
    """

    namespace = credential_namespace(session, workspace_id)
    selected = str(backend or "database").strip().lower()
    current = str(current_reference or "").strip()
    submitted = str(secret_value or "").strip()
    if selected not in {"database", "environment", "keyring", "file"}:
        raise ValueError(
            "Credential storage must be database, environment, keyring, or file."
        )
    if (
        delete_previous
        and current
        and not namespace.host_credentials_allowed
        and credential_backend(current) in {"environment", "keyring", "file"}
    ):
        raise ValueError(_HOST_CREDENTIAL_REQUIRED)
    if selected != "database" and not namespace.host_credentials_allowed:
        raise ValueError(_HOST_CREDENTIAL_REQUIRED)
    if selected == "keyring" and not submitted:
        desired = keyring_reference(key)
        if current != desired:
            raise ValueError(
                "Enter the credential value before moving it to the operating-system store."
            )
        if not staged_in_batch and not resolve_secret_reference(
            database, paths, desired, workspace_id=namespace.workspace_id
        ).configured:
            raise ValueError(
                "The operating-system credential store does not contain this credential."
            )
    elif selected == "environment":
        if submitted:
            raise ValueError(
                "Do not send a credential value when using an environment variable."
            )
        if not resolve_secret_reference(
            database,
            paths,
            environment_reference(locator),
            workspace_id=namespace.workspace_id,
        ).configured:
            raise ValueError(
                "That environment variable is not available to this Pandrator process. "
                "Set it for the launching account, restart Pandrator, and try again."
            )
    elif selected == "file":
        if submitted:
            raise ValueError("Do not send a credential value when using a secret file.")
        if not resolve_secret_reference(
            database,
            paths,
            secret_file_reference(locator),
            workspace_id=namespace.workspace_id,
        ).configured:
            raise ValueError("The secret file does not contain a usable value.")


def _give_own_endpoints_their_own_key(session: Session, key: str, workspace_id: str) -> None:
    """Keep the new key of a service from connections that lead elsewhere.

    Up to 0.21.0 a connection to another server could store its key in the
    place of the service. It keeps that key, now in a place of its own. If the
    key was deleted since, the connection has none.
    """
    reference = database_reference(key)
    stored = session.get(StoredCredential, (workspace_id, key))
    for provider in session.scalars(
        select(Provider).where(
            Provider.workspace_id == workspace_id,
            Provider.kind == "llm",
            Provider.secret_ref == reference,
        )
    ):
        if is_own_endpoint(provider.provider_key, provider.options_json, provider.base_url):
            if stored is None:
                provider.secret_ref = None
            else:
                own_key = provider_credential_key(provider.id)
                upsert_credential(
                    session, own_key, provider.label, stored.secret_value, workspace_id=workspace_id
                )
                provider.secret_ref = database_reference(own_key)
            provider.revision += 1
            provider.updated_at = utcnow()


def configure_credential_reference(
    session: Session,
    database: Database,
    paths: DataPaths,
    *,
    key: str,
    label: str,
    current_reference: object = "",
    backend: object = "database",
    locator: object = "",
    secret_value: object = "",
    delete_previous: bool = False,
    workspace_id: str | None = None,
) -> CredentialConfiguration:
    """Validate and configure a credential backend before changing its reference.

    Database remains the default.  External backends are verified first, and an
    old app-controlled value is deleted only when the caller explicitly asks.
    Shared credentials are retained because another LLM/TTS connection may
    still use them.
    """

    check_credential_reference(
        session,
        database,
        paths,
        key=key,
        current_reference=current_reference,
        backend=backend,
        locator=locator,
        secret_value=secret_value,
        delete_previous=delete_previous,
        workspace_id=workspace_id,
    )
    namespace = credential_namespace(session, workspace_id)
    selected = str(backend or "database").strip().lower()
    current = str(current_reference or "").strip()
    submitted = str(secret_value or "").strip()
    desired: str | None

    if selected == "database":
        desired = database_reference(key)
        if submitted:
            if key.startswith("shared:"):
                _give_own_endpoints_their_own_key(session, key, namespace.workspace_id)
            upsert_credential(
                session,
                key,
                label,
                submitted,
                workspace_id=namespace.workspace_id,
            )
        elif current == desired:
            # Keeping an already configured database reference requires no
            # round-trip of its write-only value.
            pass
        else:
            # Keyless local endpoints are valid.  Do not create a dangling
            # database reference when the user supplied no value.
            desired = None
    elif selected == "keyring":
        desired = keyring_reference(key)
        if submitted:
            target = desired[len(KEYRING_REFERENCE_PREFIX) :]
            service, _separator, username = target.partition("/")
            try:
                keyring, _backend = _load_keyring()
                keyring.set_password(service, username, submitted)
                stored = str(keyring.get_password(service, username) or "")
            except RuntimeError:
                raise
            except Exception as error:
                raise RuntimeError(
                    "The operating-system credential store could not save the value."
                ) from error
            if not stored or not secrets.compare_digest(stored, submitted):
                raise RuntimeError(
                    "The operating-system credential store did not verify the saved value."
                )
        elif current != desired:
            raise ValueError(
                "Enter the credential value before moving it to the operating-system store."
            )
        resolved = resolve_secret_reference(
            database, paths, desired, workspace_id=namespace.workspace_id
        )
        if not resolved.configured:
            raise ValueError(
                "The operating-system credential store does not contain this credential."
            )
    elif selected == "environment":
        if submitted:
            raise ValueError(
                "Do not send a credential value when using an environment variable."
            )
        desired = environment_reference(locator)
        resolved = resolve_secret_reference(
            database, paths, desired, workspace_id=namespace.workspace_id
        )
        if not resolved.configured:
            raise ValueError(
                "That environment variable is not available to this Pandrator process. "
                "Set it for the launching account, restart Pandrator, and try again."
            )
    else:
        if submitted:
            raise ValueError("Do not send a credential value when using a secret file.")
        desired = secret_file_reference(locator)
        resolved = resolve_secret_reference(
            database, paths, desired, workspace_id=namespace.workspace_id
        )
        if not resolved.configured:
            raise ValueError("The secret file does not contain a usable value.")

    previous_retained = bool(current and current != str(desired or ""))
    if delete_previous and previous_retained:
        try:
            removed = delete_managed_reference(
                session, current, workspace_id=namespace.workspace_id
            )
        except Exception:
            session.rollback()
            raise
        previous_retained = not removed
    return CredentialConfiguration(
        reference=desired,
        backend=selected,
        previous_credential_retained=previous_retained,
    )


def credential_status(
    database: Database,
    paths: DataPaths,
    reference: object,
    *,
    fallback_environment_variable: str = "",
    workspace_id: str | None = None,
) -> dict[str, Any]:
    try:
        resolved = resolve_secret_reference(
            database,
            paths,
            reference,
            fallback_environment_variable=fallback_environment_variable,
            workspace_id=workspace_id,
        )
        return {
            "credential_configured": resolved.configured,
            "credential_source": resolved.source,
        }
    except (OSError, RuntimeError, ValueError, json.JSONDecodeError):
        return {"credential_configured": False, "credential_source": "unavailable"}


def resolve_provider_credential(
    database: Database,
    paths: DataPaths,
    provider_id: object,
    reference: object,
    *,
    fallback_environment_variable: str = "",
    shared: bool = True,
    preloaded_database_credentials: CredentialValues | None = None,
    workspace_id: str | None = None,
) -> ResolvedCredential:
    """Resolve shared database credentials only for database references.

    An explicit external or invalid reference is authoritative and must reach
    ``resolve_secret_reference`` without falling back to shared database data.
    """

    normalized_provider_id = normalize_credential_id(provider_id).replace("-", "_")
    with database.session() as session:
        namespace = credential_namespace(session, workspace_id)
        return _resolve_provider_credential_in_namespace(
            session,
            paths,
            normalized_provider_id,
            reference,
            namespace=namespace,
            fallback_environment_variable=fallback_environment_variable,
            shared=shared,
            preloaded_database_credentials=preloaded_database_credentials,
        )


def _resolve_provider_credential_in_namespace(
    session: Session,
    paths: DataPaths,
    provider_id: object,
    reference: object,
    *,
    namespace: CredentialNamespace,
    fallback_environment_variable: str = "",
    shared: bool = True,
    preloaded_database_credentials: CredentialValues | None = None,
) -> ResolvedCredential:
    """Resolve a provider reference using its caller-validated namespace."""

    normalized = normalize_credential_id(provider_id).replace("-", "_")
    if (
        shared
        and normalized in SHARED_PROVIDER_CREDENTIALS
        and credential_backend(reference) == "database"
    ):
        resolved = _resolve_secret_reference_in_namespace(
            session,
            paths,
            database_reference(shared_provider_credential_key(normalized)),
            namespace=namespace,
            preloaded_database_credentials=preloaded_database_credentials,
        )
        if resolved.configured:
            return resolved
    return _resolve_secret_reference_in_namespace(
        session,
        paths,
        reference,
        namespace=namespace,
        fallback_environment_variable=fallback_environment_variable,
        preloaded_database_credentials=preloaded_database_credentials,
    )


ProviderCredentialInput = tuple[object, object, str, bool]


def _credential_database_keys(
    provider_id: object,
    reference: object,
    shared: bool,
) -> set[str]:
    keys: set[str] = set()
    direct_key = reference_key(reference)
    if direct_key:
        keys.add(direct_key)
    if shared:
        try:
            normalized = normalize_credential_id(provider_id).replace("-", "_")
        except ValueError:
            return keys
        if normalized in SHARED_PROVIDER_CREDENTIALS:
            keys.add(shared_provider_credential_key(normalized))
    return keys


def _project_database_credentials(
    session: Session,
    keys: set[str],
    namespace: CredentialNamespace,
) -> ScopedCredentialValues:
    rows = (
        session.execute(
            select(StoredCredential.key, StoredCredential.secret_value).where(
                StoredCredential.workspace_id == namespace.workspace_id,
                StoredCredential.key.in_(keys),
            )
        )
        .all()
        if keys
        else []
    )
    return ScopedCredentialValues(
        namespace.workspace_id,
        {str(key): str(secret_value or "") for key, secret_value in rows},
    )


def resolve_provider_credentials(
    database: Database,
    paths: DataPaths,
    credentials: Iterable[ProviderCredentialInput],
    *,
    workspace_id: str | None = None,
) -> list[ResolvedCredential]:
    """Resolve provider credentials in input order with one database read."""

    inputs = list(credentials)
    with database.snapshot_session() as session:
        namespace = credential_namespace(session, workspace_id)
        if not namespace.host_credentials_allowed:
            if any(
                str(reference or "").strip()
                and credential_backend(reference)
                in {"environment", "keyring", "file"}
                for _provider_id, reference, _fallback_environment_variable, _shared in inputs
            ):
                raise ValueError(_HOST_CREDENTIAL_REQUIRED)
        keys: set[str] = set()
        for provider_id, reference, _fallback_environment_variable, shared in inputs:
            keys.update(_credential_database_keys(provider_id, reference, shared))
        preloaded = _project_database_credentials(session, keys, namespace)
        resolved = [
            _resolve_provider_credential_in_namespace(
                session,
                paths,
                provider_id,
                reference,
                namespace=namespace,
                fallback_environment_variable=fallback_environment_variable,
                shared=shared,
                preloaded_database_credentials=preloaded,
            )
            for provider_id, reference, fallback_environment_variable, shared in inputs
        ]
    return resolved


def provider_credential_status(
    database: Database,
    paths: DataPaths,
    provider_id: object,
    reference: object,
    *,
    fallback_environment_variable: str = "",
    shared: bool = True,
    preloaded_database_credentials: CredentialValues | None = None,
    workspace_id: str | None = None,
) -> dict[str, Any]:
    try:
        resolved = resolve_provider_credential(
            database,
            paths,
            provider_id,
            reference,
            fallback_environment_variable=fallback_environment_variable,
            shared=shared,
            preloaded_database_credentials=preloaded_database_credentials,
            workspace_id=workspace_id,
        )
        return {
            "credential_configured": resolved.configured,
            "credential_source": resolved.source,
        }
    except (OSError, RuntimeError, ValueError, json.JSONDecodeError):
        return {"credential_configured": False, "credential_source": "unavailable"}


def is_sensitive_field(key: object) -> bool:
    return _is_sensitive_name(str(key or ""))


@lru_cache(maxsize=4096)
def _is_sensitive_name(name: str) -> bool:
    # The speech catalogue alone asks for the same few hundred names some
    # hundred thousand times when a page opens.
    normalized = re.sub(r"[-\s]+", "_", name.strip().lower())
    return (
        bool(_SENSITIVE_FIELD.search(normalized))
        or normalized.endswith(("_token", "_private_key", "_secret_key"))
        or normalized
        in {
            "access_token",
            "refresh_token",
            "azure_ad_token",
            "hf_token",
            "auth_token",
            "bearer_token",
            "token",
            "private_key",
            "secret_key",
            "subscription_key",
            "authorization",
            "proxy_authorization",
        }
    )


def contains_inline_secret(value: Any) -> bool:
    if isinstance(value, dict):
        return any(
            is_sensitive_field(key) or contains_inline_secret(item)
            for key, item in value.items()
        )
    if isinstance(value, list):
        return any(contains_inline_secret(item) for item in value)
    return False


def redact_inline_secrets(value: Any) -> Any:
    """Return an API-safe copy with secret values removed but references retained."""

    if isinstance(value, dict):
        return {
            key: redact_inline_secrets(item)
            for key, item in value.items()
            if not is_sensitive_field(key)
        }
    if isinstance(value, list):
        return [redact_inline_secrets(item) for item in value]
    if value is None or isinstance(value, (str, int, float)):
        return value
    return copy.deepcopy(value)


def validate_provider_options(options: dict[str, Any] | None) -> None:
    if contains_inline_secret(options or {}):
        raise ValueError(
            "Provider secrets must be saved in the API key field, not advanced options."
        )


def validate_request_options(options: dict[str, Any] | None, *, host_credentials: bool) -> None:
    """Refuse request options that would be left out of every request."""
    refused = refused_request_options(
        (options or {}).get("request_options"), host_credentials=host_credentials
    )
    if refused:
        raise ValueError(
            f"Remove the request option {', '.join(refused)}. It could send your text or a key "
            "to another service, so Pandrator does not use it."
            if host_credentials
            else f"Remove the request option {', '.join(refused)}. It is not available in this "
            "workspace."
        )


def validate_vertex_service_account_json(value: object) -> dict[str, Any]:
    """Validate pasted Vertex service-account JSON without exposing its contents."""

    try:
        payload = json.loads(str(value or "").strip())
    except json.JSONDecodeError as error:
        raise ValueError("Vertex credentials must be valid JSON.") from error
    if not isinstance(payload, dict):
        raise ValueError("Vertex credentials must be a JSON object.")
    if payload.get("type") != "service_account":
        raise ValueError(
            "Paste a Google service-account key JSON object. For user or federated credentials, configure Application Default Credentials instead."
        )
    required = ("project_id", "client_email", "private_key", "token_uri")
    if any(not str(payload.get(key) or "").strip() for key in required):
        raise ValueError(
            "The service-account JSON must include project_id, client_email, private_key, and token_uri."
        )
    return payload


@dataclass
class _PendingCredential:
    """One record's credential work, held until the whole batch validates."""

    record: dict[str, Any]
    service_id: str
    normalized_id: str
    previous_record: dict[str, Any]
    submitted_key: str
    clear_key: bool
    requested_backend: Any
    requested_locator: Any
    delete_previous: bool
    existing_reference: str


def prepare_tts_settings_for_storage(
    session: Session,
    database: Database,
    paths: DataPaths,
    value: Any,
    previous_value: Any,
    *,
    workspace_id: str | None = None,
) -> dict[str, Any]:
    """Prepare one TTS settings batch inside its validated credential owner."""

    try:
        namespace = credential_namespace(session, workspace_id)
        prepared, configure = _prepare_tts_settings_for_storage(
            session,
            database,
            paths,
            value,
            previous_value,
            workspace_id=namespace.workspace_id,
        )
        _validate_workspace_provider_credential_references(prepared, namespace)
        _revalidate_credential_namespace(session, namespace)
        # Nothing above this line changes a credential store, so a rejected
        # batch leaves the keyring as it found it.
        configure()
        return prepared
    except Exception:
        session.rollback()
        raise


def _prepare_tts_settings_for_storage(
    session: Session,
    database: Database,
    paths: DataPaths,
    value: Any,
    previous_value: Any,
    *,
    workspace_id: str,
) -> tuple[dict[str, Any], Callable[[], None]]:
    """Move submitted inline TTS keys to the credential table and retain only references."""

    if not isinstance(value, dict):
        raise ValueError("TTS service settings must be an object.")
    prepared = copy.deepcopy(value)
    previous = previous_value if isinstance(previous_value, dict) else {}
    previous_records = {
        str(item.get("id") or item.get("name") or item.get("provider") or "")
        .strip()
        .lower()
        .replace("-", "_"): item
        for item in previous.get("provider_configs", [])
        if isinstance(item, dict)
    }
    records = prepared.get("provider_configs")
    if not isinstance(records, list):
        return prepared, lambda: None
    current_ids: set[str] = set()
    pending: list[_PendingCredential] = []
    # Keys an earlier record of this batch writes to the keyring.
    keyring_writes: set[str] = set()
    for record in records:
        if not isinstance(record, dict):
            continue
        service_id = str(
            record.get("id") or record.get("name") or record.get("provider") or ""
        ).strip()
        if not service_id:
            raise ValueError("Every TTS provider configuration requires an ID.")
        strip_stored_tts_service_fields(record)
        normalized_id = service_id.lower().replace("-", "_")
        current_ids.add(normalized_id)
        previous_record = previous_records.get(normalized_id, {})
        connection_mode = str(record.get("connection_mode") or "external").strip().lower()
        if connection_mode not in {"external", "managed_local"}:
            raise ValueError("TTS connection mode must be 'external' or 'managed_local'.")
        record["connection_mode"] = connection_mode
        if connection_mode == "managed_local":
            binding = binding_for_provider(normalized_id)
            if binding is None:
                raise ValueError(f"{service_id} cannot be bound to a manager-owned service.")
            requested_service = str(record.get("managed_service_id") or binding.service_id).strip()
            if requested_service != binding.service_id:
                raise ValueError(f"{service_id} must use managed service {binding.service_id}.")
            record["managed_service_id"] = binding.service_id
        else:
            record.pop("managed_service_id", None)
        record.pop("credential_configured", None)
        record.pop("credential_source", None)
        record.pop("previous_credential_retained", None)
        submitted_key = str(record.pop("api_key", "") or "").strip()
        clear_key = bool(record.pop("clear_api_key", False))
        requested_backend = record.pop("credential_backend", None)
        requested_locator = record.pop("credential_reference", "")
        delete_previous = bool(record.pop("delete_previous_credential", False))
        existing_reference = str(
            record.get("secret_ref") or previous_record.get("secret_ref") or ""
        ).strip()
        if submitted_key and normalized_id == "vertex_ai":
            validate_vertex_service_account_json(submitted_key)
        if requested_backend is not None or submitted_key:
            # Everything configuration would refuse is refused here, before
            # any record of the batch has written a credential.
            check_key = tts_service_credential_key(normalized_id)
            check_credential_reference(
                session,
                database,
                paths,
                key=check_key,
                current_reference=str(
                    previous_record.get("secret_ref") or existing_reference
                ),
                backend=requested_backend or "database",
                locator=requested_locator,
                secret_value=submitted_key,
                delete_previous=delete_previous,
                workspace_id=workspace_id,
                staged_in_batch=check_key in keyring_writes,
            )
            if submitted_key and str(requested_backend or "").strip().lower() == "keyring":
                keyring_writes.add(check_key)
        elif existing_reference and not clear_key:
            # A kept reference is what the workspace validators must see; no
            # credential is configured for it again.
            record["secret_ref"] = existing_reference
        pending.append(
            _PendingCredential(
                record=record,
                service_id=service_id,
                normalized_id=normalized_id,
                previous_record=previous_record,
                submitted_key=submitted_key,
                clear_key=clear_key,
                requested_backend=requested_backend,
                requested_locator=requested_locator,
                delete_previous=delete_previous,
                existing_reference=existing_reference,
            )
        )
    removals = [
        (normalized_id, previous_record)
        for normalized_id, previous_record in previous_records.items()
        if normalized_id not in current_ids
    ]
    if contains_inline_secret(prepared):
        raise ValueError("TTS credentials must be saved in the API key field.")

    def configure() -> None:
        for item in pending:
            record = item.record
            if item.requested_backend is not None or item.submitted_key:
                key = tts_service_credential_key(item.normalized_id)
                configured = configure_credential_reference(
                    session,
                    database,
                    paths,
                    key=key,
                    label=f"{record.get('name') or item.service_id} API key",
                    current_reference=str(
                        item.previous_record.get("secret_ref")
                        or item.existing_reference
                    ),
                    backend=item.requested_backend or "database",
                    locator=item.requested_locator,
                    secret_value=item.submitted_key,
                    delete_previous=item.delete_previous,
                    workspace_id=workspace_id,
                )
                if configured.reference:
                    record["secret_ref"] = configured.reference
                else:
                    record.pop("secret_ref", None)
            elif item.clear_key:
                current_reference = item.existing_reference or database_reference(
                    tts_service_credential_key(item.normalized_id)
                )
                delete_managed_reference(
                    session,
                    current_reference,
                    preserve_shared=False,
                    workspace_id=workspace_id,
                )
                record.pop("secret_ref", None)
            elif item.existing_reference:
                record["secret_ref"] = item.existing_reference
        for normalized_id, previous_record in removals:
            previous_reference = str(previous_record.get("secret_ref") or "").strip()
            delete_managed_reference(
                session,
                previous_reference or database_reference(tts_service_credential_key(normalized_id)),
                workspace_id=workspace_id,
            )

    return prepared, configure


def _stt_credential_key_in_use(
    key: str, service_ids: Iterable[str], *, excluding: str = ""
) -> bool:
    """Return whether another configured STT profile resolves to *key*."""

    return any(
        service_id != excluding and stt_service_credential_key(service_id) == key
        for service_id in service_ids
    )


def _database_credential_exists(
    session: Session,
    key: str,
    *,
    workspace_id: str | None = None,
) -> bool:
    """Check a managed credential locator without loading its secret value."""

    namespace = credential_namespace(session, workspace_id)
    return (
        session.execute(
            select(StoredCredential.key).where(
                StoredCredential.workspace_id == namespace.workspace_id,
                StoredCredential.key == key,
            )
        ).scalar_one_or_none()
        is not None
    )


def prepare_stt_settings_for_storage(
    session: Session,
    database: Database,
    paths: DataPaths,
    value: Any,
    previous_value: Any,
    *,
    workspace_id: str | None = None,
) -> dict[str, Any]:
    """Prepare one STT settings batch inside its validated credential owner."""

    try:
        namespace = credential_namespace(session, workspace_id)
        prepared, configure = _prepare_stt_settings_for_storage(
            session,
            database,
            paths,
            value,
            previous_value,
            workspace_id=namespace.workspace_id,
        )
        _validate_workspace_provider_credential_references(prepared, namespace)
        _revalidate_credential_namespace(session, namespace)
        # Nothing above this line changes a credential store, so a rejected
        # batch leaves the keyring as it found it.
        configure()
        return prepared
    except Exception:
        session.rollback()
        raise


def _prepare_stt_settings_for_storage(
    session: Session,
    database: Database,
    paths: DataPaths,
    value: Any,
    previous_value: Any,
    *,
    workspace_id: str,
) -> tuple[dict[str, Any], Callable[[], None]]:
    """Move submitted cloud-STT keys into credential storage.

    Recognition profiles deliberately use their own settings catalogue and
    write-only credential references. Every profile is validated before any
    credential is written: a later invalid record must not leave the keyring
    changed while the database rolls back.
    """

    if not isinstance(value, dict):
        raise ValueError("STT service settings must be an object.")
    prepared = copy.deepcopy(value)
    previous = previous_value if isinstance(previous_value, dict) else {}
    previous_records = {
        str(item.get("id") or "").strip().lower().replace("-", "_"): item
        for item in previous.get("provider_configs", [])
        if isinstance(item, dict)
    }
    records = prepared.get("provider_configs")
    if not isinstance(records, list):
        return prepared, lambda: None
    # Collect all current profiles before changing any one credential.  The
    # Azure MAI profiles intentionally share one canonical credential key,
    # so a sibling later in the list must protect it during this pass too.
    current_ids: set[str] = {
        str(item.get("id") or "").strip().lower().replace("-", "_")
        for item in records
        if isinstance(item, dict) and str(item.get("id") or "").strip()
    }
    credential_consumer_ids: set[str] = {
        str(item.get("id") or "").strip().lower().replace("-", "_")
        for item in records
        if isinstance(item, dict)
        and str(item.get("id") or "").strip()
        and not (
            bool(item.get("clear_api_key", False))
            and item.get("credential_backend") is None
            and not str(item.get("api_key") or "").strip()
        )
    }
    pending: list[_PendingCredential] = []
    # Keys an earlier record of this batch writes to the keyring.
    keyring_writes: set[str] = set()
    for record in records:
        if not isinstance(record, dict):
            continue
        service_id = str(record.get("id") or "").strip()
        if not service_id:
            raise ValueError("Every STT provider configuration requires an ID.")
        normalized_id = service_id.lower().replace("-", "_")
        expected_environment = STT_SERVICE_ENVS.get(normalized_id)
        if expected_environment is None:
            raise ValueError(f"Unsupported STT provider configuration: {service_id}")
        for endpoint_field in ("api_base", "base_url"):
            if record.get(endpoint_field):
                endpoint = str(record[endpoint_field]).strip().rstrip("/")
                if endpoint.casefold() == "https://your-resource-name.cognitiveservices.azure.com":
                    record[endpoint_field] = (
                        "https://YOUR-RESOURCE-NAME.cognitiveservices.azure.com"
                    )
                else:
                    try:
                        record[endpoint_field] = normalize_azure_speech_api_base(endpoint)
                    except CloudSTTConfigurationError as error:
                        raise ValueError(str(error)) from error
        record["id"] = normalized_id
        record["api_key_env"] = expected_environment
        current_ids.add(normalized_id)
        previous_record = previous_records.get(normalized_id, {})
        record.pop("credential_configured", None)
        record.pop("credential_source", None)
        record.pop("previous_credential_retained", None)
        submitted_key = str(record.pop("api_key", "") or "").strip()
        clear_key = bool(record.pop("clear_api_key", False))
        requested_backend = record.pop("credential_backend", None)
        requested_locator = record.pop("credential_reference", "")
        delete_previous = bool(record.pop("delete_previous_credential", False))
        existing_reference = str(
            record.get("secret_ref") or previous_record.get("secret_ref") or ""
        ).strip()
        if (
            normalized_id in AZURE_MAI_TRANSCRIBE_V2_ENGINES
            and not existing_reference
            and str(requested_backend or "database").strip().lower() == "database"
            and _database_credential_exists(
                session,
                stt_service_credential_key(normalized_id),
                workspace_id=workspace_id,
            )
        ):
            # A newly selected MAI profile may arrive without the
            # write-only reference that was materialized for legacy 1.5.
            # Reuse the canonical locator when its row already exists; never
            # read or copy the stored secret.
            existing_reference = database_reference(stt_service_credential_key(normalized_id))
        if requested_backend is not None or submitted_key:
            # Everything configuration would refuse is refused here, before
            # any record of the batch has written a credential.
            check_key = stt_service_credential_key(normalized_id)
            check_credential_reference(
                session,
                database,
                paths,
                key=check_key,
                current_reference=str(
                    previous_record.get("secret_ref") or existing_reference
                ),
                backend=requested_backend or "database",
                locator=requested_locator,
                secret_value=submitted_key,
                delete_previous=delete_previous
                and not _stt_credential_key_in_use(
                    check_key, credential_consumer_ids, excluding=normalized_id
                ),
                workspace_id=workspace_id,
                staged_in_batch=check_key in keyring_writes,
            )
            # The Azure MAI profiles share one key: a record that writes it
            # restores it for a later sibling that keeps its reference.
            if submitted_key and str(requested_backend or "").strip().lower() == "keyring":
                keyring_writes.add(check_key)
        elif existing_reference and not clear_key:
            # A kept reference is what the workspace validators must see; no
            # credential is configured for it again.
            record["secret_ref"] = existing_reference
        pending.append(
            _PendingCredential(
                record=record,
                service_id=service_id,
                normalized_id=normalized_id,
                previous_record=previous_record,
                submitted_key=submitted_key,
                clear_key=clear_key,
                requested_backend=requested_backend,
                requested_locator=requested_locator,
                delete_previous=delete_previous,
                existing_reference=existing_reference,
            )
        )
    removals = [
        (normalized_id, previous_record)
        for normalized_id, previous_record in previous_records.items()
        if normalized_id not in current_ids
    ]
    if contains_inline_secret(prepared):
        raise ValueError("STT credentials must be saved in the API key field.")

    def configure() -> None:
        for item in pending:
            record = item.record
            normalized_id = item.normalized_id
            if item.requested_backend is not None or item.submitted_key:
                key = stt_service_credential_key(normalized_id)
                shared_by_sibling = _stt_credential_key_in_use(
                    key, credential_consumer_ids, excluding=normalized_id
                )
                configured = configure_credential_reference(
                    session,
                    database,
                    paths,
                    key=key,
                    label=f"{record.get('name') or item.service_id} API key",
                    current_reference=str(
                        item.previous_record.get("secret_ref")
                        or item.existing_reference
                    ),
                    backend=item.requested_backend or "database",
                    locator=item.requested_locator,
                    secret_value=item.submitted_key,
                    delete_previous=item.delete_previous and not shared_by_sibling,
                    workspace_id=workspace_id,
                )
                if configured.reference:
                    record["secret_ref"] = configured.reference
                else:
                    record.pop("secret_ref", None)
            elif item.clear_key:
                current_reference = item.existing_reference or database_reference(
                    stt_service_credential_key(normalized_id)
                )
                if not _stt_credential_key_in_use(
                    stt_service_credential_key(normalized_id),
                    credential_consumer_ids,
                    excluding=normalized_id,
                ):
                    delete_managed_reference(
                        session,
                        current_reference,
                        preserve_shared=False,
                        workspace_id=workspace_id,
                    )
                record.pop("secret_ref", None)
            elif item.existing_reference:
                record["secret_ref"] = item.existing_reference
        for normalized_id, previous_record in removals:
            key = stt_service_credential_key(normalized_id)
            if _stt_credential_key_in_use(key, credential_consumer_ids):
                continue
            previous_reference = str(previous_record.get("secret_ref") or "").strip()
            delete_managed_reference(
                session,
                previous_reference or database_reference(key),
                preserve_shared=False,
                workspace_id=workspace_id,
            )

    return prepared, configure


def hydrate_stt_settings(
    database: Database,
    paths: DataPaths,
    settings: dict[str, Any],
    *,
    session_id: str | None = None,
    workspace_id: str | None = None,
) -> dict[str, Any]:
    """Inject only the selected cloud-recognition credential at runtime."""

    namespace = _settings_credential_namespace(
        database, session_id=session_id, workspace_id=workspace_id
    )
    hydrated = copy.deepcopy(settings or {})
    if not namespace.host_credentials_allowed:
        hydrated["stt_allow_environment_credentials"] = False
    service_id = (
        str(hydrated.get("stt_engine") or hydrated.get("stt_backend") or "whisper")
        .strip()
        .lower()
        .replace("-", "_")
    )
    records = [
        dict(item) for item in hydrated.get("provider_configs", []) if isinstance(item, dict)
    ]
    record = next(
        (
            item
            for item in records
            if str(item.get("id") or "").strip().lower().replace("-", "_") == service_id
        ),
        None,
    )
    if record is None:
        return hydrated
    fallback_env = STT_SERVICE_ENVS.get(service_id, "")
    reference = record.get("secret_ref")
    if not reference and service_id in AZURE_MAI_TRANSCRIBE_V2_ENGINES:
        # These profiles reuse the legacy 1.5 locator. Resolve that canonical
        # reference only at runtime so no secret is copied into settings.
        reference = database_reference(stt_service_credential_key(service_id))
    resolved = resolve_provider_credential(
        database,
        paths,
        service_id,
        reference,
        fallback_environment_variable=fallback_env,
        shared=False,
        workspace_id=namespace.workspace_id,
    )
    if resolved.value:
        record["api_key"] = resolved.value
        record["api_key_env"] = ""
    elif resolved.environment_variable:
        record["api_key_env"] = resolved.environment_variable
    elif not namespace.host_credentials_allowed:
        record["api_key_env"] = ""
    hydrated["provider_configs"] = records
    return hydrated


def hydrate_tts_settings(
    database: Database,
    paths: DataPaths,
    settings: dict[str, Any],
    *,
    manager_bridge: Any | None = None,
    session_id: str | None = None,
    workspace_id: str | None = None,
) -> dict[str, Any]:
    """Inject only the selected TTS credential into a transient runtime settings copy."""

    namespace = _settings_credential_namespace(
        database, session_id=session_id, workspace_id=workspace_id
    )
    from pandrator.logic import tts_handler

    hydrated = copy.deepcopy(settings or {})
    selected_value = str(hydrated.get("service") or hydrated.get("tts_service") or "XTTS")
    if selected_value.strip().lower() in {
        "openai compatible",
        "openai-compatible",
        "custom",
    }:
        selected_value = str(hydrated.get("openai_audio_endpoint") or selected_value)
    selected = tts_handler.get_service_config(hydrated, selected_value)
    if selected is None:
        return hydrated
    service_id = str(selected.get("id") or selected_value).strip().lower().replace("-", "_")
    configured_provider_ids = configured_tts_provider_ids(hydrated)
    fallback_env = str(selected.get("api_key_env") or TTS_SERVICE_ENVS.get(service_id, ""))
    resolved = resolve_provider_credential(
        database,
        paths,
        service_id,
        selected.get("secret_ref"),
        fallback_environment_variable=fallback_env,
        workspace_id=namespace.workspace_id,
    )
    records = [
        dict(item) for item in hydrated.get("provider_configs", []) if isinstance(item, dict)
    ]
    record = next(
        (
            item
            for item in records
            if str(item.get("id") or item.get("name") or "").strip().lower().replace("-", "_")
            == service_id
        ),
        None,
    )
    if record is None:
        record = {"id": service_id}
        records.append(record)
    if resolved.value:
        record["api_key"] = resolved.value
        record["api_key_env"] = ""
    elif resolved.environment_variable:
        record["api_key_env"] = resolved.environment_variable
    elif not namespace.host_credentials_allowed:
        record["api_key_env"] = ""
    hydrated["provider_configs"] = records
    if not namespace.legacy_host_access:
        connection_mode = effective_tts_connection_mode(
            selected,
            configured_provider_ids=configured_provider_ids,
            manager_configured=True,
        )
        if connection_mode == "managed_local":
            raise ValueError(_HOST_APPROVED_BINDING_REQUIRED)
        return hydrated
    from .manager_proxy import LocalManagerProxy, ManagerProxyError

    with ExitStack() as stack:
        bridge = LocalManagerProxy() if manager_bridge is None else manager_bridge
        if manager_bridge is None:
            stack.callback(bridge.close)
        connection_mode = effective_tts_connection_mode(
            selected,
            configured_provider_ids=configured_provider_ids,
            manager_configured=bool(
                getattr(
                    bridge,
                    "configured",
                    manager_bridge is not None,
                )
            ),
        )
        if connection_mode == "managed_local":
            binding = binding_for_provider(service_id)
            if binding is None:
                raise ValueError(f"{selected_value} has no qualified local manager binding.")
            requested_service = str(
                selected.get("managed_service_id") or binding.service_id
            ).strip()
            if requested_service != binding.service_id:
                raise ValueError(f"{selected_value} has an invalid managed-service binding.")
            try:
                managed = bridge.managed_service(binding.service_id)
            except ManagerProxyError as error:
                raise RuntimeError(
                    f"The managed local {selected_value} service is unavailable: {error}"
                ) from error
            endpoint = str(managed.get("endpoint") or "").strip().rstrip("/")
            health = str((managed.get("health") or {}).get("state") or "stopped")
            if not endpoint:
                raise RuntimeError(f"The managed local {selected_value} service has no endpoint.")
            # A degraded service is running but slow to answer; the request
            # that follows has its own timeout.
            if health not in {"healthy", "degraded"}:
                raise RuntimeError(
                    f"The managed local {selected_value} service is {health}. "
                    "Start it in Providers & Services before generating audio."
                )
            hydrated[binding.settings_url_key] = endpoint
            if str(hydrated.get("preview_service_id") or "") == service_id:
                hydrated["preview_api_base"] = endpoint
            record["api_base"] = endpoint
            record["connection_mode"] = "managed_local"
            record["managed_service_id"] = binding.service_id
        return hydrated


def auxiliary_reference_map(session: Session, *, workspace_id: str | None = None) -> dict[str, str]:
    namespace = credential_namespace(session, workspace_id)
    record = workspace_setting_in_workspace(
        session, namespace.workspace_id, AUXILIARY_REFERENCES_SETTING
    )
    if record is None or not isinstance(record.value_json, dict):
        return {}
    return {
        normalize_credential_id(key): str(value or "").strip()
        for key, value in record.value_json.items()
        if str(value or "").strip()
    }


def set_auxiliary_reference(
    session: Session,
    credential_id: object,
    reference: str | None,
    *,
    workspace_id: str | None = None,
) -> None:
    try:
        normalized = normalize_credential_id(credential_id)
        namespace = credential_namespace(session, workspace_id)
        selected_reference = str(reference or "").strip()
        if (
            selected_reference
            and not namespace.host_credentials_allowed
            and credential_backend(selected_reference) in {"environment", "keyring", "file"}
        ):
            raise ValueError(_HOST_CREDENTIAL_REQUIRED)
        result = session.execute(
            sqlite_insert(WorkspaceSetting)
            .values(
                workspace_id=namespace.workspace_id,
                key=AUXILIARY_REFERENCES_SETTING,
                value_json={},
                revision=1,
                updated_at=utcnow(),
            )
            .on_conflict_do_nothing(
                index_elements=[
                    WorkspaceSetting.workspace_id,
                    WorkspaceSetting.key,
                ]
            )
        )
        created = bool(getattr(result, "rowcount", 0))
        _revalidate_credential_namespace(session, namespace)
        record = workspace_setting_in_workspace(
            session, namespace.workspace_id, AUXILIARY_REFERENCES_SETTING
        )
        if record is None:
            raise RuntimeError("The auxiliary credential map could not be stored.")
        values = {
            normalize_credential_id(key): str(value or "").strip()
            for key, value in (
                record.value_json.items() if isinstance(record.value_json, dict) else ()
            )
            if str(value or "").strip()
        }
        if selected_reference:
            values[normalized] = selected_reference
        else:
            values.pop(normalized, None)
        current_values = _auxiliary_reference_map_from_value(record.value_json)
        if values != current_values:
            if not created:
                session.add(
                    WorkspaceSettingHistory(
                        workspace_id=namespace.workspace_id,
                        key=AUXILIARY_REFERENCES_SETTING,
                        value_json=copy.deepcopy(record.value_json),
                        revision=record.revision,
                    )
                )
                record.revision += 1
            record.value_json = values
            record.updated_at = utcnow()
            session.flush()
        _revalidate_credential_namespace(session, namespace)
    except Exception:
        session.rollback()
        raise


def _auxiliary_reference_map_from_value(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    return {
        normalize_credential_id(key): str(item or "").strip()
        for key, item in value.items()
        if str(item or "").strip()
    }


def auxiliary_profiles(
    database: Database,
    paths: DataPaths,
    *,
    workspace_id: str | None = None,
) -> list[dict[str, Any]]:
    with database.session() as session:
        namespace = credential_namespace(session, workspace_id)
        references = auxiliary_reference_map(session, workspace_id=namespace.workspace_id)
    result: list[dict[str, Any]] = []
    for profile in AUXILIARY_CREDENTIALS:
        reference = references.get(
            profile["id"],
            database_reference(auxiliary_credential_key(profile["id"])),
        )
        status = credential_status(
            database,
            paths,
            reference,
            fallback_environment_variable=profile["environment_variable"],
            workspace_id=namespace.workspace_id,
        )
        result.append(
            {
                **profile,
                **status,
                "secret_ref": reference,
                "credential_backend": credential_backend(reference),
                "credential_reference": credential_reference_input(reference),
            }
        )
    return result


def resolve_auxiliary_credential(
    database: Database,
    paths: DataPaths,
    credential_id: object,
    *,
    session_id: str | None = None,
    workspace_id: str | None = None,
) -> ResolvedCredential:
    normalized = normalize_credential_id(credential_id)
    profile = next(
        (item for item in AUXILIARY_CREDENTIALS if item["id"] == normalized),
        None,
    )
    if profile is None:
        raise ValueError(f"Unsupported auxiliary credential: {normalized}")
    with database.snapshot_session() as session:
        actual_workspace_id = settings_workspace_id(
            session, session_id=session_id, workspace_id=workspace_id
        )
        namespace = credential_namespace(session, actual_workspace_id)
        references = auxiliary_reference_map(session, workspace_id=namespace.workspace_id)
    reference = references.get(normalized, database_reference(auxiliary_credential_key(normalized)))
    return resolve_secret_reference(
        database,
        paths,
        reference,
        fallback_environment_variable=profile["environment_variable"],
        workspace_id=namespace.workspace_id,
    )


def _secret_references(value: Any) -> set[str]:
    references: set[str] = set()
    if isinstance(value, dict):
        for item in value.values():
            references.update(_secret_references(item))
    elif isinstance(value, list):
        for item in value:
            references.update(_secret_references(item))
    elif isinstance(value, str) and value.startswith(
        (
            DATABASE_REFERENCE_PREFIX,
            ENVIRONMENT_REFERENCE_PREFIX,
            KEYRING_REFERENCE_PREFIX,
            SECRET_FILE_REFERENCE_PREFIX,
            LEGACY_FILE_REFERENCE_PREFIX,
        )
    ):
        references.add(value.strip())
    return references


def _is_redaction_placeholder(secret_value: str) -> bool:
    return secret_value.strip().casefold() in _REDACTION_PLACEHOLDER_VALUES


def _redacts_inside_text(secret_value: str) -> bool:
    return (
        len(secret_value) >= _REDACTION_MIN_SUBSTRING_LENGTH
        and not _is_redaction_placeholder(secret_value)
    )


def _redacts_as_whole_word(secret_value: str) -> bool:
    return (
        _REDACTION_MIN_WORD_LENGTH
        <= len(secret_value)
        < _REDACTION_MIN_SUBSTRING_LENGTH
        and not _is_redaction_placeholder(secret_value)
    )


def redact_secret_text(
    value: object, secret_values: list[str] | tuple[str, ...] = ()
) -> str:
    """Remove known values and common inline assignments from diagnostic text."""

    text = str(value or "")
    secrets = {str(item) for item in secret_values if item}
    stripped = text.strip()
    if stripped and stripped in secrets and not _is_redaction_placeholder(stripped):
        return "[REDACTED]"
    for secret_value in sorted(secrets, key=len, reverse=True):
        if _redacts_inside_text(secret_value):
            text = text.replace(secret_value, "[REDACTED]")
        elif _redacts_as_whole_word(secret_value):
            # Underscores separate words here, so embedded short keys are redacted.
            text = re.sub(
                rf"(?<![^\W_]){re.escape(secret_value)}(?![^\W_])",
                "[REDACTED]",
                text,
            )
    text = re.sub(
        r"(?i)\b(Bearer\s+)([A-Za-z0-9._~+/=-]{8,})",
        lambda match: (
            match.group(0)
            if match.group(2).strip().casefold() in _REDACTION_PLACEHOLDER_VALUES
            else f"{match.group(1)}[REDACTED]"
        ),
        text,
    )
    for pattern in _KEY_TOKEN_PATTERNS:
        text = pattern.sub("[REDACTED]", text)
    text = _TEXT_SECRET_ASSIGNMENT.sub(r"\1\2[REDACTED]", text)
    return text


class SecretRedactor:
    """Short-lived cache of configured values used to sanitize logs and failures."""

    def __init__(
        self,
        database: Database,
        paths: DataPaths | None = None,
        *,
        ttl_seconds: float = 30.0,
    ):
        self.database = database
        self.paths = paths or DataPaths(database.path.parent)
        self.ttl_seconds = max(1.0, float(ttl_seconds))
        self._expires_at = 0.0
        self._values: tuple[str, ...] = ()
        self._lock = threading.Lock()

    def _load_values(self) -> tuple[str, ...]:
        values: set[str] = set()
        references: set[str] = set()
        original_workspace_id: str | None = None
        with self.database.session() as session:
            values.update(
                str(item or "")
                for item in session.scalars(select(StoredCredential.secret_value)).all()
            )
            original_workspace_ids = list(
                session.scalars(
                    select(Workspace.id)
                    .join(User, Workspace.personal_owner_user_id == User.id)
                    .where(
                        Workspace.kind == "personal",
                        User.legacy_subject == "owner",
                    )
                ).all()
            )
            if len(original_workspace_ids) == 1:
                original_workspace_id = str(original_workspace_ids[0])
                references.update(
                    str(item or "").strip()
                    for item in session.scalars(
                        select(Provider.secret_ref).where(
                            Provider.workspace_id == original_workspace_id
                        )
                    ).all()
                    if str(item or "").strip()
                )
                for setting in session.scalars(
                    select(WorkspaceSetting.value_json).where(
                        WorkspaceSetting.workspace_id == original_workspace_id
                    )
                ).all():
                    references.update(_secret_references(setting))
            for setting in session.scalars(select(AppSetting.value_json)).all():
                references.update(_secret_references(setting))
        environment_names = self._environment_names()
        if original_workspace_id is not None:
            for reference in references:
                if reference.startswith(ENVIRONMENT_REFERENCE_PREFIX):
                    environment_names.add(reference[len(ENVIRONMENT_REFERENCE_PREFIX) :].strip())
                if reference.startswith(DATABASE_REFERENCE_PREFIX):
                    continue
                try:
                    resolved = resolve_secret_reference(
                        self.database,
                        self.paths,
                        reference,
                        workspace_id=original_workspace_id,
                    )
                    values.add(resolved.resolved_value())
                except (OSError, RuntimeError, ValueError, json.JSONDecodeError):
                    continue
        values.update(os.environ.get(name, "") for name in environment_names)
        return self._ordered(values)

    @staticmethod
    def _environment_names() -> set[str]:
        return {
            *DEFAULT_PROVIDER_ENVS.values(),
            *TTS_SERVICE_ENVS.values(),
            *STT_SERVICE_ENVS.values(),
            *(str(profile["environment_variable"]) for profile in AUXILIARY_CREDENTIALS),
        }

    @staticmethod
    def _ordered(values: Iterable[str]) -> tuple[str, ...]:
        return tuple(sorted({item for item in values if item}, key=len, reverse=True))

    def values(self) -> tuple[str, ...]:
        now = time.monotonic()
        if now < self._expires_at:
            return self._values
        with self._lock:
            if now >= self._expires_at:
                lifetime = self.ttl_seconds
                try:
                    self._values = self._load_values()
                except Exception:
                    # Redaction is used while reporting failures, including
                    # database and credential-backend failures. It must never
                    # hide the original error by raising another one, and it
                    # must not forget the secrets that it knows.
                    self._values = self._values or self._ordered(
                        os.environ.get(name, "") for name in self._environment_names()
                    )
                    lifetime = min(lifetime, 2.0)
                self._expires_at = time.monotonic() + lifetime
        return self._values

    @contextmanager
    def scoped_values(self, values: Iterable[str]) -> Iterator[None]:
        current_values = _SCOPED_REDACTION_VALUES.get()
        added_values = tuple(
            value for value in values if isinstance(value, str) and value
        )
        token = _SCOPED_REDACTION_VALUES.set((*current_values, *added_values))
        try:
            yield
        finally:
            _SCOPED_REDACTION_VALUES.reset(token)

    def redact(self, value: object) -> str:
        return redact_secret_text(
            value,
            (*self.values(), *_SCOPED_REDACTION_VALUES.get()),
        )

    def redact_value(self, value: Any) -> Any:
        """Return a diagnostic/export-safe copy while preserving JSON types."""

        structural_copy = redact_inline_secrets(value)

        def redact(item: Any) -> Any:
            if isinstance(item, dict):
                return {key: redact(child) for key, child in item.items()}
            if isinstance(item, list):
                return [redact(child) for child in item]
            if isinstance(item, tuple):
                return [redact(child) for child in item]
            if isinstance(item, str):
                return self.redact(item)
            return item

        return redact(structural_copy)
