import json
import os
import tempfile
import time
import unittest
from threading import Event, Lock

import pytest

from pandrator.logic import llm_handler
from pandrator.logic.dubbing import llm_correction, srt_utils

SAMPLE_SRT = """1
00:00:00,000 --> 00:00:01,000
hello

2
00:00:01,100 --> 00:00:02,000
uh

3
00:00:02,100 --> 00:00:04,000
one two
"""


def _settings():
    return {
        "correction_model": "anthropic/claude-sonnet-4-6",
        "original_language": "English",
        "llm_provider_configs": llm_handler.get_provider_configs(None),
        "request_timeout_seconds": 30,
        "reasoning_effort": "",
        "char_limit": 6000,
        "max_segments_per_batch": 40,
        "max_line_length": 42,
        "context": True,
    }


class DubbingLLMCorrectionTests(unittest.TestCase):
    def test_parse_correction_operations_extracts_fenced_json(self):
        operations = llm_correction.parse_correction_operations(
            """Here is the result:
```json
{"operations":[{"action":"edit","cue_ids":[1],"texts":["Hello."]}]}
```
"""
        )

        self.assertEqual(
            operations,
            [
                {
                    "action": "edit",
                    "cue_ids": [1],
                    "id_namespace": "source_revision_cue",
                    "texts": ["Hello."],
                }
            ],
        )

    def test_parse_correction_operations_rejects_malformed_entries_instead_of_skipping(
        self,
    ):
        with self.assertRaisesRegex(ValueError, "unsupported action"):
            llm_correction.parse_correction_operations(
                '{"operations":[{"action":"rewrite","cue_ids":[1],"texts":["Hello."]}]}'
            )
        with self.assertRaisesRegex(ValueError, "operations"):
            llm_correction.parse_correction_operations("{}")

    def test_apply_correction_operations_supports_edit_delete_merge_split(self):
        block = [
            {"index": 10, "start": 0.0, "end": 1.0, "text": "hello"},
            {"index": 11, "start": 1.1, "end": 2.0, "text": "world"},
            {"index": 12, "start": 2.1, "end": 4.1, "text": "one two"},
        ]

        corrected = llm_correction.apply_correction_operations(
            block,
            [
                {"action": "merge", "cue_ids": [10, 11], "texts": ["Hello world."]},
                {"action": "split", "cue_ids": [12], "texts": ["One.", "Two."]},
            ],
        )

        self.assertEqual(
            [subtitle["text"] for subtitle in corrected],
            ["Hello world.", "One.", "Two."],
        )
        self.assertEqual(corrected[0]["start"], 0.0)
        self.assertEqual(corrected[0]["end"], 2.0)
        self.assertEqual(corrected[1]["start"], 2.1)
        self.assertEqual(corrected[2]["end"], 4.1)

    def test_apply_correction_operations_rejects_ambiguous_shapes_and_removes_visual_line_breaks(
        self,
    ):
        block = [
            {"index": 1, "start": 0.0, "end": 1.0, "text": "first"},
            {"index": 2, "start": 1.0, "end": 2.0, "text": "second"},
        ]

        corrected = llm_correction.apply_correction_operations(
            block,
            [
                {"action": "edit", "cue_ids": [1, 2], "texts": ["invalid merge"]},
                {"action": "edit", "cue_ids": [1], "texts": ["First\ncorrected."]},
            ],
        )

        self.assertEqual(
            [subtitle["text"] for subtitle in corrected], ["First corrected.", "second"]
        )

    def test_correction_prompt_delegates_visual_layout_to_finalization(self):
        prompt = llm_correction.build_correction_prompt(
            [{"index": 1, "start": 0.0, "end": 1.0, "text": "hello\nthere"}],
            max_line_length=18,
        )

        self.assertIn("visual wrapping, and line layout are handled by Pandrator", prompt)
        self.assertIn("Do not insert line breaks", prompt)
        self.assertNotIn("max 2 lines", prompt)
        self.assertNotIn('"char_count"', prompt)
        self.assertIn('"text": "hello there"', prompt)

    def test_correction_prompt_exposes_distinct_editorial_styles(self):
        publishable = llm_correction.build_correction_task_instructions(
            subtitle_count=2,
            correction_style="publishable",
        )
        faithful = llm_correction.build_correction_task_instructions(
            subtitle_count=2,
            correction_style="faithful",
        )
        preservation_prompt = llm_correction.build_correction_task_instructions(
            subtitle_count=2,
            no_remove_subtitles=True,
        )

        self.assertIn("Remove incidental fillers", publishable)
        self.assertIn("use a merge operation", publishable)
        self.assertIn("Deletion is an ordinary editorial action", publishable)
        self.assertNotIn("do not use this action", publishable)
        self.assertIn("preserving meaningful delivery", faithful)
        self.assertNotIn("Remove incidental fillers", faithful)
        self.assertIn("do not use this action", preservation_prompt)
        self.assertNotIn("Deletion is an ordinary editorial action", preservation_prompt)

    def test_correction_prompt_marks_overlap_as_non_spoken_evidence(self):
        prompt = llm_correction.build_correction_prompt(
            [
                {
                    "index": 2,
                    "start": 0.8,
                    "end": 1.5,
                    "text": "Okay",
                    "speaker": "Speaker 2",
                    "overlap_with_previous_ms": 200,
                }
            ],
            timing_context_mode="overlap_only",
        )
        cue = json.loads(prompt.rsplit("\nThe subtitles:\n", 1)[1])[0]

        self.assertEqual(cue["speaker"], "Speaker 2")
        self.assertEqual(cue["timing"]["overlap_with_previous_ms"], 200)
        self.assertIn("non-spoken evidence", prompt)

    def test_correction_prompt_can_include_timing_and_gap_policy(self):
        prompt = llm_correction.build_correction_prompt(
            [
                {
                    "index": 2,
                    "start_ms": 3100,
                    "end_ms": 4200,
                    "start": 3.1,
                    "end": 4.2,
                    "text": "A continued thought",
                    "gap_from_previous_ms": 2100,
                }
            ],
            include_timing_context=True,
            substantial_gap_ms=2000,
        )
        cue = json.loads(prompt.rsplit("\nThe subtitles:\n", 1)[1])[0]

        self.assertEqual(3100, cue["timing"]["start_ms"])
        self.assertEqual(4200, cue["timing"]["end_ms"])
        self.assertEqual(2100, cue["timing"]["gap_from_previous_ms"])
        self.assertIn("A gap of at least 2000 ms", prompt)

    def test_dispatch_correction_prompt_does_not_treat_asr_consensus_as_resolution(self):
        prompt = llm_correction.build_correction_task_instructions(
            subtitle_count=1,
            dispatch_result=True,
        )

        self.assertIn(
            "Agreement among ASR witnesses does not resolve a result that remains "
            "semantically incoherent",
            prompt,
        )
        self.assertIn("audio-native witness or mark the cue uncertain", prompt)

    def test_correction_prompt_timing_modes_are_exact(self):
        block = [
            {
                "index": 9,
                "start_ms": 800,
                "end_ms": 1500,
                "text": "Okay",
                "gap_from_previous_ms": 0,
                "overlap_with_previous_ms": 200,
            }
        ]
        full_prompt = llm_correction.build_correction_prompt(
            block,
            timing_context_mode="full",
        )
        full_cue = json.loads(full_prompt.rsplit("\nThe subtitles:\n", 1)[1])[0]
        self.assertEqual(
            {
                "start_ms": 800,
                "end_ms": 1500,
                "overlap_with_previous_ms": 200,
            },
            full_cue["timing"],
        )
        overlap_prompt = llm_correction.build_correction_prompt(
            block,
            timing_context_mode="overlap_only",
        )
        overlap_cue = json.loads(overlap_prompt.rsplit("\nThe subtitles:\n", 1)[1])[0]
        self.assertEqual(
            {"overlap_with_previous_ms": 200},
            overlap_cue["timing"],
        )
        none_prompt = llm_correction.build_correction_prompt(
            block,
            timing_context_mode="none",
        )
        none_cue = json.loads(none_prompt.rsplit("\nThe subtitles:\n", 1)[1])[0]
        self.assertNotIn("timing", none_cue)
        self.assertNotIn("start_ms", none_prompt)

    def test_structured_speakers_are_non_spoken_prompt_evidence_and_block_cross_speaker_merge(
        self,
    ):
        content = """1
00:00:00,000 --> 00:00:01,000
An unfinished thought,

2
00:00:01,050 --> 00:00:02,000
answered by somebody else.
"""
        prompts = []

        def fake_completion(**kwargs):
            prompts.append(kwargs["messages"][-1]["content"])
            return llm_handler.ChatCompletionResult(
                content='{"operations":[{"action":"merge","cue_ids":[1,2],"texts":["An unfinished thought, answered by somebody else."]}]}'
            )

        result = llm_correction.correct_srt_content(
            content,
            _settings(),
            completion_func=fake_completion,
            speaker_by_subtitle={1: "Speaker 0", 2: "Speaker 1"},
        )

        prompt_cues = json.loads(prompts[0].rsplit("\nThe subtitles:\n", 1)[1])
        self.assertEqual(
            [item["text"] for item in prompt_cues],
            ["An unfinished thought,", "answered by somebody else."],
        )
        self.assertEqual(
            ["Speaker 0", "Speaker 1"],
            [item["speaker"] for item in prompt_cues],
        )
        segments = srt_utils.parse_srt(result.srt_content)
        self.assertEqual(len(segments), 2)
        self.assertNotIn("[SPEAKER_", result.srt_content)

    def test_concurrent_correction_runs_independent_blocks_and_keeps_output_order(self):
        content = """1
00:00:00,000 --> 00:00:01,000
one

2
00:00:01,100 --> 00:00:02,000
two

3
00:00:02,100 --> 00:00:03,000
three
"""
        gate = Event()
        lock = Lock()
        active = 0
        maximum_active = 0
        prompts = []

        def fake_completion(**kwargs):
            nonlocal active, maximum_active
            prompt = kwargs["messages"][-1]["content"]
            cue = json.loads(prompt.rsplit("\nThe subtitles:\n", 1)[1])[0]
            prompts.append(prompt)
            with lock:
                active += 1
                maximum_active = max(maximum_active, active)
                if active >= 2:
                    gate.set()
            self.assertTrue(gate.wait(120))
            if cue["text"] == "one":
                time.sleep(0.05)
            with lock:
                active -= 1
            return llm_handler.ChatCompletionResult(
                content=json.dumps(
                    {
                        "operations": [
                            {
                                "action": "edit",
                                "cue_ids": [cue["cue_id"]],
                                "texts": [cue["text"].upper()],
                            }
                        ]
                    }
                )
            )

        result = llm_correction.correct_srt_content(
            content,
            {
                **_settings(),
                "max_segments_per_batch": 1,
                "llm_concurrent_calls": 2,
            },
            completion_func=fake_completion,
        )

        self.assertGreaterEqual(maximum_active, 2)
        self.assertTrue(all("Prior corrected cues" not in prompt for prompt in prompts))
        self.assertEqual(
            ["ONE", "TWO", "THREE"],
            [segment.text for segment in srt_utils.parse_srt(result.srt_content)],
        )

    def test_apply_correction_operations_can_prevent_deletion(self):
        block = [
            {"index": 1, "start": 0.0, "end": 1.0, "text": "uh"},
            {"index": 2, "start": 1.0, "end": 2.0, "text": "um"},
        ]

        corrected = llm_correction.apply_correction_operations(
            block,
            [{"action": "delete", "cue_ids": [1, 2], "texts": []}],
            no_remove_subtitles=True,
        )

        self.assertEqual(corrected, block)

    def test_correct_srt_content_uses_pandrator_llm_request_shape(self):
        calls = []

        def fake_completion(**kwargs):
            calls.append(kwargs)
            return llm_handler.ChatCompletionResult(
                content='{"operations":[{"action":"edit","cue_ids":[1],"texts":["[SPEAKER_0]: Hello."]},{"action":"delete","cue_ids":[2],"texts":[]}]}',
                cost=0.025,
            )

        settings = {**_settings(), "reasoning_effort": "high"}
        result = llm_correction.correct_srt_content(
            SAMPLE_SRT,
            settings,
            correction_instructions="Keep names unchanged.",
            completion_func=fake_completion,
        )

        segments = srt_utils.parse_srt(result.srt_content)
        self.assertEqual([segment.text for segment in segments], ["Hello.", "one two"])
        self.assertEqual(result.cost, 0.025)
        self.assertEqual(result.response_count, 1)
        self.assertEqual(calls[0]["model_name"], "anthropic/claude-sonnet-4-6")
        self.assertEqual(calls[0]["messages"][0]["role"], "system")
        self.assertIn("Keep names unchanged.", calls[0]["messages"][1]["content"])
        self.assertIn("provider_configs", calls[0]["llm_settings"])
        self.assertEqual(calls[0]["llm_settings"]["request_timeout_seconds"], 30)
        self.assertEqual(calls[0]["llm_settings"]["reasoning_effort"], "high")
        self.assertNotIn("max_tokens", calls[0])
        self.assertNotIn("temperature", calls[0])

    def test_correct_srt_content_honors_max_subtitles_per_call(self):
        srt_content = "\n\n".join(
            f"{index}\n00:00:{index - 1:02d},000 --> 00:00:{index:02d},000\nSubtitle {index}."
            for index in range(1, 6)
        )
        prompt_batch_sizes = []

        def fake_completion(**kwargs):
            prompt = kwargs["messages"][-1]["content"]
            subtitles = json.loads(prompt.rsplit("\nThe subtitles:\n", 1)[1])
            prompt_batch_sizes.append(len(subtitles))
            return llm_handler.ChatCompletionResult(content='{"operations":[]}')

        settings = {
            **_settings(),
            "char_limit": 100_000,
            "max_segments_per_batch": 2,
        }
        progress_updates = []
        result = llm_correction.correct_srt_content(
            srt_content,
            settings,
            completion_func=fake_completion,
            progress_callback=lambda value, detail=None: progress_updates.append((value, detail)),
        )

        self.assertEqual(prompt_batch_sizes, [2, 2, 1])
        self.assertEqual(result.response_count, 3)
        self.assertEqual(len(srt_utils.parse_srt(result.srt_content)), 5)
        completed = [
            (value, detail)
            for value, detail in progress_updates
            if str(detail).startswith("Corrected ")
        ]
        self.assertEqual([0.4, 0.8, 1.0], [value for value, _detail in completed])
        self.assertEqual("Corrected 5 of 5 subtitles", completed[-1][1])

    def test_correct_srt_content_retries_invalid_response(self):
        responses = iter(
            [
                llm_handler.ChatCompletionResult(content="not JSON", cost=0.01),
                llm_handler.ChatCompletionResult(
                    content='{"operations":[{"action":"edit","cue_ids":[1],"texts":["Hello."]}]}',
                    cost=0.02,
                ),
            ]
        )

        result = llm_correction.correct_srt_content(
            SAMPLE_SRT,
            _settings(),
            completion_func=lambda **_kwargs: next(responses),
        )

        self.assertEqual(result.response_count, 2)
        self.assertEqual(result.cost, 0.03)
        self.assertEqual(srt_utils.parse_srt(result.srt_content)[0].text, "Hello.")

    def test_correct_srt_content_retries_valid_json_with_invalid_operations(self):
        calls = []
        responses = iter(
            [
                llm_handler.ChatCompletionResult(
                    content='{"operations":[{"action":"edit","cue_ids":[99],"texts":["Wrong."]}]}',
                    cost=0.01,
                ),
                llm_handler.ChatCompletionResult(
                    content='{"operations":[{"action":"edit","cue_ids":[1],"texts":["Hello."]}]}',
                    cost=0.02,
                ),
            ]
        )

        def complete(**kwargs):
            calls.append(kwargs)
            return next(responses)

        result = llm_correction.correct_srt_content(
            SAMPLE_SRT,
            _settings(),
            completion_func=complete,
        )

        self.assertEqual(2, result.response_count)
        self.assertAlmostEqual(0.03, result.cost)
        self.assertIn("previous response was rejected", calls[1]["messages"][2]["content"])
        self.assertEqual("Hello.", srt_utils.parse_srt(result.srt_content)[0].text)

    def test_next_batch_context_contains_corrected_cues_not_prior_operations(self):
        settings = {**_settings(), "char_limit": 1}
        prompts = []

        def fake_completion(**kwargs):
            prompts.append(kwargs["messages"][-1]["content"])
            if len(prompts) == 1:
                return llm_handler.ChatCompletionResult(
                    content='{"operations":[{"action":"edit","cue_ids":[1],"texts":["Hello."]}]}',
                )
            return llm_handler.ChatCompletionResult(content='{"operations":[]}')

        llm_correction.correct_srt_content(SAMPLE_SRT, settings, completion_func=fake_completion)

        self.assertGreater(len(prompts), 1)
        context = prompts[1].split("Prior corrected cues", 1)[1].split("The subtitles:", 1)[0]
        self.assertIn('[{"text": "Hello."}]', context)
        self.assertNotIn('"action"', context)

    def test_correct_srt_file_with_result_returns_output_path_and_usage(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            srt_path = os.path.join(temp_dir, "native.srt")
            with open(srt_path, "w", encoding="utf-8") as handle:
                handle.write(SAMPLE_SRT)

            result = llm_correction.correct_srt_file_with_result(
                temp_dir,
                srt_path,
                _settings(),
                completion_func=lambda **_kwargs: llm_handler.ChatCompletionResult(
                    content='{"operations":[{"action":"edit","cue_ids":[1],"texts":["Hello."]}]}',
                    cost=0.03,
                ),
            )

            self.assertTrue(result.output_path.endswith("native_corrected.srt"))
            self.assertTrue(os.path.exists(result.output_path))
            self.assertEqual(result.cost, 0.03)
            self.assertEqual(result.response_count, 1)

    def test_completed_correction_unit_is_restored_without_another_request(self):
        checkpoints = {}
        first_calls = []

        class CheckpointSaved(RuntimeError):
            pass

        def stop_after_checkpoint(key, payload):
            checkpoints[key] = payload
            raise CheckpointSaved

        with self.assertRaisesRegex(RuntimeError, "persist the completed correction unit"):
            llm_correction.correct_srt_content(
                SAMPLE_SRT,
                {**_settings(), "max_segments_per_batch": 1},
                completion_func=lambda **kwargs: (
                    first_calls.append(kwargs)
                    or llm_handler.ChatCompletionResult(
                        content='{"operations":[{"action":"edit","cue_ids":[1],"texts":["Hello fixed."]}]}'
                    )
                ),
                on_unit_completed=stop_after_checkpoint,
            )

        resumed_calls = []
        result = llm_correction.correct_srt_content(
            SAMPLE_SRT,
            {**_settings(), "max_segments_per_batch": 1},
            completion_func=lambda **kwargs: (
                resumed_calls.append(kwargs)
                or llm_handler.ChatCompletionResult(content='{"operations":[]}')
            ),
            completed_units=checkpoints,
        )

        self.assertEqual(1, len(first_calls))
        self.assertEqual(2, len(resumed_calls))
        self.assertEqual(
            ["Hello fixed.", "uh", "one two"],
            [segment.text for segment in srt_utils.parse_srt(result.srt_content)],
        )

    def test_a_restored_logical_correction_keeps_its_new_turn(self):
        checkpoints = {}
        settings = {**_settings(), "_logical_passages_version": 1}
        answer = llm_handler.ChatCompletionResult(
            content=(
                '{"operations":[{"action":"edit","cue_ids":[1],"texts":["Hello fixed."],'
                '"starts_new_turn":true}]}'
            )
        )
        first = llm_correction.correct_srt_content(
            SAMPLE_SRT,
            settings,
            completion_func=lambda **_kwargs: answer,
            on_unit_completed=lambda key, payload: checkpoints.update({key: payload}),
        )
        restored = llm_correction.correct_srt_content(
            SAMPLE_SRT,
            settings,
            completion_func=lambda **_kwargs: self.fail("The unit was requested again."),
            completed_units=json.loads(json.dumps(checkpoints)),
        )
        self.assertEqual(
            [True, None, None],
            [row.get("starts_new_turn") for row in first.logical_passages],
        )
        self.assertEqual(first.logical_passages, restored.logical_passages)

        for payload in checkpoints.values():
            payload["corrected_subtitles"][0]["starts_new_turn"] = "yes"
        with self.assertRaisesRegex(ValueError, "invalid turn marker"):
            llm_correction.correct_srt_content(SAMPLE_SRT, settings, completed_units=checkpoints)

    def test_malformed_boundaries_are_refused_as_an_invalid_answer(self):
        block = [{"index": 1, "start": 0.0, "end": 2.0, "text": "One. Two."}]
        for field in ("split_boundary_ids", "new_turn_boundary_ids"):
            for value in ([{"id": "anchor"}], "anchor"):
                with (
                    self.subTest(field=field, value=value),
                    self.assertRaisesRegex(ValueError, f"{field} must be a list"),
                ):
                    llm_correction.validate_correction_operations(
                        block,
                        [
                            {
                                "action": "split",
                                "cue_ids": [1],
                                "texts": ["One.", "Two."],
                                field: value,
                            }
                        ],
                        logical_passages=True,
                    )

    def test_explicit_known_speaker_allows_cross_speaker_merge(self):
        content = """1
00:00:00,000 --> 00:00:01,000
First half,

2
00:00:01,050 --> 00:00:02,000
same person after all.
"""
        result = llm_correction.correct_srt_content(
            content,
            _settings(),
            speaker_by_subtitle={1: "Speaker 0", 2: "Speaker 1"},
            completion_func=lambda **_kwargs: llm_handler.ChatCompletionResult(
                content=(
                    '{"operations":[{"action":"merge","cue_ids":[1,2],'
                    '"texts":["First half, same person after all."],'
                    '"speakers":["Speaker 0"]}]}'
                )
            ),
        )

        segments = srt_utils.parse_srt(result.srt_content)
        self.assertEqual(1, len(segments))
        self.assertEqual({1: "Speaker 0"}, result.speaker_by_subtitle)

    def test_logical_passage_merge_preserves_window_and_source_lineage(self):
        content = """1
00:00:00,000 --> 00:00:05,000
First half,

2
00:00:05,500 --> 00:00:13,680
same thought.
"""
        result = llm_correction.correct_srt_content(
            content,
            {**_settings(), "_logical_passages_version": 1},
            completion_func=lambda **_kwargs: llm_handler.ChatCompletionResult(
                content=(
                    '{"operations":[{"action":"merge","cue_ids":[1,2],'
                    '"texts":["First half, same thought."]}]}'
                )
            ),
        )

        self.assertEqual(
            [
                {
                    "start_ms": 0,
                    "end_ms": 13680,
                    "text": "First half, same thought.",
                    "speaker": "",
                    "source_cue_ids": [1, 2],
                }
            ],
            result.logical_passages,
        )
        segment = srt_utils.parse_srt(result.srt_content)[0]
        self.assertEqual((0, 13680), (segment.start_ms, segment.end_ms))

    def test_ids_are_cue_ids_and_never_batch_positions(self):
        block = [
            {"index": index, "text": f"cue {index}", "start": index, "end": index + 0.9}
            for index in range(31, 71)
        ]
        operations = llm_correction.parse_correction_operations(
            json.dumps({"operations": [{"action": "edit", "ids": [35], "texts": ["CORRECTED 35"]}]})
        )
        llm_correction.validate_correction_operations(block, operations)
        corrected = llm_correction.apply_correction_operations(block, operations)
        self.assertEqual(
            [35.0], [item["start"] for item in corrected if item["text"] == "CORRECTED 35"]
        )

        positions = llm_correction.parse_correction_operations(
            json.dumps({"operations": [{"action": "edit", "ids": [5], "texts": ["WRONG"]}]})
        )
        with self.assertRaisesRegex(ValueError, "outside this block"):
            llm_correction.validate_correction_operations(block, positions)

    def test_correction_prompt_rule_nine_follows_no_remove_subtitles(self):
        protected = llm_correction.build_correction_task_instructions(
            subtitle_count=2, no_remove_subtitles=True
        )
        self.assertNotIn("You may delete a very short", protected)
        self.assertIn("do not delete any cues", protected)
        permissive = llm_correction.build_correction_task_instructions(subtitle_count=2)
        self.assertIn("You may delete a very short", permissive)

    def test_cut_off_correction_answer_reports_the_limit_without_repeating(self):
        calls = []

        def complete(**_kwargs):
            calls.append(1)
            return llm_handler.ChatCompletionResult(
                content='{"operations":[', finish_reason="length"
            )

        with self.assertRaisesRegex(ValueError, "token limit"):
            llm_correction.correct_srt_content(SAMPLE_SRT, _settings(), completion_func=complete)
        self.assertEqual(1, len(calls))

    def test_logical_passage_correction_rejects_split_and_invalid_merge(self):
        block = [
            {"index": 1, "start_ms": 0, "end_ms": 5000, "text": "one"},
            {"index": 2, "start_ms": 9001, "end_ms": 10000, "text": "two"},
        ]
        with self.assertRaises(ValueError):
            llm_correction.validate_correction_operations(
                block,
                [{"action": "split", "cue_ids": [1], "texts": ["a", "b"]}],
                logical_passages=True,
            )
        with self.assertRaises(ValueError):
            llm_correction.validate_correction_operations(
                block,
                [{"action": "merge", "cue_ids": [1, 2], "texts": ["a"]}],
                logical_passages=True,
            )


if __name__ == "__main__":
    unittest.main()


def test_logical_correction_prompt_allows_only_atomic_outputs():
    for dispatch in (False, True):
        prompt = llm_correction.build_correction_task_instructions(
            subtitle_count=5,
            logical_passages=True,
            dispatch_result=dispatch,
        )
        assert (
            '"action":"edit|delete|merge|split"' if dispatch else '"action":"edit|delete|merge"'
        ) in prompt
        assert "exactly one complete corrected replacement text" in prompt
        assert ('   - "split":' in prompt) == dispatch
        assert "not display cues" in prompt


def test_logical_correction_checkpoint_key_includes_speaker():
    block = [{"index": 1, "text": "First.", "start": 0, "end": 5, "speaker": "A"}]
    before = llm_correction.correction_unit_key(block, logical_passages=True)
    block[0]["speaker"] = "B"
    assert before != llm_correction.correction_unit_key(block, logical_passages=True)


def test_source_split_anchors_refuse_unmatched_or_overlapping_words():
    from pandrator.logic.dubbing.correction_splits import anchored_split_windows, split_boundaries

    passage = {
        "id": "p1",
        "text": "One two three",
        "start_ms": 0,
        "end_ms": 3000,
        "source_word_ids": ["a", "b", "c"],
    }
    words = [
        {"id": key, "text": text, "start_ms": i * 1000, "end_ms": (i + 1) * 1000}
        for i, (key, text) in enumerate(zip(["a", "b", "c"], ["One", "two", "three"], strict=True))
    ]
    anchors = split_boundaries(passage, words, "r1")
    assert len(anchors) == 2
    pinned = {**passage, "split_boundaries": anchors}
    assert anchored_split_windows(pinned, [a["id"] for a in anchors], 3) == [
        (0, 1000),
        (1000, 2000),
        (2000, 3000),
    ]
    assert not split_boundaries({**passage, "text": "Someone else entirely"}, words, "r1")
    assert anchors != split_boundaries(passage, words, "r2")
    assert (
        len(
            split_boundaries(
                passage, [{**w, "start_ms": 900} if w["id"] == "b" else w for w in words], "r1"
            )
        )
        == 1
    )
    for ids in (
        [anchors[1]["id"], anchors[0]["id"]],
        [anchors[0]["id"], anchors[0]["id"]],
        ["invented"],
    ):
        with pytest.raises(ValueError):
            anchored_split_windows(pinned, ids, len(ids) + 1)


@pytest.mark.parametrize("module_name", ["llm_correction", "llm_translation"])
@pytest.mark.parametrize("usage_kind", ["dictionary", "current", "legacy", "missing"])
def test_dubbing_usage_accepts_current_legacy_and_dictionary_contracts(module_name, usage_kind):
    from types import SimpleNamespace

    from pandrator.logic.dubbing import llm_translation

    module = llm_correction if module_name == "llm_correction" else llm_translation
    payload = {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10}

    class CurrentUsage:
        def model_dump(self, *, mode):
            assert mode == "json"
            return payload

    class LegacyUsage:
        def model_dump(self):
            return payload

    usage = {
        "dictionary": payload,
        "current": CurrentUsage(),
        "legacy": LegacyUsage(),
        "missing": None,
    }[usage_kind]
    totals = {}
    module._merge_completion_usage(totals, SimpleNamespace(usage=usage))
    assert totals["prompt_tokens"] == (0 if usage_kind == "missing" else 7)
    assert totals["completion_tokens"] == (0 if usage_kind == "missing" else 3)
    assert totals["total_tokens"] == (0 if usage_kind == "missing" else 10)


@pytest.mark.parametrize("module_name", ["llm_correction", "llm_translation"])
def test_dubbing_usage_does_not_retry_unrelated_serialization_failure(module_name):
    from types import SimpleNamespace

    from pandrator.logic.dubbing import llm_translation

    module = llm_correction if module_name == "llm_correction" else llm_translation
    calls = []
    failure = ValueError("invalid usage payload")

    class BrokenUsage:
        def model_dump(self, *, mode):
            calls.append(mode)
            raise failure

    with pytest.raises(ValueError) as caught:
        module._merge_completion_usage({}, SimpleNamespace(usage=BrokenUsage()))
    assert caught.value is failure
    assert calls == ["json"]
