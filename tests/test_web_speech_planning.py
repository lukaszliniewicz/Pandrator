import json
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from pandrator.logic.llm_handler import ChatCompletionResult
from pandrator.web.speech_planning import (
    FLEXIBLE_SYSTEM_PROMPT,
    GUARDED_SYSTEM_PROMPT,
    SPEECH_PROMPT_REVISION,
    detect_candidates,
    plan_speech_text,
    plan_speech_text_batch,
)


def _decision_for(candidate):
    text = str(candidate["text"])
    if candidate["suggested_task"] == "pronunciation":
        return {
            "span_id": candidate["id"],
            "action": "pronounce",
            "spoken": "ee-mah-oh-kah",
            "confidence": "high",
        }
    verbalizations = {
        "Dr.": "Doctor",
        "20,000": "twenty thousand",
    }
    return {
        "span_id": candidate["id"],
        "action": "verbalize",
        "spoken": verbalizations.get(text, text),
        "confidence": "high",
    }


class SpeechPlanningTests(unittest.TestCase):
    def test_an_answer_that_still_lists_pauses_is_accepted(self):
        def complete(*, messages, **_kwargs):
            case = json.loads(messages[-1]["content"].split("\n", 1)[1])
            return json.dumps(
                {
                    "case_id": case["case_id"],
                    "decisions": [_decision_for(item) for item in case["unresolved_candidates"]],
                    "discoveries": [],
                    "prosody": [{"after_token_id": "T999", "kind": "whisper"}] * 3,
                }
            )

        result = plan_speech_text(
            "He paid 20,000 today.",
            language="en",
            voice_language="en",
            mode="guarded",
            model_name="local/test",
            llm_settings=SimpleNamespace(),
            completion_func=complete,
        )
        self.assertEqual("valid", result.plan["status"], result.plan["validation"])
        self.assertNotIn("prosody", result.plan)

    def test_only_a_well_formed_numeral_has_to_be_read_as_a_number(self):
        candidates, _known = detect_candidates(
            "Louis XIV sent his CV on CD and DVD in MCMXC with a MIX.",
            language="en",
            known_pronunciations=[],
        )
        policy = {
            item["text"]: (item["resolution_policy"], "roman_numeral" in item["signals"])
            for item in candidates
        }
        self.assertEqual(("required", True), policy["XIV"])
        self.assertEqual(("required", True), policy["MCMXC"])
        self.assertEqual(("review", True), policy["CV"])
        self.assertEqual(("review", True), policy["CD"])
        self.assertEqual(("review", True), policy["MIX"])
        self.assertEqual(("review", False), policy["DVD"])

    def test_batch_planning_keeps_valid_siblings_and_retries_duplicate_item(self):
        calls = []

        def complete(*, messages, **_kwargs):
            calls.append(messages)
            content = messages[-1]["content"]
            if content.startswith("Plan these speech units:\n"):
                payload = json.loads(content.split("Plan these speech units:\n", 1)[1])
                first, second = payload["items"]

                def plan(item):
                    return {
                        "case_id": item["case"]["case_id"],
                        "decisions": [],
                        "discoveries": [],
                    }

                return json.dumps(
                    {
                        "items": [
                            {
                                "batch_item_id": first["batch_item_id"],
                                "plan": plan(first),
                            },
                            {
                                "batch_item_id": second["batch_item_id"],
                                "plan": plan(second),
                            },
                            {
                                "batch_item_id": second["batch_item_id"],
                                "plan": plan(second),
                            },
                        ]
                    }
                )
            payload = json.loads(
                content.split("Plan this single speech sentence:\n", 1)[1]
            )
            return json.dumps(
                {
                    "case_id": payload["case_id"],
                    "decisions": [],
                    "discoveries": [],
                }
            )

        result = plan_speech_text_batch(
            [
                {"text": "A sentence.", "language": "en"},
                {"text": "Another sentence.", "language": "en"},
            ],
            mode="guarded",
            model_name="local/test",
            llm_settings=SimpleNamespace(),
            completion_func=complete,
        )

        self.assertEqual(2, len(result.results))
        self.assertEqual(
            ["valid", "valid"], [item.plan["status"] for item in result.results]
        )
        self.assertEqual(2, len(calls))

    def test_batch_planning_keeps_paid_usage_when_validation_is_interrupted(self):
        def complete(*, messages, **_kwargs):
            payload = json.loads(
                messages[-1]["content"].split("Plan these speech units:\n", 1)[1]
            )
            item = payload["items"][0]
            return ChatCompletionResult(
                content=json.dumps(
                    {
                        "items": [
                            {
                                "batch_item_id": item["batch_item_id"],
                                "plan": {
                                    "case_id": item["case"]["case_id"],
                                    "decisions": [],
                                    "discoveries": [],
                                },
                            }
                        ]
                    }
                ),
                usage={"prompt_tokens": 7},
                cost=0.04,
                cost_source="fixture",
            )

        with patch(
            "pandrator.web.speech_planning.plan_speech_text",
            side_effect=InterruptedError("Speech planning was canceled."),
        ):
            with self.assertRaises(InterruptedError) as raised:
                plan_speech_text_batch(
                    [{"text": "A sentence.", "language": "en"}],
                    mode="guarded",
                    model_name="local/test",
                    llm_settings=SimpleNamespace(),
                    completion_func=complete,
                )
        self.assertIsNotNone(raised.exception.result)
        self.assertEqual(0.04, raised.exception.result.cost)
        self.assertEqual(7, raised.exception.result.usage["prompt_tokens"])

    def test_polish_guidance_uses_language_not_voice_language_and_normalizes_codes(
        self,
    ):
        captured = []

        def complete(*, messages, **kwargs):
            captured.append((messages, kwargs))
            payload = json.loads(
                messages[-1]["content"].split("Plan this single speech sentence:\n", 1)[
                    1
                ]
            )
            return json.dumps(
                {
                    "case_id": payload["case_id"],
                    "decisions": [],
                    "discoveries": [],
                }
            )

        for language in ("pl", "pl-PL", "PL_pl"):
            plan_speech_text(
                "A sentence.",
                language=language,
                voice_language="en",
                mode="guarded",
                model_name="local/test",
                llm_settings=SimpleNamespace(),
                completion_func=complete,
            )
        plan_speech_text(
            "A sentence.",
            language="en",
            voice_language="pl",
            mode="guarded",
            model_name="local/test",
            llm_settings=SimpleNamespace(),
            completion_func=complete,
        )

        self.assertEqual(4, len(captured))
        for messages, _kwargs in captured[:3]:
            self.assertIn("Polish-target speech", messages[0]["content"])
            self.assertIn("i after a consonant", messages[0]["content"])
        self.assertNotIn("Polish-target speech", captured[3][0][0]["content"])

    def test_speech_completion_does_not_set_max_tokens_and_plan_has_revision(self):
        captured_kwargs = []

        def complete(*, messages, **kwargs):
            captured_kwargs.append(kwargs)
            payload = json.loads(
                messages[-1]["content"].split("Plan this single speech sentence:\n", 1)[
                    1
                ]
            )
            return json.dumps(
                {
                    "case_id": payload["case_id"],
                    "decisions": [],
                    "discoveries": [],
                }
            )

        result = plan_speech_text(
            "A sentence.",
            language="en",
            voice_language="en",
            mode="guarded",
            model_name="local/test",
            llm_settings=SimpleNamespace(),
            completion_func=complete,
        )

        self.assertTrue(captured_kwargs)
        self.assertTrue(all("max_tokens" not in kwargs for kwargs in captured_kwargs))
        self.assertEqual(SPEECH_PROMPT_REVISION, result.plan["prompt_revision"])

    def test_base_prompts_have_no_case_specific_pronunciation_example(self):
        for prompt in (GUARDED_SYSTEM_PROMPT, FLEXIBLE_SYSTEM_PROMPT):
            self.assertNotIn("łys-kon-syn", prompt)
            self.assertNotIn("Wisconsin", prompt)
            self.assertNotIn("Sims", prompt)
            self.assertNotIn("coach", prompt)

    def test_imaoka_is_detected_and_guarded_plan_compiles_structured_respelling(self):
        candidates, _known = detect_candidates(
            "Dr. Imaoka paid 20,000 francs.",
            language="en",
            known_pronunciations=[],
        )
        self.assertIn(
            "Imaoka",
            [item["text"] for item in candidates if item["task"] == "pronunciation"],
        )

        def complete(*, messages, **_kwargs):
            payload = json.loads(
                messages[-1]["content"].split("Plan this single speech sentence:\n", 1)[
                    1
                ]
            )
            return json.dumps(
                {
                    "case_id": payload["case_id"],
                    "decisions": [
                        _decision_for(item) for item in payload["unresolved_candidates"]
                    ],
                    "discoveries": [],
                }
            )

        result = plan_speech_text(
            "Dr. Imaoka paid 20,000 francs.",
            language="en",
            voice_language="en",
            mode="guarded",
            model_name="local/test",
            llm_settings=SimpleNamespace(),
            cancel_event=threading.Event(),
            completion_func=complete,
        )

        self.assertEqual(
            "Doctor eemahohkah paid twenty thousand francs.",
            result.text,
        )
        self.assertEqual("valid", result.plan["status"])
        self.assertEqual("guarded", result.plan["mode_used"])
        pronunciation = next(
            item for item in result.plan["decisions"] if item["action"] == "pronounce"
        )
        self.assertEqual("ee-mah-oh-kah", pronunciation["spoken"])

    def test_flexible_plan_with_broken_placeholders_falls_back_to_guarded(self):
        attempted_modes = []

        def complete(*, messages, **_kwargs):
            payload = json.loads(
                messages[-1]["content"].split("Plan this single speech sentence:\n", 1)[
                    1
                ]
            )
            flexible = "contextual speech-text editor" in messages[0]["content"]
            attempted_modes.append("flexible" if flexible else "guarded")
            response = {
                "case_id": payload["case_id"],
                "decisions": [
                    _decision_for(item) for item in payload["unresolved_candidates"]
                ],
                "discoveries": [],
            }
            if flexible:
                response["speech_template"] = "The model removed every placeholder."
            return json.dumps(response)

        result = plan_speech_text(
            "Imaoka arrived.",
            language="en",
            voice_language="en",
            mode="flexible",
            model_name="local/test",
            llm_settings=SimpleNamespace(),
            completion_func=complete,
        )

        self.assertEqual(["flexible", "guarded"], attempted_modes)
        self.assertEqual("guarded", result.plan["mode_used"])
        self.assertEqual("eemahohkah arrived.", result.text)
        self.assertFalse(result.plan["attempts"][0]["valid"])
        self.assertTrue(result.plan["attempts"][1]["valid"])

    def test_guarded_plan_retries_failed_deterministic_validation(self):
        calls = []

        def complete(*, messages, **_kwargs):
            calls.append(messages)
            payload = json.loads(
                messages[1]["content"].split("Plan this single speech sentence:\n", 1)[
                    1
                ]
            )
            if len(calls) == 1:
                return "{}"
            return json.dumps(
                {
                    "case_id": payload["case_id"],
                    "decisions": [
                        _decision_for(item) for item in payload["unresolved_candidates"]
                    ],
                    "discoveries": [],
                }
            )

        result = plan_speech_text(
            "Imaoka arrived.",
            language="en",
            voice_language="en",
            mode="guarded",
            model_name="local/test",
            llm_settings=SimpleNamespace(),
            max_attempts_per_mode=2,
            completion_func=complete,
        )

        self.assertEqual("valid", result.plan["status"])
        self.assertEqual(2, len(result.plan["attempts"]))
        self.assertIn("failed deterministic validation", calls[1][2]["content"])

    def test_reviewed_pronunciation_is_compiled_without_becoming_model_work(self):
        seen_payload = {}

        def complete(*, messages, **_kwargs):
            payload = json.loads(
                messages[-1]["content"].split("Plan this single speech sentence:\n", 1)[
                    1
                ]
            )
            seen_payload.update(payload)
            return json.dumps(
                {
                    "case_id": payload["case_id"],
                    "decisions": [],
                    "discoveries": [],
                }
            )

        result = plan_speech_text(
            "Imaoka arrived.",
            language="en",
            voice_language="en",
            mode="guarded",
            model_name="local/test",
            llm_settings=SimpleNamespace(),
            known_pronunciations=[
                {
                    "id": "entry-1",
                    "revision": 3,
                    "source_form": "Imaoka",
                    "phonetic": "ee-mah-oh-kah",
                }
            ],
            completion_func=complete,
        )

        self.assertEqual([], seen_payload["unresolved_candidates"])
        self.assertEqual(
            [
                {
                    "id": "K1",
                    "text": "Imaoka",
                    "spoken": "ee-mah-oh-kah",
                }
            ],
            seen_payload["reviewed_pronunciations"],
        )
        self.assertEqual("eemahohkah arrived.", result.text)
        self.assertEqual("entry-1", result.plan["known_pronunciations"][0]["entry_id"])
        self.assertEqual(3, result.plan["known_pronunciations"][0]["entry_revision"])

    def test_unicode_pronunciation_decision_is_validated_and_compiled(self):
        def complete(*, messages, **_kwargs):
            payload = json.loads(
                messages[-1]["content"].split("Plan this single speech sentence:\n", 1)[
                    1
                ]
            )
            decisions = []
            for item in payload["unresolved_candidates"]:
                decisions.append(
                    {
                        "span_id": item["id"],
                        "action": "pronounce",
                        "spoken": "łys-kon-syn"
                        if item["text"] == "Imaoka"
                        else "ee-mah-oh-kah",
                        "confidence": "high",
                    }
                )
            return json.dumps(
                {
                    "case_id": payload["case_id"],
                    "decisions": decisions,
                    "discoveries": [],
                }
            )

        result = plan_speech_text(
            "We visited Imaoka.",
            language="en",
            voice_language="en",
            mode="guarded",
            model_name="local/test",
            llm_settings=SimpleNamespace(),
            completion_func=complete,
        )

        self.assertEqual("We visited łyskonsyn.", result.text)
        self.assertEqual("valid", result.plan["status"])

    def test_unicode_pronunciation_discovery_is_validated_and_compiled(self):
        def complete(*, messages, **_kwargs):
            payload = json.loads(
                messages[-1]["content"].split("Plan this single speech sentence:\n", 1)[
                    1
                ]
            )
            return json.dumps(
                {
                    "case_id": payload["case_id"],
                    "decisions": [],
                    "discoveries": [
                        {
                            "start_token_id": "T3",
                            "end_token_id": "T3",
                            "source_text": "hello",
                            "action": "pronounce",
                            "spoken": "łys-kon-syn",
                            "confidence": "high",
                        }
                    ],
                }
            )

        result = plan_speech_text(
            "We saw hello.",
            language="en",
            voice_language="en",
            mode="guarded",
            model_name="local/test",
            llm_settings=SimpleNamespace(),
            completion_func=complete,
        )

        self.assertEqual("We saw łyskonsyn.", result.text)
        self.assertEqual("valid", result.plan["status"])

    def test_model_rejects_uncased_or_unsafe_pronunciation_output(self):
        def complete(*, messages, **_kwargs):
            payload = json.loads(
                messages[-1]["content"].split("Plan this single speech sentence:\n", 1)[
                    1
                ]
            )
            return json.dumps(
                {
                    "case_id": payload["case_id"],
                    "decisions": [
                        {
                            "span_id": item["id"],
                            "action": "pronounce",
                            "spoken": "Łys-kon-syn"
                            if item["text"] == "Imaoka"
                            else "łys--kon",
                            "confidence": "high",
                        }
                        for item in payload["unresolved_candidates"]
                    ],
                    "discoveries": [],
                }
            )

        result = plan_speech_text(
            "We visited Imaoka.",
            language="en",
            voice_language="en",
            mode="guarded",
            model_name="local/test",
            llm_settings=SimpleNamespace(),
            completion_func=complete,
        )

        self.assertEqual("We visited Imaoka.", result.text)
        self.assertEqual("safe_fallback", result.plan["status"])
        self.assertFalse(result.plan["attempts"][0]["valid"])
        self.assertTrue(
            any(
                "invalid pronunciation format" in error
                for error in result.plan["attempts"][0]["errors"]
            )
        )


if __name__ == "__main__":
    unittest.main()
