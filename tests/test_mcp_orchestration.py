import unittest
from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import Mock, patch

from pydantic import ValidationError

from pandrator_mcp.clients.application import ApplicationClient
from pandrator_mcp.errors import PandratorMcpError
from pandrator_mcp.schemas import (
    CreateDispatchRunInput,
    CreateSpeechOptimizationDispatchRunInput,
    DescribeParametersInput,
    GetWorkInput,
    PlanWorkflowInput,
)
from pandrator_mcp.tools.inventory import describe_parameters
from pandrator_mcp.tools.work import get_work
from pandrator_mcp.tools.workflow import plan_workflow


class _Application:
    def __init__(self, work_states=None, workflow_kind="voiceover"):
        self.workflow_kind = workflow_kind
        self.calls = []
        self.work_states = list(work_states or [])
        self.settings = {
            "correction": {"effective": {}},
            "translation": {"effective": {}},
            "text": {"effective": {}},
            "tts": {"effective": {}},
        }

    def get_session(self, session_id):
        self.calls.append(("session", session_id))
        return {
            "id": session_id,
            "name": "Course",
            "workflow_kind": self.workflow_kind,
            "revision": 4,
            "status": "ready",
            "source_language": "en",
            "target_language": "pl",
            "credential": "must not leak",
        }

    def get_workflow(self, session_id, *, summary=False):
        self.calls.append(("workflow", session_id))
        return {
            "revision": 4,
            "stages": [
                {"key": "translate", "status": "ready", "secret": "private"},
                {"key": "generate_audio", "status": "unavailable"},
            ],
        }

    def get_session_settings(self, session_id, section):
        self.calls.append(("settings", session_id, section))
        return self.settings.get(section, {"effective": {}})

    def get_work(self, work_id):
        self.calls.append(("work", work_id))
        if self.work_states:
            state = self.work_states.pop(0)
        else:
            state = "running"
        return {"id": work_id, "state": state, "poll_after_ms": 12_000}

    def get_work_events(self, work_id, *, after, limit, newest):
        assert newest
        assert after == 0
        self.calls.append(("events", work_id, limit))
        return {"items": []}


class _Manager:
    def __init__(self, states):
        self.states = list(states)
        self.calls = []

    def operation(self, operation_id):
        self.calls.append(("operation", operation_id))
        state = self.states.pop(0) if self.states else "running"
        return {"id": operation_id, "kind": "install", "state": state}

    def operation_tasks(self, operation_id):
        self.calls.append(("tasks", operation_id))
        return {"items": []}


def _planned_export_overrides(**fields):
    application = _Application()
    application.create_workflow_plan = Mock(return_value={"plan_id": "p", "plan_digest": "d"})
    runtime = SimpleNamespace(require_application=lambda: application)
    plan_workflow(
        runtime,
        PlanWorkflowInput(session_id="session-1", target_stage="export", **fields),
    )
    return application.create_workflow_plan.call_args.kwargs["overrides"]


class OrchestrationSchemaTests(unittest.TestCase):
    def test_planner_guards_and_canonicalizes_inputs(self):
        configured = PlanWorkflowInput(
            session_id="session-1",
            passive_stages=("speech_optimization", "translation", "correction"),
        )
        self.assertEqual(
            ("correction", "translation", "speech_optimization"),
            configured.passive_stages,
        )
        self.assertIsNone(configured.subtitle_text_source)
        for kwargs in (
            {"target_stage": "export", "subtitle_text_source": "history"},
            {"passive_stages": ("translation", "translation")},
            {"overrides": {"tts": {"api_key": "secret"}}},
            {"audio_mode": "mixed"},
            {"generation_run_id": "run-1"},
            {"current_recordings": True},
            {"target_stage": "export", "generation_run_id": "run-1", "current_recordings": True},
            {"target_stage": "translate", "passive_stages": ("translation",)},
            {
                "target_stage": "export",
                "generation_run_id": "run-1",
                "passive_stages": ("translation",),
            },
            {
                "target_stage": "export",
                "current_recordings": True,
                "passive_stages": ("translation",),
            },
        ):
            with self.subTest(**kwargs), self.assertRaises(ValidationError):
                PlanWorkflowInput(session_id="session-1", **kwargs)

    def test_parameter_discovery_requires_a_filter(self):
        with self.assertRaises(ValidationError):
            DescribeParametersInput()
        with self.assertRaises(ValidationError):
            DescribeParametersInput(names=("  ",))
        filtered = DescribeParametersInput(sections=("tts",), names=("voice",))
        self.assertEqual(("tts",), filtered.sections)


class OrchestrationToolTests(unittest.TestCase):
    def test_speech_context_and_timing_overrides_are_resolved_and_validated(self):
        application = _Application()
        runtime = SimpleNamespace(require_application=lambda: application)
        arguments = PlanWorkflowInput(
            session_id="session-1",
            passive_stages=("speech_optimization",),
            overrides={
                "text": {
                    "context_before": 0,
                    "context_after": 0,
                    "include_timing": False,
                    "char_limit": 30_000,
                }
            },
        )
        planned = plan_workflow(runtime, arguments)
        packet = planned.result["phases"][0]["create_arguments"]
        self.assertEqual(0, packet["context_before"])
        self.assertEqual(0, packet["context_after"])
        self.assertFalse(packet["include_timing"])
        self.assertEqual(30_000, packet["char_limit"])
        default = plan_workflow(runtime, arguments.model_copy(update={"overrides": {}})).result[
            "phases"
        ][0]["create_arguments"]
        self.assertEqual((4, 2), (default["context_before"], default["context_after"]))
        self.assertTrue(default["include_timing"])
        self.assertNotEqual(default["idempotency_key"], packet["idempotency_key"])
        with self.assertRaises(PandratorMcpError) as caught:
            plan_workflow(
                runtime,
                arguments.model_copy(update={"overrides": {"text": {"context_before": 21}}}),
            )
        self.assertEqual("validation_error", caught.exception.code)

    def test_planner_is_live_read_only_and_merges_typed_export_options(self):
        application = _Application()
        runtime = SimpleNamespace(require_application=lambda: application)
        arguments = PlanWorkflowInput(
            session_id="session-1",
            target_stage="export",
            passive_stages=("translation", "correction"),
            overrides={"output": {"custom": "kept"}},
            subtitle_mode="burned",
            subtitle_text_source="generation_run",
            audio_mode="preserve",
        )
        outcome = plan_workflow(runtime, arguments)
        self.assertEqual(
            ["correction", "translation", "export"],
            outcome.result["phase_order"],
        )
        self.assertEqual("pandrator_create_dispatch_run", outcome.next_actions[0].tool)
        self.assertEqual("correction", outcome.next_actions[0].arguments["kind"])
        final = outcome.result["phases"][2]
        self.assertEqual("pandrator_plan_workflow", final["tool"])
        self.assertEqual("export", final["stage"])
        self.assertEqual("export", final["arguments"]["target_stage"])
        self.assertFalse(final["monitor_arguments"]["include_events"])
        self.assertEqual(
            {
                "custom": "kept",
                "audio_mode": "preserve",
                "subtitle_mode": "burned",
                "subtitle_text_source": "generation_run",
            },
            final["arguments"]["overrides"]["output"],
        )
        self.assertNotIn(("plan", "session-1"), application.calls)
        self.assertIn("not an immutable execution snapshot", outcome.result["immutability"])

    def test_an_export_of_new_speech_after_passive_stages_is_refused_up_front(self):
        def plan(application, **fields):
            return plan_workflow(
                SimpleNamespace(require_application=lambda: application),
                PlanWorkflowInput(session_id="session-1", **{"target_stage": "export", **fields}),
            )

        refused = (
            ("voiceover", {"passive_stages": ("translation",), "audio_mode": "dubbing_only"}, None),
            (
                "voiceover",
                {"passive_stages": ("correction",), "audio_mode": "mixed", "export_mode": "audio"},
                None,
            ),
            # No audio mode given: the project's saved one decides.
            ("voiceover", {"passive_stages": ("translation",)}, "dubbed"),
            (
                "audiobook",
                {"passive_stages": ("speech_optimization",), "export_mode": "audio"},
                None,
            ),
            # Flat override keys win over the saved mode, the output section
            # and the typed arguments, as in the application's plan.
            (
                "voiceover",
                {"passive_stages": ("translation",), "overrides": {"audio_mode": "mixed"}},
                "preserve",
            ),
            (
                "voiceover",
                {
                    "passive_stages": ("translation",),
                    "audio_mode": "dubbing_only",
                    "export_mode": "subtitles",
                    "overrides": {"export_mode": "audio"},
                },
                None,
            ),
            # A nested audio section is flattened after the output section.
            (
                "voiceover",
                {
                    "passive_stages": ("translation",),
                    "audio_mode": "preserve",
                    "overrides": {"audio": {"audio_mode": "mixed"}},
                },
                None,
            ),
        )
        for workflow_kind, fields, saved_audio_mode in refused:
            with self.subTest(workflow_kind=workflow_kind, fields=fields):
                application = _Application(workflow_kind=workflow_kind)
                application.settings["output"] = {"effective": {"audio_mode": saved_audio_mode}}
                with self.assertRaises(PandratorMcpError) as captured:
                    plan(application, **fields)
                self.assertEqual("validation_error", captured.exception.code)
                self.assertEqual("export_excludes_generation", captured.exception.details["reason"])
                self.assertIn("generation_run_id", str(captured.exception))
                # Refused before any passive stage's packet was resolved.
                self.assertFalse(
                    [
                        call
                        for call in application.calls
                        if call[0] == "settings" and call[2] != "output"
                    ]
                )

        allowed = (
            ("voiceover", {"passive_stages": ("translation",), "audio_mode": "preserve"}, None),
            ("voiceover", {"passive_stages": ("translation",)}, "source"),
            ("voiceover", {"passive_stages": ("translation",)}, None),
            (
                "voiceover",
                {
                    "passive_stages": ("translation",),
                    "overrides": {"output": {"audio_mode": "dubbing_only"}},
                    "target_stage": "generate_audio",
                },
                None,
            ),
            (
                "voiceover",
                {
                    "passive_stages": ("translation",),
                    "audio_mode": "dubbing_only",
                    "export_mode": "subtitles",
                },
                None,
            ),
            (
                "voiceover",
                {"passive_stages": ("translation",), "overrides": {"audio_mode": "preserve"}},
                "mixed",
            ),
            (
                "voiceover",
                {
                    "passive_stages": ("translation",),
                    "audio_mode": "dubbing_only",
                    "overrides": {"audio_mode": "preserve"},
                },
                None,
            ),
            (
                "voiceover",
                {
                    "passive_stages": ("translation",),
                    "audio_mode": "mixed",
                    "overrides": {"audio": {"audio_mode": "preserve"}},
                },
                None,
            ),
            # An explicit blank mode is the application's to refuse, not a
            # reason to read the saved one.
            (
                "voiceover",
                {"passive_stages": ("translation",), "overrides": {"output": {"audio_mode": ""}}},
                "mixed",
            ),
        )
        for workflow_kind, fields, saved_audio_mode in allowed:
            with self.subTest(workflow_kind=workflow_kind, fields=fields, saved=saved_audio_mode):
                application = _Application(workflow_kind=workflow_kind)
                application.settings["output"] = {"effective": {"audio_mode": saved_audio_mode}}
                outcome = plan(application, **fields)
                self.assertEqual(
                    fields.get("target_stage", "export"),
                    outcome.result["phases"][len(fields["passive_stages"])]["stage"],
                )

    def test_the_export_rule_matches_the_application(self):
        from itertools import product

        from pandrator.web.subtitles.export_contract import export_uses_generated_audio
        from pandrator_mcp.tools.workflow import _export_uses_generated_audio

        for workflow_kind, export_mode, audio_mode, run_id in product(
            ("audiobook", "voiceover", "media_edit", "subtitles"),
            ("media", "audio", "subtitles", "text", "video_book", None),
            ("preserve", "source", "mixed", "dubbing_only", "dubbed", "", None),
            (None, "run-1"),
        ):
            settings = {
                "export_mode": export_mode,
                "audio_mode": audio_mode,
                "generation_run_id": run_id,
            }
            with self.subTest(**settings, workflow_kind=workflow_kind):
                try:
                    expected = export_uses_generated_audio(
                        workflow_kind=workflow_kind, settings=settings
                    )
                except ValueError:
                    # The application rejects these settings itself; the
                    # orchestrator leaves them to it.
                    expected = False
                self.assertEqual(expected, _export_uses_generated_audio(workflow_kind, settings))

    def test_omitted_audio_mode_is_not_forwarded_to_the_export_plan(self):
        self.assertNotIn("output", _planned_export_overrides())
        for audio_mode in ("mixed", "dubbing_only"):
            # Without passive stages the refusal of new speech is the application's.
            supplied = _planned_export_overrides(audio_mode=audio_mode)
            self.assertEqual({"audio_mode": audio_mode}, supplied["output"])
        self.assertIsNone(
            PlanWorkflowInput(session_id="session-1", target_stage="export").audio_mode
        )

    def test_omitted_typed_selector_preserves_override_and_explicit_auto_wins(self):
        overrides = {"output": {"subtitle_selection": "source"}}
        output = _planned_export_overrides(overrides=overrides)["output"]
        self.assertEqual("source", output["subtitle_selection"])
        output = _planned_export_overrides(overrides=overrides, subtitle_selection="auto")["output"]
        self.assertEqual("auto", output["subtitle_selection"])
        self.assertEqual("source", overrides["output"]["subtitle_selection"])

    def test_passive_packets_inherit_effective_settings_and_explicit_overrides(self):
        application = _Application()
        application.settings.update(
            {
                "correction": {
                    "effective": {
                        "instructions": "persisted correction",
                        "correction_style": "faithful",
                        "char_limit": 4_000,
                        "max_segments_per_batch": 12,
                        "context_before": 5,
                    }
                },
                "translation": {
                    "effective": {
                        "source_language": "de",
                        "target_language": "fr",
                        "instructions": "persisted translation",
                        "glossary_enabled": True,
                        "glossary": {"Hello": "Bonjour"},
                    }
                },
                "text": {
                    "effective": {
                        "combined_prompt": "persisted prompt",
                        "llm_tts_document_batch_size": 0,
                    }
                },
                "tts": {"effective": {"language": "pl", "service": "Kokoro"}},
            }
        )
        runtime = SimpleNamespace(require_application=lambda: application)
        outcome = plan_workflow(
            runtime,
            PlanWorkflowInput(
                session_id="session-1",
                passive_stages=("speech_optimization", "translation", "correction"),
                overrides={
                    "correction": {"char_limit": 5_000, "source_artifact_id": "a1"},
                    "translation": {
                        "instructions": "explicit translation",
                        "glossary": [{"term": "World", "translation": "Monde"}],
                    },
                    "text": {"combined_prompt": "explicit speech", "ignored": True},
                    "tts": {"language": "en", "service": "XTTS"},
                },
            ),
        )
        phases = {phase["stage"]: phase for phase in outcome.result["phases"]}
        correction = phases["correction"]["create_arguments"]
        self.assertEqual(5_000, correction["char_limit"])
        self.assertEqual("faithful", correction["correction_style"])
        self.assertEqual("a1", correction["source_artifact_id"])
        self.assertIsNone(correction["target_language"])
        self.assertEqual({}, correction["glossary"])
        translation = phases["translation"]["create_arguments"]
        self.assertEqual("de", translation["source_language"])
        self.assertEqual("fr", translation["target_language"])
        self.assertEqual({"World": "Monde"}, translation["glossary"])
        self.assertNotIn("correction_style", translation)
        speech = phases["speech_optimization"]["create_arguments"]
        self.assertEqual("", speech["instructions"])
        self.assertEqual("en", speech["voice_language"])
        self.assertEqual("XTTS", speech["tts_service"])
        self.assertEqual(1, speech["max_units_per_batch"])
        self.assertIsNone(speech["language"])
        self.assertNotIn("ignored", speech)
        self.assertTrue(set(correction) <= set(CreateDispatchRunInput.model_fields))
        self.assertTrue(set(speech) <= set(CreateSpeechOptimizationDispatchRunInput.model_fields))

    def test_parallel_delegation_and_shared_capsule_flow_into_every_passive_stage(self):
        application = _Application()
        runtime = SimpleNamespace(require_application=lambda: application)
        outcome = plan_workflow(
            runtime,
            PlanWorkflowInput(
                session_id="session-1",
                passive_stages=("translation", "speech_optimization"),
                execution_mode="parallel",
                max_parallel_batches=3,
                context_capsule={
                    "overview": "A course narrated by Alice.",
                    "entities": {"Alice": "narrator"},
                    "style_rules": ["Keep headings concise."],
                },
            ),
        )

        for phase in outcome.result["phases"][:2]:
            arguments = phase["create_arguments"]
            self.assertEqual("parallel", arguments["execution_mode"])
            self.assertEqual(3, arguments["max_parallel_batches"])
            self.assertEqual("narrator", arguments["context_capsule"]["entities"]["Alice"])

    def test_what_was_asked_of_the_plan_holds_after_the_passive_work(self):
        runtime = SimpleNamespace(require_application=lambda: _Application())

        def final(**fields):
            arguments = PlanWorkflowInput(
                session_id="session-1",
                target_stage="export",
                passive_stages=("translation",),
                **fields,
            )
            return plan_workflow(runtime, arguments).result["phases"][-1]["arguments"]

        asked = {"rerun_stages": ["transcribe"], "view": "full"}
        self.assertEqual(asked, {key: final(**asked).get(key) for key in asked})
        self.assertFalse({"continuation", "reuse_stages", "rerun_stages", "view"} & set(final()))
        PlanWorkflowInput(**final(**asked))

    def test_planner_rejects_workflow_incompatible_passive_and_final_stages(self):
        application = _Application()
        runtime = SimpleNamespace(require_application=lambda: application)
        original = application.get_session

        application.get_session = lambda session_id: {
            **original(session_id),
            "workflow_kind": "audiobook",
        }
        with self.assertRaises(PandratorMcpError):
            plan_workflow(
                runtime,
                PlanWorkflowInput(
                    session_id="session-1",
                    passive_stages=("translation",),
                ),
            )

        application.get_session = lambda session_id: {
            **original(session_id),
            "workflow_kind": "subtitles",
        }
        with self.assertRaises(PandratorMcpError):
            plan_workflow(
                runtime,
                PlanWorkflowInput(
                    session_id="session-1",
                    target_stage="generate_audio",
                    passive_stages=("translation",),
                ),
            )

    def test_translation_glossary_safe_normalization_and_gate(self):
        application = _Application()
        application.settings["translation"] = {
            "effective": {
                "glossary_enabled": False,
                "glossary": {"Persisted": "No"},
            }
        }
        runtime = SimpleNamespace(require_application=lambda: application)
        for value, expected in (
            ({" A ": " B "}, {"A": "B"}),
            ([{"source": "C", "value": "D"}], {"C": "D"}),
            ('{"E": "F"}', {"E": "F"}),
            ("G=H\ninvalid", {"G": "H"}),
        ):
            application.settings["translation"]["effective"]["glossary_enabled"] = False
            outcome = plan_workflow(
                runtime,
                PlanWorkflowInput(
                    session_id="session-1",
                    passive_stages=("translation",),
                    overrides={"translation": {"glossary": value}},
                ),
            )
            self.assertEqual(expected, outcome.result["phases"][0]["create_arguments"]["glossary"])
        application.settings["translation"]["effective"]["glossary_enabled"] = True
        application.settings["translation"]["effective"]["glossary"] = {"Persisted": "Yes"}
        outcome = plan_workflow(
            runtime,
            PlanWorkflowInput(
                session_id="session-1",
                passive_stages=("translation",),
            ),
        )
        self.assertEqual(
            {"Persisted": "Yes"},
            outcome.result["phases"][0]["create_arguments"]["glossary"],
        )

    def test_retry_identity_is_stable_and_tracks_live_inputs(self):
        application = _Application()
        runtime = SimpleNamespace(require_application=lambda: application)

        def make(override=None):
            return plan_workflow(
                runtime,
                PlanWorkflowInput(
                    session_id="session-1",
                    passive_stages=("correction",),
                    overrides={"correction": override or {}},
                ),
            ).result["phases"][0]["create_arguments"]["idempotency_key"]

        first = make()
        self.assertEqual(first, make())
        self.assertNotEqual(first, make(override={"char_limit": 1234}))
        application.settings["correction"]["effective"]["char_limit"] = 1235
        self.assertNotEqual(first, make())
        application.get_workflow = lambda session_id, *, summary=False: {
            "revision": 5,
            "stages": [],
        }
        self.assertNotEqual(first, make())

    def test_stage_projection_excludes_secret_and_path_metadata(self):
        application = _Application()
        application.get_workflow = lambda session_id, *, summary=False: {
            "revision": 4,
            "stages": [
                {
                    "key": "translate",
                    "status": "ready",
                    "included": True,
                    "job_id": "job-1",
                    "selected_artifact_id": "art-1",
                    "selection_revision": 2,
                    "provider_api_key": "secret",
                    "path": "/private/file",
                    "artifact": {
                        "id": "art-1",
                        "role": "translation",
                        "state": "current",
                        "content_hash": "hash",
                        "path": "/private/file",
                        "metadata": {"token": "secret"},
                    },
                }
            ],
        }
        runtime = SimpleNamespace(require_application=lambda: application)
        result = plan_workflow(
            runtime,
            PlanWorkflowInput(
                session_id="session-1",
                passive_stages=("correction",),
            ),
        ).result["current_stage_statuses"][0]
        self.assertEqual(
            {
                "stage": "translate",
                "key": "translate",
                "status": "ready",
                "included": True,
                "job_id": "job-1",
                "selected_artifact_id": "art-1",
                "selection_revision": 2,
                "artifact": {
                    "id": "art-1",
                    "role": "translation",
                    "state": "current",
                    "content_hash": "hash",
                },
            },
            result,
        )

    def test_describe_parameters_passes_only_typed_filters(self):
        application = SimpleNamespace(
            describe_parameters=lambda **kwargs: {"schema_version": "1", **kwargs}
        )
        runtime = SimpleNamespace(require_application=lambda: application)
        result = describe_parameters(
            runtime,
            DescribeParametersInput(
                sections=("tts",),
                names=("voice",),
                workflow_kind="voiceover",
                query="speech",
                limit=7,
            ),
        )
        self.assertEqual(("tts",), result["sections"])
        self.assertEqual("voiceover", result["workflow_kind"])
        self.assertEqual(7, result["limit"])

    def test_application_parameter_client_repeats_section_and_name_filters(self):
        client = object.__new__(ApplicationClient)
        request = Mock(return_value={"schema_version": "1", "items": []})
        client._request_json = request
        client.describe_parameters(
            sections=("tts", "audio"),
            names=("voice", "speed"),
            workflow_kind="voiceover",
            query="speech",
            limit=9,
        )
        request.assert_called_once_with(
            "/api/v1/parameter-definitions",
            parameters=[
                ("section", "tts"),
                ("section", "audio"),
                ("name", "voice"),
                ("name", "speed"),
                ("workflow_kind", "voiceover"),
                ("query", "speech"),
                ("limit", 9),
            ],
        )


class WaitForWorkTests(unittest.TestCase):
    def test_immediate_terminal_wait_has_no_sleep_or_next_action(self):
        class Clock:
            def monotonic(self):
                return 12.0

            def sleep(self, seconds):
                raise AssertionError("terminal work must not sleep")

        application = _Application(["succeeded"])
        runtime = SimpleNamespace(require_application=lambda: application)
        with (
            patch(
                "pandrator_mcp.tools.work.time.monotonic",
                side_effect=Clock().monotonic,
            ),
            patch("pandrator_mcp.tools.work.time.sleep", side_effect=Clock().sleep),
        ):
            outcome = get_work(
                runtime,
                GetWorkInput(work_id="job-1", wait_seconds=5),
            )
        self.assertFalse(outcome.result["timed_out"])
        self.assertFalse(outcome.next_actions)

    def test_transition_timeout_clamping_and_events(self):
        class Clock:
            now = 0.0
            sleeps: ClassVar[list[float]] = []

            def __init__(self):
                self.now = 0.0
                self.sleeps = []

            def monotonic(self):
                return self.now

            def sleep(self, seconds):
                self.sleeps.append(seconds)
                self.now += seconds

        clock = Clock()
        application = _Application(["running", "succeeded"])
        runtime = SimpleNamespace(require_application=lambda: application)
        with (
            patch("pandrator_mcp.tools.work.time.monotonic", side_effect=clock.monotonic),
            patch("pandrator_mcp.tools.work.time.sleep", side_effect=clock.sleep),
        ):
            completed = get_work(
                runtime,
                GetWorkInput(work_id="job-1", wait_seconds=5, include_events=True),
            )
        self.assertFalse(completed.result["timed_out"])
        self.assertEqual([2.0], clock.sleeps)
        self.assertEqual(1, len([call for call in application.calls if call[0] == "events"]))

        clock = Clock()
        application = _Application(["running", "running", "running"])
        runtime = SimpleNamespace(require_application=lambda: application)
        with (
            patch("pandrator_mcp.tools.work.time.monotonic", side_effect=clock.monotonic),
            patch("pandrator_mcp.tools.work.time.sleep", side_effect=clock.sleep),
        ):
            timed_out = get_work(runtime, GetWorkInput(work_id="job-2", wait_seconds=1))
        self.assertTrue(timed_out.result["timed_out"])
        self.assertTrue(all(0.25 <= value <= 1.0 for value in clock.sleeps))
        self.assertEqual("pandrator_get_work", timed_out.next_actions[0].tool)

    def test_manager_wait_uses_manager_projection_and_terminal_has_no_next_action(self):
        class Clock:
            now = 0.0

            def monotonic(self):
                return self.now

            def sleep(self, seconds):
                self.now += seconds

        clock = Clock()
        manager = _Manager(["running", "succeeded"])
        runtime = SimpleNamespace(manager=manager)
        with (
            patch("pandrator_mcp.tools.work.time.monotonic", side_effect=clock.monotonic),
            patch("pandrator_mcp.tools.work.time.sleep", side_effect=clock.sleep),
        ):
            outcome = get_work(
                runtime,
                GetWorkInput(
                    work_type="manager_operation",
                    work_id="operation-1",
                    include_events=True,
                    wait_seconds=2,
                ),
            )
        self.assertEqual("succeeded", outcome.work.state)
        self.assertFalse(outcome.next_actions)
        self.assertEqual(1, len([call for call in manager.calls if call[0] == "tasks"]))


if __name__ == "__main__":
    unittest.main()
