"""One settings change for every language of a translation project."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from pandrator.web.accounts.auth import BootstrapTokenStore
from pandrator.web.api import create_app
from pandrator.web.languages.translation_project_settings import patch_project_settings
from pandrator.web.languages.translation_projects import (
    create_branches_in_session,
    create_project_in_session,
)
from pandrator_mcp.errors import PandratorMcpError
from pandrator_mcp.schemas import PatchTranslationProjectSettingsInput
from pandrator_mcp.tools.session_branches import patch_translation_project_settings
from tests.web_test_support import prepare_web_test_data_root

SRT = "1\n00:00:00,000 --> 00:00:02,000\nHello from the source.\n"


@pytest.fixture
def project(tmp_path, request):
    prepare_web_test_data_root(tmp_path)
    bootstrap = BootstrapTokenStore()
    app = create_app(data_root=tmp_path, testing=True, bootstrap_tokens=bootstrap)
    services = app.extensions["pandrator"]["services"]
    request.addfinalizer(services.close)
    client = app.test_client()
    csrf = client.post("/api/v1/auth/bootstrap", json={"token": bootstrap.issue()}).get_json()[
        "csrf_token"
    ]
    source = services.sessions.create(
        "Source",
        workflow_kind="subtitles",
        source_language="en",
        included_stages=["correct", "translate", "export"],
    )
    directory = services.paths.sessions / source.storage_key
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "corrected.srt"
    path.write_text(SRT, encoding="utf-8")
    checkpoint = services.artifacts.register(
        path, kind="srt", role="correction", session_id=source.id, metadata={"language": "en"}
    )
    services.workflow_handlers.subtitles.store_srt_document(
        source.id, checkpoint, "correction", language="en"
    )
    with services.database.immediate_session() as db:
        created = create_project_in_session(
            db, source.id, checkpoint.id, "Languages", source.revision, paths=services.paths
        )["project"]
    with services.database.immediate_session() as db:
        created = create_branches_in_session(
            db,
            created["id"],
            created["revision"],
            [{"target_language": "de"}, {"target_language": "ja"}],
            session_forks=services.session_forks,
            paths=services.paths,
            created_directories=[],
        )["project"]

    class Application:
        def patch_translation_project_settings(
            self, project_id, section, *, idempotency_key, **body
        ):
            response = client.patch(
                f"/api/v1/translation-projects/{project_id}/settings/{section}",
                json={key: value for key, value in body.items() if value is not None},
                headers={"X-CSRF-Token": csrf, "Idempotency-Key": idempotency_key},
            )
            if response.status_code >= 400:
                raise PandratorMcpError("validation_error", response.get_json()["error"]["message"])
            return response.get_json()

    sessions = {item["target_language"]: item["session_id"] for item in created["branches"]}
    runtime = SimpleNamespace(require_application=Application)
    return SimpleNamespace(id=created["id"], services=services, sessions=sessions, runtime=runtime)


def _patch(project, **arguments):
    arguments.setdefault("section", "subtitles")
    arguments.setdefault("idempotency_key", uuid.uuid4().hex)
    return patch_translation_project_settings(
        project.runtime,
        PatchTranslationProjectSettingsInput(project_id=project.id, **arguments),
    ).result


def _get(project, language, section="subtitles"):
    return project.services.workspace_settings.get(project.sessions[language], section)


def test_every_language_gets_the_patch_and_its_exception(project):
    result = _patch(
        project,
        patch={"max_chars_per_line": 37, "max_lines": 2},
        exceptions={"ja": {"max_chars_per_line": 15}},
    )

    by_language = {item["language"]: item for item in result["languages"]}
    assert set(by_language) == {"de", "ja"}
    assert by_language["de"]["changed"]["max_chars_per_line"] == 37
    assert by_language["ja"]["changed"]["max_chars_per_line"] == 15
    assert "max_lines" in by_language["de"]["already_set"]
    for language, limit in (("de", 37), ("ja", 15)):
        stored = _get(project, language)
        assert stored["override"]["max_chars_per_line"] == limit
        assert stored["revision"] == by_language[language]["revision"]

    again = _patch(project, patch={"max_chars_per_line": 37}, languages=["de"])
    (only,) = again["languages"]
    assert only["changed"] == {}
    assert only["already_set"] == ["max_chars_per_line"]
    assert only["revision"] == by_language["de"]["revision"]


def test_one_refused_language_leaves_every_language_unchanged(project):
    before = {language: _get(project, language) for language in ("de", "ja")}
    with pytest.raises(PandratorMcpError, match="ja"):
        _patch(
            project,
            patch={"max_chars_per_line": 30},
            expected_revisions={
                "de": before["de"]["revision"],
                "ja": before["ja"]["revision"] + 5,
            },
        )
    for language in ("de", "ja"):
        assert _get(project, language) == before[language]

    with pytest.raises(PandratorMcpError, match="no language fr"):
        _patch(project, patch={"max_chars_per_line": 30}, languages=["de", "fr"])
    with pytest.raises(PandratorMcpError, match="each language project"):
        _patch(project, section="tts", patch={"speed": 1.1})


def test_blocked_keys_are_refused_before_anything_is_sent(project):
    with pytest.raises(ValidationError, match="connection endpoints"):
        _patch(project, patch={}, exceptions={"ja": {"base_url": "http://x"}})


def test_a_repeated_key_replays_the_first_answer(project):
    first = _patch(project, patch={"max_chars_per_line": 33}, idempotency_key="repeat-key-1")
    second = _patch(project, patch={"max_chars_per_line": 33}, idempotency_key="repeat-key-1")
    assert first == second


def test_the_section_name_is_made_canonical_before_voices_are_refused(project):
    with pytest.raises(ValueError, match="each language project"):
        with project.services.database.immediate_session() as session:
            patch_project_settings(
                session,
                project.services.workspace_settings,
                project_id=project.id,
                section=" TTS ",
                patch={"speed": 1.1},
                languages=None,
                exceptions={},
                expected_revisions=None,
            )


def test_an_alias_is_compared_as_it_is_stored(project):
    first = _patch(project, section="stt", patch={"engine": "parakeet"}, languages=["de"])
    (only,) = first["languages"]
    assert only["changed"] == {"stt_engine": "parakeet"}
    assert only["already_set"] == []

    again = _patch(project, section="stt", patch={"engine": "parakeet"}, languages=["de"])
    (repeated,) = again["languages"]
    assert repeated["changed"] == {}
    assert repeated["already_set"] == ["stt_engine"]
    assert repeated["revision"] == only["revision"]

    other = _patch(
        project,
        section="stt",
        patch={"engine": "parakeet"},
        languages=["de"],
        exceptions={"de": {"stt_engine": "whisper"}},
    )
    assert other["languages"][0]["changed"] == {"stt_engine": "whisper"}


def test_a_moved_field_with_the_value_in_use_counts_as_already_set(project):
    in_use = _get(project, "de")["effective"]["max_lines"]
    result = _patch(
        project,
        section="stt",
        patch={"subtitle_max_lines": in_use, "subtitle_max_chars_per_line": 33},
        languages=["de"],
    )
    (only,) = result["languages"]
    assert only["changed"] == {"subtitle_max_chars_per_line": 33}
    assert "subtitle_max_lines" in only["already_set"]
    assert _get(project, "de")["effective"]["max_chars_per_line"] == 33


@pytest.mark.parametrize(
    ("section", "values"),
    [
        ("translation", {"target_language": "fr"}),
        ("translation", {"source_language": "fr"}),
        ("translation", {"source_artifact_id": "artifact-of-one-language"}),
        ("output", {"language": "fr"}),
    ],
)
def test_what_belongs_to_one_language_is_not_set_for_all(project, section, values):
    (key,) = values
    before = {language: _get(project, language, section) for language in ("de", "ja")}
    with pytest.raises(PandratorMcpError, match=f"{key} belongs to each language"):
        _patch(project, section=section, patch=values)
    assert {language: _get(project, language, section) for language in ("de", "ja")} == before


def test_an_exception_cannot_move_a_language_away_from_its_own(project):
    before = _get(project, "ja", "translation")
    with pytest.raises(PandratorMcpError, match="ja keeps its language"):
        _patch(project, section="translation", exceptions={"ja": {"target_language": "fr"}})
    assert _get(project, "ja", "translation") == before
    result = _patch(project, section="output", exceptions={"ja": {"language": "ja-JP"}})
    assert {item["language"]: item["changed"] for item in result["languages"]} == {
        "de": {},
        "ja": {"language": "ja-JP"},
    }
