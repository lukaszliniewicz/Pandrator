"""The short review list of a speech plan and its doubtful places."""

import json
import tempfile
import unittest
from types import SimpleNamespace

from pandrator.web.accounts.auth import BootstrapTokenStore
from pandrator.web.api import create_app
from pandrator_mcp.schemas import ListGenerationSegmentsInput
from pandrator_mcp.tools.generation import list_generation_segments
from tests.web_test_support import prepare_web_test_data_root


def block(text, *cues, reason="complete_utterance_boundary", speaker="", flags=()):
    return {
        "text": text,
        "speaker": speaker or None,
        "source_segment_ids": [1],
        "speech_block_provenance": {
            "source_cues": [
                {"reference": index, "start_ms": start, "end_ms": end}
                for index, (start, end) in enumerate(cues, start=1)
            ],
            "boundary_before": {"reason_code": reason},
            "risk_flags": list(flags),
        },
    }


class SpeechPlanReviewListTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        prepare_web_test_data_root(temporary.name)
        bootstrap = BootstrapTokenStore()
        app = create_app(data_root=temporary.name, testing=True, bootstrap_tokens=bootstrap)
        services = app.extensions["pandrator"]
        self.addCleanup(services["database"].dispose)
        self.client = app.test_client()
        token = bootstrap.issue()
        csrf = self.client.post("/api/v1/auth/bootstrap", json={"token": token}).get_json()[
            "csrf_token"
        ]
        self.session_id = self.client.post(
            "/api/v1/sessions",
            json={"name": "Review list", "workflow_kind": "voiceover"},
            headers={"X-CSRF-Token": csrf},
        ).get_json()["id"]
        self.generation = services["generation"]

    def plan(self, segments):
        self.generation.create_plan(
            self.session_id, source_revision_id=None, settings={}, segments=segments
        )

    def listed(self, **arguments):
        client = self.client

        class Application:
            def list_generation_segments(self, session_id, **options):
                query = {
                    key: str(value).lower() if isinstance(value, bool) else value
                    for key, value in options.items()
                    if value is not None
                }
                response = client.get(
                    f"/api/v1/sessions/{session_id}/generation-segments", query_string=query
                )
                assert response.status_code == 200, response.get_json()
                return response.get_json()

        runtime = SimpleNamespace(require_application=Application)
        return list_generation_segments(
            runtime,
            ListGenerationSegmentsInput(session_id=self.session_id, view="review", **arguments),
        )

    def test_pauses_reasons_and_doubts_are_reported_per_block(self):
        self.plan(
            [
                block("We start the first sentence", (0, 2000), reason="document_start"),
                block("and finish it here, at last.", (2500, 5000), reason="internal_gap_limit"),
                block("Then a long pause follows inside.", (7000, 8000), (9300, 11000)),
                block("Yes.", (11500, 11900)),
                block(
                    "Somebody else answers in full.",
                    (20000, 23000),
                    speaker="B",
                    reason="speaker_boundary",
                    flags=["timing_overlap"],
                ),
                block("Nothing doubtful about this one.", (40000, 43000), speaker="B"),
            ]
        )

        items = self.listed()["items"]

        self.assertEqual(
            {
                "ordinal",
                "id",
                "revision",
                "start_ms",
                "end_ms",
                "text",
                "pause_before_ms",
                "longest_pause_inside_ms",
                "pause_after_ms",
                "starts_because",
                "doubts",
            },
            set(items[0]),
        )
        self.assertEqual(
            (None, 0, 500),
            tuple(
                items[0][key]
                for key in ("pause_before_ms", "longest_pause_inside_ms", "pause_after_ms")
            ),
        )
        self.assertEqual(
            (7000, 11000, 1300),
            tuple(items[2][key] for key in ("start_ms", "end_ms", "longest_pause_inside_ms")),
        )
        self.assertEqual(["first block", "long pause"], [i["starts_because"] for i in items[:2]])
        self.assertEqual(
            [
                [],
                ["cut_inside_sentence"],
                ["long_pause_inside"],
                ["very_short"],
                ["timing_overlap"],
                [],
            ],
            [item["doubts"] for item in items],
        )

        doubtful = self.listed(doubtful_only=True, limit=2)
        self.assertEqual([1, 2], [item["ordinal"] for item in doubtful["items"]])
        self.assertEqual(4, doubtful["total"])
        rest = self.listed(doubtful_only=True, limit=200, cursor=doubtful["next_cursor"])
        self.assertEqual([3, 4], [item["ordinal"] for item in rest["items"]])
        self.assertIsNone(rest["next_cursor"])

    def test_cjk_uses_its_own_short_limit_and_quotations_end_with_a_pause(self):
        self.plan(
            [
                block("「もう行きます」", (0, 2000)),
                block("それから彼は出ました。", (2400, 4400)),
                block("はい。", (4500, 6000)),
            ]
        )

        self.assertEqual(
            [[], [], ["very_short"]], [item["doubts"] for item in self.listed()["items"]]
        )

    def test_a_whole_plan_of_460_blocks_stays_small(self):
        self.plan(
            [
                block(
                    "This is an ordinary sentence of about eighty characters, said at an easy pace.",
                    (index * 6000, index * 6000 + 4000),
                )
                for index in range(460)
            ]
        )

        size, cursor, seen = 0, 0, 0
        while cursor is not None:
            page = self.listed(limit=200, cursor=cursor)
            size += len(json.dumps(page, ensure_ascii=False).encode("utf-8"))
            seen += len(page["items"])
            cursor = page["next_cursor"]

        self.assertEqual(460, seen)
        self.assertLess(size, 200_000)


if __name__ == "__main__":
    unittest.main()
