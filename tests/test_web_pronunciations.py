import tempfile
import threading
import unittest

from pandrator.web.accounts.auth import BootstrapTokenStore
from pandrator.web.accounts.execution_actor import execution_actor_scope
from pandrator.web.api import create_app
from pandrator.web.db.database import Database
from pandrator.web.sessions.sessions import SessionService
from pandrator.web.voices.pronunciations import (
    PronunciationLibrary,
    apply_reviewed_pronunciations,
    render_respelling,
    validate_respelling,
)
from pandrator.web.workflow.workflow_handlers import WorkflowHandlers
from tests.support.run_wording import optimize_in_run
from tests.test_account_authentication_integration import case as case  # noqa: F401
from tests.test_evidence_access_routes import body, headers, team
from tests.test_provider_workspace_access import scoped_token
from tests.web_test_support import prepare_web_test_data_root


class PronunciationLibraryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.paths = prepare_web_test_data_root(self.temporary.name)
        self.database = Database(self.paths.database)
        service = SessionService(self.database)
        self.first = service.create("First", workflow_kind="audiobook")
        self.second = service.create("Second", workflow_kind="audiobook")
        self.library = PronunciationLibrary(self.database)

    def tearDown(self):
        self.database.dispose()
        self.temporary.cleanup()

    def test_reviewed_session_entry_overrides_global_and_proposals_are_inactive(self):
        global_entry = self.library.create(
            {
                "source_form": "Imaoka",
                "phonetic": "ee-mah-oh-kah",
                "language": "en",
                "scope": "global",
                "status": "reviewed",
            }
        )
        proposed = self.library.propose(
            session_id=self.first.id,
            source_form="Imaoka",
            phonetic="ih-mah-oh-kah",
            language="en",
        )

        unresolved = self.library.resolve(
            "Imaoka arrived.",
            session_id=self.first.id,
            language="en",
        )
        self.assertEqual([global_entry["id"]], [item["id"] for item in unresolved])

        reviewed = self.library.update(
            proposed["id"],
            proposed["revision"],
            {"status": "reviewed"},
        )
        first_result = self.library.resolve(
            "Imaoka arrived.",
            session_id=self.first.id,
            language="en",
        )
        second_result = self.library.resolve(
            "Imaoka arrived.",
            session_id=self.second.id,
            language="en",
        )
        self.assertEqual([reviewed["id"]], [item["id"] for item in first_result])
        self.assertEqual([global_entry["id"]], [item["id"] for item in second_result])
        self.assertEqual("ihmahohkah", render_respelling(reviewed["phonetic"]))

    def test_respelling_format_is_strict(self):
        with self.assertRaisesRegex(ValueError, "lowercase Unicode"):
            self.library.create(
                {
                    "source_form": "Imaoka",
                    "phonetic": "Ee mah oh kah",
                    "language": "en",
                }
            )

    def test_unicode_lowercase_respellings_normalize_and_render(self):
        self.assertEqual("syms", validate_respelling("syms"))
        self.assertEqual("łys-kon-syn", validate_respelling("łys-kon-syn"))
        self.assertEqual("kołcz", validate_respelling("kołcz"))
        self.assertEqual("é", validate_respelling("e\u0301"))
        self.assertEqual("łyskonsyn", render_respelling("łys-kon-syn"))

        entry = self.library.create(
            {
                "source_form": "Wisconsin",
                "phonetic": "łys-kon-syn",
                "language": "en",
                "status": "reviewed",
            }
        )
        resolved = self.library.resolve(
            "Wisconsin",
            session_id=self.first.id,
            language="en",
        )
        self.assertEqual([entry["id"]], [item["id"] for item in resolved])
        self.assertEqual("łyskonsyn", apply_reviewed_pronunciations("Wisconsin", resolved))

    def test_respelling_rejects_non_lowercase_or_unsafe_separators(self):
        invalid_values = (
            "",
            "Łys",
            "łys2",
            "łys!",
            "łys_kon",
            "łys--kon",
            "-łys",
            "łys-",
            "łys  kon",
            " łys",
            "łys ",
            "łys\tkon",
            "łys\u200bkon",
            "猫",
        )
        for value in invalid_values:
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_respelling(value)

    def test_deterministic_application_is_bounded_longest_and_non_mutating(self):
        long_entry = self.library.create(
            {
                "source_form": "existential threat",
                "phonetic": "egzistenszial fret",
                "language": "en",
                "status": "reviewed",
            }
        )
        short_entry = self.library.create(
            {
                "source_form": "threat",
                "phonetic": "fret",
                "language": "en",
                "status": "reviewed",
            }
        )
        entries = self.library.resolve(
            "An existential threat, but not threats.",
            session_id=self.first.id,
            language="en",
        )

        self.assertEqual(
            [long_entry["id"], short_entry["id"]],
            [item["id"] for item in entries],
        )
        source = "An existential threat, but not threats."
        self.assertEqual(
            "An egzistenszial fret, but not threats.",
            apply_reviewed_pronunciations(source, entries),
        )
        self.assertEqual(source, "An existential threat, but not threats.")

    def test_deterministic_application_respects_language_backend_and_scope(self):
        global_entry = self.library.create(
            {
                "source_form": "route",
                "phonetic": "root",
                "language": "en",
                "backend": "xtts",
                "status": "reviewed",
            }
        )
        session_entry = self.library.create(
            {
                "source_form": "route",
                "phonetic": "rowt",
                "language": "en",
                "backend": "xtts",
                "scope": "session",
                "session_id": self.first.id,
                "status": "reviewed",
            }
        )
        self.assertEqual(
            session_entry["id"],
            self.library.resolve(
                "The route is clear.",
                session_id=self.first.id,
                language="en",
                backend="xtts",
            )[0]["id"],
        )
        self.assertEqual(
            global_entry["id"],
            self.library.resolve(
                "The route is clear.",
                session_id=self.second.id,
                language="en",
                backend="xtts",
            )[0]["id"],
        )
        self.assertEqual(
            [],
            self.library.resolve(
                "The route is clear.",
                session_id=self.first.id,
                language="pl",
                backend="xtts",
            ),
        )
        self.assertEqual(
            [],
            self.library.resolve(
                "The route is clear.",
                session_id=self.first.id,
                language="en",
                backend="chatterbox",
            ),
        )


class PronunciationApiTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        prepare_web_test_data_root(self.temporary.name)
        bootstrap = BootstrapTokenStore()
        token = bootstrap.issue()
        self.app = create_app(
            data_root=self.temporary.name,
            testing=True,
            bootstrap_tokens=bootstrap,
        )
        self.client = self.app.test_client()
        self.csrf = self.client.post("/api/v1/auth/bootstrap", json={"token": token}).get_json()[
            "csrf_token"
        ]
        self.headers = {"X-CSRF-Token": self.csrf}

    def tearDown(self):
        self.app.extensions["pandrator"]["database"].dispose()
        self.temporary.cleanup()

    def test_create_review_and_delete_pronunciation(self):
        created_response = self.client.post(
            "/api/v1/pronunciations",
            json={
                "source_form": "Imaoka",
                "phonetic": "ee-mah-oh-kah",
                "language": "en",
                "scope": "global",
                "status": "proposed",
            },
            headers=self.headers,
        )
        self.assertEqual(201, created_response.status_code)
        created = created_response.get_json()
        self.assertEqual(
            [created["id"]],
            [
                item["id"]
                for item in self.client.get("/api/v1/pronunciations?status=proposed").get_json()[
                    "items"
                ]
            ],
        )

        reviewed_response = self.client.patch(
            f"/api/v1/pronunciations/{created['id']}",
            json={"status": "reviewed"},
            headers={
                **self.headers,
                "If-Match": f'"{created["revision"]}"',
            },
        )
        self.assertEqual(200, reviewed_response.status_code)
        reviewed = reviewed_response.get_json()
        self.assertEqual("reviewed", reviewed["status"])

        deleted = self.client.delete(
            f"/api/v1/pronunciations/{created['id']}",
            headers={
                **self.headers,
                "If-Match": f'"{reviewed["revision"]}"',
            },
        )
        self.assertEqual(204, deleted.status_code)

    def test_invalid_pronunciation_is_rejected(self):
        response = self.client.post(
            "/api/v1/pronunciations",
            json={
                "source_form": "Imaoka",
                "phonetic": "Ee mah oh kah",
                "language": "en",
            },
            headers=self.headers,
        )
        self.assertEqual(422, response.status_code)
        self.assertIn("lowercase Unicode", response.get_json()["error"]["message"])


if __name__ == "__main__":
    unittest.main()


class ReviewedPronunciationLanguageTests(unittest.TestCase):
    def setUp(self):
        self.execution_actor = execution_actor_scope(None)
        self.execution_actor.__enter__()
        self.addCleanup(self.execution_actor.__exit__, None, None, None)
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.paths = prepare_web_test_data_root(self.temporary.name)
        self.database = Database(self.paths.database)
        self.addCleanup(self.database.dispose)
        self.session = SessionService(self.database).create("Pronunciation fixture")
        self.handlers = WorkflowHandlers(self.database, self.paths)
        self.library = PronunciationLibrary(self.database)

    def test_reviewed_entries_for_a_language_apply_to_a_block_without_its_own_language(self):
        for source_form, phonetic, language in (
            ("Siobhan", "shivawn", "en"),
            ("tea", "tee", "und"),
        ):
            self.library.create(
                {
                    "source_form": source_form,
                    "phonetic": phonetic,
                    "language": language,
                    "status": "reviewed",
                }
            )
        text = "Siobhan paid for the tea."
        _revision_id, segment_ids = self.handlers._store_generation_plan(
            self.session.id,
            [{"text": text}],
            settings={},
        )

        optimized, _model = optimize_in_run(
            self.handlers,
            self.session.id,
            segment_ids,
            [text],
            {
                "llm_tts_optimization": False,
                "apply_reviewed_pronunciations": True,
                "language": "en",
                "service": "XTTS",
            },
            threading.Event(),
            lambda *_args, **_kwargs: None,
        )

        self.assertEqual(["shivawn paid for the tee."], optimized)


def test_pronunciation_search_folds_letters_outside_ascii_and_keeps_wildcards_literal(
    case, monkeypatch
):
    members = team(case, monkeypatch)
    entries = (
        ("Łukasz", "woo-kash"),
        ("Über", "ew-ber"),
        ("Straße", "shtrah-seh"),
        ("Дождь", "dozhd"),
        ("50% off", "fifty percent"),
        ("500 days", "five hundred days"),
        ("a_b", "ay bee"),
        ("axb", "ax bee"),
    )
    for source_form, phonetic in entries:
        body(
            members.owner.post(
                "/api/v1/pronunciations",
                json={"source_form": source_form, "phonetic": phonetic, "language": "en"},
                headers=members.oh,
            ),
            201,
        )

    def found(query):
        response = members.owner.get("/api/v1/pronunciations", query_string={"q": query})
        return {item["source_form"] for item in body(response)["items"]}

    assert found("łuk") == {"Łukasz"}
    assert found("ŁUK") == {"Łukasz"}
    assert found("über") == {"Über"}
    assert found("U\u0308ber") == {"Über"}
    assert found("strasse") == {"Straße"}
    assert found("дождь") == {"Дождь"}
    assert found("50%") == {"50% off"}
    assert found("a_b") == {"a_b"}


def _personal_workspace(client) -> str:
    items = body(client.get("/api/v1/workspaces"))["items"]
    return next(item["id"] for item in items if item["kind"] == "personal")


def test_pronunciations_follow_accounts_and_team_workspaces(case, monkeypatch):
    members = team(case, monkeypatch)
    services = case.app.extensions["pandrator"]["services"]
    library = services.pronunciations
    alice_workspace = _personal_workspace(members.alice)
    owner_workspace = _personal_workspace(members.owner)
    team_workspace = members.workspace_id

    alice_entry = body(
        members.alice.post(
            "/api/v1/pronunciations",
            json={
                "source_form": "Siobhan",
                "phonetic": "shi-vawn",
                "language": "en",
            },
            headers=members.ah,
        ),
        201,
    )
    owner_entry = body(
        members.owner.post(
            "/api/v1/pronunciations",
            json={
                "source_form": "Imaoka",
                "phonetic": "ee-mah-oh-kah",
                "language": "en",
            },
            headers=members.oh,
        ),
        201,
    )
    alice_list = body(members.alice.get("/api/v1/pronunciations"))
    assert alice_list["workspace_id"] == alice_workspace
    assert alice_list["can_edit"] is True
    assert [item["id"] for item in alice_list["items"]] == [alice_entry["id"]]
    owner_list = body(members.owner.get("/api/v1/pronunciations"))
    assert owner_list["workspace_id"] == owner_workspace
    assert [item["id"] for item in owner_list["items"]] == [owner_entry["id"]]

    alice_book = body(
        members.alice.post(
            "/api/v1/sessions",
            json={"name": "Alice book", "workflow_kind": "audiobook"},
            headers=headers(members.ah, "alice-pronunciation-book"),
        ),
        201,
    )
    owner_book = body(
        members.owner.post(
            "/api/v1/sessions",
            json={"name": "Owner book", "workflow_kind": "audiobook"},
            headers=headers(members.oh, "owner-pronunciation-book"),
        ),
        201,
    )
    assert [
        row["id"]
        for row in library.resolve("Siobhan came.", session_id=alice_book["id"], language="en")
    ] == [alice_entry["id"]]
    assert library.resolve("Siobhan came.", session_id=owner_book["id"], language="en") == []

    for client, csrf, entry, revision in (
        (members.owner, members.oh, alice_entry, alice_entry["revision"]),
        (members.alice, members.ah, owner_entry, owner_entry["revision"]),
    ):
        patched = client.patch(
            f"/api/v1/pronunciations/{entry['id']}",
            json={"status": "disabled"},
            headers={**csrf, "If-Match": f'"{revision}"'},
        )
        assert patched.status_code == 404
        deleted = client.delete(
            f"/api/v1/pronunciations/{entry['id']}",
            headers={**csrf, "If-Match": f'"{revision}"'},
        )
        assert deleted.status_code == 404

    team_entry = body(
        members.alice.post(
            "/api/v1/pronunciations",
            json={
                "source_form": "Nguyen",
                "phonetic": "win",
                "language": "en",
                "workspace_id": team_workspace,
            },
            headers=members.ah,
        ),
        201,
    )
    team_list = body(
        members.owner.get(
            "/api/v1/pronunciations",
            query_string={"workspace_id": team_workspace},
        )
    )
    assert team_list["workspace_id"] == team_workspace
    assert [item["id"] for item in team_list["items"]] == [team_entry["id"]]
    assert team_entry["id"] not in [
        item["id"] for item in body(members.alice.get("/api/v1/pronunciations"))["items"]
    ]

    team_book = body(
        members.alice.post(
            "/api/v1/sessions",
            json={
                "name": "Team book",
                "workflow_kind": "audiobook",
                "workspace_id": team_workspace,
            },
            headers=headers(members.ah, "team-pronunciation-book"),
        ),
        201,
    )
    assert [
        row["id"]
        for row in library.resolve("Nguyen came.", session_id=team_book["id"], language="en")
    ] == [team_entry["id"]]

    team_session_entry = body(
        members.alice.post(
            "/api/v1/pronunciations",
            json={
                "scope": "session",
                "session_id": team_book["id"],
                "source_form": "Nguyen",
                "phonetic": "ngwin",
                "language": "en",
                "workspace_id": team_workspace,
            },
            headers=members.ah,
        ),
        201,
    )
    assert [
        row["id"]
        for row in library.resolve("Nguyen came.", session_id=team_book["id"], language="en")
    ] == [team_session_entry["id"]]
    session_list = body(
        members.alice.get(
            "/api/v1/pronunciations",
            query_string={"session_id": team_book["id"]},
        )
    )
    assert [item["id"] for item in session_list["items"]] == [team_session_entry["id"]]
    assert (
        members.alice.get(
            "/api/v1/pronunciations",
            query_string={
                "session_id": team_book["id"],
                "workspace_id": alice_workspace,
            },
        ).status_code
        == 404
    )

    proposal = library.propose(
        session_id=alice_book["id"],
        source_form="Aoife",
        phonetic="ee-fa",
        language="en",
    )
    proposed = body(
        members.alice.get(
            "/api/v1/pronunciations",
            query_string={"session_id": alice_book["id"], "status": "proposed"},
        )
    )
    assert [item["id"] for item in proposed["items"]] == [proposal["id"]]
    approved = body(
        members.alice.patch(
            f"/api/v1/pronunciations/{proposal['id']}",
            json={"status": "reviewed"},
            headers={**members.ah, "If-Match": f'"{proposal["revision"]}"'},
        )
    )
    assert approved["status"] == "reviewed"

    _record, read_only = scoped_token(
        case, members.alice_id, {"app.read"}, workspace=team_workspace
    )
    read_list = body(
        members.alice.get(
            "/api/v1/pronunciations",
            query_string={"workspace_id": team_workspace},
            headers=read_only,
        )
    )
    assert {item["id"] for item in read_list["items"]} == {
        team_entry["id"],
        team_session_entry["id"],
    }
    assert read_list["can_edit"] is False
    assert (
        members.alice.post(
            "/api/v1/pronunciations",
            json={
                "source_form": "Nope",
                "phonetic": "nohp",
                "workspace_id": team_workspace,
            },
            headers=read_only,
        ).status_code
        == 403
    )
    assert (
        members.alice.patch(
            f"/api/v1/pronunciations/{team_entry['id']}",
            json={"status": "disabled"},
            headers={**read_only, "If-Match": f'"{team_entry["revision"]}"'},
        ).status_code
        == 403
    )
    assert (
        members.alice.delete(
            f"/api/v1/pronunciations/{team_entry['id']}",
            headers={**read_only, "If-Match": f'"{team_entry["revision"]}"'},
        ).status_code
        == 403
    )

    assert (
        members.alice.get(
            "/api/v1/pronunciations",
            query_string={"workspace_id": owner_workspace},
        ).status_code
        == 404
    )
    assert (
        members.alice.post(
            "/api/v1/pronunciations",
            json={
                "source_form": "Hidden",
                "phonetic": "hih-den",
                "workspace_id": owner_workspace,
            },
            headers=members.ah,
        ).status_code
        == 404
    )
    for invalid in ("", " ", "x" * 81):
        assert (
            members.alice.get(
                "/api/v1/pronunciations",
                query_string={"workspace_id": invalid},
            ).status_code
            == 422
        )
