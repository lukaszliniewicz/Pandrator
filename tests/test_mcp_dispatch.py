import unittest
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from pydantic import ValidationError

from pandrator_mcp.clients.application_dispatch import ApplicationDispatchMethods
from pandrator_mcp.schemas import (
    ClaimDispatchBatchInput,
    CreateDispatchRunInput,
    GetDispatchRunInput,
    InspectDispatchSplitBoundariesInput,
    ListDispatchRunsInput,
    RenewDispatchBatchInput,
    SubmitDispatchBatchInput,
)
from pandrator_mcp.schemas.common import WarningMessage
from pandrator_mcp.tools.dispatch import (
    claim_dispatch_batch,
    create_dispatch_run,
    get_dispatch_run,
    inspect_dispatch_split_boundaries,
    list_dispatch_runs,
    submit_dispatch_batch,
)


class _Application:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []

    def create_dispatch_run(self, session_id, **kwargs):
        self.calls.append(("create", {"session_id": session_id, **kwargs}))
        return {
            "run_id": "run-1",
            "status": "queued",
            "correction_style": "faithful",
            "instructions": "private",
        }

    def list_dispatch_runs(self, session_id, **kwargs):
        self.calls.append(("list", {"session_id": session_id, **kwargs}))
        return {
            "items": [{"run_id": "run-1", "status": "running", "prompt": "private"}],
            "total": 1,
        }

    def get_dispatch_run(self, run_id):
        self.calls.append(("get", {"run_id": run_id}))
        return {"run_id": run_id, "status": "completed", "source_batch": "private"}

    def inspect_dispatch_split_boundaries(self, **kwargs):
        self.calls.append(("split_boundaries", kwargs))
        return {
            "status": "available",
            "boundaries": [{"id": "sb-source-1", "left_end_ms": 800, "right_start_ms": 1000}],
        }

    def claim_dispatch_batch(self, run_id, **kwargs):
        self.calls.append(("claim", {"run_id": run_id, **kwargs}))
        return {
            "schema_version": "1",
            "run_id": run_id,
            "status": "leased",
            "run_status": "running",
            "batch_status": "leased",
            "batch_id": "batch-1",
            "batch_ordinal": 1,
            "lease_token": "lease-capability",
            "lease_expires_at": "2030-01-01T00:00:00+00:00",
            "task": {
                "session_id": "session-1",
                "kind": "translation",
                "source_artifact_id": "artifact-1",
                "source_language": "en",
                "target_language": "pl",
                "instructions": "Translate exactly.",
                "result_contract": {"kind": "translation"},
                "no_remove_subtitles": False,
                "correction_style": "faithful",
                "known_speakers": [],
                "glossary": {},
                "timing_context_mode": "full",
                "substantial_gap_ms": 2000,
                "quality_policy": None,
                "unrelated": "must not leak",
            },
            "batch": {
                "id_namespace": "source_revision_cue",
                "source_revision_id": "revision-1",
                "cue_count": 1,
                "valid_cue_ids": [7],
                "cues": [
                    {
                        "cue_id": 7,
                        "text": "Hello",
                        "timing": {
                            "start_ms": 0,
                            "end_ms": 1000,
                            "unrelated": "must not leak",
                        },
                        "unrelated": "must not leak",
                    }
                ],
                "context": {
                    "previous_output": [{"text": "Earlier", "unrelated": "must not leak"}],
                    "previous_source": [{"text": "Earlier source", "unrelated": "must not leak"}],
                    "following_source": [{"text": "Later", "speaker": "S1"}],
                    "unrelated": "must not leak",
                },
                "unrelated": "must not leak",
            },
            "delegation": {
                "execution_mode": "parallel",
                "max_parallel_batches": 3,
                "wave_number": 1,
                "wave_batch_count": 3,
                "context_capsule": {
                    "overview": "Shared",
                    "notes": ["Keep this"],
                    "secret": "must not leak",
                },
            },
            "unrelated": "must not leak",
        }

    def submit_dispatch_batch(self, batch_id, **kwargs):
        self.calls.append(("submit", {"batch_id": batch_id, **kwargs}))
        return {"batch_id": batch_id, "run_id": "run-1", "status": "accepted"}


class _RecordingDispatchClient(ApplicationDispatchMethods):
    def __init__(self, timeout_seconds: float):
        self.timeout_seconds = timeout_seconds
        self.request: tuple[str, dict[str, Any]] | None = None

    def _request_json(self, path: str, **kwargs: Any) -> dict[str, Any]:
        self.request = (path, kwargs)
        return {"status": "accepted"}

    def _request_binary_json(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        raise AssertionError("Binary requests are not part of this test.")


class DispatchHandlerTests(unittest.TestCase):
    def setUp(self):
        self.application = _Application()
        self.runtime = SimpleNamespace(require_application=lambda: self.application)

    def test_create_run_surfaces_pre_edit_timeline_warnings_in_the_envelope(self):
        message = (
            "This session has a reviewed media edit, but the selected source is on the "
            "pre-edit timeline."
        )
        self.application.create_dispatch_run = lambda session_id, **kwargs: {
            "id": "run-1",
            "status": "ready",
            "warnings": [message],
        }
        outcome = create_dispatch_run(
            self.runtime,
            CreateDispatchRunInput(
                session_id="session-1",
                kind="correction",
                idempotency_key="create:warning",
            ),
        )
        self.assertEqual("run-1", outcome.result["id"])
        self.assertNotIn("warnings", outcome.result)
        self.assertEqual(
            [WarningMessage(code="source_on_pre_edit_timeline", message=message)],
            outcome.warnings,
        )

        self.application.create_dispatch_run = lambda session_id, **kwargs: {
            "id": "run-2",
            "status": "ready",
            "warnings": [],
        }
        quiet = create_dispatch_run(
            self.runtime,
            CreateDispatchRunInput(
                session_id="session-1",
                kind="correction",
                idempotency_key="create:quiet",
            ),
        )
        self.assertEqual([], quiet.warnings)

    def test_split_anchor_inspection_preserves_lease_and_pagination(self):
        arguments = InspectDispatchSplitBoundariesInput(
            batch_id="batch-1",
            lease_token="lease-capability",
            cue_id=7,
            offset=20,
            limit=10,
        )
        result = inspect_dispatch_split_boundaries(self.runtime, arguments)
        self.assertEqual("available", result["status"])
        self.assertEqual(800, result["boundaries"][0]["left_end_ms"])
        self.assertEqual(("split_boundaries", arguments.model_dump()), self.application.calls[-1])
        for invalid in ({"cue_id": True}, {"limit": 101}, {"offset": -1}):
            with self.assertRaises(ValidationError):
                InspectDispatchSplitBoundariesInput.model_validate(
                    {**arguments.model_dump(), **invalid}
                )

    def test_strict_inputs_bound_lease_and_response_limits(self):
        with self.assertRaises(ValidationError):
            GetDispatchRunInput(run_id="run", extra="rejected")
        with self.assertRaises(ValidationError):
            ClaimDispatchBatchInput(
                run_id="run",
                lease_seconds=29,
                idempotency_key="claim:one",
            )
        with self.assertRaises(ValidationError):
            SubmitDispatchBatchInput(
                batch_id="batch",
                lease_token="lease",
                response_text="x" * 524_289,
                idempotency_key="submit:one",
            )
        self.assertNotIn("token", RenewDispatchBatchInput.model_fields)
        self.assertIn("lease_token", RenewDispatchBatchInput.model_fields)
        with self.assertRaises(ValidationError):
            SubmitDispatchBatchInput(
                batch_id="batch",
                lease_token="lease",
                idempotency_key="submit:empty",
            )
        with self.assertRaises(ValidationError):
            SubmitDispatchBatchInput(
                batch_id="batch",
                lease_token="lease",
                result={
                    "kind": "correction",
                    "operations": [{"action": "edit", "cue_ids": [1], "texts": []}],
                },
                idempotency_key="submit:shape",
            )
        with self.assertRaises(ValidationError):
            SubmitDispatchBatchInput(
                batch_id="batch",
                lease_token="lease",
                result={
                    "kind": "correction",
                    "operations": [],
                    "uncertainties": [
                        {
                            "cue_id": 1,
                            "reason": "still unclear",
                            "evidence_ids": ["same", "same"],
                        }
                    ],
                },
                idempotency_key="submit:duplicate-evidence",
            )
        with self.assertRaises(ValidationError):
            CreateDispatchRunInput(
                session_id="session-1",
                kind="translation",
                target_language="pl",
                glossary={"empty": "  "},
                idempotency_key="create:blank-glossary",
            )

    def test_submit_response_limit_is_measured_in_utf8_bytes(self):
        with self.assertRaises(ValueError):
            SubmitDispatchBatchInput(
                batch_id="batch",
                lease_token="lease",
                response_text="ą" * 300_000,
                idempotency_key="submit-key-123",
            )
        self.assertEqual(
            6_000,
            CreateDispatchRunInput(
                session_id="session",
                kind="correction",
                instructions="Keep cue boundaries.",
                idempotency_key="create:one",
            ).char_limit,
        )
        self.assertEqual(
            "publishable",
            CreateDispatchRunInput(
                session_id="session",
                kind="correction",
                idempotency_key="create:default-style",
            ).correction_style,
        )

    def test_create_and_submit_outcomes_point_to_next_loop_step(self):
        created = create_dispatch_run(
            self.runtime,
            CreateDispatchRunInput(
                session_id="session",
                kind="correction",
                instructions="Keep cue boundaries.",
                correction_style="faithful",
                idempotency_key="create:one",
            ),
        )
        self.assertEqual("run-1", created.result["run_id"])
        self.assertEqual("faithful", created.result["correction_style"])
        create_call = self.application.calls[0][1]
        self.assertEqual("serial", create_call["execution_mode"])
        self.assertEqual(1, create_call["max_parallel_batches"])
        self.assertEqual("faithful", create_call["correction_style"])
        self.assertEqual(
            {
                "overview": "",
                "terminology": {},
                "entities": {},
                "style_rules": [],
                "decisions": [],
                "notes": [],
            },
            create_call["context_capsule"],
        )
        self.assertEqual(
            "pandrator_claim_dispatch_batch",
            created.next_actions[0].tool,
        )
        self.assertEqual("run-1", created.next_actions[0].arguments["run_id"])
        self.assertNotIn("instructions", created.result)

        submitted = submit_dispatch_batch(
            self.runtime,
            SubmitDispatchBatchInput(
                batch_id="batch-1",
                lease_token="lease-capability",
                result={"kind": "correction", "operations": []},
                idempotency_key="submit:one",
            ),
        )
        self.assertEqual("accepted", submitted.result["status"])
        submit_call = self.application.calls[-1][1]
        self.assertEqual(
            {
                "terminology": {},
                "entities": {},
                "style_rules": [],
                "decisions": [],
                "notes": [],
            },
            submit_call["context_delta"],
        )
        self.assertEqual(
            "pandrator_claim_dispatch_batch",
            submitted.next_actions[0].tool,
        )

    def test_a_batch_opened_again_can_be_claimed_each_time(self):
        keys = set()
        for lease_token in ("lease-1", "lease-2"):
            with patch.object(
                self.application,
                "submit_dispatch_batch",
                return_value={
                    "batch_id": "batch-1",
                    "run_id": "run-1",
                    "status": "running",
                    "run_status": "running",
                    "accepted": False,
                    "error_message": "Change cue 1: batch 1 is open again.",
                },
            ):
                refused = submit_dispatch_batch(
                    self.runtime,
                    SubmitDispatchBatchInput(
                        batch_id="batch-1",
                        lease_token=lease_token,
                        result={"kind": "correction", "operations": []},
                        idempotency_key=f"submit:{lease_token}",
                    ),
                )
            (action,) = refused.next_actions
            self.assertEqual("pandrator_claim_dispatch_batch", action.tool)
            keys.add(action.arguments["idempotency_key"])
        self.assertEqual(2, len(keys))

    def test_submit_dispatch_uses_a_bounded_per_request_timeout(self):
        for configured_timeout, expected_timeout in ((15.0, 120.0), (180.0, 180.0)):
            with self.subTest(configured_timeout=configured_timeout):
                client = _RecordingDispatchClient(configured_timeout)
                client.submit_dispatch_batch(
                    "batch-1",
                    lease_token="lease-capability",
                    result={"kind": "correction", "operations": []},
                    idempotency_key="submit:timeout-test",
                )

                self.assertIsNotNone(client.request)
                _path, request = client.request
                self.assertEqual(expected_timeout, request["request_timeout_seconds"])
                self.assertEqual(300.0, request["request_timeout_limit_seconds"])

    def test_logical_passage_claim_retains_distinct_audio_evidence_ids(self):
        payload = self.application.claim_dispatch_batch("run-1")
        payload["batch"]["id_namespace"] = "logical_passage"
        payload["batch"]["valid_cue_ids"] = [42]
        cue = payload["batch"]["cues"][0]
        cue.update(cue_id=42, evidence_cue_ids=[7, 8])
        self.application.claim_dispatch_batch = lambda run_id, **kwargs: payload

        claimed = claim_dispatch_batch(
            self.runtime,
            ClaimDispatchBatchInput(
                run_id="run-1", idempotency_key="claim:logical", packet_format="standard"
            ),
        )
        actual = claimed.result["batch"]["cues"][0]
        self.assertEqual("logical_passage", claimed.result["batch"]["id_namespace"])
        self.assertEqual(42, actual["cue_id"])
        self.assertEqual([7, 8], actual["evidence_cue_ids"])
        self.assertNotIn("unrelated", actual)

    def test_claim_only_discloses_batch_content_and_completed_claim_gets_run(self):
        listed = list_dispatch_runs(
            self.runtime,
            ListDispatchRunsInput(session_id="session"),
        )
        self.assertNotIn("prompt", str(listed))
        inspected = get_dispatch_run(
            self.runtime,
            GetDispatchRunInput(run_id="run-1"),
        )
        self.assertNotIn("source_batch", str(inspected))

        claimed = claim_dispatch_batch(
            self.runtime,
            ClaimDispatchBatchInput(
                run_id="run-1",
                idempotency_key="claim:one",
                packet_format="standard",
            ),
        )
        self.assertEqual("lease-capability", claimed.result["lease_token"])
        self.assertEqual("Hello", claimed.result["batch"]["cues"][0]["text"])
        self.assertEqual(
            {"start_ms": 0, "end_ms": 1000},
            claimed.result["batch"]["cues"][0]["timing"],
        )
        self.assertNotIn("unrelated", claimed.result)
        self.assertNotIn("unrelated", claimed.result["batch"])
        self.assertEqual(
            {"text": "Earlier"},
            claimed.result["batch"]["context"]["previous_output"][0],
        )
        self.assertNotIn("unrelated", claimed.result["task"])
        self.assertEqual("faithful", claimed.result["task"]["correction_style"])
        self.assertEqual(
            [{"text": "Earlier source"}],
            claimed.result["batch"]["context"]["previous_source"],
        )
        self.assertEqual(
            {
                "execution_mode": "parallel",
                "max_parallel_batches": 3,
                "wave_number": 1,
                "wave_batch_count": 3,
                "context_capsule": {"overview": "Shared", "notes": ["Keep this"]},
            },
            claimed.result["delegation"],
        )
        self.assertNotIn("source_batch", claimed.result)
        self.assertNotIn("prompt", claimed.result)

        self.application.claim_dispatch_batch = lambda run_id, **kwargs: {
            "run_id": run_id,
            "batch_id": "batch-1",
            "status": "completed",
            "run_status": "running",
            "batch_status": "completed",
        }
        accepted_replay = claim_dispatch_batch(
            self.runtime,
            ClaimDispatchBatchInput(
                run_id="run-1",
                idempotency_key="claim:two",
            ),
        )
        self.assertEqual(
            "pandrator_claim_dispatch_batch",
            accepted_replay.next_actions[0].tool,
        )

        self.application.claim_dispatch_batch = lambda run_id, **kwargs: {
            "run_id": run_id,
            "status": "completed",
            "run_status": "completed",
            "batch_status": "completed",
            "final_artifact_id": "artifact-1",
        }
        completed = claim_dispatch_batch(
            self.runtime,
            ClaimDispatchBatchInput(
                run_id="run-1",
                idempotency_key="claim:three",
            ),
        )
        self.assertEqual(
            "pandrator_get_dispatch_run",
            completed.next_actions[0].tool,
        )


if __name__ == "__main__":
    unittest.main()


class DelegationContextCapsuleTests(unittest.TestCase):
    def test_empty_values_are_ignored_and_empty_keys_still_fail(self):
        capsule = CreateDispatchRunInput(
            session_id="session-1",
            kind="correction",
            idempotency_key="create:empty-context",
            context_capsule={
                "overview": "Shared",
                "terminology": {"kept": "kept value", "blank": "", "spaces": "   "},
                "entities": {"empty": ""},
                "style_rules": ["", "Keep titles formal.", "  "],
                "notes": [""],
            },
        )
        self.assertEqual({"kept": "kept value"}, capsule.context_capsule.terminology)
        self.assertEqual({}, capsule.context_capsule.entities)
        self.assertEqual(["Keep titles formal."], capsule.context_capsule.style_rules)
        self.assertEqual([], capsule.context_capsule.notes)
        with self.assertRaises(ValidationError):
            CreateDispatchRunInput(
                session_id="session-1",
                kind="correction",
                idempotency_key="create:empty-key",
                context_capsule={"terminology": {"": "value"}},
            )

    def test_empty_context_values_reach_the_application_cleaned(self):
        application = _Application()
        runtime = SimpleNamespace(require_application=lambda: application)
        create_dispatch_run(
            runtime,
            CreateDispatchRunInput(
                session_id="session-1",
                kind="correction",
                idempotency_key="create:cleaned-context",
                context_capsule={"notes": ["", "Real note"], "entities": {"blank": ""}},
            ),
        )
        capsule = application.calls[0][1]["context_capsule"]
        self.assertEqual(["Real note"], capsule["notes"])
        self.assertEqual({}, capsule["entities"])
        self.assertEqual({}, capsule["terminology"])
