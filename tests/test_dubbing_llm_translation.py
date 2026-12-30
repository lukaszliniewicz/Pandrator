import json
import os
import tempfile
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Lock, Thread
from types import SimpleNamespace

import deepl
import pytest

from pandrator.logic import llm_handler
from pandrator.logic.dubbing import llm_translation, srt_utils

SAMPLE_SRT = """1
00:00:00,000 --> 00:00:01,000
Hello.

2
00:00:01,100 --> 00:00:02,000
Remove this.
"""


def _settings(glossary_enabled=False):
    return {
        "translation_backend": "llm",
        "translation_model": "anthropic/claude-sonnet-4-6",
        "original_language": "English",
        "target_language": "pl",
        "llm_provider_configs": llm_handler.get_provider_configs(None),
        "request_timeout_seconds": 30,
        "reasoning_effort": "",
        "char_limit": 6000,
        "max_segments_per_batch": 40,
        "context": True,
        "glossary_enabled": glossary_enabled,
    }


class DubbingLLMTranslationTests(unittest.TestCase):
    def test_translation_prompt_is_display_first_and_does_not_reedit_disfluencies(self):
        prompt = llm_translation.build_translation_task_instructions(
            subtitle_count=2,
            source_language="English",
            target_language="German",
        )
        preservation_prompt = llm_translation.build_translation_task_instructions(
            subtitle_count=2,
            source_language="English",
            target_language="German",
            no_remove_subtitles=True,
        )

        self.assertIn("designed for on-screen reading", prompt)
        self.assertIn("Do not delete fillers", prompt)
        self.assertIn("separate correction stage", prompt)
        self.assertIn('Use "[REMOVE]" only', prompt)
        self.assertNotIn("MUST NOT remove any subtitles", prompt)
        self.assertIn("MUST NOT remove any subtitles", preservation_prompt)

    def test_translation_prompt_marks_overlap_as_non_spoken_evidence(self):
        prompt = llm_translation.build_translation_prompt(
            [
                {
                    "index": 2,
                    "text": "Okay",
                    "speaker": "Speaker 2",
                    "overlap_with_previous_ms": 200,
                }
            ],
            source_language="English",
            target_language="German",
            timing_context_mode="overlap_only",
        )
        cue = json.loads(prompt.rsplit("\nThe subtitles:\n", 1)[1])[0]

        self.assertEqual(cue["speaker"], "Speaker 2")
        self.assertEqual(cue["timing"]["overlap_with_previous_ms"], 200)
        self.assertIn("non-spoken evidence", prompt)

    def test_translation_prompt_can_include_timing_and_gap_policy(self):
        prompt = llm_translation.build_translation_prompt(
            [
                {
                    "index": 2,
                    "text": "A continued thought",
                    "start_ms": 3100,
                    "end_ms": 4200,
                    "gap_from_previous_ms": 2100,
                }
            ],
            source_language="English",
            target_language="German",
            include_timing_context=True,
            substantial_gap_ms=2000,
        )
        cue = json.loads(prompt.rsplit("\nThe subtitles:\n", 1)[1])[0]

        self.assertEqual(3100, cue["timing"]["start_ms"])
        self.assertEqual(4200, cue["timing"]["end_ms"])
        self.assertEqual(2100, cue["timing"]["gap_from_previous_ms"])
        self.assertIn("A gap of at least 2000 ms", prompt)

    def test_translation_prompt_timing_modes_are_exact(self):
        block = [
            {
                "index": 9,
                "text": "Okay",
                "start_ms": 800,
                "end_ms": 1500,
                "overlap_with_previous_ms": 200,
            }
        ]
        overlap_prompt = llm_translation.build_translation_prompt(
            block,
            source_language="English",
            target_language="German",
            timing_context_mode="overlap_only",
        )
        overlap_cue = json.loads(overlap_prompt.rsplit("\nThe subtitles:\n", 1)[1])[0]
        self.assertEqual(
            {"overlap_with_previous_ms": 200},
            overlap_cue["timing"],
        )
        none_prompt = llm_translation.build_translation_prompt(
            block,
            source_language="English",
            target_language="German",
            timing_context_mode="none",
        )
        none_cue = json.loads(none_prompt.rsplit("\nThe subtitles:\n", 1)[1])[0]
        self.assertNotIn("timing", none_cue)
        self.assertNotIn("start_ms", none_prompt)

    def test_translation_prompt_agrees_with_removal_glossary_and_auto_language(self):
        prompt = llm_translation.build_translation_task_instructions(
            subtitle_count=2,
            source_language="auto",
            target_language="pl",
            no_remove_subtitles=True,
            glossary={"Guild": "ZLE"},
        )
        self.assertIn("from the source language (detect it) to Polish", prompt)
        self.assertNotIn("machine-generated", prompt)
        self.assertNotIn("[REMOVE]", prompt)
        self.assertIn("do not remove or mark any subtitle", prompt)
        self.assertIn(
            "Output the translation JSON array, then optionally the [GLOSSARY] section.",
            prompt,
        )
        named = llm_translation.build_translation_task_instructions(
            subtitle_count=2,
            source_language="en",
            target_language="de",
        )
        self.assertIn("from English to German", named)

    def test_parse_translation_response_accepts_object_form(self):
        translations, glossary, _speakers = llm_translation.parse_translation_response_details(
            '{"translations":[{"cue_id":1,"text":"Czesc."}],"glossary_updates":{"Guild":"ZLE"}}',
            expected_count=1,
        )
        self.assertEqual(["Czesc."], translations)
        self.assertEqual({"Guild": "ZLE"}, glossary)

    def test_parse_translation_response_extracts_glossary(self):
        translations, glossary, _speakers = llm_translation.parse_translation_response_details(
            """[
  {"number": 1, "text": "Czesc."}
]
[GLOSSARY]
hello = czesc
""",
            expected_count=1,
        )

        self.assertEqual(translations, ["Czesc."])
        self.assertEqual(glossary, {"hello": "czesc"})

    def test_parse_translation_response_validates_identity_and_restores_input_order(
        self,
    ):
        translations, _glossary, _speakers = llm_translation.parse_translation_response_details(
            '[{"number":12,"text":"Twelve"},{"number":7,"text":"Seven"}]',
            expected_numbers=[7, 12],
        )
        self.assertEqual(["Seven", "Twelve"], translations)

        with self.assertRaisesRegex(ValueError, "repeated subtitle identifier 7"):
            llm_translation.parse_translation_response_details(
                '[{"number":7,"text":"One"},{"number":7,"text":"Two"}]',
                expected_numbers=[7, 12],
            )

    def test_structured_translation_does_not_reparse_text_or_glossary_markers(self):
        translations, glossary, speakers = (
            llm_translation.parse_translation_items_details(
                [
                    {
                        "cue_id": 7,
                        "text": "Say [GLOSSARY] literally.",
                        "speaker": "Speaker 1",
                    }
                ],
                expected_numbers=[7],
                known_speakers={"Speaker 1"},
                glossary={"source=term": "target\nterm"},
            )
        )

        self.assertEqual(["Say [GLOSSARY] literally."], translations)
        self.assertEqual({"source=term": "target\nterm"}, glossary)
        self.assertEqual(["Speaker 1"], speakers)

    def test_translation_responses_to_srt_removes_marked_subtitles(self):
        srt_content = llm_translation.translation_responses_to_srt(
            [
                {
                    "translation": ["Czesc.", "[REMOVE]"],
                    "original_indices": [1, 2],
                }
            ],
            SAMPLE_SRT,
        )

        segments = srt_utils.parse_srt(srt_content)
        self.assertEqual(len(segments), 1)
        self.assertEqual(segments[0].text, "Czesc.")
        self.assertEqual(segments[0].start_ms, 0)
        self.assertEqual(segments[0].end_ms, 1000)

    def test_deepl_language_code_mapping(self):
        self.assertEqual(llm_translation.get_deepl_language_code("English"), "EN-US")
        self.assertEqual(llm_translation.get_deepl_language_code("pt-BR"), "PT-BR")
        self.assertEqual(llm_translation.get_deepl_language_code("Japanese"), "JA")

    def test_translate_blocks_deepl_maps_translated_units_to_original_indices(self):
        class FakeTranslator:
            def __init__(self):
                self.target_langs = []
                self.source_langs = []
                self.batches = []

            def translate_text(self, text, target_lang, source_lang=None):
                self.target_langs.append(target_lang)
                self.source_langs.append(source_lang)
                self.batches.append(list(text))
                return [
                    SimpleNamespace(
                        text=item.replace("Hello.", "Czesc.").replace(
                            "Remove this.", "Usun to."
                        )
                    )
                    for item in text
                ]

        fake_translator = FakeTranslator()
        responses = llm_translation.translate_blocks_deepl(
            [
                [
                    {"index": 1, "text": "Hello."},
                    {"index": 2, "text": "Remove this."},
                ]
            ],
            "English",
            "pl",
            "test-key",
            translator_factory=lambda auth_key: fake_translator,
        )

        self.assertEqual(fake_translator.target_langs, ["PL"])
        self.assertEqual(fake_translator.source_langs, ["EN"])
        self.assertEqual(fake_translator.batches, [["Hello.", "Remove this."]])
        self.assertEqual(responses[0]["translation"], ["Czesc.", "Usun to."])
        self.assertEqual(responses[0]["original_indices"], [1, 2])

    def test_the_deepl_library_sends_what_is_written_and_leaves_an_empty_caption(self):
        """With the real client, whose rules change between its versions."""
        requests = []

        class Answer(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append(
                    {key: body[key] for key in ("text", "source_lang", "target_lang")}
                    | {"path": self.path, "key": self.headers["Authorization"]}
                )
                answer = json.dumps(
                    {
                        "translations": [
                            {"detected_source_language": "EN", "text": text.upper()}
                            for text in body["text"]
                        ]
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(answer)))
                self.end_headers()
                self.wfile.write(answer)

            def log_message(self, *_arguments):
                pass

        captions = [
            {"index": 1, "text": "Hello."},
            {"index": 2, "text": " "},
            {"index": 3, "text": "Remove this."},
        ]
        server = ThreadingHTTPServer(("127.0.0.1", 0), Answer)
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            responses = llm_translation.translate_blocks_deepl(
                [captions, [{"index": 4, "text": ""}]],
                "English",
                "pl",
                "test-key",
                translator_factory=lambda key: deepl.DeepLClient(
                    key, server_url=f"http://127.0.0.1:{server.server_port}"
                ),
            )
            only_empty = llm_translation.translate_blocks_deepl(
                [[{"index": 1, "text": ""}]], "English", "pl", "test-key"
            )
        finally:
            server.shutdown()
            server.server_close()

        self.assertEqual(
            requests,
            [
                {
                    "path": "/v2/translate",
                    "key": "DeepL-Auth-Key test-key",
                    "text": ["Hello.", "Remove this."],
                    "source_lang": "EN",
                    "target_lang": "PL",
                }
            ],
        )
        self.assertEqual(
            [response["translation"] for response in responses],
            [["HELLO.", "", "REMOVE THIS."], [""]],
        )
        self.assertEqual(only_empty[0]["translation"], [""])

    def test_translate_srt_content_uses_pandrator_llm_request_shape(self):
        calls = []

        def fake_completion(**kwargs):
            calls.append(kwargs)
            return llm_handler.ChatCompletionResult(
                content='[{"number":1,"text":"Czesc."},{"number":2,"text":"[REMOVE]"}]\n[GLOSSARY]\nhello = czesc',
                cost=0.05,
            )

        settings = {
            **_settings(glossary_enabled=True),
            "reasoning_effort": "low",
        }
        result = llm_translation.translate_srt_content(
            SAMPLE_SRT,
            settings,
            translation_instructions="Use informal language.",
            glossary={"test": "test"},
            completion_func=fake_completion,
        )

        self.assertIn("Czesc.", result.srt_content)
        self.assertNotIn("Remove this.", result.srt_content)
        self.assertEqual(result.glossary["hello"], "czesc")
        self.assertEqual(result.cost, 0.05)
        self.assertEqual(calls[0]["model_name"], "anthropic/claude-sonnet-4-6")
        self.assertIn("Use informal language.", calls[0]["messages"][0]["content"])
        self.assertIn("provider_configs", calls[0]["llm_settings"])
        self.assertEqual(calls[0]["llm_settings"]["reasoning_effort"], "low")
        self.assertNotIn("max_tokens", calls[0])

    def test_translation_source_language_prefers_a_concrete_language(self):
        prompts = []

        def fake_completion(**kwargs):
            prompts.append(kwargs["messages"][0]["content"])
            return llm_handler.ChatCompletionResult(
                content='[{"number":1,"text":"Czesc."},{"number":2,"text":"Usun to."}]'
            )

        cases = (
            (
                {"original_language": "auto", "stt_language": "pl", "whisper_language": "de"},
                "pl",
            ),
            (
                {"original_language": "auto", "stt_language": "auto", "whisper_language": "de"},
                "de",
            ),
            # No language named: the automatic choice is passed on, as before,
            # and English is assumed only when nothing is set.
            (
                {"original_language": "AUTO", "stt_language": "auto", "whisper_language": "auto"},
                "AUTO",
            ),
            (
                {"original_language": "", "stt_language": None, "whisper_language": "  "},
                "English",
            ),
            (
                {"original_language": "auto", "stt_language": "   ", "whisper_language": "de"},
                "de",
            ),
        )
        expected_names = {
            "pl": "Polish",
            "de": "German",
            "AUTO": "the source language (detect it)",
            "English": "English",
        }
        for overrides, expected in cases:
            with self.subTest(expected=expected):
                prompts.clear()
                llm_translation.translate_srt_content(
                    SAMPLE_SRT,
                    {**_settings(), **overrides},
                    completion_func=fake_completion,
                )
                self.assertIn(f"from {expected_names[expected]} to", prompts[0])

    def test_legacy_speaker_labels_stay_out_of_llm_translation_and_output(self):
        labelled = """1
00:00:00,000 --> 00:00:01,000
[SPEAKER_0]: Hello.

2
00:00:01,100 --> 00:00:02,000
[Speaker 1] Goodbye.
"""
        prompt_cues = []

        def fake_completion(**kwargs):
            prompt = kwargs["messages"][0]["content"]
            prompt_cues.extend(json.loads(prompt.rsplit("\nThe subtitles:\n", 1)[1]))
            return llm_handler.ChatCompletionResult(
                content='[{"number":1,"text":"[SPEAKER_0]: Cześć."},{"number":2,"text":"[Speaker 1] Do widzenia."}]'
            )

        result = llm_translation.translate_srt_content(
            labelled,
            _settings(),
            completion_func=fake_completion,
        )

        self.assertEqual([item["text"] for item in prompt_cues], ["Hello.", "Goodbye."])
        self.assertEqual(
            ["SPEAKER_0", "Speaker 1"],
            [item["speaker"] for item in prompt_cues],
        )
        self.assertNotIn("SPEAKER", result.srt_content.upper())

    def test_concurrent_translation_runs_independent_blocks_and_keeps_output_order(
        self,
    ):
        content = """1
00:00:00,000 --> 00:00:01,000
One.

2
00:00:01,100 --> 00:00:02,000
Two.

3
00:00:02,100 --> 00:00:03,000
Three.
"""
        gate = Event()
        lock = Lock()
        active = 0
        maximum_active = 0
        prompts = []

        def fake_completion(**kwargs):
            nonlocal active, maximum_active
            prompt = kwargs["messages"][0]["content"]
            cue = json.loads(prompt.rsplit("\nThe subtitles:\n", 1)[1])[0]
            prompts.append(prompt)
            with lock:
                active += 1
                maximum_active = max(maximum_active, active)
                if active >= 2:
                    gate.set()
            self.assertTrue(gate.wait(120))
            if cue["cue_id"] == 1:
                time.sleep(0.05)
            with lock:
                active -= 1
            return llm_handler.ChatCompletionResult(
                content=(
                    json.dumps(
                        [
                            {
                                "cue_id": cue["cue_id"],
                                "text": f"T-{cue['text']}",
                            }
                        ]
                    )
                    + f"\n[GLOSSARY]\nterm{cue['cue_id']} = translated{cue['cue_id']}"
                )
            )

        result = llm_translation.translate_srt_content(
            content,
            {
                **_settings(glossary_enabled=True),
                "max_segments_per_batch": 1,
                "llm_concurrent_calls": 2,
            },
            glossary={"base": "basis"},
            completion_func=fake_completion,
        )

        self.assertGreaterEqual(maximum_active, 2)
        self.assertTrue(
            all(
                "final version of the previous subtitle block" not in prompt
                for prompt in prompts
            )
        )
        self.assertTrue(all('"base": "basis"' in prompt for prompt in prompts))
        self.assertFalse(
            any('"term1"' in prompt or '"term2"' in prompt for prompt in prompts)
        )
        self.assertEqual(
            ["T-One.", "T-Two.", "T-Three."],
            [segment.text for segment in srt_utils.parse_srt(result.srt_content)],
        )
        self.assertEqual(
            {"base", "term1", "term2", "term3"},
            set(result.glossary),
        )

    def test_sequential_context_matches_non_actionable_boundary_shape(self):
        prompts = []

        def fake_completion(**kwargs):
            prompt = kwargs["messages"][0]["content"]
            prompts.append(prompt)
            cue = json.loads(prompt.rsplit("\nThe subtitles:\n", 1)[1])[0]
            return llm_handler.ChatCompletionResult(
                content=json.dumps(
                    [
                        {
                            "cue_id": cue["cue_id"],
                            "text": f"T-{cue['text']}",
                        }
                    ]
                )
            )

        llm_translation.translate_srt_content(
            SAMPLE_SRT,
            {
                **_settings(),
                "max_segments_per_batch": 1,
                "llm_concurrent_calls": 1,
                "context_before": 8,
                "context_after": 2,
            },
            completion_func=fake_completion,
        )

        following = prompts[0].split("Following source cues", 1)[1].split(
            "The subtitles:", 1
        )[0]
        previous = prompts[1].split("final version of the previous", 1)[1].split(
            "The subtitles:", 1
        )[0]
        self.assertIn('{"text": "Remove this."}', following)
        self.assertIn('{"text": "T-Hello."}', previous)
        self.assertNotIn("cue_id", following + previous)
        self.assertNotIn("timing", following + previous)

    def test_legacy_speaker_labels_stay_out_of_deepl_requests(self):
        labelled = """1
00:00:00,000 --> 00:00:01,000
[SPEAKER_0]: Hello.

2
00:00:01,100 --> 00:00:02,000
[SPEAKER_1]: Goodbye.
"""

        class FakeTranslator:
            request_text = []

            def translate_text(self, text, target_lang, source_lang=None):
                self.request_text = list(text)
                return [
                    SimpleNamespace(
                        text=item.replace("Hello.", "Cześć.").replace(
                            "Goodbye.", "Do widzenia."
                        )
                    )
                    for item in text
                ]

        translator = FakeTranslator()
        result = llm_translation.translate_srt_content_deepl(
            labelled,
            _settings(),
            "test-key",
            translator_factory=lambda _auth_key: translator,
        )

        self.assertEqual(translator.request_text, ["Hello.", "Goodbye."])
        self.assertNotIn("SPEAKER", result.srt_content.upper())

    def test_translate_srt_content_honors_max_subtitles_per_call(self):
        srt_content = "\n\n".join(
            f"{index}\n00:00:{index - 1:02d},000 --> 00:00:{index:02d},000\nSubtitle {index}."
            for index in range(1, 6)
        )
        prompt_batch_sizes = []

        def fake_completion(**kwargs):
            prompt = kwargs["messages"][0]["content"]
            subtitles = json.loads(prompt.rsplit("\nThe subtitles:\n", 1)[1])
            prompt_batch_sizes.append(len(subtitles))
            return llm_handler.ChatCompletionResult(
                content=json.dumps(
                    [
                        {"cue_id": item["cue_id"], "text": f"Translated {item['text']}"}
                        for item in subtitles
                    ]
                )
            )

        settings = {
            **_settings(),
            "char_limit": 100_000,
            "max_segments_per_batch": 2,
        }
        progress_updates = []
        result = llm_translation.translate_srt_content(
            srt_content,
            settings,
            completion_func=fake_completion,
            progress_callback=lambda value, detail=None: progress_updates.append(
                (value, detail)
            ),
        )

        self.assertEqual(prompt_batch_sizes, [2, 2, 1])
        self.assertEqual(result.response_count, 3)
        self.assertEqual(len(srt_utils.parse_srt(result.srt_content)), 5)
        completed = [
            (value, detail)
            for value, detail in progress_updates
            if str(detail).startswith("Translated ")
        ]
        self.assertEqual([0.4, 0.8, 1.0], [value for value, _detail in completed])
        self.assertEqual("Translated 5 of 5 subtitles", completed[-1][1])

    def test_deepl_reports_each_known_request(self):
        class FakeTranslator:
            def translate_text(self, text, target_lang, source_lang=None):
                return [SimpleNamespace(text=item.upper()) for item in text]

        updates = []
        blocks = [
            [{"index": 1, "text": "one"}],
            [{"index": 2, "text": "two"}],
        ]
        responses = llm_translation.translate_blocks_deepl(
            blocks,
            "English",
            "pl",
            "test-key",
            translator_factory=lambda _auth_key: FakeTranslator(),
            progress_callback=lambda value, detail=None: updates.append(
                (value, detail)
            ),
        )

        self.assertEqual(["ONE", "TWO"], [responses[0]["translation"][0], responses[1]["translation"][0]])
        completed = [
            (value, detail)
            for value, detail in updates
            if str(detail).startswith("Completed DeepL")
        ]
        self.assertEqual([1.0], [value for value, _detail in completed])
        self.assertEqual("Completed DeepL request 1 of 1", completed[-1][1])

    def test_translate_srt_content_retries_count_mismatch_and_accounts_for_cost(self):
        calls = []
        responses = iter(
            [
                llm_handler.ChatCompletionResult(
                    content='[{"number":1,"text":"Czesc."}]',
                    cost=0.01,
                ),
                llm_handler.ChatCompletionResult(
                    content='[{"number":1,"text":"Czesc."},{"number":2,"text":"Usun to."}]',
                    cost=0.02,
                ),
            ]
        )

        def complete(**kwargs):
            calls.append(kwargs)
            return next(responses)

        result = llm_translation.translate_srt_content(
            SAMPLE_SRT,
            _settings(),
            completion_func=complete,
        )

        self.assertEqual(2, result.response_count)
        self.assertAlmostEqual(0.03, result.cost)
        self.assertEqual(2, len(calls))
        self.assertIn(
            "previous response was rejected", calls[1]["messages"][1]["content"]
        )
        self.assertEqual(
            ["Czesc.", "Usun to."],
            [segment.text for segment in srt_utils.parse_srt(result.srt_content)],
        )

    def test_translate_srt_content_splits_a_persistently_invalid_batch(self):
        def complete(**kwargs):
            prompt = kwargs["messages"][0]["content"]
            subtitles = json.loads(prompt.rsplit("\nThe subtitles:\n", 1)[1])
            if len(subtitles) > 1:
                return llm_handler.ChatCompletionResult(
                    content=json.dumps(
                        [{"cue_id": subtitles[0]["cue_id"], "text": "Incomplete"}]
                    )
                )
            item = subtitles[0]
            return llm_handler.ChatCompletionResult(
                content=json.dumps(
                    [{"cue_id": item["cue_id"], "text": f"Translated {item['text']}"}]
                )
            )

        result = llm_translation.translate_srt_content(
            SAMPLE_SRT,
            {
                **_settings(),
                "translation_structured_max_attempts": 1,
                "translation_recovery_split_depth": 2,
            },
            completion_func=complete,
        )

        self.assertEqual(3, result.response_count)
        self.assertEqual(
            ["Translated Hello.", "Translated Remove this."],
            [segment.text for segment in srt_utils.parse_srt(result.srt_content)],
        )

    def test_translate_srt_content_retries_removal_when_prevention_is_enabled(self):
        responses = iter(
            [
                '[{"cue_id":1,"text":"Hallo."},{"cue_id":2,"text":"[REMOVE]"}]',
                '[{"cue_id":1,"text":"Hallo."},{"cue_id":2,"text":"Behalte dies."}]',
            ]
        )

        result = llm_translation.translate_srt_content(
            SAMPLE_SRT,
            {
                **_settings(),
                "no_remove_subtitles": True,
                "translation_structured_max_attempts": 2,
            },
            completion_func=lambda **_kwargs: llm_handler.ChatCompletionResult(
                content=next(responses)
            ),
        )

        self.assertEqual(2, result.response_count)
        self.assertEqual(
            ["Hallo.", "Behalte dies."],
            [segment.text for segment in srt_utils.parse_srt(result.srt_content)],
        )

    def test_translate_srt_file_with_result_returns_output_path_and_usage(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            srt_path = os.path.join(temp_dir, "native.srt")
            with open(srt_path, "w", encoding="utf-8") as handle:
                handle.write(SAMPLE_SRT)

            result = llm_translation.translate_srt_file_with_result(
                temp_dir,
                srt_path,
                _settings(),
                completion_func=lambda **_kwargs: llm_handler.ChatCompletionResult(
                    content='[{"number":1,"text":"Czesc."},{"number":2,"text":"[REMOVE]"}]',
                    cost=0.04,
                ),
            )

            self.assertTrue(result.output_path.endswith("native_pl.srt"))
            self.assertTrue(os.path.exists(result.output_path))
            self.assertEqual(result.cost, 0.04)
            self.assertEqual(result.response_count, 1)

    def test_recursive_split_leaf_is_restored_after_failure(self):
        checkpoints = {}

        def first_run(**kwargs):
            prompt = kwargs["messages"][0]["content"]
            subtitles = json.loads(prompt.rsplit("\nThe subtitles:\n", 1)[1])
            if len(subtitles) > 1:
                return llm_handler.ChatCompletionResult(
                    content=json.dumps(
                        [{"cue_id": subtitles[0]["cue_id"], "text": "Incomplete"}]
                    )
                )
            item = subtitles[0]
            if item["cue_id"] == 2:
                raise RuntimeError("temporary provider outage")
            return llm_handler.ChatCompletionResult(
                content=json.dumps([{"cue_id": item["cue_id"], "text": "Czesc."}])
            )

        with self.assertRaisesRegex(RuntimeError, "provider outage"):
            llm_translation.translate_srt_content(
                SAMPLE_SRT,
                {
                    **_settings(),
                    "translation_structured_max_attempts": 1,
                    "translation_recovery_split_depth": 2,
                },
                completion_func=first_run,
                on_unit_completed=lambda key, payload: checkpoints.__setitem__(
                    key, payload
                ),
            )

        resumed_prompts = []

        def resumed(**kwargs):
            prompt = kwargs["messages"][0]["content"]
            resumed_prompts.append(prompt)
            subtitles = json.loads(prompt.rsplit("\nThe subtitles:\n", 1)[1])
            self.assertEqual([2], [item["cue_id"] for item in subtitles])
            return llm_handler.ChatCompletionResult(
                content='[{"number":2,"text":"Usun to."}]'
            )

        result = llm_translation.translate_srt_content(
            SAMPLE_SRT,
            {
                **_settings(),
                "translation_structured_max_attempts": 1,
                "translation_recovery_split_depth": 2,
            },
            completion_func=resumed,
            completed_units=checkpoints,
        )

        self.assertEqual(1, len(resumed_prompts))
        self.assertEqual(
            ["Czesc.", "Usun to."],
            [segment.text for segment in srt_utils.parse_srt(result.srt_content)],
        )

    def test_manual_glossary_overrides_research_seed_and_speaker_can_be_corrected(self):
        prompts = []

        def complete(**kwargs):
            prompts.append(kwargs["messages"][0]["content"])
            return llm_handler.ChatCompletionResult(
                content=(
                    '[{"number":1,"text":"Czesc.","speaker":"Speaker 1"},'
                    '{"number":2,"text":"Usun to.","speaker":"Speaker 1"}]'
                )
            )

        result = llm_translation.translate_srt_content(
            SAMPLE_SRT,
            {
                **_settings(glossary_enabled=True),
                "glossary": "Nautilus = Nautylus",
            },
            glossary={"nautilus": "wrong", "Nemo": "Nemo"},
            completion_func=complete,
            speaker_by_subtitle={1: "Speaker 0", 2: "Speaker 1"},
        )

        self.assertEqual("Nautylus", result.glossary["Nautilus"])
        self.assertNotIn("nautilus", result.glossary)
        self.assertIn('"Nautilus": "Nautylus"', prompts[0])
        self.assertEqual(
            {1: "Speaker 1", 2: "Speaker 1"},
            result.speaker_by_subtitle,
        )

    def test_logical_passage_translation_merge_uses_combined_window_and_lineage(self):
        content = """1
00:00:00,000 --> 00:00:05,000
First half,

2
00:00:05,500 --> 00:00:13,680
same thought.
"""
        result = llm_translation.translate_srt_content(
            content,
            {**_settings(), "_logical_passages_version": 1},
            completion_func=lambda **_kwargs: llm_handler.ChatCompletionResult(
                content='[{"cue_ids":[1,2],"text":"Pierwsza myśl."}]'
            ),
        )

        self.assertEqual(
            [
                {
                    "start_ms": 0,
                    "end_ms": 13680,
                    "text": "Pierwsza myśl.",
                    "speaker": "",
                    "source_cue_ids": [1, 2],
                }
            ],
            result.logical_passages,
        )
        self.assertEqual(
            [(0, 13680)],
            [
                (segment.start_ms, segment.end_ms)
                for segment in srt_utils.parse_srt(result.srt_content)
            ],
        )

    def test_logical_passage_parser_rejects_overlap_speaker_and_order_errors(self):
        overlap = [
            {"index": 1, "start_ms": 0, "end_ms": 6000, "text": "one"},
            {"index": 2, "start_ms": 5000, "end_ms": 8000, "text": "two"},
        ]
        with self.assertRaisesRegex(ValueError, "overlap"):
            llm_translation.parse_translation_passage_items_details(
                [{"cue_ids": [1, 2], "text": "merged"}], block=overlap
            )

        different_speakers = [
            {"index": 1, "start_ms": 0, "end_ms": 1000, "text": "one", "speaker": "A"},
            {
                "index": 2,
                "start_ms": 1100,
                "end_ms": 2000,
                "text": "two",
                "speaker": "B",
            },
        ]
        with self.assertRaisesRegex(ValueError, "speakers"):
            llm_translation.parse_translation_passage_items_details(
                [{"cue_ids": [1, 2], "text": "merged"}], block=different_speakers
            )
        with self.assertRaises(ValueError):
            llm_translation.parse_translation_passage_items_details(
                [
                    {"cue_id": 2, "text": "two"},
                    {"cue_id": 1, "text": "one"},
                ],
                block=different_speakers,
            )

    def test_logical_translation_checkpoint_restores_group_without_request(self):
        content = """1
00:00:00,000 --> 00:00:05,000
First.

2
00:00:05,500 --> 00:00:13,680
Second.
"""
        settings = {**_settings(), "_logical_passages_version": 1}
        checkpoints = {}
        llm_translation.translate_srt_content(
            content,
            settings,
            completion_func=lambda **_kwargs: llm_handler.ChatCompletionResult(
                content='[{"cue_ids":[1,2],"text":"Razem."}]'
            ),
            on_unit_completed=lambda key, payload: checkpoints.__setitem__(
                key, payload
            ),
        )
        result = llm_translation.translate_srt_content(
            content,
            settings,
            completed_units=checkpoints,
            completion_func=lambda **_kwargs: (_ for _ in ()).throw(
                AssertionError("restored logical unit made another request")
            ),
        )
        self.assertEqual([[1, 2]], result.block_responses[0]["source_groups"])
        self.assertEqual([1, 2], result.logical_passages[0]["source_cue_ids"])

    def test_logical_deepl_records_singleton_source_groups(self):
        class FakeTranslator:
            def translate_text(self, text, target_lang, source_lang=None):
                return [SimpleNamespace(text=item.upper()) for item in text]

        result = llm_translation.translate_srt_content_deepl(
            SAMPLE_SRT,
            {**_settings(), "_logical_passages_version": 1},
            "test-key",
            translator_factory=lambda _key: FakeTranslator(),
        )
        self.assertEqual([[1], [2]], result.block_responses[0]["source_groups"])
        self.assertEqual(
            [[1], [2]], [row["source_cue_ids"] for row in result.logical_passages]
        )


if __name__ == "__main__":
    unittest.main()


def test_logical_checkpoint_is_invalidated_by_speaker_changes():
    content = "1\n00:00:00,000 --> 00:00:05,000\nFirst.\n\n2\n00:00:05,500 --> 00:00:13,680\nSecond.\n"
    settings = {**_settings(), "_logical_passages_version": 1}
    checkpoints = {}
    llm_translation.translate_srt_content(
        content,
        settings,
        speaker_by_subtitle={1: "A", 2: "A"},
        completion_func=lambda **_kwargs: '[{"cue_ids":[1,2],"text":"Razem."}]',
        on_unit_completed=lambda key, payload: checkpoints.__setitem__(key, payload),
    )
    calls = []

    def complete(**_kwargs):
        calls.append(True)
        return '[{"cue_id":1,"text":"Pierwszy."},{"cue_id":2,"text":"Drugi."}]'

    result = llm_translation.translate_srt_content(
        content,
        settings,
        speaker_by_subtitle={1: "A", 2: "B"},
        completed_units=checkpoints,
        completion_func=complete,
    )
    assert calls
    assert [row["source_cue_ids"] for row in result.logical_passages] == [[1], [2]]
    assert [row["speaker"] for row in result.logical_passages] == ["A", "B"]


def test_restored_logical_groups_reject_speaker_boundaries_by_retranslating():
    unit = [
        {"index": 1, "text": "First.", "start_ms": 0, "end_ms": 5000, "speaker": "A"},
        {
            "index": 2,
            "text": "Second.",
            "start_ms": 5500,
            "end_ms": 13680,
            "speaker": "B",
        },
    ]
    key = llm_translation.translation_unit_key(unit, logical_passages=True)
    checkpoint = {
        key: {
            "original_indices": [1, 2],
            "source_groups": [[1, 2]],
            "translations": ["Razem."],
            "speakers": ["A"],
        }
    }
    assert llm_translation._restore_translation_unit(
        unit, checkpoint, logical_passages=True
    ) is None


def test_empty_translation_is_rejected_when_removal_is_disabled():
    responses = iter(
        [
            '[{"cue_id":1,"text":"Cześć."},{"cue_id":2,"text":""}]',
            '[{"cue_id":1,"text":"Cześć."},{"cue_id":2,"text":"Żegnaj."}]',
        ]
    )
    result = llm_translation.translate_srt_content(
        SAMPLE_SRT,
        {
            **_settings(),
            "no_remove_subtitles": True,
            "translation_structured_max_attempts": 2,
        },
        completion_func=lambda **_kwargs: llm_handler.ChatCompletionResult(
            content=next(responses)
        ),
    )
    assert result.response_count == 2
    assert [
        segment.text for segment in srt_utils.parse_srt(result.srt_content)
    ] == ["Cześć.", "Żegnaj."]


def test_empty_translation_is_stored_as_remove_when_removal_is_allowed():
    checkpoints = {}
    result = llm_translation.translate_srt_content(
        SAMPLE_SRT,
        _settings(),
        completion_func=lambda **_kwargs: llm_handler.ChatCompletionResult(
            content='[{"cue_id":1,"text":"Cześć."},{"cue_id":2,"text":""}]'
        ),
        on_unit_completed=lambda key, payload: checkpoints.__setitem__(key, payload),
    )
    assert result.response_count == 1
    assert list(checkpoints.values())[0]["translations"] == ["Cześć.", "[REMOVE]"]
    assert [
        segment.text for segment in srt_utils.parse_srt(result.srt_content)
    ] == ["Cześć."]


def test_stored_bad_translation_unit_is_asked_again_and_valid_units_are_kept():
    settings = {
        **_settings(),
        "max_segments_per_batch": 1,
        "no_remove_subtitles": True,
    }

    def first_completion(**kwargs):
        prompt = kwargs["messages"][0]["content"]
        cues = json.loads(prompt.rsplit("\nThe subtitles:\n", 1)[1])
        return llm_handler.ChatCompletionResult(
            content=json.dumps(
                [
                    {
                        "cue_id": cues[0]["cue_id"],
                        "text": "Cześć." if cues[0]["cue_id"] == 1 else "Żegnaj.",
                    }
                ]
            )
        )

    checkpoints = {}
    llm_translation.translate_srt_content(
        SAMPLE_SRT,
        settings,
        completion_func=first_completion,
        on_unit_completed=lambda key, payload: checkpoints.__setitem__(key, payload),
    )
    bad_key = next(
        key
        for key, payload in checkpoints.items()
        if payload.get("original_indices") == [2]
    )
    bad_checkpoints = {
        **checkpoints,
        bad_key: {**checkpoints[bad_key], "translations": [""]},
    }
    unit_two = [
        {"index": 2, "start_ms": 1100, "end_ms": 2000, "text": "Remove this."}
    ]
    assert (
        llm_translation._restore_translation_unit(unit_two, bad_checkpoints) is None
    )

    asked = []

    def resumed_completion(**kwargs):
        prompt = kwargs["messages"][0]["content"]
        cues = json.loads(prompt.rsplit("\nThe subtitles:\n", 1)[1])
        asked.extend(item["cue_id"] for item in cues)
        return llm_handler.ChatCompletionResult(
            content='[{"cue_id":2,"text":"Żegnaj."}]'
        )

    result = llm_translation.translate_srt_content(
        SAMPLE_SRT,
        settings,
        completed_units=bad_checkpoints,
        completion_func=resumed_completion,
    )
    assert asked == [2]
    assert [
        segment.text for segment in srt_utils.parse_srt(result.srt_content)
    ] == ["Cześć.", "Żegnaj."]


def test_empty_passage_translation_obeys_removal_policy():
    import pytest

    block = [{"index": 1, "text": "First.", "start_ms": 0, "end_ms": 1000}]
    translations, _glossary, _speakers, _groups = (
        llm_translation.parse_translation_passage_items_details(
            [{"cue_id": 1, "text": ""}], block=block
        )
    )
    assert translations == ["[REMOVE]"]
    with pytest.raises(ValueError, match="empty"):
        llm_translation.parse_translation_passage_items_details(
            [{"cue_id": 1, "text": ""}], block=block, no_remove_subtitles=True
        )
    translations, _glossary, _speakers = (
        llm_translation.parse_translation_items_details(
            [{"cue_id": 1, "text": ""}], expected_numbers=[1]
        )
    )
    assert translations == ["[REMOVE]"]
    with pytest.raises(ValueError, match="empty"):
        llm_translation.parse_translation_items_details(
            [{"cue_id": 1, "text": ""}],
            expected_numbers=[1],
            no_remove_subtitles=True,
        )


def test_logical_translation_rejects_turn_crossing_for_top_level_and_nested_ids():
    import pytest

    cases = [
        (
            {"turn_id": "turn-a"},
            {"turn_id": "turn-b"},
            "",
            None,
        ),
        (
            {"_passage": {"turn_id": "turn-a"}},
            {"_passage": {"turn_id": "turn-b"}},
            "SPEAKER_00",
            "SPEAKER_01",
        ),
    ]
    for left_metadata, right_metadata, source_speaker, response_speaker in cases:
        block = [
            {"index": 1, "text": "First fragment", "speaker": source_speaker, **left_metadata},
            {"index": 2, "text": "second fragment.", "speaker": source_speaker, **right_metadata},
        ]
        response = {"cue_ids": [1, 2], "text": "A joined translation."}
        if response_speaker:
            response["speaker"] = response_speaker
        with pytest.raises(ValueError, match="utterance turn boundary"):
            llm_translation.parse_translation_passage_items_details(
                [response],
                block=block,
                known_speakers={"SPEAKER_00", "SPEAKER_01"},
            )


def test_deepl_sends_two_thousand_russian_cues_within_the_request_limit():
    from types import SimpleNamespace

    blocks = [
        [{"index": index, "text": f"Русский текст номер {index}继续。"}]
        for index in range(1, 2001)
    ]
    bodies = []

    class FakeTranslator:
        def translate_text(self, texts, target_lang, source_lang=None):
            assert source_lang == "RU"
            bodies.append(
                llm_translation._deepl_request_body_bytes(
                    list(texts), target_lang, source_lang
                )
            )
            assert len(texts) <= llm_translation.DEEPL_MAX_ITEMS_PER_REQUEST
            return [SimpleNamespace(text=f"PL {item}") for item in texts]

    responses = llm_translation.translate_blocks_deepl(
        blocks,
        "Russian",
        "pl",
        "test-key",
        translator_factory=lambda _key: FakeTranslator(),
    )
    assert bodies
    assert max(bodies) < 128 * 1024
    translations = [text for response in responses for text in response["translation"]]
    assert len(translations) == 2000
    assert translations[0] == "PL Русский текст номер 1继续。"
    assert translations[-1] == "PL Русский текст номер 2000继续。"


def test_deepl_failure_in_the_third_batch_resumes_from_its_checkpoints():
    from types import SimpleNamespace

    srt = "\n\n".join(
        f"{index}\n00:{index // 60:02d}:{index % 60:02d},000 --> "
        f"00:{index // 60:02d}:{index % 60:02d},900\nСтрока {index}.\n"
        for index in range(1, 141)
    )
    checkpoints = {}
    calls = []

    class FailingTranslator:
        def translate_text(self, texts, target_lang, source_lang=None):
            calls.append(list(texts))
            if len(calls) == 3:
                raise RuntimeError("DeepL refused the third request")
            return [SimpleNamespace(text=f"Tłumaczenie {item}") for item in texts]

    class ResumingTranslator:
        def translate_text(self, texts, target_lang, source_lang=None):
            calls.append(list(texts))
            return [SimpleNamespace(text=f"Tłumaczenie {item}") for item in texts]

    settings = {
        "original_language": "Russian",
        "target_language": "pl",
        "max_segments_per_batch": 140,
    }
    with pytest.raises(RuntimeError, match="third request"):
        llm_translation.translate_srt_content_deepl(
            srt,
            settings,
            "test-key",
            translator_factory=lambda _key: FailingTranslator(),
            on_unit_completed=lambda key, output: checkpoints.update({key: output}),
        )
    first_batch_count = len(calls)
    assert first_batch_count == 3
    assert len(checkpoints) == 2

    result = llm_translation.translate_srt_content_deepl(
        srt,
        settings,
        "test-key",
        translator_factory=lambda _key: ResumingTranslator(),
        completed_units=checkpoints,
        on_unit_completed=lambda key, output: checkpoints.update({key: output}),
    )
    assert len(calls) == first_batch_count + 1
    segments = srt_utils.parse_srt(result.srt_content)
    assert len(segments) == 140
    assert segments[0].text == "Tłumaczenie Строка 1."
    assert segments[-1].text == "Tłumaczenie Строка 140."


def test_logical_translation_prompt_allows_atomic_merges_without_display_constraints():
    for dispatch in (False, True):
        prompt = llm_translation.build_translation_task_instructions(
            subtitle_count=5,
            source_language="en",
            target_language="de",
            logical_passages=True,
            dispatch_result=dispatch,
        )
        assert '"cue_ids": [1, 2]' in prompt
        assert "Return fewer items when merging" in prompt
        assert "exactly 5 translations" not in prompt
        assert "EXACTLY 5" not in prompt
        assert "designed for on-screen reading" not in prompt
        assert "former internal timing boundary is discarded" in prompt
        assert "same source `turn_id`" in prompt
