"""What the readiness endpoints answer, for the API description and the web client."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

Place = Literal["this_computer", "account", "server"]


class _Answer(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ReadyProvider(_Answer):
    id: str
    name: str
    place: Place = Field(
        description="On this computer, through an account with a key, or on somebody's own server."
    )
    answering: bool | None = Field(
        default=None, description="What the last check of the connection found, if there was one."
    )
    engines: list[str] = Field(default_factory=list)


class ReadinessSummary(_Answer):
    state: Literal["ready", "missing", "unknown"] = Field(
        description="unknown: the Manager is there and has not answered yet."
    )
    by: list[ReadyProvider]


class ReadinessManager(_Answer):
    configured: bool


class SetupReadiness(_Answer):
    speech: ReadinessSummary
    transcription: ReadinessSummary
    language_model: ReadinessSummary
    manager: ReadinessManager
    workspace_id: str
    can_manage: bool
    can_refresh: bool


class TranscriptionAnswer(_Answer):
    state: Literal["ready", "missing"]
    code: Literal[
        "",
        "engine_missing",
        "key_missing",
        "language_unsupported",
        "model_needs_administrator",
    ]
    message: str
    engine: str
    engine_name: str
    download: bool = Field(description="A model is downloaded when the transcription starts.")
    alternatives: list[ReadyProvider] = Field(
        description="What is ready and could transcribe this instead."
    )


READINESS_SCHEMAS: dict[str, type[BaseModel]] = {
    model.__name__: model for model in (SetupReadiness, TranscriptionAnswer)
}


def extend_readiness_paths(paths: dict[str, Any]) -> None:
    def security() -> dict[str, Any]:
        return {
            "x-required-scopes": ["app.read"],
            "security": [
                {"cookieAuth": []},
                {"bearerToken": []},
                {"nativeOAuth": ["app.read"]},
            ],
        }

    def json_answer(name: str, description: str) -> dict[str, Any]:
        return {
            "description": description,
            "content": {
                "application/json": {"schema": {"$ref": f"#/components/schemas/{name}"}}
            },
        }

    workspace = {
        "name": "workspace_id",
        "in": "query",
        "required": False,
        "schema": {"type": "string", "minLength": 1, "maxLength": 80},
        "description": "Workspace to read; without it the caller's personal workspace.",
    }
    paths["/api/v1/readiness"] = {
        "get": {
            "operationId": "getReadiness",
            "summary": "Who can read aloud, transcribe and answer as a language model",
            "description": (
                "Made of saved connections and what is on disk. No service is asked, so "
                "ready means set up, and answering what the last check found."
            ),
            "parameters": [workspace],
            "responses": {
                "200": json_answer("SetupReadiness", "What is set up"),
                "404": {"description": "Workspace is unavailable to this caller"},
                "422": {"description": "Invalid workspace"},
            },
            **security(),
        }
    }
    project = paths["/api/v1/sessions/{sessionId}/transcription-readiness"]["post"]
    word_times = {
        "type": "boolean",
        "default": True,
        "description": "Whether the time of each word is needed, as for subtitles.",
    }
    body = project["requestBody"]["content"]["application/json"]["schema"]
    body["properties"]["word_times"] = word_times
    result = project["responses"]["200"]["content"]["application/json"]["schema"]
    result["properties"]["answer"] = {"$ref": "#/components/schemas/TranscriptionAnswer"}
    result["required"].append("answer")
    paths["/api/v1/transcription-readiness"] = {
        "post": {
            "operationId": "assessTranscription",
            "summary": "Whether a transcription with these settings can start",
            "description": (
                "Asks nothing outside this computer and needs no project. Settings that are "
                "left out are the saved ones."
            ),
            "parameters": [workspace],
            "requestBody": {
                "required": True,
                "content": {"application/json": {"schema": body}},
            },
            "responses": {
                "200": json_answer("TranscriptionAnswer", "Ready, or what is missing"),
                "404": {"description": "Workspace is unavailable to this caller"},
                "413": {"description": "Request exceeds 32 KiB"},
                "422": {"description": "Invalid selection or request shape"},
            },
            **security(),
        }
    }
