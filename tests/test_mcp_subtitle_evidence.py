import asyncio
import copy
import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import cast, get_args
from unittest.mock import patch

from pydantic import ValidationError

from pandrator.web.schemas import SubtitleEvidenceCreateRequest
from pandrator.web.subtitle_evidence import EVIDENCE_ROUTES, evidence_stt_routes
from pandrator_mcp.context import McpRuntime
from pandrator_mcp.schemas.subtitle_evidence import (
    GetSubtitleEvidenceInput,
    GetSubtitleEvidenceRoutesInput,
    RequestSubtitleEvidenceInput,
    ResolveSubtitleEvidenceInput,
)
from pandrator_mcp.tools.subtitle_evidence import (
    get_subtitle_evidence,
    get_subtitle_evidence_routes,
    request_subtitle_evidence,
    resolve_subtitle_evidence,
)


class _Application:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.status = "queued"
        self.candidates: list[dict] = []

    def request_subtitle_evidence(self, session_id, **kwargs):
        self.calls.append(("request", {"session_id": session_id, **kwargs}))
        return {
            "record": {
                "id": "evidence-1",
                "session_id": session_id,
                "source_artifact_id": kwargs["source_artifact_id"],
                "cue_id": kwargs["cue_id"],
                "status": self.status,
                "reason": kwargs["reason"],
                "audio_model_ids": kwargs["audio_model_ids"],
                "candidates": self.candidates,
                "private_path": "/must/not/leak.wav",
            },
            "job": {"id": "job-1", "status": self.status},
            "unrelated": "must not leak",
        }

    def get_subtitle_evidence(self, evidence_id):
        self.calls.append(("get", {"evidence_id": evidence_id}))
        return {
            "record": {
                "id": evidence_id,
                "revision": "a" * 64,
                "status": self.status,
                "candidates": self.candidates,
                "private_path": "/must/not/leak.json",
            },
            "job": {"id": "job-1", "status": self.status},
        }

    def resolve_subtitle_evidence(self, session_id, evidence_id, **kwargs):
        self.calls.append(
            (
                "resolve",
                {
                    "session_id": session_id,
                    "evidence_id": evidence_id,
                    **kwargs,
                },
            )
        )
        return {
            "record": {
                "id": evidence_id,
                "session_id": session_id,
                "status": "resolved",
                "candidates": self.candidates,
                "resolution": {"action": kwargs["action"]},
            },
            "job": {"id": "job-1", "status": "succeeded"},
        }

    def get_subtitle_evidence_routes(self, **kwargs):
        self.calls.append(("routes", kwargs))
        return {"audio_models": [{"id": "team-audio-model"}], "routes": []}


class SubtitleEvidenceMcpTests(unittest.TestCase):
    def test_api_mcp_and_service_route_enums_match_all_seven_routes(self):
        expected = set(evidence_stt_routes()) | {"audio_llm"}
        mcp_route_type = get_args(
            RequestSubtitleEvidenceInput.model_fields["routes"].annotation
        )[0]
        web_route_type = get_args(
            SubtitleEvidenceCreateRequest.model_fields["routes"].annotation
        )[0]
        mcp_routes = set(get_args(mcp_route_type))
        web_routes = set(get_args(web_route_type))
        self.assertEqual(expected, mcp_routes)
        self.assertEqual(expected, web_routes)
        self.assertEqual(expected, set(EVIDENCE_ROUTES))

        routes = evidence_stt_routes() + ["audio_llm"]
        values = {
            "source_artifact_id": "artifact-1", "cue_id": 1,
            "reason": "Check every supported route.", "routes": routes,
            "audio_model_ids": ["audio-model"],
        }
        web_request = SubtitleEvidenceCreateRequest.model_validate(values)
        mcp_request = RequestSubtitleEvidenceInput.model_validate({
            "session_id": "session-1", "idempotency_key": "evidence:all-routes", **values,
        })
        self.assertEqual(expected, set(web_request.routes))
        self.assertEqual(expected, set(mcp_request.routes))

    def test_flat_server_tool_registration_matches_route_schemas(self):
        try:
            from pandrator_mcp.context import build_runtime
            from pandrator_mcp.server import build_server
            from pandrator_mcp.settings import McpSettings

            runtime = build_runtime(
                McpSettings(
                    target_name="unconfigured",
                    configuration_path=Path("/tmp/pandrator-missing-targets.json"),
                )
            )
            server = build_server(runtime)
        except (ImportError, RuntimeError) as error:
            self.skipTest(f"MCP server dependency is unavailable: {error}")

        registered = asyncio.run(server.list_tools())
        tool = next(
            item
            for item in registered
            if item.name == "pandrator_request_subtitle_evidence"
        )
        route_schema = tool.input_schema["properties"]["routes"]
        self.assertEqual(
            set(evidence_stt_routes()) | {"audio_llm"},
            set(route_schema["items"]["enum"]),
        )
        self.assertEqual(len(set(evidence_stt_routes()) | {"audio_llm"}), route_schema["maxItems"])
        resolve_tool = next(item for item in registered if item.name == "pandrator_resolve_subtitle_evidence")
        self.assertIn("expected_revision", resolve_tool.input_schema["properties"])
        route_tool = next(item for item in registered if item.name == "pandrator_get_subtitle_evidence_routes")
        self.assertIn("session_id", route_tool.input_schema["properties"])

    def test_failed_job_does_not_keep_polling_a_queued_record(self):
        with patch.object(self.application, "get_subtitle_evidence", return_value={
            "record": {"id": "evidence-1", "status": "queued", "error_message": None},
            "job": {"id": "job-1", "status": "failed", "error_message": "Service unavailable"},
        }):
            outcome = get_subtitle_evidence(
                self.runtime, GetSubtitleEvidenceInput(evidence_id="evidence-1")
            )
        self.assertEqual("failed", outcome.result["status"])
        self.assertEqual("Service unavailable", outcome.result["error_message"])
        self.assertEqual([], outcome.next_actions)

    def setUp(self):
        self.application = _Application()
        self.runtime = cast(McpRuntime, SimpleNamespace(require_application=lambda: self.application))

    def test_inputs_are_strict_and_resolution_shapes_are_action_specific(self):
        with self.assertRaises(ValidationError):
            RequestSubtitleEvidenceInput(
                session_id="session-1",
                source_artifact_id="artifact-1",
                cue_id=1,
                reason="check",
                routes=["whisper", "whisper"],
                idempotency_key="evidence:one",
            )
        with self.assertRaises(ValidationError):
            ResolveSubtitleEvidenceInput(
                session_id="session-1",
                evidence_id="evidence-1",
                action="accepted",
                idempotency_key="resolve:one",
            )
        with self.assertRaises(ValidationError):
            ResolveSubtitleEvidenceInput(
                session_id="session-1",
                evidence_id="evidence-1",
                action="accepted",
                candidate_id="whisper-1",
                text="not valid for accepted evidence",
                idempotency_key="resolve:two",
            )
        with self.assertRaises(ValidationError):
            ResolveSubtitleEvidenceInput(
                session_id="session-1",
                evidence_id="evidence-1",
                action="uncertain",
                idempotency_key="resolve:three",
            )
        with self.assertRaises(ValidationError):
            GetSubtitleEvidenceInput.model_validate({"evidence_id": "evidence-1", "extra": "rejected"})

    def test_request_projects_the_record_envelope_and_points_to_polling(self):
        outcome = request_subtitle_evidence(
            self.runtime,
            RequestSubtitleEvidenceInput(
                session_id="session-1",
                source_artifact_id="artifact-1",
                cue_id=5,
                reason="The cue is incoherent in context.",
                routes=["whisper", "moss"],
                idempotency_key="evidence:request:one",
            ),
        )
        self.assertEqual("evidence-1", outcome.result["evidence_id"])
        self.assertEqual("job-1", outcome.result["job_id"])
        self.assertEqual("queued", outcome.result["job_status"])
        self.assertNotIn("private_path", outcome.result)
        self.assertNotIn("unrelated", outcome.result)
        self.assertEqual(
            "pandrator_get_subtitle_evidence", outcome.next_actions[0].tool
        )
        self.assertEqual(
            ["whisper", "moss"], self.application.calls[0][1]["routes"]
        )
        self.assertEqual([], outcome.result["audio_model_ids"])

    def test_get_stops_polling_at_terminal_state_and_resolve_is_explicit(self):
        queued = get_subtitle_evidence(
            self.runtime, GetSubtitleEvidenceInput(evidence_id="evidence-1")
        )
        self.assertEqual(1, len(queued.next_actions))
        self.application.status = "completed"
        completed = get_subtitle_evidence(
            self.runtime, GetSubtitleEvidenceInput(evidence_id="evidence-1")
        )
        self.assertEqual([], completed.next_actions)
        self.assertEqual("a" * 64, completed.result["revision"])

        resolved = resolve_subtitle_evidence(
            self.runtime,
            ResolveSubtitleEvidenceInput(
                session_id="session-1",
                evidence_id="evidence-1",
                action="accepted",
                candidate_id="whisper-1",
                note="Matches the surrounding sentence.",
                expected_revision=completed.result["revision"],
                idempotency_key="evidence:resolve:one",
            ),
        )
        self.assertEqual("resolved", resolved["status"])
        call = self.application.calls[-1][1]
        self.assertEqual("accepted", call["action"])
        self.assertEqual("whisper-1", call["candidate_id"])
        self.assertEqual("a" * 64, call["expected_revision"])

    def test_routes_forward_the_project_scope_and_revisions_are_strict(self):
        result = get_subtitle_evidence_routes(
            self.runtime,
            GetSubtitleEvidenceRoutesInput(session_id="team-source", language="de"),
        )
        self.assertEqual("team-audio-model", result["audio_models"][0]["id"])
        self.assertEqual({"session_id": "team-source", "language": "de", "include_languages": False}, self.application.calls[-1][1])
        for revision in (True, 1, "a" * 63, "A" * 64):
            with self.subTest(revision=revision), self.assertRaises(ValidationError):
                ResolveSubtitleEvidenceInput.model_validate({
                    "session_id": "session-1", "evidence_id": "evidence-1",
                    "action": "dismissed", "idempotency_key": "evidence:strict-revision",
                    "expected_revision": revision,
                })

    def test_summary_projects_candidates_across_request_get_and_resolve(self):
        candidate = {
            "id": "whisper-1",
            "route": "whisper",
            "status": "success",
            "text": "The cue keeps its complete transcript.",
            "context_text": "The full nearby sentence remains intact.",
            "selection_method": "word_overlap",
            "language": "en",
            "timing_kind": "native_word",
            "timing_method": "word_alignment",
            "provider": "Local STT",
            "model": "whisper-model",
            "engine": "whisper",
            "compute_backend": "cpu",
            "transcript_artifact_id": "transcript-1",
            "segments": [
                {
                    "start_ms": 100,
                    "end_ms": 800,
                    "text": "raw segment text",
                    "words": [
                        {"start_ms": 100, "end_ms": 400, "text": "raw"},
                        {"start_ms": 400, "end_ms": 800, "text": "words"},
                    ],
                }
            ],
            "words": [
                {"start_ms": 100, "end_ms": 400, "text": "raw"},
                {"start_ms": 400, "end_ms": 800, "text": "words"},
            ],
            "cost": {
                "kind": "estimate",
                "amount": 0.02,
                "currency": "USD",
                "unit": "request",
                "cost_source": "provider estimate",
                "credentials": "must not leak",
            },
            "cache": {
                "version": 1,
                "key_sha256": "a" * 64,
                "media_sha256": "b" * 64,
                "configuration_sha256": "c" * 64,
                "prompt_sha256": None,
                "route": "whisper",
                "model_id": "whisper-model",
                "clip_window_ms": [0, 2_000],
                "cue_window_ms": [100, 800],
                "source_language_sha256": "d" * 64,
                "private_path": "/must/not/leak/cache.json",
                "api_key": "must not leak",
            },
            "reused_from": {
                "evidence_id": "evidence-old",
                "candidate_id": "whisper-old",
                "transcript_artifact_id": "transcript-old",
                "source_artifact_id": "artifact-old",
                "source_revision_id": "revision-old",
                "source_media_artifact_id": "media-old",
                "private_path": "/must/not/leak/old.json",
            },
            "private_path": "/must/not/leak/candidate.json",
        }
        nested_only_words = {
            "id": "parakeet-1",
            "route": "parakeet",
            "status": "success",
            "text": "A second complete transcript.",
            "segments": [{"words": [{"text": "nested"}, {"text": "count"}]}],
        }
        failed_candidate = {
            "id": "moss-1",
            "route": "moss",
            "status": "failed",
            "error": "The provider returned a safe diagnostic.",
            "error_message": "An alternate bounded diagnostic.",
        }
        self.application.candidates = [candidate, nested_only_words, failed_candidate]
        original_candidates = copy.deepcopy(self.application.candidates)

        request = request_subtitle_evidence(
            self.runtime,
            RequestSubtitleEvidenceInput(
                session_id="session-1",
                source_artifact_id="artifact-1",
                cue_id=5,
                reason="Check the spoken wording.",
                routes=["whisper"],
                idempotency_key="evidence:summary:request",
            ),
        )
        fetched = get_subtitle_evidence(
            self.runtime,
            GetSubtitleEvidenceInput(evidence_id="evidence-1"),
        )
        resolved = resolve_subtitle_evidence(
            self.runtime,
            ResolveSubtitleEvidenceInput(
                session_id="session-1",
                evidence_id="evidence-1",
                action="accepted",
                candidate_id="whisper-1",
                idempotency_key="evidence:summary:resolve",
            ),
        )

        for result, expected_status in zip(
            (request.result, fetched.result, resolved),
            ("queued", "queued", "resolved"),
            strict=True,
        ):
            summary, nested_summary, failed_summary = result["candidates"]
            self.assertEqual("evidence-1", result["evidence_id"])
            self.assertEqual(expected_status, result["status"])
            self.assertEqual("job-1", result["job_id"])
            self.assertEqual("The cue keeps its complete transcript.", summary["text"])
            self.assertEqual(
                "The full nearby sentence remains intact.",
                summary["context_text"],
            )
            self.assertEqual("transcript-1", summary["transcript_artifact_id"])
            self.assertEqual(1, summary["segments_count"])
            self.assertEqual(2, summary["words_count"])
            self.assertTrue(summary["has_timing_detail"])
            self.assertNotIn("segments", summary)
            self.assertNotIn("words", summary)
            self.assertNotIn("private_path", summary)
            self.assertEqual("whisper", summary["cache"]["route"])
            self.assertEqual([0, 2_000], summary["cache"]["clip_window_ms"])
            self.assertNotIn("api_key", summary["cache"])
            self.assertNotIn("private_path", summary["cache"])
            self.assertEqual("evidence-old", summary["reused_from"]["evidence_id"])
            self.assertNotIn("private_path", summary["reused_from"])
            self.assertEqual(0.02, summary["cost"]["amount"])
            self.assertNotIn("credentials", summary["cost"])
            self.assertEqual(2, nested_summary["words_count"])
            self.assertTrue(nested_summary["has_timing_detail"])
            self.assertEqual(
                "The provider returned a safe diagnostic.",
                failed_summary["error"],
            )
            self.assertEqual(
                "An alternate bounded diagnostic.",
                failed_summary["error_message"],
            )
        self.assertEqual(original_candidates, self.application.candidates)

        encoded = json.dumps([candidate], ensure_ascii=False)
        with patch.object(
            self.application,
            "get_subtitle_evidence",
            return_value={
                "record": {
                    "id": "evidence-1",
                    "status": "completed",
                    "candidates_json": encoded,
                }
            },
        ):
            encoded_result = get_subtitle_evidence(
                self.runtime,
                GetSubtitleEvidenceInput(evidence_id="evidence-1"),
            ).result
        encoded_candidates = json.loads(encoded_result["candidates_json"])
        self.assertNotIn("segments", encoded_candidates[0])
        self.assertNotIn("words", encoded_candidates[0])
        self.assertNotIn("private_path", encoded_candidates[0])

    def test_full_detail_preserves_candidate_timing_arrays(self):
        candidate = {
            "id": "whisper-1",
            "route": "whisper",
            "status": "success",
            "text": "The transcript remains complete.",
            "segments": [{"start_ms": 100, "end_ms": 900, "text": "segment"}],
            "words": [{"start_ms": 100, "end_ms": 400, "text": "word"}],
        }
        self.application.candidates = [candidate]
        outcome = get_subtitle_evidence(
            self.runtime,
            GetSubtitleEvidenceInput(evidence_id="evidence-1", detail="full"),
        )

        self.assertEqual([candidate], outcome.result["candidates"])
        self.assertEqual("summary", GetSubtitleEvidenceInput(evidence_id="evidence-1").detail)
        with self.assertRaises(ValidationError):
            GetSubtitleEvidenceInput.model_validate({"evidence_id": "evidence-1", "detail": "invalid"})


if __name__ == "__main__":
    unittest.main()
