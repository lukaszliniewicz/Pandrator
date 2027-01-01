"""The API and the command line refuse what they cannot do, and say so."""

import json
from argparse import Namespace
from unittest.mock import Mock

import pytest

from pandrator.web import cli
from pandrator.web.db.models import SessionRecord
from pandrator.web.settings.parameter_definitions import PARAMETER_DEFINITIONS
from tests.test_project_space import client as client  # noqa: F401
from tests.test_project_space import library as library  # noqa: F401


def _if(revision):
    return {"If-Match": f'"{revision}"'}


def _refused(response, status=422, code="validation_error"):
    assert (response.status_code, response.get_json()["error"]["code"]) == (status, code)
    return response.get_json()["error"]


def test_every_default_is_one_of_its_choices():
    wrong = [
        (section, name, item["default"])
        for section, settings in PARAMETER_DEFINITIONS.items()
        for name, item in settings.items()
        if item.get("choices") and item["default"] not in (*item["choices"], None, "")
    ]
    assert wrong == []


@pytest.mark.parametrize("field", ["label", "enabled", "options", "provider_key"])
def test_a_provider_keeps_what_cannot_be_empty(client, field):  # noqa: F811
    provider = client.post(
        "/api/v1/providers", json={"provider_key": "mine", "label": "Mine"}
    ).get_json()
    _refused(
        client.patch(
            f"/api/v1/providers/{provider['id']}",
            json={field: None},
            headers=_if(provider["revision"]),
        )
    )


def test_a_model_has_a_name_and_keeps_what_cannot_be_empty(client):  # noqa: F811
    provider = client.post(
        "/api/v1/providers", json={"provider_key": "mine", "label": "Mine"}
    ).get_json()
    models = f"/api/v1/providers/{provider['id']}/models"
    for name in ("", "  "):
        _refused(client.post(models, json={"model_id": name}))
    model = client.post(models, json={"model_id": "large"}).get_json()
    for field in ("model_id", "is_active", "context_window_tokens", "input_modalities"):
        _refused(
            client.patch(
                f"{models}/{model['id']}", json={field: None}, headers=_if(model["revision"])
            )
        )


def test_a_project_is_not_given_a_state_or_an_unknown_kind(library, client):  # noqa: F811
    film = library.film
    address = f"/api/v1/sessions/{film.id}"
    for change in ({"status": "idle"}, {"name": None}, {"included_stages": None}):
        _refused(client.patch(address, json=change, headers=_if(film.revision)))
    # Blank, so it is refused by the project and not by the form.
    _refused(client.patch(address, json={"name": "   "}, headers=_if(film.revision)))

    plan = client.get(f"{address}/outcome-plan").get_json()
    for kind in ("x", 7, ["audiobook"]):
        _refused(
            client.put(
                f"{address}/outcome-plan",
                json={"value": {**plan["value"], "workflow_kind": kind}},
                headers=_if(plan["revision"]),
            )
        )
    same = client.put(
        f"{address}/outcome-plan", json={"value": plan["value"]}, headers=_if(plan["revision"])
    )
    assert same.status_code == 200, same.get_json()
    with library.database.session() as session:
        assert session.get_one(SessionRecord, film.id).workflow_kind == "voiceover"


def test_every_change_that_makes_sense_is_taken(library, client):  # noqa: F811
    project = {
        "name": "Film 2",
        "workflow_kind": "voiceover",
        "interface_mode": "advanced",
        "source_language": "pl",
        "target_language": None,
        "workflow_preset": "custom",
        "included_stages": ["transcribe"],
    }
    provider = {"provider_key": "ours", "label": "Ours", "enabled": False, "options": {}}
    model = {
        "model_id": "larger",
        "is_active": True,
        "is_default": False,
        "context_window_tokens": 8192,
        "input_modalities": ["text"],
        "output_modalities": ["text"],
        "options": {},
        "default_temperature": None,
    }
    made = client.post(
        "/api/v1/providers", json={"provider_key": "mine", "label": "Mine"}
    ).get_json()
    models = f"/api/v1/providers/{made['id']}/models"
    first = client.post(models, json={"model_id": "large"}).get_json()
    for address, change, revision in (
        (f"/api/v1/sessions/{library.film.id}", project, library.film.revision),
        (f"{models}/{first['id']}", model, first["revision"]),
        (f"/api/v1/providers/{made['id']}", provider, None),
    ):
        revision = revision or next(
            item["revision"]
            for item in client.get("/api/v1/providers").get_json()["items"]
            if item["id"] == made["id"]
        )
        answer = client.patch(address, json=change, headers=_if(revision))
        assert answer.status_code == 200, answer.get_json()
        saved = answer.get_json()
        # Lists and options carry the name of their column in the answer.
        column = {"options": "options_json", "included_stages": "included_stages_json"}
        named = {column.get(key, key): value for key, value in change.items()}
        assert {key: saved.get(key, "missing") for key in named} == named


def test_checking_the_files_names_those_that_are_gone(library, client):  # noqa: F811
    good, gone = library.file("upload"), library.file("export")
    path = library.paths.managed_path(gone.relative_path)
    path.unlink()

    (report,) = client.post(f"/api/v1/sessions/{library.film.id}/reindex").get_json()["reports"]

    assert report == {"artifact_id": gone.id, "status": "missing", "name": path.name}
    assert library.there(good)


@pytest.fixture
def server(monkeypatch):
    """What the remote commands ask for, and what they are told."""
    asked = []
    answers = {
        "settings-mismatches": {
            "mismatches": [{"stage": "translate", "changed_fields": ["target_language"]}]
        }
    }

    def ask(_args, method, path, *, payload=None, files=None):
        asked.append((method, path, payload))
        return answers.get(path.rsplit("/", 1)[-1], {})

    monkeypatch.setattr(cli, "_remote_api", ask)
    return asked


def _run(*words):
    assert cli.main(["--server", "http://synthetic.invalid", "--token", "x", *words]) == 0


def test_a_token_that_may_only_start_work_still_starts_it(server, monkeypatch, capsys):
    ask = cli._remote_api

    def refuse_to_read(args, method, *rest, **options):
        if method == "GET":
            raise cli._Refused("This needs app.read.")
        return ask(args, method, *rest, **options)

    monkeypatch.setattr(cli, "_remote_api", refuse_to_read)
    _run("workflow", "run", "S", "generate_audio", "--settings", "{}")
    ((method, path, sent),) = server
    assert (method, path) == ("POST", "/sessions/S/stages/generate_audio/run")
    # Nothing that was paid for is made again only because nobody could look.
    assert {"correct", "translate", "prepare_text"} < set(sent["reuse_stages"])
    assert not {"generate_audio", "export"} & set(sent["reuse_stages"])
    assert "may not read" in capsys.readouterr().err

    server.clear()
    _run("workflow", "run", "S", "generate_audio", "--rerun-changed-prerequisites")
    assert server == [("POST", "/sessions/S/stages/generate_audio/run", {})]


def test_settings_that_are_no_object_are_named_without_a_trace(server, capsys):
    words = ["workflow", "run", "S", "translate", "--settings", "[1]"]
    assert cli.main(["--server", "http://synthetic.invalid", "--token", "x", *words]) == 2
    assert "JSON object" in capsys.readouterr().err and server == []


def test_a_remote_run_keeps_a_paid_translation_like_a_local_one(server, capsys):
    _run("workflow", "run", "S", "generate_audio", "--settings", json.dumps({"a": 1}))
    assert server[-1] == (
        "POST",
        "/sessions/S/stages/generate_audio/run",
        {"a": 1, "reuse_stages": ["translate"]},
    )
    assert "--rerun-changed-prerequisites" in capsys.readouterr().err

    server.clear()
    _run("workflow", "run", "S", "generate_audio", "--rerun-changed-prerequisites")
    assert server == [("POST", "/sessions/S/stages/generate_audio/run", {})]


def test_remote_lists_take_the_options_of_the_local_ones(server):
    _run("session", "list")
    _run("session", "list", "--include-trashed")
    _run("artifact", "list", "--session-id", "S", "--limit", "7")
    assert [path for _method, path, _payload in server] == [
        "/sessions",
        "/sessions?include_trashed=true",
        "/artifacts?limit=7&session_id=S",
    ]


def test_the_name_of_a_copy_fits_behind_a_long_name():
    from pandrator.web.sessions.session_forks import SessionForkService

    source = Namespace(name="N" * 255, workspace_id="w")

    nobody = Mock()
    nobody.scalars.return_value.all.return_value = []
    name = SessionForkService._unique_name(nobody, "", source, "translate", workspace_id="w")
    assert len(name) == 255 and name.endswith("N — Translate fork")
