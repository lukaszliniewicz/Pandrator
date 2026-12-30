"""Subtitle import and patch tools read every caption and handle long films."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
import requests
from mcp import Client

from pandrator.web.api import create_app
from pandrator.web.auth import BootstrapTokenStore
from pandrator_mcp.clients.application import ApplicationClient
from pandrator_mcp.context import build_runtime
from pandrator_mcp.credentials import CredentialResolver
from pandrator_mcp.server import build_server
from pandrator_mcp.settings import McpSettings
from tests.test_mcp_application_client import FakeResponse, local_registry
from tests.web_test_support import prepare_web_test_data_root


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
def subtitle_app(tmp_path: Path):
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
    services = app.extensions["pandrator"]["services"]
    session = services.sessions.create("Subtitle flow", workflow_kind="subtitles")
    try:
        yield SimpleNamespace(
            runtime=runtime,
            session_id=session.id,
            services=services,
        )
    finally:
        services.close()


def _invoke(
    runtime: object, calls: list[tuple[str, dict[str, object]]]
) -> list[tuple[bool, dict[str, object]]]:
    async def run() -> list[tuple[bool, dict[str, object]]]:
        async with Client(
            build_server(runtime), mode="auto", raise_exceptions=False
        ) as client:
            outcomes = []
            for name, arguments in calls:
                result = await client.call_tool(name, arguments)
                text = result.content[0].text
                prefix = f"Error executing tool {name}: "
                if result.is_error and text.startswith(prefix):
                    text = text[len(prefix) :]
                outcomes.append((result.is_error, json.loads(text)))
            return outcomes

    return asyncio.run(run())


def _srt(captions: list[tuple[str, str, str]]) -> str:
    def timestamp(milliseconds: int) -> str:
        hours, rest = divmod(milliseconds, 3_600_000)
        minutes, rest = divmod(rest, 60_000)
        seconds, millis = divmod(rest, 1_000)
        return f"{hours:02}:{minutes:02}:{seconds:02},{millis:03}"

    return "\n\n".join(
        f"{index}\n{timestamp(index * 3_000)} --> "
        f"{timestamp(index * 3_000 + 2_500)}\n{text}"
        for index, text in enumerate(captions, start=1)
    )


def test_short_webvtt_times_are_read_completely(subtitle_app):
    content = (
        "WEBVTT\n\n"
        "00:01.000 --> 00:02.000\nshort one\n\n"
        "00:03.000 --> 00:04.000\nshort two\n\n"
        "01:00:05.000 --> 01:00:06.000\nwith hours\n"
    )
    imported = _invoke(
        subtitle_app.runtime,
        [
            (
                "pandrator_import_subtitles",
                {
                    "session_id": subtitle_app.session_id,
                    "stage": "transcription",
                    "expected_revision": 0,
                    "srt_content": content,
                    "idempotency_key": "import:vtt:1",
                },
            )
        ],
    )[0]
    assert imported[0] is False
    assert imported[1]["result"]["imported_cues"] == 3

    preview = _invoke(
        subtitle_app.runtime,
        [
            (
                "pandrator_preview_subtitles",
                {"session_id": subtitle_app.session_id, "stage": "transcription"},
            )
        ],
    )[0][1]["result"]
    assert [cue["text"] for cue in preview["cues"]] == [
        "short one",
        "short two",
        "with hours",
    ]


@pytest.mark.parametrize(
    "content",
    [
        (
            "1\n00:00:01,000 --> 00:00:02,000\none\n\n"
            "2\n00:00:0x,000 --> 00:00:04,000\nmistyped\n\n"
            "3\n00:00:05,000 --> 00:00:06,000\nthree\n"
        ),
        (
            "1\n00:00:01,000 --> 00:00:02,000\nfirst line\n\n"
            "second line\n"
        ),
        (
            "WEBVTT\n\n00:01.000 --> 00:02.000\none\n\n"
            "00:99.000 --> 01:40.000\nninety-nine seconds\n"
        ),
        (
            "WEBVTT\n\n00:01.000 --> 00:02.000 align:start\none\n\n"
            "00:03.000 --> 00:04.0009\nfour digits\n"
        ),
        (
            "WEBVTT\n\n00:01.000 --> 00:02.000\none\n\n"
            "00:03.000 --> 00:04.000\ntwo\n00:05.000 --> 00:06.000\nno empty line before\n"
        ),
        (
            "WEBVTT\n\n00:01.000 --> 00:02.000\none\n\n"
            "its second line\n2\n00:03.000 --> 00:04.000\ntwo\n"
        ),
    ],
)
def test_a_caption_that_cannot_be_read_is_refused_by_number(subtitle_app, content):
    failed, failure = _invoke(
        subtitle_app.runtime,
        [
            (
                "pandrator_import_subtitles",
                {
                    "session_id": subtitle_app.session_id,
                    "stage": "transcription",
                    "expected_revision": 0,
                    "srt_content": content,
                    "idempotency_key": "import:refused:1",
                },
            )
        ],
    )[0]
    assert failed is True
    assert failure["code"] == "validation_error"
    assert "Caption 2" in failure["message"]

    # Nothing was imported, so the project has no such stage.
    failed, missing = _invoke(
        subtitle_app.runtime,
        [
            (
                "pandrator_preview_subtitles",
                {"session_id": subtitle_app.session_id, "stage": "transcription"},
            )
        ],
    )[0]
    assert failed is True and missing["code"] == "not_found"


def test_a_patch_without_a_change_field_is_refused(subtitle_app):
    srt = _srt(["Hello world.", "Second caption."])
    outcomes = _invoke(
        subtitle_app.runtime,
        [
            (
                "pandrator_import_subtitles",
                {
                    "session_id": subtitle_app.session_id,
                    "stage": "transcription",
                    "expected_revision": 0,
                    "srt_content": srt,
                    "idempotency_key": "import:small:1",
                },
            ),
            (
                "pandrator_patch_subtitle_cues",
                {
                    "session_id": subtitle_app.session_id,
                    "stage": "transcription",
                    "expected_revision": 1,
                    "cues": [{"ordinal": 1, "new_text": "Changed"}],
                    "idempotency_key": "patch:typo:1",
                },
            ),
        ],
    )
    imported, refused = outcomes
    assert imported[0] is False
    assert refused[0] is True
    assert refused[1]["code"] == "validation_error"
    assert any(
        "text, speaker, start_ms and end_ms" in str(error.get("msg") or "")
        for error in refused[1]["details"]["errors"]
    )

    preview = _invoke(
        subtitle_app.runtime,
        [
            (
                "pandrator_preview_subtitles",
                {"session_id": subtitle_app.session_id, "stage": "transcription"},
            )
        ],
    )[0][1]["result"]
    assert preview["revision"] == 1
    assert preview["cues"][0]["text"] == "Hello world."


def test_a_patch_that_changes_nothing_saves_no_revision(subtitle_app):
    srt = _srt(["Hello world.", "Second caption."])
    outcomes = _invoke(
        subtitle_app.runtime,
        [
            (
                "pandrator_import_subtitles",
                {
                    "session_id": subtitle_app.session_id,
                    "stage": "transcription",
                    "expected_revision": 0,
                    "srt_content": srt,
                    "idempotency_key": "import:noop:1",
                },
            ),
            (
                "pandrator_patch_subtitle_cues",
                {
                    "session_id": subtitle_app.session_id,
                    "stage": "transcription",
                    "expected_revision": 1,
                    "cues": [{"ordinal": 1, "text": "Hello world."}],
                    "idempotency_key": "patch:noop:1",
                },
            ),
            (
                "pandrator_patch_subtitle_cues",
                {
                    "session_id": subtitle_app.session_id,
                    "stage": "transcription",
                    "expected_revision": 1,
                    "cues": [
                        {
                            "ordinal": 1,
                            "text": "Changed.",
                            "preview_metadata": "ignored",
                        }
                    ],
                    "idempotency_key": "patch:extra:1",
                },
            ),
        ],
    )
    noop = outcomes[1]
    assert noop[0] is False
    assert noop[1]["result"]["patched_count"] == 0
    assert noop[1]["result"]["revision"] == 1
    assert noop[1]["result"]["changes"] == []

    changed = outcomes[2]
    assert changed[0] is False
    assert changed[1]["result"]["patched_count"] == 1
    assert changed[1]["result"]["revision"] == 2
    assert any(
        "preview_metadata" in warning["message"]
        for warning in changed[1]["warnings"]
    )


def test_a_document_of_5000_captions_imports_and_patches(subtitle_app):
    content = _srt(
        [f"This is an ordinary caption of a talk, number {index}." for index in range(1, 5_001)]
    )
    outcomes = _invoke(
        subtitle_app.runtime,
        [
            (
                "pandrator_import_subtitles",
                {
                    "session_id": subtitle_app.session_id,
                    "stage": "transcription",
                    "expected_revision": 0,
                    "srt_content": content,
                    "idempotency_key": "import:long:1",
                },
            ),
            (
                "pandrator_patch_subtitle_cues",
                {
                    "session_id": subtitle_app.session_id,
                    "stage": "transcription",
                    "expected_revision": 1,
                    "cues": [
                        {
                            "ordinal": 1,
                            "text": "This caption has one word corrected.",
                        }
                    ],
                    "idempotency_key": "patch:long:1",
                },
            ),
            (
                "pandrator_preview_subtitles",
                {
                    "session_id": subtitle_app.session_id,
                    "stage": "transcription",
                    "around_ordinal": 1,
                    "context": 0,
                },
            ),
        ],
    )
    imported, patched, preview = outcomes
    assert imported[0] is False
    assert imported[1]["result"]["imported_cues"] == 5_000
    assert imported[1]["result"]["revision"] == 1
    assert patched[0] is False
    assert patched[1]["result"]["patched_count"] == 1
    assert patched[1]["result"]["revision"] == 2
    assert preview[0] is False
    assert preview[1]["result"]["total_cues"] == 5_000
    assert preview[1]["result"]["cues"][0]["text"] == (
        "This caption has one word corrected."
    )


def test_a_first_caption_right_after_the_header_is_not_dropped():
    from pandrator_mcp.errors import PandratorMcpError
    from pandrator_mcp.tools.sessions import _parse_exact_captions

    with pytest.raises(PandratorMcpError, match="between WEBVTT and the first caption"):
        _parse_exact_captions("WEBVTT\n00:01.000 --> 00:02.000\none\n")
    header = "WEBVTT - film\nKind: captions\nLanguage: en\n\n"
    assert len(_parse_exact_captions(header + "intro\n00:01.000 --> 00:02.000\none\n")) == 1
