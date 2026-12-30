"""One bad passage is marked with the provider's sentence and the book goes on."""

from __future__ import annotations

import threading
import time
import unittest
from unittest.mock import patch

from pydub import AudioSegment

from pandrator.logic import tts_handler
from pandrator.logic.retry_utils import wait_for_retry
from pandrator.logic.tts_retry import TtsRetryGate
from pandrator.web.cast import plan_blocks
from pandrator.web.db.models import GenerationRun, Job
from pandrator.web.jobs.jobs import Worker
from pandrator.web.providers.tts_providers import TtsCapabilities
from tests import test_generation_missing_only as missing_only


class FailureContractTests(unittest.TestCase):
    """HTTP answers carry standing passage failures and run counts."""

    setUp = missing_only.GenerationMissingOnlyTests.setUp
    _override = staticmethod(missing_only.GenerationMissingOnlyTests._override)
    _create_case = missing_only.GenerationMissingOnlyTests._create_case
    _job_payload = missing_only.GenerationMissingOnlyTests._job_payload

    def _execute(self, started, synthesize, *, capabilities=None):
        payload = self._job_payload(started["job_id"])
        details = []
        caps = capabilities or TtsCapabilities(batch_synthesis=False, streaming_batch=False)
        with (
            patch.object(self.handlers.tts_providers, "synthesize", side_effect=synthesize),
            patch.object(self.handlers.tts_providers, "synthesis_capabilities", return_value=caps),
        ):
            finished = self.handlers.run_generation(
                {
                    "generation_run_id": started["id"],
                    "segment_ids": payload["segment_ids"],
                    "operation": payload["operation"],
                },
                lambda _value, detail=None: details.append(detail),
                threading.Event(),
            )
        with self.database.immediate_session() as session:
            job = session.get(Job, started["job_id"])
            if job is not None:
                job.result_json = finished
        return finished, details

    def test_one_failed_passage_carries_the_reason_and_the_book_goes_on(self):
        texts = ["One", "Two", "FAILTTS three", "Four", "Five", "Six"]

        def synthesize(text, _settings, **_kwargs):
            if "FAILTTS" in text:
                raise tts_handler.TtsGenerationError(
                    "FAILTTS: the provider would not speak it.",
                    retryable=True,
                    reason="provider_error",
                )
            return AudioSegment.silent(duration=20)

        session_id, _revision, segment_ids = self._create_case(texts=texts)
        started = self.generation.start(session_id, run_override=self._override(max_attempts=1))
        finished, details = self._execute(started, synthesize)
        self.assertEqual("partial", finished["status"])
        self.assertEqual(5, finished["generated"])
        self.assertEqual(1, len(finished["failed_segments"]))
        entry = finished["failed_segments"][0]
        self.assertEqual(segment_ids[2], entry["segment_id"])
        self.assertEqual(2, entry["ordinal"])
        self.assertEqual("FAILTTS: the provider would not speak it.", entry["message"])
        self.assertEqual("provider_error", entry["reason"])
        self.assertEqual(started["id"], entry["run_id"])
        self.assertTrue(any("Skipped passage 3 of 6" in item for item in details))

        passages = self.client.get(f"/api/v1/sessions/{session_id}/generation-segments").get_json()[
            "items"
        ]
        self.assertEqual(
            [
                None,
                None,
                {
                    "message": "FAILTTS: the provider would not speak it.",
                    "kind": "provider_error",
                    "run_id": started["id"],
                    "kept_previous": False,
                },
                None,
                None,
                None,
            ],
            [item["failure"] for item in passages],
        )
        self.assertEqual(
            ["completed", "completed", "failed", "completed", "completed", "completed"],
            [item["status"] for item in passages],
        )
        run = self.client.get(f"/api/v1/generation-runs/{started['id']}").get_json()
        self.assertEqual("partial", run["status"])
        self.assertEqual(1, run["failed_count"])
        self.assertEqual([segment_ids[2]], run["failed_segment_ids"])
        self.assertEqual("1 passage could not be spoken (3).", run["error_message"])

        with self.database.session() as session:
            session.get(Job, started["job_id"]).status = "succeeded"

        # A new take clears the failure and the run's standing count.
        regenerated = self.generation.start(
            session_id,
            run_override=self._override(max_attempts=1),
            segment_ids=segment_ids[2:3],
            generation_run_id=started["id"],
            operation="regenerate",
        )
        self._execute(
            regenerated,
            lambda *_a, **_k: AudioSegment.silent(duration=20),
        )
        passages = self.client.get(f"/api/v1/sessions/{session_id}/generation-segments").get_json()[
            "items"
        ]
        self.assertIsNone(passages[2]["failure"])
        self.assertEqual("completed", passages[2]["status"])
        run = self.client.get(f"/api/v1/generation-runs/{started['id']}").get_json()
        self.assertEqual(0, run["failed_count"])
        self.assertEqual([], run["failed_segment_ids"])
        self.assertIsNone(run["error_message"])

    def test_text_change_clears_the_failure(self):
        def synthesize(text, _settings, **_kwargs):
            if "FAILTTS" in text:
                raise tts_handler.TtsGenerationError(
                    "FAILTTS: provider refused",
                    retryable=False,
                    reason="content_refused",
                )
            return AudioSegment.silent(duration=20)

        session_id, _revision, segment_ids = self._create_case(
            texts=["One", "FAILTTS two", "Three"]
        )
        started = self.generation.start(session_id, run_override=self._override(max_attempts=1))
        self._execute(started, synthesize)
        passages = self.client.get(f"/api/v1/sessions/{session_id}/generation-segments").get_json()[
            "items"
        ]
        self.assertIsNotNone(passages[1]["failure"])

        changed = self.client.patch(
            f"/api/v1/generation-segments/{segment_ids[1]}",
            json={"text": "Two, rewritten"},
            headers={
                **self.headers,
                "If-Match": f'"{passages[1]["revision"]}"',
            },
        )
        self.assertEqual(200, changed.status_code, changed.get_json())
        passages = self.client.get(f"/api/v1/sessions/{session_id}/generation-segments").get_json()[
            "items"
        ]
        self.assertIsNone(passages[1]["failure"])
        self.assertEqual("stale", passages[1]["status"])

    def test_switched_off_service_stops_after_three_passages(self):
        def synthesize(_text, _settings, **_kwargs):
            raise tts_handler.TtsGenerationError(
                "The speech service is unavailable.", retryable=True, reason="provider_unavailable"
            )

        session_id, _revision, _segment_ids = self._create_case(
            texts=["One", "Two", "Three", "Four", "Five"]
        )
        started = self.generation.start(session_id, run_override=self._override(max_attempts=1))
        with self.assertRaises(tts_handler.TtsGenerationError):
            self._execute(started, synthesize)
        with self.database.session() as session:
            statuses = [
                plan_blocks.block_by_id(session, item["id"]).status
                for item in self.client.get(
                    f"/api/v1/sessions/{session_id}/generation-segments"
                ).get_json()["items"]
            ]
        self.assertEqual(["failed", "failed", "failed", "ready", "ready"], statuses)

    def test_a_service_that_is_not_there_stops_at_once(self):
        def synthesize(_text, _settings, **_kwargs):
            raise tts_handler.TtsGenerationError(
                "The service is not answering.", retryable=True, reason="unreachable"
            )

        session_id, _revision, _segment_ids = self._create_case(texts=["One", "Two", "Three"])
        started = self.generation.start(session_id, run_override=self._override(max_attempts=1))
        with self.assertRaises(tts_handler.TtsGenerationError):
            self._execute(started, synthesize)
        with self.database.session() as session:
            statuses = [
                plan_blocks.block_by_id(session, item["id"]).status
                for item in self.client.get(
                    f"/api/v1/sessions/{session_id}/generation-segments"
                ).get_json()["items"]
            ]
        self.assertEqual(["failed", "ready", "ready"], statuses)

    def test_pause_interrupts_the_retry_wait_within_a_second(self):
        pause = threading.Event()
        timer = threading.Timer(0.3, pause.set)
        started = time.monotonic()
        timer.start()
        try:
            self.assertFalse(wait_for_retry(30.0, None, pause_event=pause))
        finally:
            timer.cancel()
        self.assertLess(time.monotonic() - started, 1.0)

        gate = TtsRetryGate(clock=lambda: 0.0, waiter=lambda delay, *_a: False)
        gate.publish_429("scope", 30.0)
        pause = threading.Event()
        pause.set()
        self.assertIsNone(gate.wait_for_admission("scope", pause_event=pause))

    def test_cancel_works_while_a_run_is_pausing(self):
        session_id, _revision, _ids = self._create_case(texts=["One", "Two"])
        started = self.generation.start(session_id, run_override=self._override(max_attempts=1))
        paused = self.client.post(
            f"/api/v1/generation-runs/{started['id']}/pause", headers=self.headers
        )
        self.assertEqual(202, paused.status_code, paused.get_json())
        self.assertEqual("pausing", paused.get_json()["status"])
        canceled = self.client.post(
            f"/api/v1/generation-runs/{started['id']}/cancel", headers=self.headers
        )
        self.assertIn(canceled.status_code, (200, 202), canceled.get_json())
        self.assertEqual("canceled", canceled.get_json()["status"])


def _unavailable(_text, _settings, **_kwargs):
    raise tts_handler.TtsGenerationError(
        "The speech service is unavailable.", retryable=True, reason="provider_unavailable"
    )


class FailureReceiptTests(unittest.TestCase):
    """Where a run keeps what failed, and how it is read back."""

    setUp = missing_only.GenerationMissingOnlyTests.setUp
    _override = staticmethod(missing_only.GenerationMissingOnlyTests._override)
    _create_case = missing_only.GenerationMissingOnlyTests._create_case
    _job_payload = missing_only.GenerationMissingOnlyTests._job_payload
    _execute = FailureContractTests._execute

    def _passages(self, session_id):
        return self.client.get(f"/api/v1/sessions/{session_id}/generation-segments").get_json()[
            "items"
        ]

    def _run_as_worker(self, synthesize):
        worker = Worker(
            self.services["jobs"],
            "failing-run",
            {"generation.run": self.handlers.handlers()["generation.run"]},
        )
        with (
            patch.object(self.handlers.tts_providers, "synthesize", side_effect=synthesize),
            patch.object(
                self.handlers.tts_providers,
                "synthesis_capabilities",
                return_value=TtsCapabilities(batch_synthesis=False, streaming_batch=False),
            ),
        ):
            self.assertTrue(worker.run_once())

    def _one_failed_passage(self):
        def synthesize(text, _settings, **_kwargs):
            if "FAILTTS" in text:
                _unavailable(text, _settings)
            return AudioSegment.silent(duration=20)

        session_id, _revision, segment_ids = self._create_case(
            texts=["One", "FAILTTS two", "Three"]
        )
        started = self.generation.start(session_id, run_override=self._override(max_attempts=1))
        self._execute(started, synthesize)
        return session_id, segment_ids, started

    def test_a_failure_stays_after_many_later_failures_elsewhere(self):
        session_id, segment_ids, started = self._one_failed_passage()
        with self.database.immediate_session() as session:
            first = session.get(Job, started["job_id"])
            for _index in range(55):
                session.add(
                    Job(
                        kind="generation.run",
                        workspace_id=first.workspace_id,
                        project_id=first.project_id,
                        session_id=session_id,
                        status="succeeded",
                        result_json={"failed_segments": [{"segment_id": segment_ids[0]}]},
                    )
                )

        failure = self._passages(session_id)[1]["failure"]

        self.assertIsNotNone(failure)
        self.assertEqual("The speech service is unavailable.", failure["message"])

    def test_an_odd_stored_result_does_not_break_the_passages(self):
        session_id, segment_ids, started = self._one_failed_passage()
        with self.database.immediate_session() as session:
            job = session.get(Job, started["job_id"])
            entry = job.result_json["failed_segments"][0]
            job.result_json = {
                "failed_segments": ["a text", 7, entry],
                "artifacts": [
                    "a text",
                    7,
                    {"stage": "generate_audio", "failed_segments": ["a text", 7, entry]},
                ],
            }

        passages = self._passages(session_id)

        self.assertIsNotNone(passages[1]["failure"])
        self.assertIsNone(passages[0]["failure"])

    def test_a_continued_voiceover_reports_its_failures_too(self):
        session_id, segment_ids, started = self._one_failed_passage()
        with self.database.immediate_session() as session:
            job = session.get(Job, started["job_id"])
            job.kind = "workflow.continue"
            job.result_json = {
                "artifacts": [{"stage": "generate_audio", **job.result_json}],
                "target_stage": "generate_audio",
            }

        run = next(
            item
            for item in self.client.get(
                f"/api/v1/sessions/{session_id}/generation-runs"
            ).get_json()["items"]
            if item["id"] == started["id"]
        )
        self.assertEqual(1, run["failed_count"])
        self.assertEqual([segment_ids[1]], run["failed_segment_ids"])
        self.assertIn("could not be spoken", run["error_message"])
        self.assertIsNotNone(self._passages(session_id)[1]["failure"])
        with self.database.immediate_session() as session:
            session.get(GenerationRun, started["id"]).status = "paused"
        summary = self.client.get(f"/api/v1/sessions/{session_id}/generation/summary").get_json()
        self.assertEqual(1, summary["active_run"]["failed_count"])

    def test_passage_numbers_count_the_whole_plan(self):
        def synthesize(text, _settings, **_kwargs):
            if "FAILTTS" in text:
                _unavailable(text, _settings)
            return AudioSegment.silent(duration=20)

        session_id, _revision, segment_ids = self._create_case(
            texts=["One", "Two", "FAILTTS three"]
        )
        started = self.generation.start(
            session_id,
            segment_ids=segment_ids[1:],
            run_override=self._override(max_attempts=1),
        )
        _finished, details = self._execute(started, synthesize)

        self.assertIn("Generating speech: passage 2 of 3", details)
        self.assertIn("Generated passage 2 of 3", details)
        self.assertTrue(any(str(item).startswith("Skipped passage 3 of 3") for item in details))

    def test_a_failed_run_keeps_the_reason_of_its_passage(self):
        session_id, _revision, segment_ids = self._create_case(texts=["One"])
        started = self.generation.start(session_id, run_override=self._override(max_attempts=1))
        with self.database.immediate_session() as session:
            session.get(Job, started["job_id"]).max_attempts = 1

        self._run_as_worker(_unavailable)

        with self.database.session() as session:
            self.assertEqual("failed", session.get(Job, started["job_id"]).status)
        failure = self._passages(session_id)[0]["failure"]
        self.assertIsNotNone(failure)
        self.assertEqual("provider_unavailable", failure["kind"])
        run = self.client.get(f"/api/v1/sessions/{session_id}/generation-runs").get_json()["items"][
            0
        ]
        self.assertEqual(1, run["failed_count"])
        self.assertEqual(segment_ids[:1], run["failed_segment_ids"])

    def test_a_run_stopped_by_failures_in_a_row_keeps_every_reason(self):
        session_id, _revision, _ids = self._create_case(texts=["One", "Two", "Three", "Four"])
        started = self.generation.start(session_id, run_override=self._override(max_attempts=1))
        with self.database.immediate_session() as session:
            session.get(Job, started["job_id"]).max_attempts = 1

        self._run_as_worker(_unavailable)

        self.assertEqual(
            [True, True, True, False],
            [item["failure"] is not None for item in self._passages(session_id)],
        )

    def test_the_silent_passage_that_ends_a_run_is_counted_once(self):
        from pandrator.web.generation import workflow_generation_execution as execution

        session_id, _revision, ids = self._create_case(texts=["One", "Two", "Three", "Four"])
        started = self.generation.start(session_id, run_override=self._override(max_attempts=1))
        with self.database.immediate_session() as session:
            session.get(Job, started["job_id"]).max_attempts = 1

        self._run_as_worker(lambda *_args, **_kwargs: None)

        self.assertEqual(3, execution.MAX_CONSECUTIVE_NO_AUDIO_SEGMENTS)
        with self.database.session() as session:
            details = session.get(Job, started["job_id"]).result_json
        self.assertEqual(ids[:3], [item["segment_id"] for item in details["failed_segments"]])
