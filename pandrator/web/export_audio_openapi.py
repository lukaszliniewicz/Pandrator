"""HTTP contract for naming the audio version an export would use."""


def export_audio_paths() -> dict:
    version = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "assembly_id": {"type": ["string", "null"]},
            "artifact_id": {"type": "string"},
            "generation_run_id": {"type": ["string", "null"]},
            "run_sequence_number": {"type": ["integer", "null"]},
            "run_status": {"type": ["string", "null"]},
            "run_exportable": {"type": ["boolean", "null"]},
            "audio_version_side": {
                "anyOf": [{"type": "string", "enum": ["before", "after"]}, {"type": "null"}]
            },
            "plan_revision_id": {"type": ["string", "null"]},
            "plan_revision_number": {"type": ["integer", "null"]},
            "active_revision": {"type": "boolean"},
            "assembled_at": {"type": "string", "format": "date-time"},
        },
        "required": [
            "assembly_id",
            "artifact_id",
            "generation_run_id",
            "run_sequence_number",
            "run_status",
            "run_exportable",
            "audio_version_side",
            "plan_revision_id",
            "plan_revision_number",
            "active_revision",
            "assembled_at",
        ],
    }
    return {
        "/api/v1/sessions/{sessionId}/export-audio": {
            "get": {
                "operationId": "getExportAudioVersion",
                "summary": "Audio version an export with no run chosen would use",
                "description": (
                    "Read-only. Names the one current assembled audio an export that "
                    "selects no generation run would use, or lists the candidates when "
                    "it cannot tell, each with its run, whether that run can be exported, "
                    "its recast side, assembly time and plan revision. Never changes "
                    "the choice. A named version with no assembly_id (audio with no "
                    "assembly record) is not bound to an export planned from it: an "
                    "assembly completed before the export runs may be used instead."
                ),
                "security": [
                    {"cookieAuth": []},
                    {"bearerToken": []},
                    {"nativeOAuth": ["app.read"]},
                ],
                "responses": {
                    "200": {
                        "description": "The version, the candidates, or neither",
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "additionalProperties": False,
                                    "properties": {
                                        "status": {
                                            "type": "string",
                                            "enum": ["named", "ambiguous", "none"],
                                        },
                                        "version": {
                                            "anyOf": [version, {"type": "null"}],
                                        },
                                        "candidates": {
                                            "type": "array",
                                            "items": version,
                                        },
                                        "current_recordings": {
                                            "type": "object",
                                            "additionalProperties": False,
                                            "description": (
                                                "Passages of the active speech plan, and how "
                                                "many of them have no recording chosen."
                                            ),
                                            "properties": {
                                                "passages": {"type": "integer"},
                                                "without_recording": {"type": "integer"},
                                            },
                                            "required": ["passages", "without_recording"],
                                        },
                                    },
                                    "required": [
                                        "status",
                                        "version",
                                        "candidates",
                                        "current_recordings",
                                    ],
                                }
                            }
                        },
                    },
                    "401": {"description": "Authentication required"},
                    "403": {"description": "Insufficient scope"},
                    "404": {"description": "Session not found"},
                },
            }
        }
    }
