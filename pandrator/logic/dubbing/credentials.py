"""Credential checks for Pandrator-native dubbing workflows."""

from __future__ import annotations

from typing import Any

from .settings import TRANSLATION_BACKEND_DEEPL, migrate_dubbing_payload


def settings_use_deepl(settings: dict[str, Any]) -> bool:
    normalized = migrate_dubbing_payload(settings, settings.get("llm_provider_configs"))
    return normalized.get("translation_backend") == TRANSLATION_BACKEND_DEEPL
