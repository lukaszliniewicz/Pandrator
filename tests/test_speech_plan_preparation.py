"""Final-unit preparation must leave the selected plan intact until commit."""

import io
import os
import tempfile
import time
import unittest
import uuid
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

from sqlalchemy import func, select

from pandrator.logic.llm_handler import ChatCompletionResult
from pandrator.web.accounts.auth import BootstrapTokenStore
from pandrator.web.api import create_app
from pandrator.web.cast import plan_blocks
from pandrator.web.db import models as m
from pandrator.web.plans.finished_units import forget_old_units
from pandrator.web.plans.speech_plan_preparation import run_speech_preparation
from pandrator.web.plans.speech_planning import SPEECH_PROMPT_REVISION
from pandrator.web.providers.tts_optimization import OptimizationUsage
from pandrator.web.settings.settings_policy import RevisionConflict
from tests.support.run_wording import optimize_in_run

SRT = (
    "1\n00:00:01,000 --> 00:00:03,000\nHello, world.\n\n"
    "2\n00:00:04,000 --> 00:00:06,000\nA second complete thought.\n\n"
    "3\n00:00:09,000 --> 00:00:11,000\nThe third one stands alone.\n\n"
    "4\n00:00:15,000 --> 00:00:17,000\nNow it ends with a fourth.\n"
)


class SpeechPlanPreparationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        bootstrap = BootstrapTokenStore()
        self.app = create_app(data_root=self.temp.name, testing=True, bootstrap_tokens=bootstrap)
        self.services = self.app.extensions["pandrator"]["services"]
        self.addCleanup(self.services.database.dispose)
        self.client = self.app.test_client()
        token = bootstrap.issue()
        csrf = self.client.post("/api/v1/auth/bootstrap", json={"token": token}).get_json()[
            "csrf_token"
        ]
        self.headers = {"X-CSRF-Token": csrf}
        self.sid = self.client.post(
            "/api/v1/sessions",
            json={"name": "Final speech preparation", "workflow_kind": "voiceover"},
            headers=self.headers,
        ).get_json()["id"]
        upload = self.client.post(
            "/api/v1/uploads",
            data={"file": (io.BytesIO(SRT.encode()), "original.srt"), "session_id": self.sid},
            headers=self.headers,
        )
        self.assertEqual(upload.status_code, 201, upload.get_json())
        with self.services.database.session() as session:
            outcome = session.get(m.OutcomePlan, self.sid)
            if outcome is None:
                outcome = m.OutcomePlan(session_id=self.sid, value_json={})
                session.add(outcome)
            outcome.value_json = {
                **dict(outcome.value_json or {}),
                "inputs": {"generation": "source"},
            }

    def _set_optimization(self, enabled):
        with self.services.database.session() as session:
            row = session.get(m.SessionSetting, (self.sid, "text"))
            if row is None:
                row = m.SessionSetting(session_id=self.sid, section="text", value_json={})
                session.add(row)
            row.value_json = {**dict(row.value_json or {}), "llm_tts_optimization": enabled}
            row.revision = int(row.revision or 0) + 1
            outcome = session.get(m.OutcomePlan, self.sid)
            value = dict(outcome.value_json or {})
            value["transformations"] = {
                **dict(value.get("transformations") or {}),
                "llm_tts_optimization": enabled,
            }
            outcome.value_json = value

    def _prepare(self, source_artifact_id=None):
        state = self.client.get(f"/api/v1/sessions/{self.sid}/generation-plan/status").get_json()
        return self.client.post(
            f"/api/v1/sessions/{self.sid}/generation-plan/prepare",
            json={
                "expected_revision": state["session_revision"],
                "expected_plan_revision_id": state["selected_revision_id"],
                "source_artifact_id": source_artifact_id or state["current_input"]["artifact_id"],
            },
            headers={**self.headers, "Idempotency-Key": uuid.uuid4().hex},
        )

    @staticmethod
    def _model(*args, **kwargs):
        return SimpleNamespace(
            provider_configs=[], default_model="fake/model", request_timeout_seconds=1
        ), "fake/model"

    def _queue(self):
        self._set_optimization(True)
        with patch(
            "pandrator.web.plans.speech_plan_preparation.build_llm_settings",
            side_effect=self._model,
        ):
            response = self._prepare()
        self.assertEqual(response.status_code, 200, response.get_json())
        result = response.get_json()
        self.assertEqual(result["status"], "queued")
        self.assertFalse(result["synthesis_started"])
        with self.services.database.session() as session:
            job = session.get(m.Job, result["job_id"])
            payload = dict(job.payload_json)
            job.status = "running"
        return payload

    def test_job_claims_the_card_only_for_a_model_on_this_machine(self):
        from pandrator.web.jobs.job_lane_kinds import DELIVERY_LANE_JOB_KINDS

        self.assertIn("speech.prepare", DELIVERY_LANE_JOB_KINDS)
        project = [f"session:{self.sid}", "service:llm"]
        for api_base, extra in (
            ("https://api.example.invalid/v1", []),
            ("http://127.0.0.1:1234/v1", ["gpu:default"]),
        ):
            with self.subTest(api_base=api_base):
                settings = SimpleNamespace(
                    provider_configs=[
                        {
                            "id": "fake",
                            "provider": "openai",
                            "api_base": api_base,
                            "is_custom": True,
                        }
                    ]
                )
                self._set_optimization(True)
                with patch(
                    "pandrator.web.plans.speech_plan_preparation.build_llm_settings",
                    return_value=(settings, "custom:fake/model"),
                ):
                    response = self._prepare()
                self.assertEqual(response.status_code, 200, response.get_json())
                with self.services.database.session() as session:
                    job = session.get(m.Job, response.get_json()["job_id"])
                    self.assertEqual(job.resource_keys_json, sorted(project + extra))
                    job.status = "cancelled"

    def test_the_card_claim_follows_the_provider_inference_would_call(self):
        from pandrator.web.plans.speech_plan_preparation import _model_runs_here

        local, remote = "http://localhost:1234/v1", "https://api.example.invalid/v1"
        settings = SimpleNamespace(
            provider_configs=[
                {"id": "mine", "provider": "openai", "api_base": remote, "is_custom": True},
                {"id": "openai", "provider": "openai", "api_base": local},
                {"id": "there", "provider": "openai", "api_base": local, "is_custom": True},
            ]
        )
        # A built-in selector skips the custom configurations created before it.
        self.assertTrue(_model_runs_here(settings, "openai/model"))
        self.assertFalse(_model_runs_here(settings, "custom:mine/model"))
        self.assertTrue(_model_runs_here(settings, "custom:there/model"))

    def test_a_model_that_became_local_while_the_job_waited_is_not_run(self):
        payload = self._queue()

        def moved(*args, **kwargs):
            return SimpleNamespace(
                provider_configs=[
                    {"id": "ollama", "provider": "ollama", "api_base": "http://localhost:11434"}
                ],
                default_model="fake/model",
                request_timeout_seconds=1,
            ), "ollama/model"

        payload["model"] = payload["settings"]["tts_optimization_model"] = "ollama/model"
        with (
            patch(
                "pandrator.web.plans.speech_plan_preparation.build_llm_settings", side_effect=moved
            ),
            patch("pandrator.web.providers.tts_optimization.optimize_texts") as optimize,
            self.assertRaisesRegex(RevisionConflict, "language model changed while the job waited"),
        ):
            run_speech_preparation(
                self.services.workflow_handlers, payload, lambda *_: None, Event()
            )
        optimize.assert_not_called()

    def test_optimizes_before_selecting_new_plan_and_keeps_source_fields(self):
        initial = self._prepare().get_json()
        self.assertIn("selected_revision_id", initial)
        payload = self._queue()
        seen = []

        def optimize(texts, settings, llm_settings, model, cancel, progress, **kwargs):
            seen.extend(texts)
            self.assertEqual(model, "fake/model")
            self.assertEqual(len(kwargs["languages"]), len(texts))
            self.assertEqual(len(kwargs["voice_languages"]), len(texts))
            self.assertIsNotNone(kwargs["known_pronunciation_resolver"])
            with self.services.database.session() as session:
                plan = session.scalar(
                    select(m.GenerationPlan).where(m.GenerationPlan.session_id == self.sid)
                )
                self.assertEqual(plan.active_revision_id, initial["selected_revision_id"])
            return [f"Spoken: {text}" for text in texts], OptimizationUsage(
                cost=0.01, response_count=1, usage={"prompt_tokens": 10}, cost_sources=["test"]
            )

        with (
            patch(
                "pandrator.web.plans.speech_plan_preparation.build_llm_settings",
                side_effect=self._model,
            ),
            patch("pandrator.web.providers.tts_optimization.optimize_texts", side_effect=optimize),
        ):
            result = self.services.workflow_handlers.handler_registry["speech.prepare"](
                payload, lambda *_: None, Event()
            )
        self.assertTrue(seen)
        with self.services.database.session() as session:
            plan = session.scalar(
                select(m.GenerationPlan).where(m.GenerationPlan.session_id == self.sid)
            )
            self.assertEqual(plan.active_revision_id, result["selected_revision_id"])
            original = list(
                session.scalars(
                    select(m.GenerationSegment)
                    .where(m.GenerationSegment.plan_revision_id == initial["selected_revision_id"])
                    .order_by(m.GenerationSegment.ordinal)
                )
            )
            revised = list(
                session.scalars(
                    select(m.GenerationSegment)
                    .where(m.GenerationSegment.plan_revision_id == result["selected_revision_id"])
                    .order_by(m.GenerationSegment.ordinal)
                )
            )
            self.assertEqual(len(original), len(revised))
            for old, new in zip(original, revised, strict=True):
                self.assertEqual(new.text, old.text)
                self.assertEqual(new.source_segment_ids_json, old.source_segment_ids_json)
                self.assertEqual(new.speech_block_provenance_json, old.speech_block_provenance_json)
                self.assertEqual(new.speaker, old.speaker)
                self.assertEqual(new.optimized_text, f"Spoken: {old.text}")
            revision = session.get(m.GenerationPlanRevision, result["selected_revision_id"])
            self.assertFalse(revision.settings_json["llm_tts_optimization"])
            self.assertTrue(revision.settings_json["_prepared_for_review"])
            self.assertEqual(revision.settings_json["_final_unit_optimization_model"], "fake/model")
            usage = session.scalar(
                select(m.UsageEvent).where(m.UsageEvent.job_id == payload["job_id"])
            )
            self.assertIsNotNone(usage)
            self.assertEqual(usage.input_tokens, 10)
            session.get(m.Job, payload["job_id"]).status = "completed"
        generation = self.services.generation.start(
            self.sid, speech_plan_revision_id=result["selected_revision_id"]
        )
        with self.services.database.session() as session:
            snapshot = session.get(m.GenerationRun, generation["id"]).settings_snapshot_json
            self.assertFalse(snapshot["text"]["llm_tts_optimization"])

    def test_failed_or_cancelled_optimizer_never_selects_partial_plan(self):
        initial = self._prepare().get_json()
        payload = self._queue()

        def fails_after_one_unit(_texts, *_args, **kwargs):
            kwargs["on_unit_completed"](
                "unit-1",
                {
                    "items": [{"index": 0, "text": "Spoken."}],
                    "plan": {},
                    "cost": 0.02,
                    "response_count": 1,
                    "usage": {"prompt_tokens": 7},
                    "cost_sources": ["test"],
                },
            )
            raise RuntimeError("LLM failed")

        with (
            patch(
                "pandrator.web.plans.speech_plan_preparation.build_llm_settings",
                side_effect=self._model,
            ),
            patch(
                "pandrator.web.providers.tts_optimization.optimize_texts",
                side_effect=fails_after_one_unit,
            ),
        ):
            with self.assertRaisesRegex(RuntimeError, "LLM failed"):
                run_speech_preparation(
                    self.services.workflow_handlers, payload, lambda *_: None, Event()
                )
        with self.services.database.session() as session:
            plan = session.scalar(
                select(m.GenerationPlan).where(m.GenerationPlan.session_id == self.sid)
            )
            self.assertEqual(plan.active_revision_id, initial["selected_revision_id"])
            usage = session.scalar(
                select(m.UsageEvent).where(m.UsageEvent.job_id == payload["job_id"])
            )
            self.assertEqual(usage.input_tokens, 7)
        cancelled = Event()
        cancelled.set()
        self.assertEqual(
            run_speech_preparation(
                self.services.workflow_handlers, payload, lambda *_: None, cancelled
            ),
            {},
        )

    def _run(self, payload, reply, cancelled=None):
        """The real optimiser with a model that answers from ``reply``."""
        texts = []
        payload["settings"].update(llm_tts_batch_size=1, llm_concurrent_calls=1)

        def plan(text, **kwargs):
            texts.append(text)
            said = reply(text)
            response = ChatCompletionResult(
                model="fake/model",
                usage={"prompt_tokens": 5, "completion_tokens": 2, "provider_response_count": 1},
                cost=0.01,
                cost_source="fixture",
            )
            return SimpleNamespace(
                text=said,
                plan={"prompt_revision": SPEECH_PROMPT_REVISION, "status": "planned"},
                responses=[response],
            )

        with (
            patch(
                "pandrator.web.plans.speech_plan_preparation.build_llm_settings",
                side_effect=self._model,
            ),
            patch("pandrator.web.plans.speech_planning.plan_speech_text", side_effect=plan),
        ):
            try:
                result = run_speech_preparation(
                    self.services.workflow_handlers,
                    payload,
                    lambda *_: None,
                    cancelled or Event(),
                )
            except (InterruptedError, RevisionConflict, RuntimeError):
                result = None
        with self.services.database.session() as session:
            session.get(m.Job, payload["job_id"]).status = "succeeded" if result else "failed"
        return texts, result

    def _spent(self):
        with self.services.database.session() as session:
            return round(
                session.scalar(
                    select(func.sum(m.UsageEvent.cost_usd)).where(
                        m.UsageEvent.session_id == self.sid
                    )
                )
                or 0.0,
                4,
            )

    def _kept(self):
        with self.services.database.session() as session:
            key = session.get(m.SessionRecord, self.sid).storage_key
        return self.services.paths.sessions / key / "speech-preparation.jsonl"

    def test_an_interrupted_preparation_goes_on_where_it_stopped(self):
        self._prepare()
        cancelled = Event()

        def stop_after_two(text):
            stop_after_two.count += 1
            if stop_after_two.count == 2:
                cancelled.set()
            return f"First: {text}"

        stop_after_two.count = 0
        first, result = self._run(self._queue(), stop_after_two, cancelled)
        self.assertIsNone(result)
        self.assertEqual(2, len(first))
        self.assertEqual(0.02, self._spent())

        second, result = self._run(self._queue(), lambda text: f"Second: {text}")
        self.assertTrue(second)
        self.assertFalse(set(first) & set(second))
        self.assertEqual(round(0.01 * len(first + second), 4), self._spent())
        with self.services.database.session() as session:
            spoken = list(
                session.scalars(
                    select(m.GenerationSegment.optimized_text)
                    .where(m.GenerationSegment.plan_revision_id == result["selected_revision_id"])
                    .order_by(m.GenerationSegment.ordinal)
                )
            )
        self.assertEqual(
            [f"First: {text}" for text in first] + [f"Second: {text}" for text in second], spoken
        )

        # The plan is there, so whoever prepares it again wants new wording.
        self.assertFalse(self._kept().exists())
        third, _result = self._run(self._queue(), lambda text: f"Third: {text}")
        self.assertEqual(first + second, third)

    def test_what_shapes_the_request_asks_again(self):
        self._prepare()
        everything = []

        def fail_at_the_end(text):
            everything.append(text)
            return text

        with patch(
            "pandrator.web.plans.speech_plan_preparation.prepare_speech_plan",
            side_effect=RevisionConflict("A setting changed meanwhile."),
        ):
            self._run(self._queue(), fail_at_the_end)
        self.assertGreater(len(everything), 2)

        payload = self._queue()
        payload["settings"]["speech_optimization_mode"] = "flexible"
        with patch(
            "pandrator.web.plans.speech_plan_preparation.prepare_speech_plan",
            side_effect=RevisionConflict("A setting changed meanwhile."),
        ):
            again, _result = self._run(payload, lambda text: text)
        self.assertEqual(everything, again)

        nothing, result = self._run(self._queue(), lambda text: text)
        self.assertEqual([], nothing)
        self.assertIsNotNone(result)
        self.assertEqual(round(0.02 * len(everything), 4), self._spent())

    def test_a_job_that_was_killed_is_paid_for_in_the_books(self):
        self._prepare()
        killed = self._queue()

        def two_units(text):
            if text != texts[0]:
                raise RuntimeError("The computer lost its power.")
            return "Spoken."

        texts = ["Hello, world."]
        with patch.object(type(self.services.workflow_handlers.usage), "record"):
            asked, _result = self._run(killed, two_units)
        self.assertEqual(0.0, self._spent())
        with self._kept().open("a", encoding="utf-8") as file:
            file.write('{"request": "the last line was not finis')

        rest, _result = self._run(self._queue(), lambda text: text)
        self.assertNotIn(texts[0], rest)
        self.assertEqual(round(0.01 * (1 + len(rest)), 4), self._spent())
        with self.services.database.session() as session:
            booked = session.scalar(
                select(m.UsageEvent.cost_usd).where(m.UsageEvent.job_id == killed["job_id"])
            )
        self.assertAlmostEqual(0.01, booked)

    def test_what_nobody_goes_on_with_is_forgotten_after_a_month(self):
        self._kept().parent.mkdir(parents=True, exist_ok=True)
        for days, forgotten in ((29, 0), (31, 1)):
            self._kept().write_text("{}", encoding="utf-8")
            os.utime(self._kept(), (time.time() - days * 86400,) * 2)
            self.assertEqual(forgotten, forget_old_units(self.services.paths))
            self.assertEqual(not forgotten, self._kept().exists())

    def test_failed_optimizer_records_spent_usage_before_raising(self):
        from pandrator.logic.llm_handler import LLMRequestError

        initial = self._prepare().get_json()
        payload = self._queue()
        partial = ChatCompletionResult(
            model="fake/model",
            usage={
                "prompt_tokens": 5,
                "completion_tokens": 2,
                "provider_response_count": 1,
            },
            cost=0.04,
            cost_source="fixture",
        )
        refused = LLMRequestError("provider refused", status_code=401, result=partial)

        def fails(*_args, **_kwargs):
            raise refused

        with (
            patch(
                "pandrator.web.plans.speech_plan_preparation.build_llm_settings",
                side_effect=self._model,
            ),
            patch("pandrator.web.providers.tts_optimization.optimize_texts", side_effect=fails),
        ):
            with self.assertRaises(LLMRequestError):
                run_speech_preparation(
                    self.services.workflow_handlers,
                    payload,
                    lambda *_: None,
                    Event(),
                )
        with self.services.database.session() as session:
            plan = session.scalar(
                select(m.GenerationPlan).where(m.GenerationPlan.session_id == self.sid)
            )
            self.assertEqual(plan.active_revision_id, initial["selected_revision_id"])
            usage = session.scalar(
                select(m.UsageEvent).where(m.UsageEvent.job_id == payload["job_id"])
            )
            self.assertEqual(usage.stage, "tts_optimization")
            self.assertEqual(usage.input_tokens, 5)
            self.assertEqual(usage.output_tokens, 2)
            self.assertAlmostEqual(usage.cost_usd, 0.04)
            self.assertEqual(usage.raw_usage_json["response_count"], 1)

    def test_preparation_records_the_subtitle_source_signatures(self):
        response = self._prepare()
        self.assertEqual(200, response.status_code, response.get_json())
        result = response.get_json()
        status = self.client.get(f"/api/v1/sessions/{self.sid}/generation-plan/status").get_json()
        with self.services.database.session() as session:
            revision = session.get(m.GenerationPlanRevision, result["selected_revision_id"])
            settings = revision.settings_json
            artifact = session.get(m.Artifact, settings["_source_artifact_id"])
        self.assertEqual(status["current_input"]["artifact_id"], artifact.id)
        self.assertEqual(artifact.content_hash, settings["_source_content_hash"])
        self.assertTrue(settings["_source_text_signature"])
        self.assertTrue(settings["_source_timing_signature"])

    def test_changed_settings_rejected_before_model_call(self):
        payload = self._queue()
        self._set_optimization(False)
        with patch(
            "pandrator.web.plans.speech_plan_preparation.build_llm_settings",
            side_effect=AssertionError("model selected"),
        ):
            with self.assertRaises(RevisionConflict):
                run_speech_preparation(
                    self.services.workflow_handlers, payload, lambda *_: None, Event()
                )

    def test_marked_text_is_refused_before_the_first_paid_request(self):
        from pandrator.web.plans import speech_plan_preparation as preparation

        payload = self._queue()
        prepare = preparation.prepare_speech_plan_data

        def marked(*args, **kwargs):
            prepared = prepare(*args, **kwargs)
            prepared["records"][-1]["speech_xml"] = (
                "<segment><dialogue>Second.</dialogue></segment>"
            )
            return prepared

        with (
            patch.object(preparation, "prepare_speech_plan_data", side_effect=marked),
            patch.object(preparation, "build_llm_settings", side_effect=self._model),
            patch("pandrator.web.providers.tts_optimization.optimize_texts") as optimize,
        ):
            with self.assertRaisesRegex(ValueError, "speech markup"):
                run_speech_preparation(
                    self.services.workflow_handlers, payload, lambda *_: None, Event()
                )
        optimize.assert_not_called()

    def test_a_passage_longer_than_the_limit_can_be_spoken(self):
        plan = self.services.generation.create_plan(
            self.sid,
            source_revision_id=None,
            settings={},
            segments=[
                {"text": "Short."},
                {"text": "In 1789 and 1848.", "optimized_text": "In seventeen eighty-nine " * 12},
            ],
        )
        with self.services.database.session() as session:
            rows = list(
                session.scalars(
                    select(m.GenerationSegment)
                    .where(m.GenerationSegment.plan_revision_id == plan["active_revision_id"])
                    .order_by(m.GenerationSegment.ordinal)
                )
            )
            rows[1].optimized_text = "In seventeen eighty-nine " * 12
        status = self.client.get(f"/api/v1/sessions/{self.sid}/generation-plan/status").get_json()
        self.assertIn("Passage 2 has 300 characters", status["warning"])
        self.assertIsNone(status["generation_blocked_reason"])
        self.assertTrue(status["can_generate"])

    def test_settings_changed_during_optimizer_never_selects_result(self):
        initial = self._prepare().get_json()
        payload = self._queue()

        def optimize(texts, *_args, **_kwargs):
            self._set_optimization(False)
            return [f"Spoken: {text}" for text in texts], SimpleNamespace()

        with (
            patch(
                "pandrator.web.plans.speech_plan_preparation.build_llm_settings",
                side_effect=self._model,
            ),
            patch("pandrator.web.providers.tts_optimization.optimize_texts", side_effect=optimize),
        ):
            with self.assertRaises(RevisionConflict):
                run_speech_preparation(
                    self.services.workflow_handlers, payload, lambda *_: None, Event()
                )
        with self.services.database.session() as session:
            plan = session.scalar(
                select(m.GenerationPlan).where(m.GenerationPlan.session_id == self.sid)
            )
            self.assertEqual(plan.active_revision_id, initial["selected_revision_id"])

    def test_document_and_final_optimization_cannot_queue_together(self):
        source_artifact_id = self.client.get(
            f"/api/v1/sessions/{self.sid}/generation-plan/status"
        ).get_json()["current_input"]["artifact_id"]
        self._set_optimization(True)
        with self.services.database.session() as session:
            row = session.get(m.SessionSetting, (self.sid, "text"))
            row.value_json = {**row.value_json, "llm_tts_document_optimization": True}
            row.revision += 1
            outcome = session.get(m.OutcomePlan, self.sid)
            outcome.value_json = {
                **outcome.value_json,
                "transformations": {
                    **outcome.value_json["transformations"],
                    "llm_tts_document_optimization": True,
                },
            }
        with patch(
            "pandrator.web.plans.speech_plan_preparation.build_llm_settings",
            side_effect=AssertionError("model selected"),
        ):
            response = self._prepare(source_artifact_id)
        self.assertEqual(response.status_code, 422, response.get_json())
        self.assertIn("Document and final-unit", str(response.get_json()))

    def test_saved_false_overrides_enabled_text_before_preparation(self):
        self._set_optimization(True)
        with self.services.database.session() as session:
            outcome = session.get(m.OutcomePlan, self.sid)
            outcome.value_json = {
                **outcome.value_json,
                "transformations": {
                    "llm_tts_optimization": False,
                    "llm_tts_document_optimization": False,
                },
            }
        with patch(
            "pandrator.web.plans.speech_plan_preparation.build_llm_settings",
            side_effect=AssertionError("No LLM should be selected"),
        ):
            response = self._prepare()
        self.assertEqual(200, response.status_code, response.get_json())
        self.assertIn("selected_revision_id", response.get_json())
        self.assertNotIn("job_id", response.get_json())

    def test_legacy_inline_rejects_xml_before_provider_and_preserves_it(self):
        revision_id = self._prepare().get_json()["selected_revision_id"]
        with self.services.database.session() as session:
            segments = list(
                session.scalars(
                    select(m.GenerationSegment)
                    .where(m.GenerationSegment.plan_revision_id == revision_id)
                    .order_by(m.GenerationSegment.ordinal)
                )
            )
            original = dict(segments[0].speech_plan_json or {})
            xml = '<segment id="1"><span>Hello, world.</span></segment>'
            segments[0].speech_plan_json = {**original, "speech_xml": xml}
            ids = [segment.id for segment in segments]
            texts = [segment.text for segment in segments]
        with patch.object(
            self.services.workflow_handlers,
            "_with_database_llm_settings",
            side_effect=AssertionError("provider must not be resolved"),
        ):
            with self.assertRaisesRegex(ValueError, "Speech XML"):
                optimize_in_run(
                    self.services.workflow_handlers,
                    self.sid,
                    ids,
                    texts,
                    {"llm_tts_optimization": True, "service": "XTTS"},
                    Event(),
                    lambda *_: None,
                )
        with self.services.database.session() as session:
            segment = plan_blocks.block_by_id(session, ids[0])
            self.assertEqual(segment.speech_plan_json["speech_xml"], xml)
            self.assertIsNone(segment.optimized_text)
            self.assertEqual(segment.optimization_status, "not_requested")

    def test_unannotated_legacy_inline_still_optimizes(self):
        revision_id = self._prepare().get_json()["selected_revision_id"]
        with self.services.database.session() as session:
            segment = session.scalar(
                select(m.GenerationSegment)
                .where(m.GenerationSegment.plan_revision_id == revision_id)
                .order_by(m.GenerationSegment.ordinal)
            )
            segment_id, source_text = segment.id, segment.text
        settings = {
            "llm_tts_optimization": True,
            "speech_optimization_mode": "legacy",
            "tts_optimization_model": "fake/model",
            "llm_default_model": "fake/model",
            "llm_provider_configs": [],
            "request_timeout_seconds": 1,
            "service": "XTTS",
            "apply_reviewed_pronunciations": False,
        }
        with (
            patch.object(
                self.services.workflow_handlers,
                "_with_database_llm_settings",
                return_value=settings,
            ),
            patch(
                "pandrator.web.providers.tts_optimization.optimize_texts",
                return_value=([f"Spoken: {source_text}"], OptimizationUsage()),
            ),
        ):
            revised, model = optimize_in_run(
                self.services.workflow_handlers,
                self.sid,
                [segment_id],
                [source_text],
                settings,
                Event(),
                lambda *_: None,
            )
        self.assertEqual(revised, [f"Spoken: {source_text}"])
        self.assertEqual(model, "fake/model")

    def test_legacy_inline_rejects_document_optimized_source_and_setting(self):
        revision_id = self._prepare().get_json()["selected_revision_id"]
        with self.services.database.session() as session:
            segment = session.scalar(
                select(m.GenerationSegment).where(
                    m.GenerationSegment.plan_revision_id == revision_id
                )
            )
            revision = session.get(m.GenerationPlanRevision, revision_id)
            source_id = revision.settings_json["_source_artifact_id"]
            segment_id, source_text = segment.id, segment.text
            session.get(m.Artifact, source_id).role = "tts_optimized"
        with patch.object(
            self.services.workflow_handlers,
            "_with_database_llm_settings",
            side_effect=AssertionError("provider must not be resolved"),
        ):
            with self.assertRaisesRegex(ValueError, "document-level optimization"):
                optimize_in_run(
                    self.services.workflow_handlers,
                    self.sid,
                    [segment_id],
                    [source_text],
                    {"llm_tts_optimization": True},
                    Event(),
                    lambda *_: None,
                    source_artifact_id=source_id,
                )
            with self.assertRaisesRegex(ValueError, "Document-level speech optimization"):
                optimize_in_run(
                    self.services.workflow_handlers,
                    self.sid,
                    [segment_id],
                    [source_text],
                    {"llm_tts_optimization": True, "llm_tts_document_optimization": True},
                    Event(),
                    lambda *_: None,
                )


if __name__ == "__main__":
    unittest.main()
