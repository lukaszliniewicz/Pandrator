"""TrustedRouter requests, captured at the HTTP layer after LiteLLM builds them."""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest

from pandrator.logic import llm_handler

BASE = "https://api.trustedrouter.com/v1"
KEY = "sk-tr-synthetic"
OTHER_KEY = "sk-key-of-another-service"


@pytest.fixture(autouse=True)
def other_services(monkeypatch):
    """Another program's OpenAI settings must reach nobody but OpenAI."""
    monkeypatch.setenv("OPENAI_API_KEY", OTHER_KEY)
    monkeypatch.setenv("OPENAI_BASE_URL", "https://elsewhere.example.test/v1")
    monkeypatch.setenv("OPENROUTER_API_KEY", OTHER_KEY)
    monkeypatch.delenv("TRUSTEDROUTER_API_KEY", raising=False)


@pytest.fixture
def sent(monkeypatch):
    requests = []

    def send(_client, request, **_kwargs):
        if "model_prices" not in str(request.url):
            requests.append(request)
        return httpx.Response(
            200,
            json={
                "id": "answer",
                "object": "chat.completion",
                "created": 1,
                "model": "some-model",
                "data": [{"id": "trustedrouter/auto"}, {"id": "openai/gpt-5.4-mini"}],
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": "OK"},
                    }
                ],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
            request=request,
        )

    monkeypatch.setattr(httpx.Client, "send", send)
    return requests


def ask(model_name, **provider):
    settings = SimpleNamespace(
        provider_configs=[
            {"id": "mine", "provider": "trustedrouter", "api_base": BASE, "api_key": KEY, **provider}
        ]
    )
    result = llm_handler.chat_completion_with_metadata(
        messages=[{"role": "user", "content": "Hello"}],
        model_name=model_name,
        llm_settings=settings,
    )
    assert result.content == "OK", result.error_message


@pytest.mark.parametrize(
    "model_id", ["openai/gpt-5.4-mini", "anthropic/claude-sonnet-5.6", "trustedrouter/auto"]
)
@pytest.mark.parametrize("api_base", [BASE, ""])
def test_a_request_keeps_the_full_model_name(sent, model_id, api_base):
    ask(f"custom:mine/{model_id}", api_base=api_base)
    assert [str(request.url) for request in sent] == [f"{BASE}/chat/completions"]
    assert json.loads(sent[0].content)["model"] == model_id
    assert sent[0].headers["authorization"] == f"Bearer {KEY}"
    assert sent[0].headers["x-title"] == "Pandrator"


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("trustedrouter/auto", "trustedrouter/auto"),
        ("trustedrouter/trustedrouter/auto", "trustedrouter/auto"),
        ("trustedrouter/openai/gpt-5.4-mini", "openai/gpt-5.4-mini"),
    ],
)
def test_a_saved_profile_is_used_for_a_model_named_without_custom(sent, name, expected):
    ask(name, id="trustedrouter")
    assert str(sent[0].url) == f"{BASE}/chat/completions"
    assert json.loads(sent[0].content)["model"] == expected
    assert sent[0].headers["authorization"] == f"Bearer {KEY}"


def test_no_other_key_stands_in_for_a_missing_one(sent):
    ask("custom:mine/openai/gpt-5.4-mini", api_key="")
    assert sent[0].headers["authorization"] == f"Bearer {llm_handler.PLACEHOLDER_API_KEY}"


def test_the_chosen_effort_is_sent_for_a_model_litellm_does_not_know(sent):
    model = {"id": "z-ai/glm-5.3", "default_reasoning_effort": "low"}
    ask("custom:mine/z-ai/glm-5.3", models=[model])
    assert json.loads(sent[0].content)["reasoning_effort"] == "low"


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("trustedrouter/auto", "trustedrouter/auto"),
        ("trustedrouter/deepseek/deepseek-r1", "deepseek/deepseek-r1"),
    ],
)
def test_a_model_can_be_named_with_only_the_variable_set(sent, monkeypatch, name, expected):
    assert not llm_handler.validate_model_credentials(name).ok
    monkeypatch.setenv("TRUSTEDROUTER_API_KEY", KEY)
    assert llm_handler.validate_model_credentials(name).ok
    llm_handler.chat_completion_with_metadata(
        messages=[{"role": "user", "content": "Hello"}], model_name=name
    )
    assert str(sent[0].url) == f"{BASE}/chat/completions"
    assert json.loads(sent[0].content)["model"] == expected
    assert sent[0].headers["authorization"] == f"Bearer {KEY}"


def test_the_effort_of_a_task_is_sent_for_a_model_without_a_record(sent, monkeypatch):
    monkeypatch.setenv("TRUSTEDROUTER_API_KEY", KEY)
    answer = llm_handler.process_text(
        "Hello",
        "Correct this: ",
        model_name="trustedrouter/deepseek/deepseek-r1",
        llm_settings=SimpleNamespace(reasoning_effort="low"),
    )
    assert answer == "OK"
    assert json.loads(sent[0].content)["reasoning_effort"] == "low"


@pytest.mark.parametrize("api_base", [BASE, f"{BASE}/models", ""])
def test_the_public_text_model_list_is_read_without_the_key(sent, api_base):
    found = llm_handler.discover_provider_models(
        {"provider": "trustedrouter", "api_base": api_base, "api_key": KEY}
    )
    assert found.source == "endpoint"
    assert found.models == ("trustedrouter/auto", "openai/gpt-5.4-mini")
    assert str(sent[0].url) == f"{BASE}/models?output_modalities=text"
    assert "authorization" not in sent[0].headers
