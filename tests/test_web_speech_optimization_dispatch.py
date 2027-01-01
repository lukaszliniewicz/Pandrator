import json
import tempfile
import unittest
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch
from xml.sax.saxutils import escape

from sqlalchemy import select

from pandrator.logic.dubbing.srt_utils import parse_srt
from pandrator.web.accounts.auth import BootstrapTokenStore
from pandrator.web.api import create_app
from pandrator.web.db.models import (
    Artifact,
    ArtifactEdge,
    Document,
    DocumentRevision,
    Segment,
    SpeechOptimizationDispatchBatch,
    SpeechOptimizationDispatchRun,
    utcnow,
)
from pandrator.web.dispatch.dispatch import DispatchError
from pandrator.web.dispatch.dispatch_schemas import (
    SpeechOptimizationDispatchBatchClaimResponse,
    SpeechOptimizationDispatchBatchSubmitResponse,
)
from pandrator.web.dispatch.speech_optimization_dispatch import _speakers_by_time
from tests.web_test_support import prepare_web_test_data_root


class SpeechOptimizationDispatchWebTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        prepare_web_test_data_root(self.temporary.name)
        bootstrap = BootstrapTokenStore()
        self.app = create_app(
            data_root=self.temporary.name,
            testing=True,
            bootstrap_tokens=bootstrap,
            background_maintenance=False,
        )
        self.client = self.app.test_client()
        token = bootstrap.issue()
        self.csrf = self.client.post("/api/v1/auth/bootstrap", json={"token": token}).get_json()[
            "csrf_token"
        ]
        self.extension = self.app.extensions["pandrator"]

    def tearDown(self):
        self.extension["database"].dispose()
        self.temporary.cleanup()

    def _headers(self, key: str | None = None):
        headers = {"X-CSRF-Token": self.csrf}
        if key:
            headers["Idempotency-Key"] = key
        return headers

    def _create_source(
        self,
        *,
        workflow_kind: str,
        role: str,
        filename: str,
        content: str,
    ):
        record = self.extension["sessions"].create(
            "Passive speech optimisation",
            workflow_kind=workflow_kind,
            source_language="en",
            target_language="de" if workflow_kind == "voiceover" else None,
        )
        directory = self.extension["paths"].sessions / record.storage_key
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / filename
        path.write_text(content, encoding="utf-8")
        artifact = self.extension["artifacts"].register(
            path,
            kind=path.suffix.removeprefix("."),
            role=role,
            session_id=record.id,
        )
        return record, artifact, path

    def _create_run(self, session_id: str, **overrides):
        response = self.client.post(
            f"/api/v1/sessions/{session_id}/speech-optimization-dispatch-runs",
            json={"instructions": "Prefer natural spoken forms.", **overrides},
            headers=self._headers("speech-create-1"),
        )
        self.assertEqual(201, response.status_code, response.get_json())
        return response.get_json()

    def _assert_no_dispatch_rows(self, session_id: str):
        with self.extension["database"].session() as session:
            runs = list(
                session.scalars(
                    select(SpeechOptimizationDispatchRun).where(
                        SpeechOptimizationDispatchRun.session_id == session_id
                    )
                ).all()
            )
            batches = list(
                session.scalars(
                    select(SpeechOptimizationDispatchBatch)
                    .join(
                        SpeechOptimizationDispatchRun,
                        SpeechOptimizationDispatchRun.id
                        == SpeechOptimizationDispatchBatch.dispatch_run_id,
                    )
                    .where(SpeechOptimizationDispatchRun.session_id == session_id)
                ).all()
            )
        self.assertEqual([], runs)
        self.assertEqual([], batches)

    def _assert_structured_source_error(self, response):
        self.assertEqual(422, response.status_code, response.get_json())
        payload = response.get_json()
        self.assertEqual("structured_speech_source_required", payload["error"]["code"])
        message = payload["error"]["message"].lower()
        self.assertIn("prepare_text", message)
        self.assertIn("prepared_text", message)
        self.assertIn("json", message)

    def _claim(self, run_id: str, ordinal: int):
        response = self.client.post(
            f"/api/v1/speech-optimization-dispatch-runs/{run_id}/claim",
            json={"lease_seconds": 900},
            headers=self._headers(f"speech-claim-{ordinal}"),
        )
        self.assertEqual(200, response.status_code, response.get_json())
        claimed = response.get_json()
        SpeechOptimizationDispatchBatchClaimResponse.model_validate(claimed)
        return claimed

    def _submit(self, claimed, items, ordinal: int, context_delta=None):
        body = {
            "lease_token": claimed["lease_token"],
            "result": {"kind": "speech_optimization", "items": items},
        }
        if context_delta is not None:
            body["context_delta"] = context_delta
        response = self.client.post(
            f"/api/v1/speech-optimization-dispatch-batches/{claimed['batch_id']}/submit",
            json=body,
            headers=self._headers(f"speech-submit-{ordinal}"),
        )
        self.assertIn(response.status_code, {200, 202}, response.get_json())
        payload = response.get_json()
        SpeechOptimizationDispatchBatchSubmitResponse.model_validate(payload)
        return payload

    def _text_source(self, content: bytes, *, metadata=None, record=None, name="book.txt"):
        if record is None:
            record, artifact, path = self._create_source(
                workflow_kind="audiobook", role="clean_text", filename=name, content=""
            )
        else:
            path = self.extension["paths"].sessions / record.storage_key / name
        path.write_bytes(content)
        artifact = self.extension["artifacts"].register(
            path,
            kind="text",
            role="clean_text",
            session_id=record.id,
            metadata=metadata,
        )
        return record, artifact

    def _answer_all(self, run, change=lambda text: text, *, first_key=0, markup=False):
        """Claim and answer every batch with its own text; the batches and the result."""
        batches, ordinal = [], first_key
        while True:
            ordinal += 1
            claimed = self._claim(run["id"], ordinal)
            units = claimed["batch"]["units"]
            batches.append(units)
            items = []
            for unit in units:
                item = {"unit_id": unit["unit_id"], "text": change(unit["text"])}
                if markup:
                    item = {
                        "unit_id": unit["unit_id"],
                        "speech_xml": unit.get("speech_xml")
                        or f'<segment id="{unit["unit_id"]}"><narrator>'
                        f"{escape(unit['text'])}</narrator></segment>",
                    }
                items.append(item)
            done = self._submit(claimed, items, ordinal)
            if done["finalized"]:
                break
        with self.extension["database"].session() as session:
            artifact = session.get(Artifact, done["result_artifact_id"])
            path = self.extension["artifacts"].paths.managed_path(artifact.relative_path)
            return batches, path.read_bytes(), dict(artifact.metadata_json)

    def test_a_long_plain_text_comes_in_parts_and_is_put_together_again(self):
        sentence = "This sentence belongs to a paragraph of a long book. "
        paragraphs = [f"Paragraph {index}. " + sentence * (index % 9) for index in range(1300)]
        paragraphs.insert(7, "One paragraph longer than a whole batch. " * 300)
        text = "\r\n\r\n".join(part.strip() for part in paragraphs) + "\r\n"
        self.assertGreater(len(text), 300_000)
        content = text.encode("utf-8")
        record, source = self._text_source(content)
        run = self._create_run(record.id, source_artifact_id=source.id, char_limit=5000)
        self.assertGreater(run["batch_count"], 1)

        changed = "Paragraph 500. " + (sentence * (500 % 9))
        changed = changed.strip()
        batches, result, metadata = self._answer_all(
            run, lambda value: "Changed." if value == changed else value
        )

        units = [unit for batch in batches for unit in batch]
        self.assertEqual(list(range(1, len(units) + 1)), [unit["unit_id"] for unit in units])
        for batch in batches:
            sizes = [len(unit["text"]) for unit in batch]
            self.assertLessEqual(sum(sizes) - max(sizes), 5000)
            self.assertLessEqual(max(sizes), 5000)
        self.assertEqual(content.replace(changed.encode(), b"Changed."), result)
        self.assertEqual("paragraphs", metadata["text_units"])
        self.assertNotIn("text_unit_spans", metadata)

    def test_markup_saved_by_paragraph_lands_on_the_same_paragraphs_again(self):
        content = b"First paragraph.\n\nSecond one is here. And it goes on.\n\nThird.\n"
        record, source = self._text_source(content)
        run = self._create_run(record.id, source_artifact_id=source.id, char_limit=25)
        first, result, metadata = self._answer_all(run, markup=True)
        self.assertEqual(content, result)
        self.assertEqual(4, len(metadata["speech_markup"]))

        _record, again = self._text_source(
            result, metadata=metadata, record=record, name="again.txt"
        )
        # Another limit would cut elsewhere; the markup keeps the places.
        response = self.client.post(
            f"/api/v1/sessions/{record.id}/speech-optimization-dispatch-runs",
            json={"source_artifact_id": again.id, "char_limit": 1000},
            headers=self._headers("speech-create-2"),
        )
        self.assertEqual(201, response.status_code, response.get_json())
        second, result_again, _metadata = self._answer_all(
            response.get_json(), first_key=10, markup=True
        )
        units = [unit for batch in second for unit in batch]
        self.assertEqual(
            [unit["text"] for batch in first for unit in batch],
            [unit["text"] for unit in units],
        )
        self.assertTrue(all(unit.get("speech_xml") for unit in units))
        self.assertEqual(content, result_again)

    def test_markup_of_a_whole_text_keeps_the_text_whole(self):
        content = b"First paragraph.\n\nSecond.\n"
        xml = '<segment id="1"><narrator>First paragraph.\n\nSecond.</narrator></segment>'
        record, source = self._text_source(content, metadata={"speech_markup": {"1": xml}})
        run = self._create_run(record.id, source_artifact_id=source.id, char_limit=10)
        batches, result, metadata = self._answer_all(run, markup=True)
        self.assertEqual(1, len(batches[0]))
        self.assertEqual("First paragraph.\n\nSecond.", result.decode())
        self.assertEqual("whole", metadata["text_units"])

    def test_a_run_begun_before_paragraphs_is_finished_as_one_unit(self):
        record, source = self._text_source(b"First.\n\nSecond.\n")
        run = self._create_run(record.id, source_artifact_id=source.id)
        with self.extension["database"].session() as session:
            row = session.get(SpeechOptimizationDispatchRun, run["id"])
            settings = dict(row.settings_json)
            del settings["text_units"], settings["text_unit_limit"]
            row.settings_json = settings
            batch = session.scalar(
                select(SpeechOptimizationDispatchBatch).where(
                    SpeechOptimizationDispatchBatch.dispatch_run_id == run["id"]
                )
            )
            batch.input_json = {
                "units": [{"unit_id": 1, "text": "First.\n\nSecond.", "language": "en"}]
            }
        _batches, result, _metadata = self._answer_all(run)
        self.assertEqual(b"First.\n\nSecond.", result)

    def test_parallel_claims_are_wave_bounded_and_merge_deltas_by_ordinal(self):
        rows = [
            {"processed_sentence": f"Source {index}.", "language": "en"} for index in range(1, 5)
        ]
        record, _source, _path = self._create_source(
            workflow_kind="audiobook",
            role="prepared_text",
            filename="prepared.json",
            content=json.dumps(rows),
        )
        run = self._create_run(
            record.id,
            max_units_per_batch=1,
            execution_mode="parallel",
            max_parallel_batches=3,
            context_capsule={"overview": "Shared context."},
        )
        self.assertEqual("parallel", run["execution_mode"])
        self.assertEqual(3, run["max_parallel_batches"])

        claims = [self._claim(run["id"], ordinal) for ordinal in range(1, 4)]
        self.assertEqual([1, 2, 3], [item["batch_ordinal"] for item in claims])
        for item in claims:
            self.assertEqual(
                {
                    "execution_mode": "parallel",
                    "max_parallel_batches": 3,
                    "wave_number": 1,
                    "wave_batch_count": 3,
                    "context_capsule": {
                        "overview": "Shared context.",
                        "terminology": {},
                        "entities": {},
                        "style_rules": [],
                        "decisions": [],
                        "notes": [],
                    },
                },
                item["delegation"],
            )
        self.assertEqual([], claims[0]["batch"]["context"]["previous_source"])
        self.assertEqual(
            "Source 1.",
            claims[1]["batch"]["context"]["previous_source"][0]["text"],
        )
        self.assertEqual([], claims[1]["batch"]["context"]["previous_output"])

        busy = self.client.post(
            f"/api/v1/speech-optimization-dispatch-runs/{run['id']}/claim",
            json={"lease_seconds": 900},
            headers=self._headers("speech-claim-4"),
        )
        self.assertEqual(409, busy.status_code, busy.get_json())
        self.assertEqual("run_busy", busy.get_json()["error"]["code"])
        self.assertGreaterEqual(busy.get_json()["error"]["details"]["retry_after_seconds"], 1)

        self._submit(
            claims[1],
            [{"unit_id": 2, "text": "Output 2."}],
            2,
            {"entities": {"shared": "ordinal-2", "second": "accepted"}},
        )
        blocked = self.client.post(
            f"/api/v1/speech-optimization-dispatch-runs/{run['id']}/claim",
            json={"lease_seconds": 900},
            headers=self._headers("speech-claim-4"),
        )
        self.assertEqual(409, blocked.status_code, blocked.get_json())
        self.assertEqual("run_busy", blocked.get_json()["error"]["code"])
        self._submit(
            claims[0],
            [{"unit_id": 1, "text": "Output 1."}],
            1,
            {"entities": {"shared": "ordinal-1", "first": "accepted"}},
        )
        self._submit(
            claims[2],
            [{"unit_id": 3, "text": "Output 3."}],
            3,
            {"entities": {"shared": "ordinal-3", "third": "accepted"}},
        )
        fourth = self._claim(run["id"], 4)
        self.assertEqual(4, fourth["batch_ordinal"])
        self.assertEqual(2, fourth["delegation"]["wave_number"])
        self.assertEqual(1, fourth["delegation"]["wave_batch_count"])
        self.assertEqual(
            {
                "shared": "ordinal-3",
                "first": "accepted",
                "second": "accepted",
                "third": "accepted",
            },
            fourth["delegation"]["context_capsule"]["entities"],
        )
        self.assertEqual(
            "Output 3.",
            fourth["batch"]["context"]["previous_output"][0]["text"],
        )

    def test_expired_lease_reclaim_does_not_reset_a_live_sibling(self):
        rows = [
            {"processed_sentence": f"Source {index}.", "language": "en"} for index in range(1, 4)
        ]
        record, _source, _path = self._create_source(
            workflow_kind="audiobook",
            role="prepared_text",
            filename="prepared.json",
            content=json.dumps(rows),
        )
        run = self._create_run(
            record.id,
            max_units_per_batch=1,
            execution_mode="parallel",
            max_parallel_batches=3,
        )
        first, sibling = [self._claim(run["id"], index) for index in (1, 2)]
        with self.extension["database"].immediate_session() as db_session:
            expired = db_session.get(
                SpeechOptimizationDispatchBatch,
                first["batch_id"],
            )
            assert expired is not None
            expired.lease_expires_at = utcnow() - timedelta(seconds=1)

        reclaimed = self._claim(run["id"], 3)
        self.assertEqual(first["batch_id"], reclaimed["batch_id"])
        self.assertNotEqual(first["lease_token"], reclaimed["lease_token"])
        with self.extension["database"].session() as db_session:
            live = db_session.get(
                SpeechOptimizationDispatchBatch,
                sibling["batch_id"],
            )
            self.assertIsNotNone(live)
            self.assertEqual("leased", live.status)
            self.assertEqual(sibling["lease_token"], live.lease_token)

    def test_serial_context_delta_is_visible_only_to_the_next_claim(self):
        rows = [
            {"processed_sentence": "Source one.", "language": "en"},
            {"processed_sentence": "Source two.", "language": "en"},
        ]
        record, _source, _path = self._create_source(
            workflow_kind="audiobook",
            role="prepared_text",
            filename="prepared.json",
            content=json.dumps(rows),
        )
        run = self._create_run(record.id, max_units_per_batch=1)
        first = self._claim(run["id"], 1)
        self._submit(
            first,
            [{"unit_id": 1, "text": "Output one."}],
            1,
            {"terminology": {"one": "uno"}},
        )
        second = self._claim(run["id"], 2)
        self.assertEqual("serial", second["delegation"]["execution_mode"])
        self.assertEqual(1, second["delegation"]["max_parallel_batches"])
        self.assertEqual(
            {"one": "uno"},
            second["delegation"]["context_capsule"]["terminology"],
        )
        self.assertEqual([], second["batch"]["context"]["previous_source"])
        self.assertEqual(
            "Output one.",
            second["batch"]["context"]["previous_output"][0]["text"],
        )

    def test_zero_context_omits_neighbours_but_keeps_units_and_capsule(self):
        rows = [
            {"processed_sentence": f"Source {index}.", "language": "en"} for index in range(1, 4)
        ]
        record, _source, _path = self._create_source(
            workflow_kind="audiobook",
            role="prepared_text",
            filename="prepared.json",
            content=json.dumps(rows),
        )
        run = self._create_run(
            record.id,
            max_units_per_batch=1,
            context_before=0,
            context_after=0,
            context_capsule={"overview": "Keep this shared guidance."},
        )
        self.assertEqual(0, run["context_before"])
        self.assertEqual(0, run["context_after"])
        first = self._claim(run["id"], 1)
        self._submit(
            first, [{"unit_id": 1, "text": "Output one."}], 1, {"terminology": {"one": "uno"}}
        )
        second = self._claim(run["id"], 2)
        self.assertEqual(
            {"previous_output": [], "previous_source": [], "following_source": []},
            second["batch"]["context"],
        )
        self.assertEqual([2], second["batch"]["valid_unit_ids"])
        self.assertEqual("Source 2.", second["batch"]["units"][0]["text"])
        self.assertEqual({"one": "uno"}, second["delegation"]["context_capsule"]["terminology"])
        self.assertEqual(
            "Keep this shared guidance.", second["delegation"]["context_capsule"]["overview"]
        )

    def test_zero_context_omits_parallel_source_neighbours(self):
        record, _source, _path = self._create_source(
            workflow_kind="audiobook",
            role="prepared_text",
            filename="prepared.json",
            content=json.dumps(
                [
                    {"processed_sentence": f"Source {index}.", "language": "en"}
                    for index in range(1, 4)
                ]
            ),
        )
        run = self._create_run(
            record.id,
            max_units_per_batch=1,
            execution_mode="parallel",
            max_parallel_batches=3,
            context_before=0,
            context_after=0,
        )
        self._claim(run["id"], 1)
        second = self._claim(run["id"], 2)
        self.assertEqual(
            {"previous_output": [], "previous_source": [], "following_source": []},
            second["batch"]["context"],
        )
        self.assertEqual([2], second["batch"]["valid_unit_ids"])
        self.assertEqual("parallel", second["delegation"]["execution_mode"])

    def test_same_key_retry_requires_the_same_context_delta(self):
        rows = [
            {"processed_sentence": "Source one.", "language": "en"},
            {"processed_sentence": "Source two.", "language": "en"},
        ]
        record, _source, _path = self._create_source(
            workflow_kind="audiobook",
            role="prepared_text",
            filename="prepared.json",
            content=json.dumps(rows),
        )
        run = self._create_run(record.id, max_units_per_batch=1)
        first = self._claim(run["id"], 1)
        body = {
            "lease_token": first["lease_token"],
            "result": {
                "kind": "speech_optimization",
                "items": [{"unit_id": 1, "text": "Output one."}],
            },
            "context_delta": {"notes": ["Keep the first sentence concise."]},
        }
        response = self.client.post(
            f"/api/v1/speech-optimization-dispatch-batches/{first['batch_id']}/submit",
            json=body,
            headers=self._headers("speech-submit-retry"),
        )
        self.assertEqual(200, response.status_code, response.get_json())
        replay = self.client.post(
            f"/api/v1/speech-optimization-dispatch-batches/{first['batch_id']}/submit",
            json=body,
            headers=self._headers("speech-submit-retry"),
        )
        self.assertEqual(202, replay.status_code, replay.get_json())
        changed = {**body, "context_delta": {"notes": ["Changed."]}}
        conflict = self.client.post(
            f"/api/v1/speech-optimization-dispatch-batches/{first['batch_id']}/submit",
            json=changed,
            headers=self._headers("speech-submit-retry"),
        )
        self.assertEqual(409, conflict.status_code, conflict.get_json())

    def test_json_primitive_row_publishes_structured_speech_markup(self):
        record, source, _path = self._create_source(
            workflow_kind="audiobook",
            role="prepared_text",
            filename="primitive.json",
            content=json.dumps(["Hello there."]),
        )
        run = self._create_run(record.id, max_units_per_batch=1)
        claimed = self._claim(run["id"], 1)
        final = self._submit(
            claimed,
            [
                {
                    "unit_id": 1,
                    "speech_xml": '<segment id="1"><narrator>Hello there.</narrator></segment>',
                }
            ],
            1,
        )
        self.assertTrue(final["finalized"])
        _artifact, output_path = self.extension["artifacts"].resolve(final["final_artifact_id"])
        output = json.loads(output_path.read_text(encoding="utf-8"))
        self.assertEqual("Hello there.", output[0]["text"])
        self.assertEqual("Hello there.", output[0]["source_text"])
        self.assertEqual("Hello there.", output[0]["tts_optimized_sentence"])
        self.assertIn("<narrator>Hello there.</narrator>", output[0]["speech_xml"])
        self.assertEqual(output[0]["speech_xml"], output[0]["speech_plan"]["speech_xml"])

    def test_json_batches_are_sequential_and_materialize_normal_artifact(self):
        rows = [
            {"processed_sentence": "Dr. Jones arrived.", "language": "en"},
            {"processed_sentence": "Room 101 is ready.", "language": "en"},
            {"processed_sentence": "Chapter IV begins.", "language": "en"},
        ]
        record, source, _path = self._create_source(
            workflow_kind="audiobook",
            role="prepared_text",
            filename="prepared.json",
            content=json.dumps(rows),
        )
        run = self._create_run(
            record.id,
            max_units_per_batch=2,
            context_before=1,
            context_after=1,
        )
        self.assertEqual(2, run["batch_count"])
        self.assertIsNone(run.get("provider"))

        first = self._claim(run["id"], 1)
        self.assertEqual([1, 2], first["batch"]["valid_unit_ids"])
        self.assertEqual([], first["batch"]["context"]["previous_output"])
        self.assertEqual(
            "Chapter IV begins.",
            first["batch"]["context"]["following_source"][0]["text"],
        )

        rejected = self.client.post(
            f"/api/v1/speech-optimization-dispatch-batches/{first['batch_id']}/submit",
            json={
                "lease_token": first["lease_token"],
                "result": {
                    "kind": "speech_optimization",
                    "items": [
                        {"unit_id": 2, "text": "Room one oh one is ready."},
                        {"unit_id": 1, "text": "Doctor Jones arrived."},
                    ],
                },
            },
            headers=self._headers("speech-submit-rejected"),
        )
        self.assertEqual(422, rejected.status_code, rejected.get_json())
        self.assertEqual("invalid_model_response", rejected.get_json()["error"]["code"])

        self._submit(
            first,
            [
                {"unit_id": 1, "text": "Doctor Jones arrived."},
                {"unit_id": 2, "text": "Room one oh one is ready."},
            ],
            1,
        )
        replay = self.client.post(
            f"/api/v1/speech-optimization-dispatch-runs/{run['id']}/claim",
            json={"lease_seconds": 900},
            headers=self._headers("speech-claim-1"),
        )
        self.assertEqual(200, replay.status_code, replay.get_json())
        self.assertEqual(first["batch_id"], replay.get_json()["batch_id"])
        self.assertEqual("completed", replay.get_json()["batch_status"])

        second = self._claim(run["id"], 2)
        self.assertEqual([3], second["batch"]["valid_unit_ids"])
        self.assertEqual(
            "Room one oh one is ready.",
            second["batch"]["context"]["previous_output"][0]["text"],
        )
        final = self._submit(
            second,
            [{"unit_id": 3, "text": "Chapter Four begins."}],
            2,
        )
        self.assertTrue(final["finalized"])

        artifact, output_path = self.extension["artifacts"].resolve(final["final_artifact_id"])
        self.assertEqual("tts_optimized", artifact.role)
        self.assertIsNone(artifact.metadata_json["provider"])
        self.assertIsNone(artifact.metadata_json["model"])
        output = json.loads(output_path.read_text(encoding="utf-8"))
        self.assertEqual(
            [
                "Doctor Jones arrived.",
                "Room one oh one is ready.",
                "Chapter Four begins.",
            ],
            [item["tts_optimized_sentence"] for item in output],
        )
        self.assertEqual(
            [item["processed_sentence"] for item in rows],
            [item["source_text"] for item in output],
        )
        with self.extension["database"].session() as session:
            self.assertIsNotNone(session.get(ArtifactEdge, (source.id, final["final_artifact_id"])))

    def test_srt_timing_is_actionable_once_and_revision_preserves_speakers(self):
        srt = (
            "1\n00:00:00,000 --> 00:00:01,200\n"
            "[SPEAKER_00] Dr. Jones arrived.\n\n"
            "2\n00:00:01,300 --> 00:00:02,500\n"
            "[SPEAKER_01] Room 101 is ready.\n"
        )
        record, source, _path = self._create_source(
            workflow_kind="voiceover",
            role="translation",
            filename="translation.srt",
            content=srt,
        )
        run = self._create_run(
            record.id,
            source_artifact_id=source.id,
            language="en",
            voice_language="en-US",
        )
        claimed = self._claim(run["id"], 1)
        self.assertEqual(
            {"start_ms": 0, "end_ms": 1200, "duration_ms": 1200},
            claimed["batch"]["units"][0]["timing"],
        )
        self.assertNotIn("timing", claimed["batch"]["context"].get("previous_output", {}))
        final = self._submit(
            claimed,
            [
                {"unit_id": 1, "text": "Doctor Jones arrived."},
                {"unit_id": 2, "text": "Room one oh one is ready."},
            ],
            1,
        )
        artifact, output_path = self.extension["artifacts"].resolve(final["final_artifact_id"])
        output = parse_srt(output_path.read_text(encoding="utf-8"))
        self.assertEqual(
            [(0, 1200), (1300, 2500)], [(item.start_ms, item.end_ms) for item in output]
        )
        self.assertEqual(
            ["Doctor Jones arrived.", "Room one oh one is ready."],
            [item.text for item in output],
        )
        self.assertEqual(source.id, artifact.metadata_json["source_artifact_id"])
        with self.extension["database"].session() as session:
            document = session.scalar(
                select(Document).where(
                    Document.session_id == record.id,
                    Document.stage == "tts_optimization",
                )
            )
            self.assertIsNotNone(document)
            segments = list(
                session.scalars(
                    select(Segment)
                    .where(Segment.revision_id == final["result_revision_id"])
                    .order_by(Segment.ordinal)
                ).all()
            )
            self.assertEqual(["SPEAKER_00", "SPEAKER_01"], [item.speaker for item in segments])

    def test_words_before_a_colon_stay_and_speakers_come_from_the_revision(self):
        srt = (
            "1\n00:00:00,000 --> 00:00:02,000\nRemember: the door stays shut.\n\n"
            "2\n00:00:02,000 --> 00:00:04,000\nI will, Dr. Smith.\n"
        )
        record, source, _path = self._create_source(
            workflow_kind="voiceover",
            role="translation",
            filename="translation.srt",
            content=srt,
        )
        # A stored revision that knows who speaks, as diarisation would leave it.
        with self.extension["database"].immediate_session() as session:
            document = Document(session_id=record.id, stage="transcription", language="en")
            session.add(document)
            session.flush()
            revision = DocumentRevision(
                document_id=document.id, revision_number=1, content_hash="speakers"
            )
            session.add(revision)
            session.flush()
            session.add_all(
                [
                    Segment(
                        revision_id=revision.id,
                        ordinal=0,
                        start_ms=0,
                        end_ms=2000,
                        text="Remember: the door stays shut.",
                        speaker="SPEAKER_00",
                    ),
                    Segment(
                        revision_id=revision.id,
                        ordinal=1,
                        start_ms=2000,
                        end_ms=4000,
                        text="I will, Dr. Smith.",
                        speaker="SPEAKER_01",
                    ),
                ]
            )
            document.active_revision_id = revision.id
            managed = session.get(Artifact, source.id)
            managed.metadata_json = {
                **dict(managed.metadata_json or {}),
                "revision_id": revision.id,
            }

        run = self._create_run(
            record.id,
            source_artifact_id=source.id,
            language="en",
        )
        claimed = self._claim(run["id"], 1)

        units = claimed["batch"]["units"]
        self.assertEqual(
            ["Remember: the door stays shut.", "I will, Dr. Smith."],
            [unit["text"] for unit in units],
        )
        self.assertEqual(["SPEAKER_00", "SPEAKER_01"], [unit["speaker"] for unit in units])
        final = self._submit(
            claimed,
            [
                {"unit_id": 1, "text": "Remember, the door stays shut."},
                {"unit_id": 2, "text": "I will, Doctor Smith."},
            ],
            1,
        )
        with self.extension["database"].session() as session:
            rows = list(
                session.scalars(
                    select(Segment)
                    .where(Segment.revision_id == final["result_revision_id"])
                    .order_by(Segment.ordinal)
                )
            )
        self.assertEqual(["SPEAKER_00", "SPEAKER_01"], [row.speaker for row in rows])

    def test_labels_of_an_older_import_are_speakers_from_start_to_finish(self):
        record, source, _path = self._create_source(
            workflow_kind="voiceover",
            role="transcription",
            filename="older-import.srt",
            content=(
                "1\n00:00:00,000 --> 00:00:02,000\nAnna: Come in.\n\n"
                "2\n00:00:00,000 --> 00:00:02,000\nBen: Thank you.\n\n"
                "3\n00:00:02,000 --> 00:00:04,000\nAnna: Sit down.\n\n"
                "4\n00:00:04,000 --> 00:00:06,000\nBen: Gladly.\n"
            ),
        )
        with self.extension["database"].immediate_session() as session:
            managed = session.get(Artifact, source.id)
            managed.metadata_json = {
                **dict(managed.metadata_json or {}),
                "imported_source_hash": "a" * 64,
            }

        run = self._create_run(record.id, source_artifact_id=source.id, language="en")
        claimed = self._claim(run["id"], 1)
        units = claimed["batch"]["units"]
        self.assertEqual(
            [
                ("Anna", "Come in."),
                ("Ben", "Thank you."),
                ("Anna", "Sit down."),
                ("Ben", "Gladly."),
            ],
            [(unit["speaker"], unit["text"]) for unit in units],
        )
        final = self._submit(
            claimed, [{"unit_id": unit["unit_id"], "text": unit["text"]} for unit in units], 1
        )
        with self.extension["database"].session() as session:
            speakers = session.scalars(
                select(Segment.speaker)
                .where(Segment.revision_id == final["result_revision_id"])
                .order_by(Segment.ordinal)
            ).all()
        self.assertEqual(["Anna", "Ben", "Anna", "Ben"], speakers)

    def test_cues_shown_at_once_keep_their_own_speakers(self):
        def cue(speaker, start, end):
            return SimpleNamespace(speaker=speaker, start_ms=start, end_ms=end)

        revision = [cue("Anna", 0, 2000), cue("Ben", 0, 2000), cue(None, 2000, 3000)]
        cues = [cue("", 0, 2000), cue("", 0, 2000), cue("", 2000, 3000)]
        self.assertEqual(["Anna", "Ben", ""], _speakers_by_time(cues, revision))
        # Other cues take the speaker they share the most time with.
        self.assertEqual(["Anna"], _speakers_by_time([cue("", 100, 2400)], revision))

    def test_finalization_conflict_commits_failed_run_state(self):
        srt = "1\n00:00:00,000 --> 00:00:01,200\nOriginal text.\n"
        record, source, path = self._create_source(
            workflow_kind="voiceover",
            role="translation",
            filename="translation.srt",
            content=srt,
        )
        run = self._create_run(record.id, source_artifact_id=source.id)
        claimed = self._claim(run["id"], 1)

        replacement_path = path.parent / "replacement.srt"
        replacement_path.write_text(
            "1\n00:00:00,000 --> 00:00:01,200\nReplacement text.\n",
            encoding="utf-8",
        )
        replacement_artifact = self.extension["artifacts"].register(
            replacement_path,
            kind="srt",
            role="translation",
            session_id=record.id,
            parent_ids=[source.id],
        )
        from pandrator.web.artifacts.artifact_selection import choose_artifact

        with self.extension["database"].session() as session:
            choose_artifact(session, record.id, "translate", replacement_artifact.id)

        submission = {
            "lease_token": claimed["lease_token"],
            "result": {
                "kind": "speech_optimization",
                "items": [{"unit_id": 1, "text": "Original text."}],
            },
        }
        submit = f"/api/v1/speech-optimization-dispatch-batches/{claimed['batch_id']}/submit"
        response = self.client.post(
            submit, json=submission, headers=self._headers("speech-finalization-conflict")
        )
        self.assertEqual(409, response.status_code, response.get_json())
        self.assertEqual("finalization_conflict", response.get_json()["error"]["code"])
        with self.extension["database"].session() as session:
            failed = session.get(SpeechOptimizationDispatchRun, run["id"])
            self.assertEqual("failed", failed.status)
            batch = session.get(SpeechOptimizationDispatchBatch, claimed["batch_id"])
            self.assertEqual("completed", batch.status)
        # Sent again after a lost answer: the work was taken, and the run says how it went.
        again = self.client.post(
            submit, json=submission, headers=self._headers("speech-finalization-conflict")
        )
        self.assertEqual(202, again.status_code, again.get_json())

    def _changed_run(self):
        rows = [{"processed_sentence": f"Source {n}.", "language": "en"} for n in range(1, 4)]
        record, source, path = self._create_source(
            workflow_kind="audiobook",
            role="prepared_text",
            filename="prepared.json",
            content=json.dumps(rows),
        )
        return self._create_run(record.id, max_units_per_batch=1), source, path

    def test_a_changed_text_ends_the_run_at_the_next_claim(self):
        run, source, _path = self._changed_run()
        claimed = self._claim(run["id"], 1)
        unit = claimed["batch"]["units"][0]
        self._submit(claimed, [{"unit_id": unit["unit_id"], "text": unit["text"]}], 1)
        with self.extension["database"].session() as session:
            session.get(Artifact, source.id).state = "superseded"

        url = f"/api/v1/speech-optimization-dispatch-runs/{run['id']}/claim"
        refused = self.client.post(url, json={}, headers=self._headers("speech-changed-2"))
        self.assertEqual(409, refused.status_code, refused.get_json())
        self.assertEqual("source_changed", refused.get_json()["error"]["code"])
        with self.extension["database"].session() as session:
            self.assertEqual("failed", session.get(SpeechOptimizationDispatchRun, run["id"]).status)
        late = self.client.post(url, json={}, headers=self._headers("speech-changed-3"))
        self.assertIn("create a new one", late.get_json()["error"]["message"])

    def test_a_batch_of_a_run_that_has_failed_is_not_given_out_again(self):
        run, _source, _path = self._changed_run()
        self._claim(run["id"], 1)
        with self.extension["database"].session() as session:
            session.get(SpeechOptimizationDispatchRun, run["id"]).status = "failed"
            batch = session.scalar(
                select(SpeechOptimizationDispatchBatch).where(
                    SpeechOptimizationDispatchBatch.dispatch_run_id == run["id"],
                    SpeechOptimizationDispatchBatch.status == "leased",
                )
            )
            key = batch.claim_key
        service = self.extension["speech_optimization_dispatch"]
        with (
            self.extension["database"].session() as session,
            self.assertRaises(DispatchError) as refused,
        ):
            service.claim_in_session(session, run_id=run["id"], claim_key=key, lease_seconds=900)
        self.assertEqual("run_failed", refused.exception.code)

    def test_a_claim_writes_the_result_that_a_full_disk_prevented(self):
        run, _source, _path = self._changed_run()
        with patch.object(
            self.extension["speech_optimization_dispatch"],
            "_materialize",
            side_effect=OSError("No space left on device"),
        ):
            for ordinal in range(1, 4):
                claimed = self._claim(run["id"], ordinal)
                unit = claimed["batch"]["units"][0]
                receipt = self._submit(
                    claimed, [{"unit_id": unit["unit_id"], "text": unit["text"]}], ordinal
                )
        self.assertEqual("finalizing", receipt["run_status"])
        finished = self.client.post(
            f"/api/v1/speech-optimization-dispatch-runs/{run['id']}/claim",
            json={},
            headers=self._headers("speech-full-disk"),
        )
        self.assertEqual(200, finished.status_code, finished.get_json())
        self.assertNotIn("batch", finished.get_json())
        self.assertTrue(finished.get_json()["finalized"])
        self.assertTrue(finished.get_json()["result_artifact_id"])

    def test_attached_library_source_is_eligible_and_remains_pinned(self):
        record = self.extension["sessions"].create(
            "Attached passive speech source",
            workflow_kind="voiceover",
            source_language="de",
            target_language="de",
        )
        source_path = self.extension["paths"].uploads / "attached-course.srt"
        source_path.write_text(
            "1\n00:00:00,000 --> 00:00:01,500\nIARF heißt Sie willkommen.\n",
            encoding="utf-8",
        )
        source = self.extension["artifacts"].register(
            source_path,
            kind="srt",
            role="upload",
            session_id=None,
        )
        asset = self.extension["source_library"].ensure_for_artifact(
            source.id,
            display_name="attached-course.srt",
            kind="srt",
        )
        self.extension["source_library"].attach(record.id, asset.id)

        run = self._create_run(record.id)
        # Attaching subtitles now registers a session-local timed derivative.
        # Dispatch pins that revision, retaining its original library provenance.
        adopted, _ = self.extension["artifacts"].resolve(run["source_artifact_id"])
        self.assertEqual(record.id, adopted.session_id)
        self.assertEqual("transcription", adopted.role)
        self.assertEqual(source.id, adopted.metadata_json["imported_source_artifact_id"])
        claimed = self._claim(run["id"], 1)
        final = self._submit(
            claimed,
            [{"unit_id": 1, "text": "I A R F heißt Sie willkommen."}],
            1,
        )
        artifact, output_path = self.extension["artifacts"].resolve(final["final_artifact_id"])
        self.assertEqual(record.id, artifact.session_id)
        self.assertIn("I A R F", output_path.read_text(encoding="utf-8"))

    def test_audiobook_speaker_annotations_reject_explicit_clean_text(self):
        record, source, _path = self._create_source(
            workflow_kind="audiobook",
            role="clean_text",
            filename="clean.txt",
            content="Plain audiobook text.",
        )
        response = self.client.post(
            f"/api/v1/sessions/{record.id}/speech-optimization-dispatch-runs",
            json={
                "source_artifact_id": source.id,
                "annotation_mode": "speakers",
            },
            headers=self._headers("speech-structured-clean-text"),
        )
        self._assert_structured_source_error(response)
        self._assert_no_dispatch_rows(record.id)

    def test_audiobook_dialogue_annotations_reject_auto_fallback(self):
        record, _source, _path = self._create_source(
            workflow_kind="audiobook",
            role="upload",
            filename="uploaded.txt",
            content="Uploaded audiobook text.",
        )
        response = self.client.post(
            f"/api/v1/sessions/{record.id}/speech-optimization-dispatch-runs",
            json={"annotation_mode": "dialogue"},
            headers=self._headers("speech-structured-auto-fallback"),
        )
        self._assert_structured_source_error(response)
        self._assert_no_dispatch_rows(record.id)

    def test_audiobook_annotations_accept_prepared_text_json(self):
        rows = [
            {
                "processed_sentence": "Prepared audiobook text.",
                "language": "en",
                "speaker": "Narrator",
            }
        ]
        record, source, _path = self._create_source(
            workflow_kind="audiobook",
            role="prepared_text",
            filename="prepared.json",
            content=json.dumps(rows),
        )
        run = self._create_run(
            record.id,
            source_artifact_id=source.id,
            annotation_mode="dialogue",
        )
        self.assertEqual(source.id, run["source_artifact_id"])
        self.assertEqual("prepared_text", source.role)
        self.assertEqual("json", run["source_format"])
        self.assertEqual("dialogue", run["annotation_mode"])
        self.assertEqual(1, run["batch_count"])

    def test_audiobook_annotations_reject_wrong_format_prepared_text(self):
        record, source, _path = self._create_source(
            workflow_kind="audiobook",
            role="prepared_text",
            filename="prepared.txt",
            content="Prepared audiobook text.",
        )
        response = self.client.post(
            f"/api/v1/sessions/{record.id}/speech-optimization-dispatch-runs",
            json={
                "source_artifact_id": source.id,
                "annotation_mode": "speakers",
            },
            headers=self._headers("speech-structured-wrong-format"),
        )
        self._assert_structured_source_error(response)
        self._assert_no_dispatch_rows(record.id)

    def test_audiobook_plain_text_remains_available_without_annotations(self):
        record, source, _path = self._create_source(
            workflow_kind="audiobook",
            role="clean_text",
            filename="clean.txt",
            content="Plain audiobook text.",
        )
        run = self._create_run(record.id, source_artifact_id=source.id)
        self.assertEqual(source.id, run["source_artifact_id"])
        self.assertEqual("txt", run["source_format"])
        self.assertEqual("off", run["annotation_mode"])
        self.assertEqual(1, run["batch_count"])

    def test_audiobook_auto_selection_ignores_original_epub(self):
        record, _upload, _path = self._create_source(
            workflow_kind="audiobook",
            role="upload",
            filename="book.epub",
            content="not an extracted text source",
        )
        response = self.client.post(
            f"/api/v1/sessions/{record.id}/speech-optimization-dispatch-runs",
            json={},
            headers=self._headers("speech-no-materialized-source"),
        )
        self.assertEqual(422, response.status_code, response.get_json())
        self.assertEqual("source_not_found", response.get_json()["error"]["code"])

    def test_terminate_cancels_an_open_run_and_refuses_late_submission(self):
        from pandrator.web.sessions.session_purge import SessionPurgeService
        from pandrator.web.sources.source_management import assert_session_idle

        rows = [{"processed_sentence": "Hello world.", "language": "en"}]
        record, _source, _path = self._create_source(
            workflow_kind="audiobook",
            role="prepared_text",
            filename="prepared.json",
            content=json.dumps(rows),
        )
        run = self._create_run(record.id, max_units_per_batch=1)
        claimed = self._claim(run["id"], 1)
        terminated = self.client.post(
            f"/api/v1/speech-optimization-dispatch-runs/{run['id']}/terminate",
            json={},
            headers=self._headers("speech-terminate-1"),
        )
        self.assertEqual(200, terminated.status_code, terminated.get_json())
        self.assertEqual("cancelled", terminated.get_json()["status"])
        self.assertEqual("cancelled", terminated.get_json()["termination"]["action"])

        late = self.client.post(
            f"/api/v1/speech-optimization-dispatch-batches/{claimed['batch_id']}/submit",
            json={
                "lease_token": claimed["lease_token"],
                "result": {
                    "kind": "speech_optimization",
                    "items": [
                        {"unit_id": claimed["batch"]["units"][0]["unit_id"], "text": "Hello world."}
                    ],
                },
            },
            headers=self._headers("speech-late-submit"),
        )
        self.assertEqual(409, late.status_code, late.get_json())
        self.assertEqual("run_terminated", late.get_json()["error"]["code"])

        with self.extension["database"].session() as session:
            assert_session_idle(session, record.id)
            purge = SessionPurgeService(self.extension["database"], self.extension["paths"])
            self.assertEqual([], purge._busy(session, record.id))


if __name__ == "__main__":
    unittest.main()
