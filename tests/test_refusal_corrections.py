"""Spent usage survives a later refusal or cancellation, and wait wording is plain."""

from __future__ import annotations

import threading
from unittest.mock import patch

import pytest

from pandrator.logic import llm_handler, retry_utils


def _empty_answer_with_cost():
    return {
        "id": "chatcmpl-empty",
        "model": "gpt-5.4-mini",
        "choices": [
            {
                "message": {"role": "assistant", "content": ""},
                "finish_reason": "length",
            }
        ],
        "usage": {
            "prompt_tokens": 8,
            "completion_tokens": 5,
            "total_tokens": 13,
            "cost": 0.02,
        },
    }


def _request():
    return {
        "messages": [{"role": "user", "content": "hi"}],
        "model_name": "openai/gpt-5.4-mini",
        "llm_settings": {
            "llm_max_attempts": 3,
            "provider_configs": [],
        },
    }


def test_a_later_refusal_keeps_the_usage_spent_by_an_empty_answer():
    class Refused(RuntimeError):
        status_code = 401

    answers = iter([_empty_answer_with_cost(), Refused("invalid key")])

    def completion(**_kwargs):
        answer = next(answers)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    with (
        patch(
            "pandrator.logic.llm_handler._get_litellm_clients",
            return_value=(completion, None),
        ),
        patch("pandrator.logic.llm_handler.wait_for_retry", return_value=True),
    ):
        with pytest.raises(llm_handler.LLMRequestError) as raised:
            llm_handler.chat_completion_with_metadata(**_request())

    error = raised.value
    assert error.status_code == 401
    assert error.result is not None
    assert error.result.content == ""
    assert error.result.model
    assert error.result.cost == pytest.approx(0.02)
    assert error.result.cost_source == "response_usage"
    assert error.result.usage["provider_response_count"] == 1
    assert error.result.usage["prompt_tokens"] == 8
    assert error.result.usage["completion_tokens"] == 5


def test_cancellation_after_an_answer_keeps_its_usage_on_the_interruption():
    cancelled = threading.Event()

    def completion(**_kwargs):
        return _empty_answer_with_cost()

    def wait(delay, cancel_event=None):
        del delay
        cancel_event.set()
        return False

    with (
        patch(
            "pandrator.logic.llm_handler._get_litellm_clients",
            return_value=(completion, None),
        ),
        patch("pandrator.logic.llm_handler.wait_for_retry", side_effect=wait),
    ):
        with pytest.raises(InterruptedError) as raised:
            llm_handler.chat_completion_with_metadata(
                cancel_event=cancelled,
                **_request(),
            )

    error = raised.value
    assert error.result is not None
    assert error.result.cost == pytest.approx(0.02)
    assert error.result.usage["provider_response_count"] == 1
    assert error.result.usage["prompt_tokens"] == 8


def test_cancellation_while_the_provider_answers_keeps_its_usage_and_raises():
    cancelled = threading.Event()

    def completion(**_kwargs):
        cancelled.set()
        return {
            "id": "chatcmpl-answer",
            "model": "gpt-5.4-mini",
            "choices": [
                {
                    "message": {"role": "assistant", "content": "OK"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 2, "completion_tokens": 1},
            "_hidden_params": {"response_cost": 0.05},
        }

    with patch(
        "pandrator.logic.llm_handler._get_litellm_clients",
        return_value=(completion, None),
    ):
        with pytest.raises(InterruptedError) as raised:
            llm_handler.chat_completion_with_metadata(
                cancel_event=cancelled,
                **_request(),
            )

    error = raised.value
    assert error.result is not None
    assert error.result.content == ""
    assert error.result.cost == pytest.approx(0.05)
    assert error.result.usage["provider_response_count"] == 1


def test_an_attempt_that_never_answered_leaves_no_partial_result():
    class Refused(RuntimeError):
        status_code = 401

    def completion(**_kwargs):
        raise Refused("invalid key")

    with patch(
        "pandrator.logic.llm_handler._get_litellm_clients",
        return_value=(completion, None),
    ):
        with pytest.raises(llm_handler.LLMRequestError) as raised:
            llm_handler.chat_completion_with_metadata(**_request())

    assert raised.value.result is None


def test_local_spent_totals_merge_with_the_errors_partial_result():
    partial = llm_handler.ChatCompletionResult(
        model="openai/gpt-5.4-mini",
        usage={"prompt_tokens": 3, "provider_response_count": 2},
        cost=0.02,
        cost_source="response_usage",
    )
    error = llm_handler.LLMRequestError("later refusal", status_code=401, result=partial)
    summary = llm_handler.completion_result_summary(
        model="openai/gpt-5.4-mini",
        cost=0.04,
        response_count=1,
        cost_sources=["fixture"],
        usage={"prompt_tokens": 4, "completion_tokens": 2},
    )

    combined = llm_handler.carry_completion_usage(error, summary)

    assert combined is not None and error.result is combined
    assert combined.cost == pytest.approx(0.06)
    assert combined.cost_source == "fixture,response_usage"
    assert combined.usage["prompt_tokens"] == 7
    assert combined.usage["completion_tokens"] == 2
    assert combined.usage["provider_response_count"] == 3


@pytest.mark.parametrize("stage", ["correction", "translation"])
def test_dubbing_retains_usage_from_earlier_protocol_attempts(stage):
    from pandrator.logic.dubbing import llm_correction, llm_translation
    from pandrator.logic.llm_handler import ChatCompletionResult, LLMRequestError

    srt = "1\n00:00:01,000 --> 00:00:02,000\nHello world.\n"
    provider = {
        "id": "lm",
        "name": "lm",
        "provider": "openai",
        "api_base": "http://127.0.0.1:9/v1",
        "api_key": "sk-testkey-123456",
        "is_custom": True,
        "models": ["m"],
    }
    settings = {
        "correction_model" if stage == "correction" else "translation_model": "custom:lm/m",
        "original_language": "English",
        "llm_provider_configs": [provider],
        "request_timeout_seconds": 5,
        "char_limit": 6000,
        "max_segments_per_batch": 40,
        "context": True,
        "glossary_enabled": False,
    }
    if stage == "translation":
        settings.update({"translation_backend": "llm", "target_language": "de"})
    calls = []

    def completion(**_kwargs):
        calls.append(1)
        if len(calls) == 1:
            return ChatCompletionResult(
                content="not json",
                usage={"prompt_tokens": 4, "completion_tokens": 2},
                cost=0.03,
                cost_source="fixture",
            )
        raise LLMRequestError(
            "later refusal",
            status_code=401,
            result=ChatCompletionResult(
                model="openai/m",
                usage={
                    "prompt_tokens": 5,
                    "completion_tokens": 1,
                    "provider_response_count": 2,
                },
                cost=0.07,
                cost_source="response_usage",
            ),
        )

    run = (
        llm_correction.correct_srt_content
        if stage == "correction"
        else llm_translation.translate_srt_content
    )
    with pytest.raises(LLMRequestError) as raised:
        run(srt, settings, completion_func=completion)
    assert len(calls) == 2
    spent = raised.value.result
    assert spent is not None
    assert spent.cost == pytest.approx(0.1)
    assert spent.cost_source == "fixture,response_usage"
    assert spent.usage["prompt_tokens"] == 9
    assert spent.usage["completion_tokens"] == 3
    assert spent.usage["provider_response_count"] == 3


@pytest.mark.parametrize("stage", ["correction", "translation"])
def test_dubbing_partial_summary_counts_provider_responses(stage):
    from pandrator.logic.dubbing import llm_correction, llm_translation
    from pandrator.logic.llm_handler import ChatCompletionResult, LLMRequestError

    srt = "1\n00:00:01,000 --> 00:00:02,000\nHello world.\n"
    provider = {
        "id": "lm",
        "name": "lm",
        "provider": "openai",
        "api_base": "http://127.0.0.1:9/v1",
        "api_key": "sk-testkey-123456",
        "is_custom": True,
        "models": ["m"],
    }
    settings = {
        "correction_model" if stage == "correction" else "translation_model": "custom:lm/m",
        "original_language": "English",
        "llm_provider_configs": [provider],
        "request_timeout_seconds": 5,
        "char_limit": 6000,
        "max_segments_per_batch": 40,
        "context": True,
        "glossary_enabled": False,
    }
    if stage == "translation":
        settings.update({"translation_backend": "llm", "target_language": "de"})
    calls = []

    def completion(**_kwargs):
        calls.append(1)
        if len(calls) == 1:
            return ChatCompletionResult(
                content="not json",
                usage={
                    "prompt_tokens": 4,
                    "completion_tokens": 2,
                    "provider_response_count": 3,
                },
                cost=0.03,
                cost_source="fixture",
            )
        raise LLMRequestError(
            "later refusal",
            status_code=401,
            result=ChatCompletionResult(
                model="openai/m",
                usage={
                    "prompt_tokens": 5,
                    "completion_tokens": 1,
                    "provider_response_count": 2,
                },
                cost=0.07,
                cost_source="response_usage",
            ),
        )

    run = (
        llm_correction.correct_srt_content
        if stage == "correction"
        else llm_translation.translate_srt_content
    )
    with pytest.raises(LLMRequestError) as raised:
        run(srt, settings, completion_func=completion)
    spent = raised.value.result
    assert spent is not None
    assert spent.cost == pytest.approx(0.1)
    assert spent.usage["provider_response_count"] == 5


def test_source_cleaning_partial_summary_counts_provider_responses():
    from pandrator.logic.source_cleaning import agent as cleaning_agent

    agent_result = cleaning_agent.SourceCleaningAgentResult()
    cleaning_agent._record_llm_call(
        agent_result,
        1,
        {
            "usage": {
                "prompt_tokens": 4,
                "completion_tokens": 2,
                "provider_response_count": 3,
            },
            "cost": 0.03,
            "cost_source": "fixture",
        },
    )
    summary = cleaning_agent._agent_usage_summary(agent_result, "openai/gpt-5.4-mini")
    assert summary is not None
    assert summary.cost == pytest.approx(0.03)
    assert summary.usage["provider_response_count"] == 3


def test_sum_completion_results_keeps_fractional_usage_cost():
    first = llm_handler.ChatCompletionResult(
        content="",
        usage={"prompt_tokens": 1, "cost": 0.02},
        cost=0.02,
        cost_source="fixture",
    )
    second = llm_handler.ChatCompletionResult(
        content="",
        usage={"prompt_tokens": 1, "cost": 0},
        cost=0,
        cost_source="fixture",
    )
    combined = llm_handler.sum_completion_results([first, second])
    assert combined is not None
    assert combined.usage["cost"] == pytest.approx(0.02)


@pytest.mark.parametrize("stage", ["correction", "translation"])
def test_dubbing_merges_partial_usage_from_failed_sibling_workers(stage):
    import threading

    from pandrator.logic.dubbing import llm_correction, llm_translation
    from pandrator.logic.llm_handler import ChatCompletionResult, LLMRequestError

    srt = (
        "1\n00:00:01,000 --> 00:00:02,000\nFirst line.\n\n"
        "2\n00:00:12,000 --> 00:00:13,000\nSecond line.\n\n"
        "3\n00:00:23,000 --> 00:00:24,000\nThird line.\n"
    )
    provider = {
        "id": "lm",
        "name": "lm",
        "provider": "openai",
        "api_base": "http://127.0.0.1:9/v1",
        "api_key": "sk-testkey-123456",
        "is_custom": True,
        "models": ["m"],
    }
    settings = {
        "correction_model" if stage == "correction" else "translation_model": "custom:lm/m",
        "original_language": "English",
        "llm_provider_configs": [provider],
        "request_timeout_seconds": 5,
        "char_limit": 6000,
        "max_segments_per_batch": 1,
        "llm_concurrent_calls": 3,
        "context": True,
        "glossary_enabled": False,
    }
    if stage == "translation":
        settings.update({"translation_backend": "llm", "target_language": "de"})
    barrier = threading.Barrier(3, timeout=5)

    def completion(**_kwargs):
        barrier.wait()
        raise LLMRequestError(
            "refused",
            status_code=401,
            result=ChatCompletionResult(
                model="openai/m",
                usage={"prompt_tokens": 3, "provider_response_count": 1},
                cost=0.02,
                cost_source="response_usage",
            ),
        )

    run = (
        llm_correction.correct_srt_content
        if stage == "correction"
        else llm_translation.translate_srt_content
    )
    with pytest.raises(LLMRequestError) as raised:
        run(srt, settings, completion_func=completion)
    spent = raised.value.result
    assert spent is not None
    assert spent.cost == pytest.approx(0.06)
    assert spent.usage["prompt_tokens"] == 9


def test_passage_wording_uses_plain_grammatical_singular_and_plural():
    from pandrator.web.providers.tts_optimization import (
        own_words_message,
        replan_passages_message,
    )

    assert own_words_message(1) == (
        "1 passage keeps its own words: the model's answer for it could not be used"
    )
    assert own_words_message(3) == (
        "3 passages keep their own words: the model's answer for them could not be used"
    )
    assert replan_passages_message(1) == (
        "Planning 1 passage again that the model could not plan before"
    )
    assert replan_passages_message(3) == (
        "Planning 3 passages again that the model could not plan before"
    )


def test_rate_limit_wait_sentence_covers_minutes_hours_and_singular():
    assert retry_utils.rate_limit_wait_sentence(67 * 60, 15 * 60) == (
        "The provider's rate limit ends in about 67 minutes, and Pandrator "
        "waits at most 15 minutes. Continue the run after that."
    )
    assert retry_utils.rate_limit_wait_sentence(60, 60) == (
        "The provider's rate limit ends in about 1 minute, and Pandrator "
        "waits at most 1 minute. Continue the run after that."
    )
    assert retry_utils.rate_limit_wait_sentence(61, 300) == (
        "The provider's rate limit ends in about 2 minutes, and Pandrator "
        "waits at most 5 minutes. Continue the run after that."
    )
    assert retry_utils.rate_limit_wait_sentence(119 * 60 + 1, 300) == (
        "The provider's rate limit ends in about 2 hours, and Pandrator "
        "waits at most 5 minutes. Continue the run after that."
    )
    assert retry_utils.rate_limit_wait_sentence(3 * 3600, 300) == (
        "The provider's rate limit ends in about 3 hours, and Pandrator "
        "waits at most 5 minutes. Continue the run after that."
    )


@pytest.mark.parametrize("stage", ["correction", "translation"])
@pytest.mark.parametrize("finish_reason", ["stop", "length"])
def test_unusable_answers_leave_what_they_cost(stage, finish_reason):
    from pandrator.logic.dubbing import llm_correction, llm_translation
    from pandrator.logic.llm_handler import ChatCompletionResult

    calls = []

    def completion(**_kwargs):
        calls.append(1)
        return ChatCompletionResult(
            content="not json",
            finish_reason=finish_reason,
            usage={"prompt_tokens": 4, "completion_tokens": 2, "provider_response_count": 1},
            cost=0.03,
            cost_source="fixture",
        )

    run, model = (
        (llm_correction.correct_srt_content, "correction_model")
        if stage == "correction"
        else (llm_translation.translate_srt_content, "translation_model")
    )
    with pytest.raises(ValueError) as raised:
        run(
            "1\n00:00:01,000 --> 00:00:02,000\nHello world.\n",
            {
                model: "custom:lm/m",
                "original_language": "English",
                "target_language": "de",
                "translation_backend": "llm",
                "llm_provider_configs": [
                    {
                        "id": "lm",
                        "name": "lm",
                        "provider": "openai",
                        "api_base": "http://127.0.0.1:9/v1",
                        "is_custom": True,
                        "models": ["m"],
                    }
                ],
            },
            completion_func=completion,
        )

    # A cut-off answer would be cut off again, so it is asked for only once.
    assert len(calls) == (1 if finish_reason == "length" else 3)
    spent = raised.value.result
    assert spent.cost == pytest.approx(0.03 * len(calls))
    assert spent.usage["provider_response_count"] == len(calls)
