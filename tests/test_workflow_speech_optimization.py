"""Regression witnesses for durable speech optimization workflow state."""

import hashlib
import inspect
import json
import tempfile
import threading
import unittest
from contextlib import contextmanager
from typing import Any, Iterator
from unittest import mock

from sqlalchemy import event, insert, select

from pandrator.logic import llm_handler
from pandrator.logic.llm_handler import ChatCompletionResult
from pandrator.web.artifacts.artifacts import ArtifactService
from pandrator.web.cast import plan_blocks
from pandrator.web.db.database import Database
from pandrator.web.db.models import (
    GenerationPlan,
    GenerationPlanRevision,
    GenerationRun,
    UsageEvent,
    generation_revision_blocks_table,
)
from pandrator.web.plans.speech_planning import detect_candidates
from pandrator.web.providers.tts_optimization import OptimizationUsage
from pandrator.web.sessions.sessions import SessionService
from pandrator.web.voices.pronunciations import PronunciationLibrary
from pandrator.web.workflow.workflow_handlers import WorkflowHandlers
from tests.support.run_wording import optimize_in_run
from tests.web_test_support import prepare_web_test_data_root


@contextmanager
def block_loads(database: Database, block_id: str) -> Iterator[list[list[Any]]]:
    """The bound parameters of each statement that loads this block."""

    captured: list[list[Any]] = []

    def capture(_connection, _cursor, statement, parameters, _context, _many) -> None:
        if "generation_revision_blocks" not in statement.lower():
            return
        values = (
            list(parameters.values()) if isinstance(parameters, dict) else list(parameters or ())
        )
        if block_id in values:
            captured.append(values)

    event.listen(database.engine, "before_cursor_execute", capture)
    try:
        yield captured
    finally:
        event.remove(database.engine, "before_cursor_execute", capture)


class WorkflowSpeechOptimizationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.paths = prepare_web_test_data_root(self.temporary.name)
        self.database = Database(self.paths.database)
        self.session = SessionService(self.database).create(
            "Speech optimization regression", workflow_kind="voiceover"
        )
        self.session_dir = self.paths.sessions / self.session.storage_key
        self.session_dir.mkdir()
        self.artifacts = ArtifactService(self.database, self.paths)
        self.handlers = WorkflowHandlers(self.database, self.paths)
        self.hydration = mock.patch.object(
            self.handlers, "_with_database_llm_settings", side_effect=self._hydrate
        )
        self.hydration.start()
        self.addCleanup(self.hydration.stop)

    def tearDown(self):
        self.database.dispose()
        self.temporary.cleanup()

    @staticmethod
    def _hydrate(settings, _stage, *, session_id=None):
        return {
            **settings,
            "llm_provider_configs": [],
            "llm_default_model": "fixture/model",
            "tts_optimization_model": "fixture/model",
            "request_timeout_seconds": 30,
            "llm_concurrent_calls": 1,
            "llm_tts_batch_size": 1,
            "apply_reviewed_pronunciations": False,
        }

    @staticmethod
    def _settings(**values):
        return {"llm_tts_optimization": True, "apply_reviewed_pronunciations": False, **values}

    @staticmethod
    def _response():
        return ChatCompletionResult(
            content=json.dumps({"items": [{"index": 0, "text": "Doctor Jones"}]}),
            usage={"prompt_tokens": 8, "completion_tokens": 5},
            cost=0.02,
            cost_source="fixture",
        )

    def _segments(self, count=1, text="Dr. Jones"):
        _revision, ids = self.handlers._store_generation_plan(
            self.session.id,
            [{"text": text, "language": "en"} for _ in range(count)],
            settings={},
        )
        return ids

    def _state(self, segment_id):
        with self.database.session() as session:
            segment = plan_blocks.block_by_id(session, segment_id)
            return {
                "status": segment.optimization_status,
                "text": segment.optimized_text,
                "source_hash": segment.optimization_source_hash,
                "model": segment.optimization_model,
                "reviewed": segment.optimization_reviewed,
                "plan": dict(segment.speech_plan_json),
            }

    def _usage(self):
        with self.database.session() as session:
            return list(
                session.scalars(
                    select(UsageEvent).where(UsageEvent.session_id == self.session.id)
                ).all()
            )

    def _assert_usage(self, event):
        self.assertEqual(8, event.input_tokens)
        self.assertEqual(5, event.output_tokens)
        self.assertAlmostEqual(0.02, event.cost_usd)
        self.assertEqual(1, event.raw_usage_json["response_count"])

    def _inline(self, ids, settings, event=None):
        return optimize_in_run(
            self.handlers,
            self.session.id,
            ids,
            ["Dr. Jones" for _ in ids],
            settings,
            event if event is not None else threading.Event(),
            lambda *_: None,
        )

    def _source(self, name, content, kind):
        path = self.session_dir / name
        path.write_text(content, encoding="utf-8")
        return self.artifacts.register(
            path, kind=kind, role="source", session_id=self.session.id
        ), path

    def _standalone(self, source, settings):
        return self.handlers.optimize_tts(
            {"session_id": self.session.id, "source_artifact_id": source.id, "settings": settings},
            lambda *_: None,
            threading.Event(),
        )

    def _share_with_a_second_revision(self, block_id: str) -> str:
        """List an existing block in a new active revision; return its ID."""

        with self.database.immediate_session() as session:
            plan = session.scalar(
                select(GenerationPlan).where(GenerationPlan.session_id == self.session.id)
            )
            revision = GenerationPlanRevision(
                plan_id=plan.id, revision_number=2, content_hash="second"
            )
            session.add(revision)
            session.flush()
            session.execute(
                insert(generation_revision_blocks_table).values(
                    revision_id=revision.id,
                    block_id=block_id,
                    ordinal=0,
                    removed=False,
                )
            )
            plan.active_revision_id = revision.id
            session.flush()
            return revision.id

    def _run(self, revision_id: str) -> str:
        with self.database.immediate_session() as session:
            run = GenerationRun(session_id=self.session.id, plan_revision_id=revision_id)
            session.add(run)
            session.flush()
            return run.id

    def test_the_inline_pass_reads_the_runs_revision_of_a_shared_block(self):
        ids = self._segments()
        with self.database.snapshot_session() as session:
            block = plan_blocks.block_by_id(session, ids[0])
            assert block is not None
            run_revision = block.plan_revision_id
        run_id = self._run(run_revision)
        # A later revision lists the same block, so a bare ID resolves to it and
        # only the run's own revision can say which listing this pass means.
        active_revision = self._share_with_a_second_revision(ids[0])

        with block_loads(self.database, ids[0]) as loads:
            self.handlers._optimize_generation_texts(
                self.session.id,
                ids,
                ["Dr. Jones" for _ in ids],
                {},
                threading.Event(),
                lambda *_: None,
                generation_run_id=run_id,
            )

        self.assertTrue(loads, "the inline pass did not load the block")
        for values in loads:
            self.assertIn(run_revision, values)
            self.assertNotIn(active_revision, values)

    def test_pre_cancelled_inline_preserves_pending_segment(self):
        ids = self._segments()
        previous = self._state(ids[0])
        self.assertEqual("not_requested", previous["status"])
        event = threading.Event()
        event.set()
        with mock.patch(
            "pandrator.web.plans.speech_planning.chat_completion_with_metadata",
            side_effect=AssertionError("Canceled optimization must not call a provider"),
        ) as provider:
            self._inline(ids, self._settings(speech_optimization_mode="legacy"), event)
        provider.assert_not_called()
        self.assertEqual(previous, self._state(ids[0]))
        self.assertEqual([], self._usage())

    def test_a_cancel_brought_by_a_report_stops_the_walk_at_once(self):
        ids = self._segments()
        event = threading.Event()
        details: list[str] = []

        def progress(_value, detail=None):
            details.append(detail)
            event.set()

        with mock.patch(
            "pandrator.web.cast.plan_blocks.block_in_revision", return_value=None
        ) as read:
            optimize_in_run(
                self.handlers,
                self.session.id,
                ids,
                ["One."] * len(ids),
                {"llm_tts_optimization": False},
                event,
                progress,
            )
        self.assertEqual(1, len(details))
        read.assert_not_called()

    def test_speech_facades_recapture_ports_and_forward_identity(self):
        from pandrator.web.plans.run_wording import optimize_generation_texts
        from pandrator.web.plans.workflow_speech_optimization import optimize_tts

        payload = {"session_id": self.session.id}
        progress = mock.Mock()
        cancel_event = threading.Event()
        contexts = []
        with mock.patch(
            "pandrator.web.workflow.workflow_handlers._optimize_tts_impl",
            autospec=True,
            return_value=mock.sentinel.standalone_result,
        ) as owner:
            for marker in (mock.sentinel.first_id, mock.sentinel.second_id):
                with (
                    mock.patch.object(self.handlers.usage, "record") as record_usage,
                    mock.patch(
                        "pandrator.web.workflow.workflow_handlers.new_id", return_value=marker
                    ),
                ):
                    result = self.handlers.optimize_tts(payload, progress, cancel_event)
                    arguments = (
                        inspect.signature(optimize_tts)
                        .bind(*owner.call_args.args, **owner.call_args.kwargs)
                        .arguments
                    )
                    context = arguments["context"]
                    contexts.append(context)
                    self.assertIs(context.database, self.database)
                    self.assertIs(context.artifacts, self.handlers.artifacts)
                    self.assertIs(context._record_usage, record_usage)
                    self.assertIs(context.new_id(), marker)
                    self.assertIs(arguments["payload"], payload)
                    self.assertIs(arguments["progress"], progress)
                    self.assertIs(arguments["cancel_event"], cancel_event)
                    self.assertIs(result, mock.sentinel.standalone_result)
        self.assertIsNot(contexts[0], contexts[1])

        ids, texts, settings, pronunciation = (
            ["fixture-segment"],
            ["Dr. Jones"],
            {},
            {"language": "pl"},
        )
        options = {
            "job_id": "fixture-job",
            "generation_run_id": "fixture-run",
            "source_artifact_id": "fixture-source",
            "pronunciation_settings": pronunciation,
            "pronunciation_language": "pl",
            "pronunciation_voice_language": "pl",
        }
        with mock.patch(
            "pandrator.web.workflow.workflow_handlers._optimize_generation_texts_impl",
            autospec=True,
            return_value=mock.sentinel.inline_result,
        ) as owner:
            result = self.handlers._optimize_generation_texts(
                self.session.id, ids, texts, settings, cancel_event, progress, **options
            )
        arguments = (
            inspect.signature(optimize_generation_texts)
            .bind(*owner.call_args.args, **owner.call_args.kwargs)
            .arguments
        )
        for name, value in {
            "segment_ids": ids,
            "texts": texts,
            "settings": settings,
            "cancel_event": cancel_event,
            "progress": progress,
            "pronunciation_settings": pronunciation,
        }.items():
            self.assertIs(arguments[name], value)
        for name, value in options.items():
            self.assertEqual(arguments[name], value)
        self.assertIs(result, mock.sentinel.inline_result)

    def test_cancelled_inline_batch_preserves_previous_state(self):
        ids = self._segments()
        with self.database.session() as session:
            segment = plan_blocks.block_by_id(session, ids[0])
            segment.optimization_status = "failed"
            segment.optimization_model = "prior/model"
            segment.optimization_reviewed = True
            segment.speech_plan_json = {"prior": "retained"}
        previous = self._state(ids[0])

        def canceled(texts, _settings, _llm, _model, event, _progress, **callbacks):
            event.set()
            if callbacks.get("on_batch"):
                callbacks["on_batch"]([(0, texts[0])])
            if callbacks.get("on_plan_batch"):
                callbacks["on_plan_batch"]([(0, texts[0], {})])
            return list(texts), OptimizationUsage()

        with mock.patch(
            "pandrator.web.providers.tts_optimization.optimize_texts", side_effect=canceled
        ):
            output, _model = self._inline(ids, self._settings(speech_optimization_mode="guarded"))
        self.assertEqual(["Dr. Jones"], output)
        self.assertEqual(previous, self._state(ids[0]))

    def _assert_guarded_plan_reused(self, extra):
        from types import SimpleNamespace

        from pandrator.web.plans.speech_planning import SPEECH_PROMPT_REVISION

        ids = self._segments()
        planned = SimpleNamespace(
            text="Doctor Jones",
            plan={
                "prompt_revision": SPEECH_PROMPT_REVISION,
                "source_hash": self.handlers._optimization_text_hash("Dr. Jones"),
                "mode_requested": "guarded",
                "model": "fixture/model",
            },
            responses=[],
        )
        with (
            mock.patch(
                "pandrator.web.plans.speech_planning.plan_speech_text",
                return_value=planned,
            ) as plan,
            mock.patch.object(self.handlers, "_save_speech_plan_proposals", return_value=[]),
        ):
            first, _model = self._inline(ids, self._settings(**extra))
            second, _model = self._inline(ids, self._settings(**extra))
        self.assertEqual(["Doctor Jones"], first)
        self.assertEqual(["Doctor Jones"], second)
        self.assertEqual(1, plan.call_count)
        self.assertEqual("guarded", self._state(ids[0])["plan"]["mode_requested"])

    def test_missing_mode_uses_guarded_plan_and_reuses_result(self):
        self._assert_guarded_plan_reused({})

    def test_legacy_mode_uses_guarded_plan_and_reuses_result(self):
        self._assert_guarded_plan_reused({"speech_optimization_mode": "legacy"})

    def _reused_with_pronunciations(self, text, entries):
        """Optimise a text twice in the stored "legacy" mode; the second pass must not ask."""
        library = PronunciationLibrary(self.database)
        for source_form, phonetic in entries:
            library.create(
                {
                    "source_form": source_form,
                    "phonetic": phonetic,
                    "language": "en",
                    "status": "reviewed",
                    "scope": "session",
                    "session_id": self.session.id,
                }
            )
        settings = {
            "apply_reviewed_pronunciations": True,
            "speech_optimization_mode": "legacy",
        }
        known = [{"source_form": form, "phonetic": spoken} for form, spoken in entries]
        candidates, _known = detect_candidates(text, language="en", known_pronunciations=known)
        answer = ChatCompletionResult(
            content=json.dumps(
                {
                    "case_id": hashlib.sha256(f"en\0en\0{text}".encode()).hexdigest()[:16],
                    "decisions": [
                        {
                            "span_id": item["id"],
                            "action": "keep",
                            "spoken": None,
                            "confidence": "high",
                        }
                        for item in candidates
                    ],
                    "discoveries": [],
                    "prosody": [],
                }
            ),
            usage={},
            cost=0.0,
            cost_source="fixture",
        )
        ids = self._segments(text=text)
        with (
            mock.patch.object(
                self.handlers,
                "_with_database_llm_settings",
                side_effect=lambda values, stage, *, session_id=None: {
                    **self._hydrate(values, stage),
                    **settings,
                },
            ),
            mock.patch(
                "pandrator.web.plans.speech_planning.chat_completion_with_metadata",
                return_value=answer,
            ) as completion,
        ):
            first, _model = self._inline_texts(ids, text, settings)
            calls = completion.call_count
            second, _model = self._inline_texts(ids, text, settings)
        self.assertEqual(calls, completion.call_count)
        self.assertEqual(first, second)
        return first[0]

    def _inline_texts(self, ids, text, settings):
        return optimize_in_run(
            self.handlers,
            self.session.id,
            ids,
            [text] * len(ids),
            self._settings(**settings),
            threading.Event(),
            lambda *_: None,
        )

    def test_a_name_said_twice_is_reused_with_its_pronunciation(self):
        spoken = self._reused_with_pronunciations(
            "New York and New York City.",
            [("New York", "noo-york"), ("New York City", "noo-york sit-ee")],
        )
        self.assertNotIn("New York", spoken)

    def test_a_no_break_space_in_a_name_does_not_hide_its_pronunciation(self):
        spoken = self._reused_with_pronunciations(
            "We saw New\u00a0York.", [("New York", "noo-york")]
        )
        self.assertNotIn("New", spoken)

    def test_a_reused_wording_does_not_get_its_pronunciations_twice(self):
        spoken = self._reused_with_pronunciations(
            "We read about a reed.", [("read", "reed"), ("reed", "rid")]
        )
        self.assertEqual("We reed about a rid.", spoken)

    def test_inline_optimization_keeps_pause_settings_on_success(self):
        for mode in ("legacy", "guarded"):
            with self.subTest(mode=mode):
                ids = self._segments(2)
                plans = [
                    {"pause_kind": "paragraph", "silence_override_ms": 700, "old": "one"},
                    {"pause_kind": "clause", "old": "two"},
                ]
                with self.database.session() as session:
                    for segment_id, plan in zip(ids, plans, strict=True):
                        plan_blocks.block_by_id(session, segment_id).speech_plan_json = plan

                def optimize(texts, _settings, _llm, _model, _event, _progress, **callbacks):
                    revised = ["Doctor Jones" for _ in texts]
                    if callbacks.get("on_batch"):
                        callbacks["on_batch"](list(enumerate(revised)))
                    if callbacks.get("on_plan_batch"):
                        callbacks["on_plan_batch"](
                            [
                                (index, text, {"status": "valid"})
                                for index, text in enumerate(revised)
                            ]
                        )
                    return revised, OptimizationUsage()

                with mock.patch(
                    "pandrator.web.providers.tts_optimization.optimize_texts", side_effect=optimize
                ):
                    output, _model = self._inline(
                        ids, self._settings(speech_optimization_mode=mode)
                    )
                self.assertEqual(["Doctor Jones", "Doctor Jones"], output)
                states = [self._state(segment_id) for segment_id in ids]
                expected = [
                    {"pause_kind": "paragraph", "silence_override_ms": 700},
                    {"pause_kind": "clause"},
                ]
                for state, pause in zip(states, expected, strict=True):
                    for key, value in pause.items():
                        self.assertEqual(value, state["plan"].get(key))
                    self.assertNotIn("old", state["plan"])
                self.assertEqual(["optimized", "optimized"], [state["status"] for state in states])

    def test_failed_inline_optimization_restores_previous_speech_plan(self):
        for mode in ("legacy", "guarded"):
            with self.subTest(mode=mode):
                ids = self._segments(2)
                plans = [
                    {"pause_kind": "paragraph", "silence_override_ms": 700, "old": "one"},
                    {"pause_kind": "clause", "old": "two"},
                ]
                with self.database.session() as session:
                    for segment_id, plan in zip(ids, plans, strict=True):
                        block = plan_blocks.block_by_id(session, segment_id)
                        block.optimization_status = "optimized"
                        block.optimization_model = "prior/model"
                        block.speech_plan_json = plan
                previous = [self._state(segment_id) for segment_id in ids]
                with (
                    mock.patch(
                        "pandrator.web.providers.tts_optimization.optimize_texts",
                        side_effect=RuntimeError("provider down"),
                    ),
                    self.assertRaisesRegex(RuntimeError, "provider down"),
                ):
                    self._inline(ids, self._settings(speech_optimization_mode=mode))
                current = [self._state(segment_id) for segment_id in ids]
                self.assertEqual(["failed", "failed"], [state["status"] for state in current])
                self.assertEqual(
                    [state["plan"] for state in previous],
                    [state["plan"] for state in current],
                )

    def test_partial_inline_failure_retains_completed_usage(self):
        ids = self._segments(2)

        def fail_second(_texts, *_args, **callbacks):
            if callbacks.get("on_unit_completed"):
                callbacks["on_unit_completed"](
                    "unit0",
                    {
                        "cost": 0.02,
                        "response_count": 1,
                        "usage": {"prompt_tokens": 8, "completion_tokens": 5},
                        "cost_sources": ["fixture"],
                    },
                )
            callbacks["on_plan_batch"]([(0, "Doctor Jones", {"version": 1})])
            raise RuntimeError("second batch failed")

        with (
            mock.patch(
                "pandrator.web.providers.tts_optimization.optimize_texts", side_effect=fail_second
            ),
            self.assertRaisesRegex(RuntimeError, "second batch failed"),
        ):
            self._inline(
                ids,
                self._settings(
                    speech_optimization_mode="guarded",
                    speech_plan_save_proposals=False,
                ),
            )
        self.assertEqual("optimized", self._state(ids[0])["status"])
        self.assertEqual("Doctor Jones", self._state(ids[0])["text"])
        self.assertEqual("failed", self._state(ids[1])["status"])
        usage = self._usage()
        self.assertEqual(1, len(usage))
        self._assert_usage(usage[0])

    def test_structured_plan_failure_does_not_publish_plain_result(self):
        ids = self._segments()
        previous = self._state(ids[0])

        def plain_then_plan(texts, *_args, **callbacks):
            callbacks["on_plan_batch"]([(0, "Doctor Jones", {})])
            return list(texts), OptimizationUsage()

        with (
            mock.patch(
                "pandrator.web.providers.tts_optimization.optimize_texts",
                side_effect=plain_then_plan,
            ),
            mock.patch.object(
                self.handlers,
                "_save_speech_plan_proposals",
                side_effect=RuntimeError("plan persistence failed"),
            ),
            self.assertRaisesRegex(RuntimeError, "plan persistence failed"),
        ):
            self._inline(ids, self._settings(speech_optimization_mode="guarded"))
        current = self._state(ids[0])
        self.assertEqual("failed", current["status"])
        self.assertEqual(previous["text"], current["text"])
        self.assertEqual(previous["source_hash"], current["source_hash"])

    def test_annotation_only_records_usage_with_artifact_lineage(self):
        source, _path = self._source("annotation.txt", "Dr. Jones", "text")

        def annotate(_database, _session_id, _texts, *, on_usage, **_kwargs):
            on_usage(self._response())
            return ["<speech>Dr. Jones</speech>"]

        with (
            mock.patch(
                "pandrator.web.plans.speech_structure_analysis.annotate_speech_units",
                side_effect=annotate,
            ),
            mock.patch(
                "pandrator.web.providers.tts_optimization.optimize_texts",
                side_effect=AssertionError("Annotation-only must not rewrite"),
            ) as optimizer,
        ):
            result = self._standalone(
                source,
                self._settings(
                    speech_optimization_mode="legacy",
                    llm_tts_annotation_only=True,
                    llm_tts_annotation_mode="dialogue",
                ),
            )
        optimizer.assert_not_called()
        _artifact, path = self.artifacts.resolve(result["artifact_id"])
        self.assertEqual("Dr. Jones", path.read_text(encoding="utf-8"))
        self.assertAlmostEqual(0.02, result["cost"])
        self.assertEqual(8, result["usage"]["input_tokens"])
        self.assertEqual(5, result["usage"]["output_tokens"])
        usage = self._usage()
        self.assertEqual(1, len(usage))
        self._assert_usage(usage[0])
        self.assertEqual(result["agent_run_id"], usage[0].agent_run_id)
        self.assertEqual(result["artifact_id"], usage[0].artifact_id)

    def test_scalar_json_normalizes_display_and_spoken_fields(self):
        original = json.dumps(["Dr. Jones"])
        source, source_path = self._source("scalar.json", original, "json")
        with mock.patch(
            "pandrator.web.providers.tts_optimization.optimize_texts",
            return_value=(["Doctor Jones"], OptimizationUsage()),
        ):
            result = self._standalone(source, self._settings(speech_optimization_mode="legacy"))
        _artifact, path = self.artifacts.resolve(result["artifact_id"])
        self.assertEqual(
            [
                {
                    "text": "Dr. Jones",
                    "source_text": "Dr. Jones",
                    "tts_optimized_sentence": "Doctor Jones",
                }
            ],
            json.loads(path.read_text(encoding="utf-8")),
        )
        self.assertEqual(original, source_path.read_text(encoding="utf-8"))

    # A block's pauses are not part of an optimization plan: a pass that rewrites the
    # plan keeps them.
    BLOCK_END = {
        "silence_override_ms": 900,
        "silence_before_override_ms": 250,
        "pause_kind": "paragraph",
    }

    def _set_plan(self, segment_id, plan):
        with self.database.session() as session:
            plan_blocks.block_by_id(session, segment_id).speech_plan_json = dict(plan)

    def _add_to_plan(self, segment_id, **keys):
        with self.database.session() as session:
            block = plan_blocks.block_by_id(session, segment_id)
            block.speech_plan_json = {**(block.speech_plan_json or {}), **keys}

    def test_a_re_optimized_block_keeps_its_pauses_in_structured_mode(self):
        ids = self._segments()
        previous = {**self.BLOCK_END, "pause_kind": "sentence", "source_hash": "old", "model": "x"}
        self._set_plan(ids[0], previous)

        def plan(texts, *_args, **callbacks):
            callbacks["on_plan_batch"](
                [(0, "Doctor Jones", {"version": 1, "status": "planned", "source_hash": "new"})]
            )
            return list(texts), OptimizationUsage()

        with (
            mock.patch("pandrator.web.providers.tts_optimization.optimize_texts", side_effect=plan),
            mock.patch.object(self.handlers, "_save_speech_plan_proposals", return_value=[]),
        ):
            self._inline(ids, self._settings(speech_optimization_mode="guarded"))
        state = self._state(ids[0])
        self.assertEqual("optimized", state["status"])
        self.assertEqual("new", state["plan"]["source_hash"])
        self.assertEqual(
            {key: state["plan"].get(key) for key in self.BLOCK_END},
            {**self.BLOCK_END, "pause_kind": "sentence"},
        )
        self.assertNotIn("model", state["plan"])

    def test_a_pause_set_during_a_pass_survives_its_write(self):
        ids = self._segments()
        self._set_plan(ids[0], {"pause_kind": "paragraph"})

        def plan_after_a_pause(texts, *_args, **callbacks):
            # The pass read its copy of the block at its start; a pause set now is newer.
            self._add_to_plan(ids[0], silence_override_ms=1200)
            callbacks["on_plan_batch"]([(0, "Doctor Jones", {"version": 1})])
            return list(texts), OptimizationUsage()

        with (
            mock.patch(
                "pandrator.web.providers.tts_optimization.optimize_texts",
                side_effect=plan_after_a_pause,
            ),
            mock.patch.object(self.handlers, "_save_speech_plan_proposals", return_value=[]),
        ):
            self._inline(ids, self._settings(speech_optimization_mode="guarded"))
        plan = self._state(ids[0])["plan"]
        self.assertEqual(
            {"pause_kind": "paragraph", "silence_override_ms": 1200},
            {key: plan[key] for key in ("pause_kind", "silence_override_ms")},
        )
        self.assertEqual(1, plan["version"])

    def test_a_pause_set_during_a_failed_or_cancelled_pass_survives(self):
        ids = self._segments()
        self._set_plan(ids[0], {"prior": "retained", "pause_kind": "paragraph"})

        def fails(texts, *_args, **_callbacks):
            self._add_to_plan(ids[0], silence_override_ms=1200)
            raise RuntimeError("the pass failed")

        with (
            mock.patch(
                "pandrator.web.providers.tts_optimization.optimize_texts", side_effect=fails
            ),
            self.assertRaisesRegex(RuntimeError, "the pass failed"),
        ):
            self._inline(ids, self._settings(speech_optimization_mode="guarded"))
        state = self._state(ids[0])
        # A pass that ends early gives the block back its plan from before, with the pause
        # set meanwhile.
        self.assertEqual("failed", state["status"])
        self.assertEqual(
            {"prior": "retained", "pause_kind": "paragraph", "silence_override_ms": 1200},
            state["plan"],
        )

        self._set_plan(ids[0], {"prior": "retained", "pause_kind": "paragraph"})

        def cancelled(texts, _settings, _llm, _model, event, _progress, **_callbacks):
            self._add_to_plan(ids[0], silence_override_ms=1200, pause_kind="sentence")
            event.set()
            return list(texts), OptimizationUsage()

        with mock.patch(
            "pandrator.web.providers.tts_optimization.optimize_texts", side_effect=cancelled
        ):
            self._inline(ids, self._settings(speech_optimization_mode="guarded"))
        self.assertEqual(
            {"prior": "retained", "pause_kind": "sentence", "silence_override_ms": 1200},
            self._state(ids[0])["plan"],
        )

    def test_inline_refusal_stops_the_job_with_the_provider_message(self):
        ids = self._segments(5)
        calls = []

        def refused(**_kwargs):
            calls.append(1)
            raise llm_handler.LLMRequestError(
                "AuthenticationError: invalid API key", status_code=401
            )

        with (
            mock.patch(
                "pandrator.web.plans.speech_planning.chat_completion_with_metadata",
                side_effect=refused,
            ),
            self.assertRaisesRegex(llm_handler.LLMRequestError, "invalid API key"),
        ):
            self._inline(ids, self._settings(speech_optimization_mode="guarded"))
        self.assertEqual(1, len(calls))

    def test_inline_rate_limit_is_named_without_a_safe_fallback(self):
        ids = self._segments(2)
        calls = []

        def limited(**_kwargs):
            calls.append(1)
            raise llm_handler.LLMRequestError("insufficient quota", status_code=429)

        with (
            mock.patch(
                "pandrator.web.plans.speech_planning.chat_completion_with_metadata",
                side_effect=limited,
            ),
            self.assertRaisesRegex(llm_handler.LLMRequestError, "insufficient quota"),
        ):
            self._inline(ids, self._settings(speech_optimization_mode="guarded"))
        self.assertEqual(1, len(calls))

    def test_inline_submits_only_as_many_batches_as_workers_on_failure(self):
        ids = self._segments(10)
        calls = []

        def refused(**_kwargs):
            calls.append(1)
            raise llm_handler.LLMRequestError("AuthenticationError: bad key")

        hydrated = {
            **self._hydrate({}, "tts_optimization"),
            "speech_optimization_mode": "guarded",
            "llm_concurrent_calls": 3,
            "llm_tts_batch_size": 1,
        }
        with (
            mock.patch.object(self.handlers, "_with_database_llm_settings", return_value=hydrated),
            mock.patch(
                "pandrator.web.plans.speech_planning.chat_completion_with_metadata",
                side_effect=refused,
            ),
            self.assertRaises(llm_handler.LLMRequestError),
        ):
            self._inline(ids, self._settings(speech_optimization_mode="guarded"))
        # A quick refusal stops a batch that has not begun yet.
        self.assertIn(len(calls), (1, 2, 3))

    def test_safe_fallback_expected_is_counted_before_and_at_the_end_of_the_job(self):
        _revision, ids = self.handlers._store_generation_plan(
            self.session.id,
            [{"text": "Hello there.", "language": "en"}],
            settings={},
        )
        settings = self._settings(
            speech_optimization_mode="guarded",
            speech_plan_structured_max_attempts=1,
        )

        def invalid(**_kwargs):
            return ChatCompletionResult(content="not a plan")

        progress_messages: list[str] = []
        with mock.patch(
            "pandrator.web.plans.speech_planning.chat_completion_with_metadata",
            side_effect=invalid,
        ):
            optimize_in_run(
                self.handlers,
                self.session.id,
                ids,
                ["Hello there."],
                settings,
                threading.Event(),
                lambda _value, detail=None: progress_messages.append(str(detail)),
            )
        state = self._state(ids[0])
        self.assertEqual("safe_fallback", state["plan"]["status"])
        self.assertEqual("optimized", state["status"])
        self.assertIn(
            "1 passage keeps its own words: the model's answer for it could not be used",
            progress_messages[-1],
        )

        calls = []

        def valid(*, messages, **_kwargs):
            calls.append(1)
            payload = json.loads(
                messages[-1]["content"].split("Plan this single speech sentence:\n", 1)[1]
            )
            return ChatCompletionResult(
                content=json.dumps(
                    {
                        "case_id": payload["case_id"],
                        "decisions": [],
                        "discoveries": [],
                        "prosody": [],
                    }
                )
            )

        progress_messages.clear()
        with mock.patch(
            "pandrator.web.plans.speech_planning.chat_completion_with_metadata",
            side_effect=valid,
        ):
            output, _model = optimize_in_run(
                self.handlers,
                self.session.id,
                ids,
                ["Hello there."],
                settings,
                threading.Event(),
                lambda _value, detail=None: progress_messages.append(str(detail)),
            )
        self.assertEqual(["Hello there."], output)
        self.assertEqual(1, len(calls))
        state = self._state(ids[0])
        self.assertEqual("valid", state["plan"]["status"])
        self.assertTrue(
            any(
                "Planning 1 passage again that the model could not plan before" in item
                for item in progress_messages
            )
        )


if __name__ == "__main__":
    unittest.main()
