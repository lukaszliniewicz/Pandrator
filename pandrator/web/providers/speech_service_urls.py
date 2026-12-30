"""Where the local speech services answer."""

from __future__ import annotations

from typing import Any

from pandrator.logic import tts_service_catalogue as catalogue


def speech_service_urls(settings: dict[str, Any]) -> dict[str, str]:
    """The address of each local speech service, as saved or by default."""
    return {
        "audio_cpp_base_url": str(
            settings.get("audio_cpp_base_url") or catalogue.AUDIO_CPP_API_BASE_URL
        ),
        "xtts_base_url": str(settings.get("xtts_base_url") or catalogue.XTTS_API_BASE_URL),
        "voxcpm_base_url": str(settings.get("voxcpm_base_url") or catalogue.VOXCPM_API_BASE_URL),
        "fishs2_base_url": str(settings.get("fishs2_base_url") or catalogue.FISHS2_API_BASE_URL),
        "voxtral_base_url": str(settings.get("voxtral_base_url") or catalogue.VOXTRAL_API_BASE_URL),
        "kokoro_base_url": str(settings.get("kokoro_base_url") or catalogue.KOKORO_API_BASE_URL),
        "silero_base_url": str(settings.get("silero_base_url") or catalogue.SILERO_API_BASE_URL),
        "chatterbox_base_url": str(
            settings.get("chatterbox_base_url") or catalogue.CHATTERBOX_API_BASE_URL
        ),
        "kobold_qwen_base_url": str(
            settings.get("kobold_qwen_base_url") or catalogue.KOBOLD_QWEN_API_BASE_URL
        ),
        "magpie_base_url": str(settings.get("magpie_base_url") or catalogue.MAGPIE_API_BASE_URL),
    }
