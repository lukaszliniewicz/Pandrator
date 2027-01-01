"""OpenAPI description of the page "AI assistants"."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict


class _Answer(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AssistantProgram(_Answer):
    id: str
    name: str
    #: ``command``: one line for a terminal. ``file``: an entry for the person's own file.
    kind: Literal["command", "file"]
    text: str
    file: str | None
    after: str


class AssistantRemote(_Answer):
    origin: str
    steps: list[str]


class AssistantCall(_Answer):
    name: str
    version: str
    at: str


class AssistantConnections(_Answer):
    here: bool
    ready: bool
    reason: str | None
    programs: list[AssistantProgram]
    remote: AssistantRemote | None
    calls: list[AssistantCall]
    folders: bool


ASSISTANT_SCHEMAS = {"AssistantConnections": AssistantConnections}


def assistant_paths() -> dict:
    return {
        "/api/v1/automation/assistants": {
            "get": {
                "operationId": "getAutomationAssistants",
                "description": (
                    "For a person signed in in the browser: how to connect an assistant, "
                    "and when this account's assistants last called. No key is in it."
                ),
                "responses": {
                    "200": {
                        "description": "Connection lines and last calls",
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/AssistantConnections"}
                            }
                        },
                    },
                    "403": {"description": "Not a browser session"},
                },
                "security": [{"cookieAuth": []}],
                "x-required-scopes": ["app.read"],
            }
        }
    }
