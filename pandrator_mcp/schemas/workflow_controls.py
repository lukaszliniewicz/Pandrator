"""Durable subtitle run lifecycle controls."""

from typing import Literal

from pydantic import Field, model_validator

from .common import IdempotencyKey, ToolInput


class TerminateDispatchRunInput(ToolInput):
    run_id: str = Field(min_length=1, max_length=120)
    expected_status: str = Field(min_length=1, max_length=40)
    action: Literal["cancelled", "superseded"]
    replacement_run_id: str | None = Field(default=None, min_length=1, max_length=120)
    reason: str = Field(min_length=1, max_length=4000)
    idempotency_key: IdempotencyKey

    @model_validator(mode="after")
    def check_replacement(self):
        if (self.action == "superseded") != bool(self.replacement_run_id):
            raise ValueError("Only supersession requires replacement_run_id.")
        return self


class TerminateEditingDispatchRunInput(ToolInput):
    """Cancel or supersede one open passive editing run.

    Optional fields keep their defaults on the wire so a newer assistant can
    talk to an older Pandrator without sending unknown request fields.
    """

    run_id: str = Field(min_length=1, max_length=120)
    expected_status: str | None = Field(default=None, min_length=1, max_length=40)
    action: Literal["cancelled", "superseded"] = "cancelled"
    reason: str = Field(default="Cancelled.", min_length=1, max_length=4000)
    replacement_run_id: str | None = Field(default=None, min_length=1, max_length=120)
    idempotency_key: IdempotencyKey

    @model_validator(mode="after")
    def check_replacement(self):
        if (self.action == "superseded") != bool(self.replacement_run_id):
            raise ValueError("Only supersession requires replacement_run_id.")
        return self


class TerminateMediaEditDispatchRunInput(TerminateEditingDispatchRunInput):
    """Terminate an open passive media-edit run."""


class TerminateSourceCleaningDispatchRunInput(TerminateEditingDispatchRunInput):
    """Terminate an open passive source-cleaning run."""


class TerminateSpeechOptimizationDispatchRunInput(TerminateEditingDispatchRunInput):
    """Terminate an open passive speech-optimisation run."""


class GetDispatchPreviewInput(ToolInput):
    run_id: str = Field(min_length=1, max_length=120)
    batch_ordinal: int | None = Field(default=None, ge=1)
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=20, ge=1, le=100)
