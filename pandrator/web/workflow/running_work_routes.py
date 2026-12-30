"""The Manager asks what is running before it ends Pandrator, and has it paused."""

from __future__ import annotations

from typing import Any

from flask import jsonify, request
from pydantic import Field

from ..credentials.manager_credential import manager_credential_refusal
from ..http.domain_blueprints import DomainBlueprints
from ..http.route_context import RouteContext
from ..http.schemas import StrictModel


class RunningWorkItem(StrictModel):
    kind: str
    label: str
    project: str | None
    progress: float
    pauses: bool
    note: str | None


class RunningWorkList(StrictModel):
    items: list[RunningWorkItem]


class PauseRunningWork(StrictModel):
    hold_seconds: float = Field(gt=0, le=3600)
    goes_on: bool


RUNNING_WORK_SCHEMAS = {
    model.__name__: model for model in (RunningWorkItem, RunningWorkList, PauseRunningWork)
}


def running_work_paths() -> dict[str, dict[str, Any]]:
    answer = {
        "200": {
            "description": "What a stop would interrupt",
            "content": {
                "application/json": {"schema": {"$ref": "#/components/schemas/RunningWorkList"}}
            },
        },
        "401": {"description": "Only the Manager of this computer may ask"},
    }
    path = "/api/v1/running-work"
    return {
        path: {
            "get": {
                "operationId": "listRunningWork",
                "summary": "What is running, for the Manager",
                "security": [],
                "responses": answer,
            }
        },
        f"{path}/pause": {
            "post": {
                "operationId": "pauseRunningWork",
                "summary": "Take no new jobs and pause recordings, before Pandrator is ended",
                "security": [],
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {"$ref": "#/components/schemas/PauseRunningWork"}
                        }
                    },
                },
                "responses": answer,
            }
        },
        f"{path}/continue": {
            "post": {
                "operationId": "continueRunningWork",
                "summary": "Go on after all, when Pandrator was not ended",
                "security": [],
                "responses": answer,
            }
        },
    }


def register_running_work_routes(app: DomainBlueprints, context: RouteContext) -> None:
    work = context.services.running_work

    def refused():
        refusal = manager_credential_refusal(
            request.remote_addr, request.headers.get("Authorization", "")
        )
        return context.guards.error_response(*refusal) if refusal is not None else None

    @app.get("/api/v1/running-work")
    def running_work_list():
        return refused() or jsonify({"items": work.items()})

    @app.post("/api/v1/running-work/pause")
    def running_work_pause():
        if (error := refused()) is not None:
            return error
        body = PauseRunningWork.model_validate(request.get_json(silent=True) or {})
        return jsonify({"items": work.pause(hold_seconds=body.hold_seconds, goes_on=body.goes_on)})

    @app.post("/api/v1/running-work/continue")
    def running_work_continue():
        if (error := refused()) is not None:
            return error
        work.go_on()
        return jsonify({"items": work.items()})
