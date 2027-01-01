from __future__ import annotations

import asyncio
import inspect
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from pandrator_mcp.catalog import ACTION_CATALOG, RiskClass
from pandrator_mcp.clients.application import ApplicationClient
from pandrator_mcp.schemas.audiobook import (
    PreviewSpeechSegmentInput,
    SpeechSelectionContextInput,
)
from pandrator_mcp.schemas.speech_editor import (
    ApplySpeechSelectionBatchInput,
    PreviewSpeechSelectionBatchInput,
)
from pandrator_mcp.tools.audiobook import (
    get_speech_selection_context,
    preview_speech_segment,
    register_audiobook_tools,
)
from pandrator_mcp.tools.speech_editor import (
    apply_speech_selection_batch,
    preview_speech_selection_batch,
)

REVISION = "b" * 64


def test_inputs_are_flat_strict_and_bounded():
    preview = PreviewSpeechSegmentInput(
        session_id="session-1",
        revision_id="revision",
        segment_id="segment",
        generation_run_id="run",
        include_request=True,
    )
    assert preview.generation_run_id == "run"
    with pytest.raises(ValidationError):
        PreviewSpeechSegmentInput(session_id="session-1", revision_id=" ", segment_id="segment")


def test_handlers_call_dedicated_client_contracts_without_next_actions():
    application = Mock()
    application.preview_speech_segment.return_value = {"compilation_only": True}
    runtime = SimpleNamespace(require_application=lambda: application)

    preview = preview_speech_segment(
        runtime,
        PreviewSpeechSegmentInput(session_id="s", revision_id="r", segment_id="segment"),
    )
    assert preview.result == {"compilation_only": True}
    assert preview.next_actions == []
    application.preview_speech_segment.assert_called_once_with(
        "s",
        revision_id="r",
        segment_id="segment",
        generation_run_id=None,
        include_request=False,
    )


def test_registered_tools_have_flat_model_signatures():
    recorded = {}

    class Server:
        def tool(self, *, name, title, annotations):
            def register(function):
                recorded[name] = (function, title, annotations)
                return function

            return register

    register_audiobook_tools(
        Server(),
        None,
        lambda *args: args,
        read_only="read",
    )
    assert set(recorded) == {
        "pandrator_preview_speech_segment",
        "pandrator_get_speech_selection_context",
    }
    assert set(inspect.signature(recorded["pandrator_preview_speech_segment"][0]).parameters) == {
        "session_id",
        "revision_id",
        "segment_id",
        "generation_run_id",
        "include_request",
    }


def _selection(**changes):
    return {
        "session_id": "session/a",
        "revision_id": "revision-1",
        "segment_id": "segment-1",
        "expected_segment_revision": 2,
        "start": 0,
        "end": 12,
        **changes,
    }


def _preview(**changes):
    """The arguments of a preview of one change, as a client sends them."""

    change = _selection(**changes)
    return {"session_id": change.pop("session_id"), "changes": [change]}


def _sent(model):
    """The one change of a validated call, as it is sent on."""

    return model.changes[0].model_dump(mode="json", exclude_unset=True)


def test_selection_models_and_client_preserve_omission_and_null():
    whole = PreviewSpeechSelectionBatchInput(**_preview())
    assert _sent(whole) == {
        "revision_id": "revision-1",
        "segment_id": "segment-1",
        "expected_segment_revision": 2,
        "start": 0,
        "end": 12,
    }
    part = PreviewSpeechSelectionBatchInput(
        **_preview(start=3, end=8, voice=None, delivery={"instruction": None, "pace": "brisk"})
    )
    assert _sent(part)["voice"] is None
    assert _sent(part)["delivery"] == {"instruction": None, "pace": "brisk"}
    with pytest.raises(ValidationError):
        PreviewSpeechSelectionBatchInput(**_preview(start=4, end=4))
    with pytest.raises(ValidationError):
        PreviewSpeechSelectionBatchInput(**_preview(start=-1))
    with pytest.raises(ValidationError):
        ApplySpeechSelectionBatchInput(
            **_preview(), expected_preview_revision="bad", idempotency_key="selection-1"
        )
    with pytest.raises(ValidationError):
        PreviewSpeechSelectionBatchInput(**_preview(speaker="character"))

    client = object.__new__(ApplicationClient)
    client._request_json = Mock(return_value={"preview_revision": REVISION})
    client.preview_speech_selection_batch("session/a", body={"changes": [_sent(part)]})
    args, kwargs = client._request_json.call_args
    assert args[0].endswith("session%2Fa/speech-plan/selection-batch-preview")
    assert kwargs["body"]["changes"][0]["delivery"] == {"instruction": None, "pace": "brisk"}
    assert kwargs.get("idempotency_key") is None
    client.apply_speech_selection_batch(
        "session/a", body={"expected_preview_revision": REVISION}, idempotency_key="selection-1"
    )
    args, kwargs = client._request_json.call_args
    assert args[0].endswith("session%2Fa/speech-plan/selection-batch")
    assert kwargs["idempotency_key"] == "selection-1"
    assert ACTION_CATALOG.get("pandrator_preview_speech_selection_batch").risk == RiskClass.READ
    assert ACTION_CATALOG.get("pandrator_apply_speech_selection_batch").requires_idempotency

    context = SpeechSelectionContextInput(**_selection(start=2, end=5))
    client.get_speech_selection_context(
        "session/a", body=context.model_dump(exclude={"session_id"})
    )
    args, kwargs = client._request_json.call_args
    assert args[0].endswith("session%2Fa/speech-plan/selection-context")
    assert kwargs["body"] == context.model_dump(exclude={"session_id"})
    assert kwargs.get("idempotency_key") is None
    action = ACTION_CATALOG.get("pandrator_get_speech_selection_context")
    assert action.risk == RiskClass.READ
    assert action.downstream_operation_id == "getSpeechSelectionContext"


def test_cursor_cue_mcp_contract_preserves_an_empty_range_and_omitted_edits():
    context = SpeechSelectionContextInput(**_selection(start=4, end=4))
    cue = {"kind": "sigh", "position": "after"}
    preview = PreviewSpeechSelectionBatchInput(**_preview(start=4, end=4, vocal_event=cue))
    body = _sent(preview)
    assert body["start"] == body["end"] == context.start
    assert body["vocal_event"] == cue
    assert not {"speaker", "voice", "delivery", "speech_xml"} & body.keys()

    client = object.__new__(ApplicationClient)
    client._request_json = Mock(return_value={"preview_revision": REVISION})
    client.preview_speech_selection_batch("session/a", body={"changes": [body]})
    assert client._request_json.call_args.kwargs["body"] == {"changes": [body]}

    for patch in ({"voice": None}, {"delivery": {}}, {"speech_xml": None}, {"speaker": "narrator"}):
        with pytest.raises(ValidationError, match="cursor selection"):
            PreviewSpeechSelectionBatchInput(**_preview(start=4, end=4, vocal_event=cue, **patch))
    with pytest.raises(ValidationError, match="reversed"):
        SpeechSelectionContextInput(**_selection(start=5, end=4))


def test_selection_handlers_forward_backend_preview_token_and_partial_patch():
    application = Mock()
    application.preview_speech_selection_batch.return_value = {"preview_revision": REVISION}
    application.apply_speech_selection_batch.return_value = {"performance_plan": {"id": "plan-1"}}
    runtime = SimpleNamespace(require_application=lambda: application)
    arguments = PreviewSpeechSelectionBatchInput(**_preview())
    preview = preview_speech_selection_batch(runtime, arguments)
    assert preview.result["preview_revision"] == REVISION
    application.preview_speech_selection_batch.assert_called_once_with(
        "session/a", body={"changes": [_sent(arguments)], "detailed_preview": False}
    )
    applied = apply_speech_selection_batch(
        runtime,
        ApplySpeechSelectionBatchInput(
            **_preview(start=3, end=8, voice=None, delivery={"emotion": "curious"}),
            expected_preview_revision=preview.result["preview_revision"],
            idempotency_key="selection-apply-1",
        ),
    )
    assert applied.result["performance_plan"]["id"] == "plan-1"
    body = application.apply_speech_selection_batch.call_args.kwargs["body"]
    assert body["changes"][0]["voice"] is None
    assert body["changes"][0]["delivery"] == {"emotion": "curious"}
    assert body["expected_preview_revision"] == REVISION
    assert "idempotency_key" not in body
    application.get_speech_selection_context.return_value = {
        "markup_reference": {"root_tag": "segment"}
    }
    context = get_speech_selection_context(runtime, SpeechSelectionContextInput(**_selection()))
    assert context.result["markup_reference"] == {"root_tag": "segment"}
    application.get_speech_selection_context.assert_called_once_with(
        "session/a",
        body=SpeechSelectionContextInput(**_selection()).model_dump(exclude={"session_id"}),
    )


def test_selection_registered_mcp_schema_and_transport_preserve_optional_fields():
    from mcp import Client

    from pandrator_mcp.server import build_server

    async def exercise():
        application = Mock()
        application.preview_speech_selection_batch.return_value = {"preview_revision": REVISION}
        application.apply_speech_selection_batch.return_value = {
            "performance_plan": {"id": "plan-1"}
        }
        application.get_speech_selection_context.return_value = {
            "markup_reference": {"root_tag": "segment"}
        }
        runtime = SimpleNamespace(require_application=lambda: application)
        async with Client(build_server(runtime), mode="auto", raise_exceptions=True) as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            preview_schema = tools["pandrator_preview_speech_selection_batch"].input_schema
            apply_schema = tools["pandrator_apply_speech_selection_batch"].input_schema
            context_schema = tools["pandrator_get_speech_selection_context"].input_schema
            change_schema = preview_schema["$defs"]["SpeechSelectionChangeInput"]
            assert "delivery" in change_schema["properties"]
            assert "voice" in change_schema["properties"]
            assert "default" not in change_schema["properties"]["voice"]
            assert "default" not in change_schema["properties"]["delivery"]
            for field in ("voice_category", "speech_xml", "vocal_event", "enable_vocalizations"):
                assert field in change_schema["properties"]
                assert "default" not in change_schema["properties"][field]
            for schema in (preview_schema, apply_schema):
                change = schema["$defs"]["SpeechSelectionChangeInput"]
                revision_schema = change["properties"]["expected_sound_plan_revision"]
                assert "default" not in revision_schema
                integer_schema = next(
                    option for option in revision_schema["anyOf"] if option.get("type") == "integer"
                )
                assert integer_schema["minimum"] == 0
            assert "expected_segment_revision" in context_schema["required"]
            assert "object object" not in str(preview_schema)
            assert "expected_preview_revision" in apply_schema["required"]
            assert "idempotency_key" in apply_schema["required"]
            result = await client.call_tool("pandrator_preview_speech_selection_batch", _preview())
            assert not result.is_error
            body = application.preview_speech_selection_batch.call_args.kwargs["body"]["changes"][0]
            assert body == _sent(PreviewSpeechSelectionBatchInput(**_preview()))
            assert "expected_sound_plan_revision" not in body
            result = await client.call_tool(
                "pandrator_preview_speech_selection_batch",
                _preview(start=3, end=8, voice=None, delivery=None),
            )
            assert not result.is_error
            body = application.preview_speech_selection_batch.call_args.kwargs["body"]["changes"][0]
            assert body["voice"] is None
            assert body["delivery"] is None
            result = await client.call_tool(
                "pandrator_preview_speech_selection_batch",
                _preview(start=3, end=8, voice=None, delivery={"pace": "brisk"}),
            )
            assert not result.is_error
            body = application.preview_speech_selection_batch.call_args.kwargs["body"]["changes"][0]
            assert body["voice"] is None
            assert body["delivery"] == {"pace": "brisk"}
            result = await client.call_tool(
                "pandrator_preview_speech_selection_batch",
                _preview(
                    speaker="dialogue",
                    voice_category="female",
                    vocal_event={"kind": "pause", "duration_ms": 250},
                ),
            )
            assert not result.is_error
            body = application.preview_speech_selection_batch.call_args.kwargs["body"]["changes"][0]
            assert body["speaker"] == "dialogue"
            assert body["voice_category"] == "female"
            assert body["vocal_event"] == {"kind": "pause", "duration_ms": 250}
            result = await client.call_tool(
                "pandrator_preview_speech_selection_batch",
                _preview(
                    vocal_event={"kind": "laugh"},
                    enable_vocalizations=True,
                ),
            )
            assert not result.is_error
            assert (
                application.preview_speech_selection_batch.call_args.kwargs["body"]["changes"][0][
                    "enable_vocalizations"
                ]
                is True
            )
            result = await client.call_tool(
                "pandrator_preview_speech_selection_batch",
                _preview(
                    speech_xml='<segment id="segment-1">Some text</segment>',
                    expected_sound_plan_revision=0,
                ),
            )
            assert not result.is_error
            body = application.preview_speech_selection_batch.call_args.kwargs["body"]["changes"][0]
            assert body["speech_xml"].startswith("<segment")
            assert body["expected_sound_plan_revision"] == 0
            result = await client.call_tool(
                "pandrator_preview_speech_selection_batch",
                _preview(
                    speech_xml='<segment id="segment-1">Some text</segment>',
                    expected_sound_plan_revision=None,
                ),
            )
            assert not result.is_error
            assert (
                application.preview_speech_selection_batch.call_args.kwargs["body"]["changes"][0][
                    "expected_sound_plan_revision"
                ]
                is None
            )
            result = await client.call_tool(
                "pandrator_preview_speech_selection_batch",
                _preview(
                    vocal_event={"kind": "laugh"},
                    enable_vocalizations=False,
                ),
            )
            assert not result.is_error
            assert (
                application.preview_speech_selection_batch.call_args.kwargs["body"]["changes"][0][
                    "enable_vocalizations"
                ]
                is False
            )
            result = await client.call_tool("pandrator_get_speech_selection_context", _selection())
            assert not result.is_error
            assert application.get_speech_selection_context.call_args.kwargs["body"] == {
                "revision_id": "revision-1",
                "segment_id": "segment-1",
                "expected_segment_revision": 2,
                "start": 0,
                "end": 12,
            }
            forwarded = application.preview_speech_selection_batch.call_count
            invalid = await client.call_tool(
                "pandrator_preview_speech_selection_batch", _preview(start=8, end=8)
            )
            assert invalid.is_error
            assert application.preview_speech_selection_batch.call_count == forwarded
            for invalid_payload in (
                _preview(vocal_event=None),
                _preview(speech_xml=None),
                _preview(
                    speech_xml='<segment id="segment-1">Some text</segment>',
                    expected_sound_plan_revision=-1,
                ),
                _preview(speech_xml="<segment/>", vocal_event={"kind": "sigh"}),
                _preview(vocal_event={"kind": "sigh", "duration_ms": 100}),
                _preview(speaker="narrator", voice_category="female"),
            ):
                invalid = await client.call_tool(
                    "pandrator_preview_speech_selection_batch", invalid_payload
                )
                assert invalid.is_error
            assert application.preview_speech_selection_batch.call_count == forwarded
            result = await client.call_tool(
                "pandrator_apply_speech_selection_batch",
                {
                    **_preview(),
                    "expected_preview_revision": REVISION,
                    "idempotency_key": "selection-apply-2",
                },
            )
            assert not result.is_error
            assert (
                application.apply_speech_selection_batch.call_args.kwargs["idempotency_key"]
                == "selection-apply-2"
            )
            result = await client.call_tool(
                "pandrator_apply_speech_selection_batch",
                {
                    **_preview(
                        vocal_event={"kind": "laugh", "position": "after"},
                        enable_vocalizations=True,
                    ),
                    "expected_preview_revision": REVISION,
                    "idempotency_key": "selection-apply-3",
                },
            )
            assert not result.is_error
            assert application.apply_speech_selection_batch.call_args.kwargs["body"]["changes"][0][
                "vocal_event"
            ] == {
                "kind": "laugh",
                "position": "after",
            }
            assert (
                application.apply_speech_selection_batch.call_args.kwargs["body"]["changes"][0][
                    "enable_vocalizations"
                ]
                is True
            )
            result = await client.call_tool(
                "pandrator_apply_speech_selection_batch",
                {
                    **_preview(
                        speech_xml='<segment id="segment-1">Updated text</segment>',
                        expected_sound_plan_revision=0,
                    ),
                    "expected_preview_revision": REVISION,
                    "idempotency_key": "selection-apply-4",
                },
            )
            assert not result.is_error
            body = application.apply_speech_selection_batch.call_args.kwargs["body"]["changes"][0]
            assert body["speech_xml"].startswith("<segment")
            assert body["expected_sound_plan_revision"] == 0
            result = await client.call_tool(
                "pandrator_apply_speech_selection_batch",
                {
                    **_preview(
                        speech_xml='<segment id="segment-1">Updated text</segment>',
                        expected_sound_plan_revision=None,
                    ),
                    "expected_preview_revision": REVISION,
                    "idempotency_key": "selection-apply-5",
                },
            )
            assert not result.is_error
            assert (
                application.apply_speech_selection_batch.call_args.kwargs["body"]["changes"][0][
                    "expected_sound_plan_revision"
                ]
                is None
            )
            applied = application.apply_speech_selection_batch.call_count
            for invalid_selection in (
                _preview(
                    speech_xml='<segment id="segment-1">Updated text</segment>',
                    expected_sound_plan_revision=-1,
                ),
            ):
                invalid = await client.call_tool(
                    "pandrator_apply_speech_selection_batch",
                    {
                        **invalid_selection,
                        "expected_preview_revision": REVISION,
                        "idempotency_key": "selection-apply-invalid",
                    },
                )
                assert invalid.is_error
            assert application.apply_speech_selection_batch.call_count == applied

    asyncio.run(exercise())


def test_a_sound_plan_revision_without_markup_is_refused():
    """It guards an edit of the markup; on its own nothing would check it."""

    cue = {"kind": "sigh"}
    for changes in ({}, {"start": 4, "end": 4, "vocal_event": cue}):
        with pytest.raises(ValidationError):
            PreviewSpeechSelectionBatchInput(**_preview(expected_sound_plan_revision=1, **changes))
