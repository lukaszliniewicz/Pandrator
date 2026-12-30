"""Focused checks for immutable generation-run history projection metadata."""

from __future__ import annotations

import unittest
from copy import deepcopy
from datetime import datetime, timezone
from types import SimpleNamespace

from pandrator.web.generation.generation_history_reads import project_generation_run
from pandrator.web.generation.generation_run_history import (
    GenerationRunHistory,
    build_generation_run_history,
)
from pandrator_mcp.schemas.e2e import ListGenerationRunsInput
from pandrator_mcp.tools.e2e import list_generation_runs


def _run(
    run_id: str,
    *,
    session_id: str = "session-1",
    sequence_number: int = 1,
    source_generation_run_id: str | None = None,
    output_generation_run_id: str | None = None,
    operation: str = "generate",
    status: str = "completed",
    marker: str | None = None,
):
    return SimpleNamespace(
        id=run_id,
        session_id=session_id,
        plan_revision_id=f"plan-{run_id}",
        source_generation_run_id=source_generation_run_id,
        output_generation_run_id=output_generation_run_id,
        operation=operation,
        status=status,
        sequence_number=sequence_number,
        created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        settings_snapshot_json=({"early_repair_parent_run_id": marker} if marker else {}),
    )


def _revision(run, *, repair_status: str = "applied", source: str | None = None):
    return SimpleNamespace(
        id=run.plan_revision_id,
        operation_json={
            "reason": "early_timing_repair",
            "source_generation_run_id": source or run.source_generation_run_id,
            "repair_status": repair_status,
        },
    )


class GenerationRunHistoryProjectionTests(unittest.TestCase):
    def test_compact_run_omits_nested_manifests_without_changing_full_history(self):
        assembly = {
            "id": "assembly",
            "artifact_id": "audio",
            "status": "completed",
            "settings_hash": "hash",
            "settings": {"takes": [{"id": "take"}]},
        }
        original = {
            "id": "run",
            "settings_snapshot": {"tts": {"voice": "Narrator"}},
            "assembly": assembly,
            "audio_version_assemblies": {"before": deepcopy(assembly)},
        }
        saved = deepcopy(original)
        compact = project_generation_run(original, view="compact")
        self.assertNotIn("settings_snapshot", compact)
        self.assertNotIn("settings", compact["assembly"])
        self.assertNotIn("settings", compact["audio_version_assemblies"]["before"])
        self.assertEqual("audio", compact["assembly"]["artifact_id"])
        self.assertEqual(saved, original)
        self.assertIs(original, project_generation_run(original, view="full"))

    def test_repair_membership_work_is_linear_in_group_size(self):
        reads = 0

        class Child:
            def __init__(self, identifier):
                self.identifier = identifier

            @property
            def id(self):
                nonlocal reads
                reads += 1
                return self.identifier

        children = tuple(Child(f"repair-{index}") for index in range(200))
        root = _run("root")
        history = GenerationRunHistory(root, children, root, {})
        for _ in range(3):
            self.assertFalse(history.is_repair_child(root.id))
            self.assertFalse(history.is_repair_child("missing"))
            for index in range(len(children)):
                self.assertTrue(history.is_repair_child(f"repair-{index}"))
        self.assertLessEqual(reads, len(children))
        # A later projection has its own membership, without a global cache.
        fresh = GenerationRunHistory(root, (), root, {})
        self.assertFalse(fresh.is_repair_child("repair-0"))

    def test_only_verified_children_group_and_result_follows_accepted_chain(self):
        root = _run("root")
        first = _run(
            "first",
            sequence_number=2,
            source_generation_run_id=root.id,
            marker=root.id,
        )
        rejected = _run(
            "rejected",
            sequence_number=3,
            source_generation_run_id=first.id,
            marker=root.id,
        )
        failed = _run(
            "failed",
            sequence_number=4,
            source_generation_run_id=first.id,
            status="failed",
            marker=root.id,
        )
        revisions = {
            first.plan_revision_id: _revision(first, source=root.id),
            rejected.plan_revision_id: _revision(
                rejected, repair_status="not_applied", source=root.id
            ),
            failed.plan_revision_id: _revision(failed, repair_status="applied", source=root.id),
        }
        histories = build_generation_run_history([root, first, rejected, failed], revisions)

        history = histories[root.id]
        self.assertEqual(
            (first.id, rejected.id, failed.id),
            tuple(child.id for child in history.repair_children),
        )
        self.assertEqual(first.id, history.result.id)
        self.assertEqual(root.id, histories[first.id].root.id)

    def test_malformed_cross_session_and_output_owned_markers_stay_standalone(self):
        root = _run("root")
        malformed = _run(
            "malformed",
            sequence_number=2,
            source_generation_run_id=root.id,
            marker=root.id,
        )
        cross_session_root = _run("foreign", session_id="session-2")
        cross_session = _run(
            "cross-session",
            sequence_number=3,
            session_id="session-1",
            source_generation_run_id=root.id,
            marker=cross_session_root.id,
        )
        output_owned = _run(
            "targeted",
            sequence_number=4,
            source_generation_run_id=root.id,
            output_generation_run_id=root.id,
            operation="regenerate",
            marker=root.id,
        )
        histories = build_generation_run_history(
            [root, malformed, cross_session_root, cross_session, output_owned],
            {
                malformed.plan_revision_id: SimpleNamespace(
                    operation_json={
                        "reason": "manual_split",
                        "source_generation_run_id": root.id,
                    }
                ),
                output_owned.plan_revision_id: _revision(output_owned, source=root.id),
            },
        )

        self.assertFalse(histories[malformed.id].is_repair_child(malformed.id))
        self.assertFalse(histories[cross_session.id].is_repair_child(cross_session.id))
        self.assertFalse(histories[output_owned.id].is_repair_child(output_owned.id))
        self.assertEqual((), histories[root.id].repair_children)

    def test_long_history_rejects_cycles_and_keeps_last_accepted_result(self):
        root = _run("root")
        children = []
        revisions = {}
        source = root.id
        for index in range(133):
            child = _run(
                f"repair-{index}",
                sequence_number=index + 2,
                source_generation_run_id=source,
                marker=root.id,
            )
            children.append(child)
            revisions[child.plan_revision_id] = _revision(child, source=root.id)
            source = child.id
        cycle = _run(
            "cycle",
            sequence_number=135,
            source_generation_run_id="cycle",
            marker=root.id,
        )
        revisions[cycle.plan_revision_id] = _revision(cycle, source=root.id)
        history = build_generation_run_history([root, *children, cycle], revisions)
        self.assertEqual(133, len(history[root.id].applied_children))
        self.assertEqual(children[-1].id, history[root.id].result.id)
        self.assertFalse(history[cycle.id].is_repair_child(cycle.id))

    def test_mcp_filters_verified_children_before_limit(self):
        requests = []

        class Application:
            def list_generation_runs(self, session_id, **kwargs):
                requests.append((session_id, kwargs))
                return {
                    "items": [
                        *[
                            {
                                "id": f"repair-{index}",
                                "early_repair_parent_run_id": "root",
                            }
                            for index in range(133, 0, -1)
                        ],
                        {"id": "root", "label": "Run 1"},
                        {"id": "manual", "label": "Run 2"},
                    ]
                }

        class Runtime:
            def require_application(self):
                return Application()

        runtime = Runtime()
        default = list_generation_runs(
            runtime,
            ListGenerationRunsInput(session_id="session-1", limit=2),
        )
        raw = list_generation_runs(
            runtime,
            ListGenerationRunsInput(session_id="session-1", limit=2, include_repairs=True),
        )
        self.assertEqual(["root", "manual"], [item["id"] for item in default["items"]])
        self.assertEqual(["repair-133", "repair-132"], [item["id"] for item in raw["items"]])
        self.assertEqual(
            [
                ("session-1", {"limit": 2, "include_repairs": False, "view": "compact"}),
                ("session-1", {"limit": 2, "include_repairs": True, "view": "compact"}),
            ],
            requests,
        )

    def test_assembly_payload_omits_settings(self):
        from datetime import datetime, timezone

        from pandrator.web.generation.generation_history_reads import GenerationHistoryReader

        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        settings = {"speech_boundaries": {"block": now.isoformat()}, "audio_version_side": "after"}
        record = SimpleNamespace(
            id="a1",
            session_id="s1",
            generation_run_id="r1",
            job_id=None,
            artifact_id="art",
            status="completed",
            settings_hash="hash",
            error_message=None,
            settings_json=settings,
            created_at=now,
            updated_at=now,
        )
        payload = GenerationHistoryReader._assembly_payload(record)
        self.assertNotIn("settings", payload)
        self.assertEqual("after", payload["audio_version_side"])

    def test_compact_topology_receipt_keeps_only_changed_entries(self):
        import json

        from pandrator.web.plans.generation_topology import compact_topology_receipt

        lineage = {f"block-{index}": [f"block-{index}"] for index in range(5000)}
        lineage["block-7"] = ["block-7-a", "block-7-b"]
        full = {
            "id": "plan",
            "plan_revision_id": "rev-2",
            "lineage": lineage,
            "unchanged_segment_ids": [f"block-{index}" for index in range(5000) if index != 7],
            "segment_ids": [f"new-{index}" for index in range(5001)],
            "operation_json": {"action": "split", "lineage": lineage},
            "affected_segment_ids": ["block-7-a", "block-7-b"],
            "review_required": {"performance": True, "changed_audio": 2},
        }
        compact = compact_topology_receipt(full)
        self.assertEqual({"block-7": ["block-7-a", "block-7-b"]}, compact["changed_entries"])
        self.assertEqual(1, compact["changed_entry_count"])
        self.assertEqual(4999, compact["unchanged_count"])
        self.assertEqual(5001, compact["segment_count"])
        self.assertEqual({"action": "split"}, compact["operation_json"])
        for omitted in ("lineage", "unchanged_segment_ids", "segment_ids"):
            self.assertNotIn(omitted, compact)
        self.assertLess(len(json.dumps(compact)), 500)
        # The stored revision row keeps its full lineage.
        self.assertEqual(5000, len(full["lineage"]))


if __name__ == "__main__":
    unittest.main()
