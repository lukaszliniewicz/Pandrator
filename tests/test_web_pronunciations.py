import base64
import itertools
import json
import tempfile
import threading
import unittest

from sqlalchemy import select, update

from pandrator.web.accounts.auth import BootstrapTokenStore
from pandrator.web.accounts.execution_actor import execution_actor_scope
from pandrator.web.api import create_app
from pandrator.web.db.database import Database
from pandrator.web.db.models import GenerationSegment, PronunciationEntry
from pandrator.web.sessions.sessions import SessionService
from pandrator.web.voices.pronunciations import (
    PronunciationLibrary,
    ReviewedPronunciationCache,
    apply_reviewed_pronunciations,
    render_respelling,
    validate_respelling,
)
from pandrator.web.workflow.workflow_handlers import WorkflowHandlers
from tests.support.phase0 import QueryCounter
from tests.support.run_wording import optimize_in_run
from tests.test_account_authentication_integration import case as case  # noqa: F401
from tests.test_evidence_access_routes import body, headers, team
from tests.test_provider_workspace_access import scoped_token
from tests.web_test_support import prepare_web_test_data_root


def _letters(index: int) -> str:
    return "".join(chr(97 + (index // 26**place) % 26) for place in range(3))


def _word(index: int) -> str:
    return "w" + _letters(index)


def _sound(index: int) -> str:
    return "ee-" + _letters(index)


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

    def _entry(self, source_form, phonetic, language, **values):
        return self.library.create(
            {
                "source_form": source_form,
                "phonetic": phonetic,
                "language": language,
                "status": "reviewed",
                **values,
            }
        )

    def _held(self, text, language, *, session_id=None):
        return [
            item["id"]
            for item in self.library.resolve(text, session_id=session_id, language=language)
        ]

    def test_an_entry_for_a_language_holds_for_its_regions_in_every_order(self):
        respellings = {"und": "tee-und", "en": "tee-en", "en-gb": "tee-gb"}
        # The entry of the passage's own tag wins, then the plain language, then und.
        winners = {"en": "en", "en-GB": "en-gb", "en-US": "en", "de": "und"}
        for order in itertools.permutations(respellings):
            created = [self._entry("Tea", respellings[language], language) for language in order]
            for passage, winner in winners.items():
                with self.subTest(order=order, passage=passage):
                    found = self.library.resolve(
                        "Tea is served.", session_id=None, language=passage
                    )
                    self.assertEqual([respellings[winner]], [item["phonetic"] for item in found])
            for entry in created:
                self.library.delete(entry["id"], entry["revision"])

    def test_a_project_entry_for_en_counts_before_a_global_entry_for_en_gb(self):
        global_entry = self._entry("Tea", "tee-gb", "en-gb")
        project_entry = self._entry(
            "Tea", "tee-en", "en", scope="session", session_id=self.first.id
        )
        self.assertEqual(
            [project_entry["id"]],
            self._held("Tea is served.", "en-GB", session_id=self.first.id),
        )
        self.assertEqual(
            [global_entry["id"]],
            self._held("Tea is served.", "en-GB", session_id=self.second.id),
        )

    def test_a_regional_entry_does_not_hold_for_the_plain_language_or_another_region(self):
        self._entry("Tea", "tee-gb", "en-gb")
        for passage in ("en", "en-US", "de"):
            with self.subTest(passage=passage):
                self.assertEqual([], self._held("Tea is served.", passage))

    def test_a_named_service_outranks_the_wildcard_service_for_the_same_word(self):
        phonetics = {"*": "tee-any", "xtts": "tee-xtts"}
        for order in itertools.permutations(phonetics):
            created = [
                self._entry("Tea", phonetics[backend], "en", backend=backend) for backend in order
            ]
            with self.subTest(order=order):
                self.assertEqual(
                    ["tee-xtts"],
                    [
                        item["phonetic"]
                        for item in self.library.resolve(
                            "Tea is served.", session_id=None, language="en", backend="xtts"
                        )
                    ],
                )
                self.assertEqual(
                    ["tee-any"],
                    [
                        item["phonetic"]
                        for item in self.library.resolve(
                            "Tea is served.", session_id=None, language="en", backend="chatterbox"
                        )
                    ],
                )
            for entry in created:
                self.library.delete(entry["id"], entry["revision"])

    def test_a_script_and_region_fall_back_one_step_at_a_time(self):
        hant = self._entry("Tea", "cha-hant", "zh-hant")
        plain = self._entry("Tea", "cha", "zh")
        self.assertEqual([hant["id"]], self._held("Tea is served.", "zh-hant-tw"))
        self.library.delete(hant["id"], hant["revision"])
        self.assertEqual([plain["id"]], self._held("Tea is served.", "zh-hant-tw"))

    def test_a_language_name_or_three_letter_code_is_stored_and_matched_as_its_tag(self):
        named = self._entry("Tea", "tee", "English")
        self.assertEqual("en", named["language"])
        self.assertEqual([named["id"]], self._held("Tea is served.", "eng"))
        self.assertEqual([named["id"]], self._held("Tea is served.", "en-GB"))

    def test_an_entry_stored_under_the_old_alias_still_holds_for_its_passages(self):
        # Entries written before aliases were resolved kept the form typed; Traditional
        # Chinese blocks are labelled zh-tw. Such an entry must keep working.
        entry = self._entry("Tea", "cha", "zh")
        with self.database.immediate_session() as session:
            session.execute(
                update(PronunciationEntry)
                .where(PronunciationEntry.id == entry["id"])
                .values(language="zh-tw")
            )
        self.assertEqual([entry["id"]], self._held("Tea is served.", "zh-tw"))

    def test_another_change_leaves_the_stored_language_name_alone(self):
        hant = self._entry("Tea", "cha-hant", "zh-hant")
        old = self._entry("Tea", "cha", "zh")
        with self.database.immediate_session() as session:
            session.execute(
                update(PronunciationEntry)
                .where(PronunciationEntry.id == old["id"])
                .values(language="zh-tw")
            )
        changed = self.library.update(old["id"], old["revision"], {"status": "disabled"})
        self.assertEqual(("disabled", "zh-tw"), (changed["status"], changed["language"]))
        again = self.library.update(
            old["id"], changed["revision"], {"language": "zh-TW", "notes": "As before."}
        )
        self.assertEqual("zh-tw", again["language"])
        self.assertEqual("zh-hant", hant["language"])
        # Where the name of today is free, the entry takes it and is found by it.
        self.library.delete(hant["id"], hant["revision"])
        free = self.library.update(old["id"], again["revision"], {"notes": "Alone now."})
        self.assertEqual("zh-hant", free["language"])
        # An empty language is an answer too: the entry then holds for all of them.
        every = self.library.update(old["id"], free["revision"], {"language": None})
        self.assertEqual("und", every["language"])

    def test_the_dictionary_is_read_once_for_any_number_of_passages(self):
        for index in range(200):
            self._entry(_word(index), _sound(index), "en")

        def statements(passages):
            with self.database.session() as session:
                cache = ReviewedPronunciationCache(session, session_id=None)
                with QueryCounter(self.database) as counter:
                    for text in passages:
                        cache.resolve(text, language="en")
            return len(counter.statements)

        few = statements([f"{_word(index)} waits." for index in range(5)])
        many = statements([f"{_word(index % 200)} waits." for index in range(500)])
        self.assertEqual(few, many)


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

    def _library(self) -> PronunciationLibrary:
        return PronunciationLibrary(self.app.extensions["pandrator"]["database"])

    def _pages(self, query: str, cursor: str | None = None) -> list[dict]:
        pages = []
        while True:
            suffix = f"&cursor={cursor}" if cursor else ""
            page = self.client.get(f"/api/v1/pronunciations?{query}{suffix}").get_json()
            pages.append(page)
            cursor = page.get("next_cursor")
            if cursor is None:
                return pages

    def test_list_pages_reach_every_entry_once_and_count_each_state(self):
        library = self._library()
        statuses = ["proposed"] * 200 + ["reviewed"] * 300 + ["disabled"] * 100
        created = [
            library.create(
                {
                    "source_form": _word(index),
                    "phonetic": _sound(index),
                    "language": "en",
                    "status": status,
                }
            )
            for index, status in enumerate(statuses)
        ]
        pages = self._pages("limit=100")
        seen = [item["id"] for page in pages for item in page["items"]]
        self.assertEqual(6, len(pages))
        self.assertEqual(sorted(entry["id"] for entry in created), sorted(seen))
        counts = {"proposed": 200, "reviewed": 300, "disabled": 100, "global": 600}
        self.assertEqual(600, pages[0]["total"])
        self.assertEqual(counts, pages[0]["counts"])
        filtered = self.client.get("/api/v1/pronunciations?status=reviewed&limit=1").get_json()
        self.assertEqual(300, filtered["total"])
        self.assertEqual(counts, filtered["counts"])

    def test_an_entry_approved_between_two_pages_is_neither_lost_nor_shown_twice(self):
        library = self._library()
        created = [
            library.create(
                {
                    "source_form": _word(index),
                    "phonetic": _sound(index),
                    "language": "en",
                    "status": "proposed",
                }
            )
            for index in range(50)
        ]
        first = self.client.get("/api/v1/pronunciations?limit=20").get_json()
        shown = {item["id"] for item in first["items"]}
        unseen = next(entry for entry in created if entry["id"] not in shown)
        response = self.client.patch(
            f"/api/v1/pronunciations/{unseen['id']}",
            json={"status": "reviewed"},
            headers={**self.headers, "If-Match": f'"{unseen["revision"]}"'},
        )
        self.assertEqual(200, response.status_code)
        later = self._pages("limit=20", first["next_cursor"])
        seen = [item["id"] for item in first["items"]] + [
            item["id"] for page in later for item in page["items"]
        ]
        self.assertEqual(sorted(entry["id"] for entry in created), sorted(seen))

    def test_a_list_costs_the_same_statements_for_fifty_and_five_hundred_entries(self):
        database = self.app.extensions["pandrator"]["database"]
        project_session = SessionService(database).create("Listed")
        library = self._library()

        def add(start, stop):
            for index in range(start, stop):
                if index % 2:
                    library.propose(
                        session_id=project_session.id,
                        source_form=_word(index),
                        phonetic=_sound(index),
                        language="en",
                    )
                else:
                    library.create(
                        {
                            "source_form": _word(index),
                            "phonetic": _sound(index),
                            "language": "en",
                            "status": "reviewed",
                        }
                    )

        def statements():
            self.client.get("/api/v1/pronunciations?limit=500")
            with QueryCounter(database) as counter:
                response = self.client.get("/api/v1/pronunciations?limit=500")
            self.assertEqual(200, response.status_code)
            return len(counter.statements)

        add(0, 50)
        fifty = statements()
        add(50, 500)
        self.assertEqual(fifty, statements())

    def test_a_malformed_cursor_is_refused_with_a_validation_error(self):
        early = base64.urlsafe_b64encode(
            json.dumps(
                {
                    "state": 0,
                    "updated_at": "0001-01-01T00:00:00+01:00",
                    "source_form": "a",
                    "id": "b",
                }
            ).encode()
        ).decode()
        for cursor in ("not-a-cursor", early):
            response = self.client.get(f"/api/v1/pronunciations?cursor={cursor}")
            self.assertEqual(422, response.status_code)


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

    def test_a_cancel_during_the_saved_wording_walk_ends_it_and_writes_nothing(self):
        texts = [f"Siobhan paid bill number {index}." for index in range(300)]
        self.library.create(
            {
                "source_form": "Siobhan",
                "phonetic": "shivawn",
                "language": "und",
                "status": "reviewed",
            }
        )
        _revision_id, segment_ids = self.handlers._store_generation_plan(
            self.session.id, [{"text": text} for text in texts], settings={}
        )

        def stored_rows():
            with self.database.session() as session:
                return [
                    (row.id, row.optimized_text, row.optimization_status, row.updated_at)
                    for row in session.scalars(
                        select(GenerationSegment).where(GenerationSegment.id.in_(segment_ids))
                    ).all()
                ]

        before = stored_rows()
        cancel = threading.Event()
        reports: list[str] = []

        def progress(_fraction, message):
            reports.append(message)
            if len(reports) == 2:
                cancel.set()

        optimized, _model = optimize_in_run(
            self.handlers,
            self.session.id,
            segment_ids,
            texts,
            {
                "llm_tts_optimization": False,
                "apply_reviewed_pronunciations": True,
                "language": "en",
                "service": "XTTS",
            },
            cancel,
            progress,
        )
        changed = sum(1 for text, spoken in zip(texts, optimized, strict=True) if spoken != text)
        self.assertTrue(any("of 300" in message for message in reports), reports)
        self.assertLess(changed, len(texts))
        self.assertEqual(texts[-1], optimized[-1])
        self.assertEqual(before, stored_rows())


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
