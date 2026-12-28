"""A finished translation becomes the speech input of a dub without a stored choice."""

from __future__ import annotations

import asyncio
import json
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

import pytest
import requests
from mcp import Client
from pydub import AudioSegment

from pandrator.web.accounts.execution_actor import HostActor, execution_actor_scope
from pandrator.web.api import create_app
from pandrator.web.auth import BootstrapTokenStore
from pandrator.web.jobs import Worker
from pandrator.web.tts_providers import TtsBatchResult, TtsCapabilities
from pandrator_mcp.clients.application import ApplicationClient
from pandrator_mcp.context import build_runtime
from pandrator_mcp.credentials import CredentialResolver
from pandrator_mcp.server import build_server
from pandrator_mcp.settings import McpSettings
from tests.test_mcp_application_client import FakeResponse, local_registry
from tests.web_test_support import prepare_web_test_data_root

CATALOG = {
    "services": [
        {
            "id": "fixture_tts",
            "name": "Fixture TTS",
            "available": True,
            "models": ["fixture-model"],
            "model_catalog": [{"id": "fixture-model", "voice_mode": "prebuilt"}],
            "voices": ["Fixture Voice"],
        }
    ]
}

SOURCE = (
    "1\n00:00:00,000 --> 00:00:01,500\nWelcome to the workshop.\n\n"
    "2\n00:00:02,000 --> 00:00:03,500\nToday we make a tide table.\n"
)


class BridgeSession(requests.Session):
    """Carry application HTTP calls into a Flask test client in-process."""

    def __init__(self, http: object) -> None:
        super().__init__()
        self.http = http

    def get(self, url: str, **options: object) -> FakeResponse:
        return self.request("GET", url, **options)

    def request(
        self,
        method: str,
        url: str,
        data: bytes | None = None,
        headers: dict[str, str] | None = None,
        params: object = None,
        **_options: object,
    ) -> FakeResponse:
        answer = self.http.open(  # type: ignore[attr-defined]
            urlsplit(url).path,
            method=method,
            data=data,
            headers=dict(headers or {}),
            query_string=params,
        )
        return FakeResponse(answer.status_code, body=answer.get_data())


@pytest.fixture
def dub_app(tmp_path: Path):
    paths = prepare_web_test_data_root(tmp_path / "data")
    tokens = BootstrapTokenStore()
    token = tokens.issue()
    app = create_app(data_root=paths.root, testing=True, bootstrap_tokens=tokens)
    http = app.test_client()
    csrf = http.post("/api/v1/auth/bootstrap", json={"token": token}).get_json()[
        "csrf_token"
    ]
    client = ApplicationClient(
        local_registry("http://127.0.0.1:8097").bind("local"),
        CredentialResolver(()),
        session=BridgeSession(http),
        local_bootstrap=lambda _target, _session: csrf,
    )
    runtime = build_runtime(
        McpSettings(
            target_name="unconfigured",
            configuration_path=tmp_path / "missing.json",
        )
    )
    runtime.application = client
    runtime.startup_error = None
    extension = app.extensions["pandrator"]
    try:
        yield SimpleNamespace(runtime=runtime, extension=extension)
    finally:
        extension["services"].close()


@contextmanager
def _speech_stand_in(extension):
    handlers = extension["workflow_handlers"]
    spoken: list[str] = []

    def synthesize(text, _settings, **_kwargs):
        spoken.append(text)
        return AudioSegment.silent(duration=20)

    def synthesize_batch(items, **_kwargs):
        for item in items:
            spoken.append(item.text)
            yield TtsBatchResult(id=item.id, audio=AudioSegment.silent(duration=20))

    capabilities = TtsCapabilities(
        batch_synthesis=False,
        streaming_batch=False,
        default_batch_size=1,
        max_batch_size=1,
    )
    with (
        patch.object(handlers.tts_providers, "synthesize", side_effect=synthesize),
        patch.object(
            handlers.tts_providers, "synthesize_batch", side_effect=synthesize_batch
        ),
        patch.object(
            handlers.tts_providers, "synthesis_capabilities", return_value=capabilities
        ),
        patch(
            "pandrator.web.tts_providers.TtsCatalogueService.snapshot",
            return_value=(CATALOG, 1),
        ),
        patch(
            "pandrator.web.tts_providers.TtsCatalogueService.service_detail",
            return_value=({"revision": 1, "service": CATALOG["services"][0]}, 1),
        ),
    ):
        yield spoken


def _parse(result, name: str) -> tuple[bool, dict]:
    text = result.content[0].text
    prefix = f"Error executing tool {name}: "
    if result.is_error and text.startswith(prefix):
        text = text[len(prefix) :]
    return result.is_error, json.loads(text)


async def _start_dub(client, name: str) -> str:
    key = name.lower().replace(" ", "-")
    failed, payload = _parse(
        await client.call_tool(
            "pandrator_create_session",
            {
                "name": name,
                "workflow_kind": "voiceover",
                "source_language": "en",
                "target_language": "de",
                "idempotency_key": f"dub:{key}:create",
            },
        ),
        "pandrator_create_session",
    )
    assert failed is False, payload
    session_id = payload["result"]["id"]
    failed, payload = _parse(
        await client.call_tool(
            "pandrator_import_subtitles",
            {
                "session_id": session_id,
                "stage": "transcription",
                "expected_revision": 0,
                "srt_content": SOURCE,
                "idempotency_key": f"dub:{key}:import",
            },
        ),
        "pandrator_import_subtitles",
    )
    assert failed is False, payload
    return session_id


async def _complete_translation(client, session_id: str, name: str) -> str:
    key = name.lower().replace(" ", "-")
    failed, payload = _parse(
        await client.call_tool(
            "pandrator_create_dispatch_run",
            {
                "session_id": session_id,
                "kind": "translation",
                "target_language": "de",
                "idempotency_key": f"dub:{key}:run",
            },
        ),
        "pandrator_create_dispatch_run",
    )
    assert failed is False, payload
    run_id = payload["result"]["id"]
    failed, payload = _parse(
        await client.call_tool(
            "pandrator_claim_dispatch_batch",
            {"run_id": run_id, "idempotency_key": f"dub:{key}:claim"},
        ),
        "pandrator_claim_dispatch_batch",
    )
    assert failed is False, payload
    claim = payload["result"]
    columns = claim["batch"]["cue_columns"]
    rows = claim["batch"]["cue_rows"]
    cue_id_index = columns.index("cue_id")
    text_index = columns.index("text")
    items = [
        {
            "cue_id": row[cue_id_index],
            "text": (
                "Willkommen zum Workshop."
                if "Welcome" in str(row[text_index])
                else "Heute bauen wir eine Gezeitentafel."
            ),
        }
        for row in rows
    ]
    failed, payload = _parse(
        await client.call_tool(
            "pandrator_submit_dispatch_batch",
            {
                "batch_id": claim["batch_id"],
                "lease_token": claim["lease_token"],
                "result": {"kind": "translation", "items": items},
                "idempotency_key": f"dub:{key}:submit",
            },
        ),
        "pandrator_submit_dispatch_batch",
    )
    assert failed is False, payload
    if payload["result"].get("run_status") != "completed":
        failed, payload = _parse(
            await client.call_tool(
                "pandrator_get_dispatch_run", {"run_id": run_id}
            ),
            "pandrator_get_dispatch_run",
        )
        assert failed is False, payload
    assert payload["result"]["status"] == "completed"
    return str(payload["result"]["result_artifact_id"])


def test_speech_optimization_of_the_settings_survives_the_finished_translation(dub_app):
    async def walk() -> tuple[dict, dict]:
        async with Client(
            build_server(dub_app.runtime), mode="auto", raise_exceptions=False
        ) as client:
            session_id = await _start_dub(client, "Optimized dub")
            settings = dub_app.extension["services"].workspace_settings
            with execution_actor_scope(HostActor("pandrator-cli")):
                settings.update(
                    session_id, "text", 0, {"llm_tts_document_optimization": True}
                )
            await _complete_translation(client, session_id, "optimized")
            failed, payload = _parse(
                await client.call_tool(
                    "pandrator_get_workflow_inputs", {"session_id": session_id}
                ),
                "pandrator_get_workflow_inputs",
            )
            assert failed is False, payload
            inputs = payload["result"]
            # The settings still decide: nobody chose for this project alone.
            with execution_actor_scope(HostActor("pandrator-cli")):
                for revision, enabled in ((1, False), (2, True)):
                    settings.update(
                        session_id, "text", revision, {"llm_tts_document_optimization": enabled}
                    )
                    outcome = dub_app.extension["services"].outcome_plans.get(session_id)
                    assert outcome["value"]["transformations"][
                        "llm_tts_document_optimization"
                    ] is enabled
                    assert outcome["value"]["inputs"]["generation"] == "translation"
            failed, payload = _parse(
                await client.call_tool(
                    "pandrator_plan_workflow",
                    {"session_id": session_id, "target_stage": "generate_audio"},
                ),
                "pandrator_plan_workflow",
            )
            return inputs, payload

    inputs, payload = asyncio.run(walk())
    assert inputs["inputs"]["generation"] == "translation"
    assert inputs["transformations"]["llm_tts_document_optimization"] is True
    assert "result" in payload, payload
    plan = payload["result"]
    steps = {step["stage"]: step["decision"] for step in plan["ordered_steps"]}
    assert plan["execution_mode"] == "continuation"
    assert steps["optimize_tts"] == steps["generate_audio"] == "run", steps
    # The optimised text does not exist yet; it will be made from the translation.
    assert plan["speech_input"] == {
        "role": "tts_optimized",
        "artifact_id": None,
        "language": "de",
        "pending": True,
    }
    assert not any("current translation" in warning for warning in plan["warnings"])


def test_a_dub_speaks_the_finished_translation_after_its_voice_is_set(dub_app):
    extension = dub_app.extension

    async def walk() -> dict:
        async with Client(
            build_server(dub_app.runtime), mode="auto", raise_exceptions=False
        ) as client:
            session_id = await _start_dub(client, "Workshop dub")
            artifact_id = await _complete_translation(
                client, session_id, "workshop"
            )
            failed, payload = _parse(
                await client.call_tool(
                    "pandrator_get_workflow_inputs", {"session_id": session_id}
                ),
                "pandrator_get_workflow_inputs",
            )
            assert failed is False, payload
            assert payload["result"]["inputs"]["generation"] == "translation"

            with _speech_stand_in(extension) as spoken:
                failed, payload = _parse(
                    await client.call_tool(
                        "pandrator_get_session_settings",
                        {"session_id": session_id, "section": "tts"},
                    ),
                    "pandrator_get_session_settings",
                )
                assert failed is False, payload
                revision = payload["result"]["revision"]
                failed, payload = _parse(
                    await client.call_tool(
                        "pandrator_configure_tts",
                        {
                            "session_id": session_id,
                            "service_id": "fixture_tts",
                            "model": "fixture-model",
                            "voice": "Fixture Voice",
                            "language": "de",
                            "expected_revision": revision,
                            "idempotency_key": "dub:workshop:voice",
                        },
                    ),
                    "pandrator_configure_tts",
                )
                assert failed is False, payload

                failed, payload = _parse(
                    await client.call_tool(
                        "pandrator_plan_workflow",
                        {"session_id": session_id, "target_stage": "generate_audio"},
                    ),
                    "pandrator_plan_workflow",
                )
                assert failed is False, payload
                plan = payload["result"]
                assert plan["speech_input"] == {
                    "role": "translation",
                    "artifact_id": artifact_id,
                    "language": "de",
                }
                assert not any(
                    "current translation" in warning
                    or "voice language" in warning
                    for warning in plan["warnings"]
                )

                action = payload["next_actions"][0]
                execute_arguments = {
                    **action["arguments"],
                    "accepted_confirmations": plan.get("required_confirmations") or [],
                }
                failed, payload = _parse(
                    await client.call_tool(action["tool"], execute_arguments),
                    action["tool"],
                )
                assert failed is False, payload
                worker = Worker(
                    extension["services"].jobs,
                    "mcp-dubbing-worker",
                    extension["workflow_handlers"].handlers(),
                )
                for _ in range(30):
                    if not worker.run_once():
                        break
                else:
                    raise AssertionError("The generation jobs did not finish.")

                failed, payload = _parse(
                    await client.call_tool(
                        "pandrator_list_generation_segments",
                        {"session_id": session_id, "limit": 50},
                    ),
                    "pandrator_list_generation_segments",
                )
                assert failed is False, payload
                return {
                    "segments": payload["result"]["items"],
                    "spoken": list(spoken),
                }

    result = asyncio.run(walk())
    texts = [segment["text"] for segment in result["segments"]]
    assert any("Willkommen zum Workshop" in text for text in texts)
    assert all(segment["language"] == "de" for segment in result["segments"])
    assert any("Willkommen zum Workshop" in text for text in result["spoken"])


def test_a_chosen_source_input_stays_and_the_plan_warns(dub_app):
    extension = dub_app.extension

    async def walk() -> dict:
        async with Client(
            build_server(dub_app.runtime), mode="auto", raise_exceptions=False
        ) as client:
            session_id = await _start_dub(client, "Chosen source")
            failed, payload = _parse(
                await client.call_tool(
                    "pandrator_get_workflow_inputs", {"session_id": session_id}
                ),
                "pandrator_get_workflow_inputs",
            )
            assert failed is False, payload
            manifest = payload["result"]
            transcription_id = manifest["consumers"]["generation"]["artifact"][
                "artifact_id"
            ]
            failed, payload = _parse(
                await client.call_tool(
                    "pandrator_select_workflow_input",
                    {
                        "session_id": session_id,
                        "consumer": "generation",
                        "role": "source",
                        "artifact_id": transcription_id,
                        "expected_outcome_revision": manifest["outcome_revision"],
                        "expected_selection_revision": manifest["consumers"][
                            "generation"
                        ]["producer_selection_revision"],
                        "idempotency_key": "dub:chosen:source",
                    },
                ),
                "pandrator_select_workflow_input",
            )
            assert failed is False, payload
            artifact_id = await _complete_translation(
                client, session_id, "chosen"
            )
            failed, payload = _parse(
                await client.call_tool(
                    "pandrator_get_workflow_inputs", {"session_id": session_id}
                ),
                "pandrator_get_workflow_inputs",
            )
            assert failed is False, payload
            assert payload["result"]["inputs"]["generation"] == "source"

            with _speech_stand_in(extension):
                failed, payload = _parse(
                    await client.call_tool(
                        "pandrator_get_session_settings",
                        {"session_id": session_id, "section": "tts"},
                    ),
                    "pandrator_get_session_settings",
                )
                assert failed is False, payload
                failed, payload = _parse(
                    await client.call_tool(
                        "pandrator_configure_tts",
                        {
                            "session_id": session_id,
                            "service_id": "fixture_tts",
                            "model": "fixture-model",
                            "voice": "Fixture Voice",
                            "language": "de",
                            "expected_revision": payload["result"]["revision"],
                            "idempotency_key": "dub:chosen:voice",
                        },
                    ),
                    "pandrator_configure_tts",
                )
                assert failed is False, payload
                failed, payload = _parse(
                    await client.call_tool(
                        "pandrator_plan_workflow",
                        {"session_id": session_id, "target_stage": "generate_audio"},
                    ),
                    "pandrator_plan_workflow",
                )
                assert failed is False, payload
                plan = payload["result"]
            assert plan["speech_input"]["role"] == "source"
            assert plan["speech_input"]["artifact_id"] == transcription_id
            assert any(
                "current translation" in warning and artifact_id in warning
                for warning in plan["warnings"]
            )
            assert any(
                "voice language" in warning and "text language" in warning
                for warning in plan["warnings"]
            )
            return plan

    plan = asyncio.run(walk())
    assert plan["speech_input"]["role"] == "source"
