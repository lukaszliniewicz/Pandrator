"""Execution-local credential redaction without database or provider access."""

from __future__ import annotations

from contextvars import Context
from typing import Any, cast
from unittest.mock import Mock

import pytest

from pandrator.web.credentials import SecretRedactor


def _redactor(
    monkeypatch: pytest.MonkeyPatch,
    cached_values: tuple[str, ...] = (),
) -> tuple[SecretRedactor, Mock]:
    redactor = object.__new__(SecretRedactor)
    values = Mock(return_value=cached_values)
    monkeypatch.setattr(redactor, "values", cast(Any, values))
    return redactor, values


def test_current_secret_is_redacted_even_after_old_values_were_cached(
    monkeypatch: pytest.MonkeyPatch,
):
    previous_secret = "previous-workspace-key-1234"
    rotated_secret = "rotated-workspace-key-5678"
    redactor, cached_values = _redactor(monkeypatch, (previous_secret,))

    assert redactor.values() == (previous_secret,)
    with redactor.scoped_values((rotated_secret,)):
        assert redactor.redact(f"provider rejected {rotated_secret}") == (
            "provider rejected [REDACTED]"
        )
        assert redactor.redact(f"old credential {previous_secret}") == (
            "old credential [REDACTED]"
        )

    assert redactor.redact(rotated_secret) == rotated_secret
    assert cached_values.call_count == 4


def test_scoped_values_do_not_refresh_or_mutate_the_secret_cache(
    monkeypatch: pytest.MonkeyPatch,
):
    redactor, cached_values = _redactor(monkeypatch)

    with redactor.scoped_values(("current-workspace-secret-1234",)):
        assert cached_values.call_count == 0

    assert cached_values.call_count == 0


def test_nested_scopes_restore_after_success_and_exception(
    monkeypatch: pytest.MonkeyPatch,
):
    redactor, _cached_values = _redactor(monkeypatch)
    outer_secret = "outer-operation-secret-1234"
    inner_secret = "inner-operation-secret-5678"
    error_secret = "error-operation-secret-9012"

    with redactor.scoped_values((outer_secret,)):
        assert redactor.redact(outer_secret) == "[REDACTED]"
        with redactor.scoped_values((inner_secret,)):
            assert redactor.redact(f"{outer_secret}|{inner_secret}") == (
                "[REDACTED]|[REDACTED]"
            )
        assert redactor.redact(outer_secret) == "[REDACTED]"
        assert redactor.redact(inner_secret) == inner_secret

        with pytest.raises(RuntimeError, match="provider failed"):
            with redactor.scoped_values((error_secret,)):
                assert redactor.redact(error_secret) == "[REDACTED]"
                raise RuntimeError("provider failed")

        assert redactor.redact(outer_secret) == "[REDACTED]"
        assert redactor.redact(error_secret) == error_secret

    assert redactor.redact(outer_secret) == outer_secret


def test_scoped_values_are_isolated_to_the_current_context(
    monkeypatch: pytest.MonkeyPatch,
):
    secret = "single-operation-secret-1234"
    redactor, _cached_values = _redactor(monkeypatch)

    with redactor.scoped_values((secret,)):
        assert redactor.redact(secret) == "[REDACTED]"
        other_context_result = Context().run(redactor.redact, secret)

    assert other_context_result == secret
    assert redactor.redact(secret) == secret


def test_scoped_values_redact_scalar_and_recursive_values(
    monkeypatch: pytest.MonkeyPatch,
):
    secret = "recursive-operation-secret-1234"
    redactor, _cached_values = _redactor(monkeypatch)

    with redactor.scoped_values((secret,)):
        assert redactor.redact(secret) == "[REDACTED]"
        assert redactor.redact_value(
            {
                "message": secret,
                "items": [secret, {"details": secret}],
                "count": 2,
            }
        ) == {
            "message": "[REDACTED]",
            "items": ["[REDACTED]", {"details": "[REDACTED]"}],
            "count": 2,
        }

def test_short_placeholder_keys_leave_words_alone_but_hide_sensitive_fields(
    monkeypatch: pytest.MonkeyPatch,
):
    from pandrator.web.credentials import SecretRedactor, redact_secret_text

    assert (
        redact_secret_text("The latest contest and sessions/ab/test.wav", ["test"])
        == "The latest contest and sessions/ab/test.wav"
    )
    assert redact_secret_text("test", ["test"]) == "test"
    assert redact_secret_text("api_key=test", ["test"]) == "api_key=[REDACTED]"
    for placeholder in ("sk-placeholder", "lm-studio", "ollama", "none", "test"):
        assert (
            redact_secret_text(f"using {placeholder} here", [placeholder])
            == f"using {placeholder} here"
        )
        assert redact_secret_text(placeholder, [placeholder]) == placeholder
    assert (
        redact_secret_text("Bearer sk-placeholder", ["sk-placeholder"])
        == "Bearer sk-placeholder"
    )

    redactor = object.__new__(SecretRedactor)
    monkeypatch.setattr(redactor, "values", lambda: ("test",))
    assert redactor.redact_value(
        {
            "title": "The latest contest",
            "path": "sessions/ab/test.wav",
            "api_key": "test",
            "note": "test",
        }
    ) == {
        "title": "The latest contest",
        "path": "sessions/ab/test.wav",
        "note": "test",
    }


def test_short_secret_values_are_hidden_as_whole_words_only():
    from pandrator.web.credentials import redact_secret_text

    assert (
        redact_secret_text("The latest contest", ["test"]) == "The latest contest"
    )
    assert (
        redact_secret_text("key hunter2 was refused", ["hunter2"])
        == "key [REDACTED] was refused"
    )
    assert (
        redact_secret_text("wrong password: hunter2", ["hunter2"])
        == "wrong password: [REDACTED]"
    )
    assert (
        redact_secret_text(
            "shunter2 hunter2s hunter22 prefix_hunter2_suffix prefix-hunter2-suffix",
            ["hunter2"],
        )
        == "shunter2 hunter2s hunter22 prefix_[REDACTED]_suffix prefix-[REDACTED]-suffix"
    )


@pytest.mark.parametrize(
    "secret",
    [
        "sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890",
        "sk-ant-api03-ABCDEFGHIJKLMNOPQRSTUVWXYZ123456",
        "AIzaSyA1234567890abcdefghijklmnopqrstuv",
        "gsk_ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890",
        "sk-or-v1-ABCDEFGHIJKLMNOPQRSTUVWXYZ123456",
        "hf_ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890",
        "xai-ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890",
        "0123456789abcdef0123456789abcdef",
    ],
)
def test_real_key_forms_are_still_redacted(secret: str):
    from pandrator.web.credentials import redact_secret_text

    assert secret not in redact_secret_text(f"provider failed with {secret} inside", [secret])
    if secret.startswith(("sk-", "AIza", "gsk_", "xai-", "hf_")):
        assert secret not in redact_secret_text(f"provider failed with {secret} inside", [])

