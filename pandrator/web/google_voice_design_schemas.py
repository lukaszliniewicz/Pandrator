"""Strict request contract for native Google prompted voice creation."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from pandrator.logic.google_tts_catalogue_http import GoogleVoiceDesignModel

_LANGUAGE_TAG = r"^[a-zA-Z]{2,3}(?:-[a-zA-Z0-9]{2,8})*$"


class GoogleVoiceDesignCreate(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        strict=True,
        str_strip_whitespace=True,
        use_enum_values=True,
    )

    service_id: Literal["gemini", "vertex_ai"]
    model: Literal[GoogleVoiceDesignModel.FLASH, GoogleVoiceDesignModel.FLASH_LITE]
    name: str = Field(min_length=1, max_length=255)
    prompt: str = Field(min_length=1, max_length=4000)
    language: str = Field(default="en", max_length=40, pattern=_LANGUAGE_TAG)
    voice_category: Literal[
        "male", "female", "androgynous", "unspecified"
    ] = "unspecified"
