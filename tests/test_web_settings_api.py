import json
import os
import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from sqlalchemy import event, func, select

from pandrator.web.accounts.auth import BootstrapTokenStore
from pandrator.web.accounts.identity import initial_personal_workspace
from pandrator.web.api import create_app
from pandrator.web.credentials.credentials import (
    database_reference,
    hydrate_tts_settings,
    resolve_provider_credentials,
    shared_provider_credential_key,
    tts_credential_key,
    upsert_credential,
)
from pandrator.web.db.models import (
    Job,
    SessionSetting,
    SessionSettingHistory,
    StoredCredential,
    Workspace,
    WorkspaceSetting,
    WorkspaceSettingHistory,
)
from pandrator.web.providers.tts_providers import TtsHealth, TtsProviderError
from pandrator.web.settings.settings_policy import RevisionConflict
from pandrator.web.settings.workspace_settings import WorkspaceSettingsService
from tests.web_test_support import prepare_web_test_data_root


class SettingsApiTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        prepare_web_test_data_root(self.temporary.name)
        bootstrap = BootstrapTokenStore()
        token = bootstrap.issue()
        self.app = create_app(
            data_root=self.temporary.name, testing=True, bootstrap_tokens=bootstrap
        )
        self.client = self.app.test_client()
        self.csrf = self.client.post("/api/v1/auth/bootstrap", json={"token": token}).get_json()[
            "csrf_token"
        ]
        self.headers = {"X-CSRF-Token": self.csrf}

    def tearDown(self):
        self.app.extensions["pandrator"]["database"].dispose()
        self.temporary.cleanup()

    def test_session_settings_report_the_origin_of_each_key(self):
        created = self.client.post(
            "/api/v1/sessions",
            json={"name": "Origin settings"},
            headers=self.headers,
        )
        self.assertEqual(201, created.status_code, created.get_json())
        session_id = created.get_json()["id"]
        with self.app.extensions["pandrator"]["database"].session() as db_session:
            workspace_id = initial_personal_workspace(db_session).id
            db_session.add(
                WorkspaceSetting(
                    workspace_id=workspace_id,
                    key="defaults.tts",
                    value_json={"speed": 0.9, "temperature": 0.4},
                    revision=1,
                )
            )
        current = self.client.get(
            f"/api/v1/sessions/{session_id}/settings/tts", headers=self.headers
        ).get_json()
        self.assertEqual("global", current["origins"]["speed"])
        self.assertEqual("global", current["origins"]["temperature"])
        self.assertEqual("builtin", current["origins"]["model"])
        self.assertEqual(0.9, current["effective"]["speed"])
        saved = self.client.put(
            f"/api/v1/sessions/{session_id}/settings/tts",
            json={"value": {"temperature": 0.8}},
            headers={**self.headers, "If-Match": f'"{current["revision"]}"'},
        )
        self.assertEqual(200, saved.status_code, saved.get_json())
        payload = saved.get_json()
        self.assertEqual("session_override", payload["origins"]["temperature"])
        self.assertEqual("global", payload["origins"]["speed"])
        # The origins name the layers; the response still carries the session
        # layers it always did, plus the two hidden ones for this section.
        self.assertTrue({"builtin", "global", "override", "origins"} <= set(payload))
        route = payload["tts_route"]
        self.assertEqual("audio_cpp", route["service"])
        self.assertEqual("builtin", route["origin"]["service"])
        self.assertIn(route["language_support"], {"supported", "unverified", "unsupported"})

    def test_tts_route_reports_the_model_and_voice_the_resolver_fills(self):
        created = self.client.post(
            "/api/v1/sessions",
            json={"name": "Route defaults"},
            headers=self.headers,
        ).get_json()
        services = self.app.extensions["pandrator"]
        path = f"/api/v1/sessions/{created['id']}/settings/tts"
        current = self.client.get(path, headers=self.headers).get_json()
        # No layer sets a model or voice, so both come from the service record.
        saved = self.client.put(
            path,
            json={"value": {"service": "voxcpm"}},
            headers={**self.headers, "If-Match": f'"{current["revision"]}"'},
        )
        self.assertEqual(200, saved.status_code, saved.get_json())
        route = saved.get_json()["tts_route"]
        with services["database"].session() as session:
            resolved, _hash = services["workspace_settings"].resolve_in_session(
                session, created["id"], ["tts"]
            )
        self.assertTrue(route["model"])
        self.assertTrue(route["voice"])
        self.assertEqual(resolved["tts"]["model"], route["model"])
        self.assertEqual(resolved["tts"]["voice"], route["voice"])

    def test_tts_retry_defaults_and_explicit_overrides(self):
        created = self.client.post(
            "/api/v1/sessions",
            json={"name": "Retry settings"},
            headers=self.headers,
        ).get_json()
        path = f"/api/v1/sessions/{created['id']}/settings/tts"
        current = self.client.get(path).get_json()
        self.assertEqual(current["effective"]["max_attempts"], 10)
        self.assertEqual(current["effective"]["retry_timeout_seconds"], 900)
        headers = {**self.headers, "If-Match": f'"{current["revision"]}"'}
        updated = self.client.put(
            path,
            headers=headers,
            json={
                "value": {"max_attempts": 1, "retry_timeout_seconds": 300},
            },
        )
        self.assertEqual(200, updated.status_code, updated.get_json())
        self.assertEqual(updated.get_json()["effective"]["max_attempts"], 1)
        self.assertEqual(updated.get_json()["effective"]["retry_timeout_seconds"], 300)
        global_update = self.client.put(
            "/api/v1/settings/defaults.tts",
            headers={
                **self.headers,
                "If-Match": '"0"',
            },
            json={"value": {"max_attempts": 12, "retry_timeout_seconds": 600}},
        )
        self.assertEqual(200, global_update.status_code, global_update.get_json())
        inherited = self.client.post(
            "/api/v1/sessions",
            json={"name": "Inherited retry defaults"},
            headers=self.headers,
        ).get_json()
        effective = self.client.get(
            f"/api/v1/sessions/{inherited['id']}/settings/tts",
        ).get_json()["effective"]
        self.assertEqual(effective["max_attempts"], 12)
        self.assertEqual(effective["retry_timeout_seconds"], 600)
        self.assertEqual(self.client.get(path).get_json()["effective"]["max_attempts"], 1)

    def test_tts_retry_settings_reject_invalid_limits(self):
        created = self.client.post(
            "/api/v1/sessions",
            json={"name": "Invalid retry settings"},
            headers=self.headers,
        ).get_json()
        path = f"/api/v1/sessions/{created['id']}/settings/tts"
        current = self.client.get(path).get_json()
        for endpoint in (path, "/api/v1/settings/defaults.tts"):
            for value in (
                {"max_attempts": 0},
                {"max_attempts": 21},
                {"max_attempts": True},
                {"retry_timeout_seconds": 0},
                {"retry_timeout_seconds": 3601},
                {"retry_timeout_seconds": 1.5},
            ):
                with self.subTest(endpoint=endpoint, value=value):
                    response = self.client.put(
                        endpoint,
                        headers={
                            **self.headers,
                            "If-Match": f'"{current["revision"]}"',
                        },
                        json={
                            "value": value,
                        },
                    )
                    self.assertEqual(422, response.status_code, response.get_json())
                    self.assertIn(next(iter(value)), response.get_json()["error"]["message"])

    def test_epub_source_narration_defaults_and_settings_validation(self):
        created = self.client.post(
            "/api/v1/sessions",
            json={"name": "EPUB narration settings"},
            headers=self.headers,
        ).get_json()
        path = f"/api/v1/sessions/{created['id']}/settings/source_cleaning"
        current = self.client.get(path).get_json()
        self.assertEqual("headers", current["effective"]["epub_table_mode"])
        self.assertEqual("descriptions", current["effective"]["epub_image_mode"])

        global_update = self.client.put(
            "/api/v1/settings/defaults.source_cleaning",
            headers={**self.headers, "If-Match": '"0"'},
            json={"value": {"epub_table_mode": "rows", "epub_image_mode": "captions"}},
        )
        self.assertEqual(200, global_update.status_code, global_update.get_json())
        self.assertEqual(
            {"epub_table_mode": "rows", "epub_image_mode": "captions"},
            global_update.get_json()["value"],
        )

        session_update = self.client.put(
            path,
            headers={**self.headers, "If-Match": f'"{current["revision"]}"'},
            json={"value": {"epub_table_mode": "rows", "epub_image_mode": "captions"}},
        )
        self.assertEqual(200, session_update.status_code, session_update.get_json())
        self.assertEqual("rows", session_update.get_json()["effective"]["epub_table_mode"])
        self.assertEqual("captions", session_update.get_json()["effective"]["epub_image_mode"])

        invalid_values = (
            {"epub_table_mode": "invalid"},
            {"epub_table_mode": None},
            {"epub_image_mode": "invalid"},
            {"epub_image_mode": None},
        )
        for endpoint, revision in (
            (path, session_update.get_json()["revision"]),
            ("/api/v1/settings/defaults.source_cleaning", global_update.get_json()["revision"]),
        ):
            for value in invalid_values:
                with self.subTest(endpoint=endpoint, value=value):
                    response = self.client.put(
                        endpoint,
                        headers={**self.headers, "If-Match": f'"{revision}"'},
                        json={"value": value},
                    )
                    self.assertEqual(422, response.status_code, response.get_json())

    def test_audiobook_sentence_packing_settings_defaults_validation_and_revisions(self):
        created = self.client.post(
            "/api/v1/sessions",
            json={"name": "Sentence packing settings"},
            headers=self.headers,
        ).get_json()
        session_id = created["id"]
        path = f"/api/v1/sessions/{session_id}/settings/text"
        defaults = self.client.get("/api/v1/defaults/text").get_json()
        self.assertEqual("auto", defaults["builtin"]["audiobook_sentence_packing"])
        self.assertEqual(300, defaults["builtin"]["audiobook_sentence_packing_threshold"])

        current = self.client.get(path).get_json()
        self.assertEqual("auto", current["effective"]["audiobook_sentence_packing"])
        self.assertEqual(300, current["effective"]["audiobook_sentence_packing_threshold"])
        saved = self.client.put(
            path,
            headers={**self.headers, "If-Match": f'"{current["revision"]}"'},
            json={
                "value": {
                    "audiobook_sentence_packing": "sentences",
                    "audiobook_sentence_packing_threshold": 351,
                }
            },
        )
        self.assertEqual(200, saved.status_code, saved.get_json())
        self.assertEqual("sentences", saved.get_json()["effective"]["audiobook_sentence_packing"])
        self.assertEqual(351, saved.get_json()["effective"]["audiobook_sentence_packing_threshold"])

        stale = self.client.put(
            path,
            headers={**self.headers, "If-Match": f'"{current["revision"]}"'},
            json={"value": {"audiobook_sentence_packing": "clauses"}},
        )
        self.assertEqual(409, stale.status_code, stale.get_json())

        revision = saved.get_json()["revision"]
        for invalid in (
            {"audiobook_sentence_packing": "split"},
            {"audiobook_sentence_packing_threshold": 1.5},
        ):
            response = self.client.put(
                path,
                headers={**self.headers, "If-Match": f'"{revision}"'},
                json={"value": invalid},
            )
            self.assertEqual(422, response.status_code, response.get_json())
        unchanged = self.client.get(path).get_json()
        self.assertEqual(revision, unchanged["revision"])
        self.assertEqual("sentences", unchanged["effective"]["audiobook_sentence_packing"])
        self.assertEqual(351, unchanged["effective"]["audiobook_sentence_packing_threshold"])

        global_current = self.client.get("/api/v1/defaults/text").get_json()
        global_saved = self.client.put(
            "/api/v1/settings/defaults.text",
            headers={**self.headers, "If-Match": f'"{global_current["revision"]}"'},
            json={
                "value": {
                    "audiobook_sentence_packing": "clauses",
                    "audiobook_sentence_packing_threshold": 350,
                }
            },
        )
        self.assertEqual(200, global_saved.status_code, global_saved.get_json())
        self.assertEqual(
            350, global_saved.get_json()["value"]["audiobook_sentence_packing_threshold"]
        )
        new_session = self.client.post(
            "/api/v1/sessions",
            json={"name": "Inherited sentence packing settings"},
            headers=self.headers,
        ).get_json()
        inherited = self.client.get(
            f"/api/v1/sessions/{new_session['id']}/settings/text"
        ).get_json()["effective"]
        self.assertEqual("clauses", inherited["audiobook_sentence_packing"])
        self.assertEqual(350, inherited["audiobook_sentence_packing_threshold"])

    def test_invalid_clean_source_mode_is_rejected_before_job_creation(self):
        created = self.client.post(
            "/api/v1/sessions",
            json={"name": "Invalid EPUB stage mode"},
            headers=self.headers,
        ).get_json()
        database = self.app.extensions["pandrator"]["database"]
        with database.session() as session:
            before = session.scalar(select(func.count(Job.id)))

        response = self.client.post(
            f"/api/v1/sessions/{created['id']}/stages/clean_source/run",
            headers=self.headers,
            json={"epub_table_mode": "invalid"},
        )
        self.assertEqual(409, response.status_code, response.get_json())
        self.assertIn("epub_table_mode", response.get_json()["error"]["message"])
        with database.session() as session:
            after = session.scalar(select(func.count(Job.id)))
        self.assertEqual(before, after)

    def _assert_settings_reply_matches_committed_revision(self, method):
        session_id = self.client.post(
            "/api/v1/sessions",
            json={"name": "Settings handoff"},
            headers=self.headers,
        ).get_json()["id"]
        database = self.app.extensions["pandrator"]["database"]
        service = WorkspaceSettingsService(database)
        original_session = database.session
        original_immediate = database.immediate_session
        changed = False

        def inject_after_commit(original):
            @contextmanager
            def transaction():
                nonlocal changed
                with original() as db_session:
                    yield db_session
                if not changed:
                    changed = True
                    with original_immediate() as writer:
                        service.update_in_session(
                            writer,
                            session_id,
                            "text",
                            1,
                            {"max_sentence_length": 333},
                        )

            return transaction

        with (
            mock.patch.object(database, "session", inject_after_commit(original_session)),
            mock.patch.object(
                database,
                "immediate_session",
                inject_after_commit(original_immediate),
            ),
        ):
            saved = getattr(service, method)(session_id, "text", 0, {"max_sentence_length": 222})
        self.assertTrue(changed)
        self.assertEqual(1, saved["revision"])
        self.assertEqual({"max_sentence_length": 222}, saved["override"])
        self.assertEqual(222, saved["effective"]["max_sentence_length"])
        current = service.get(session_id, "text")
        self.assertEqual(2, current["revision"])
        self.assertEqual({"max_sentence_length": 333}, current["override"])

    def test_settings_update_reply_matches_its_committed_revision(self):
        self._assert_settings_reply_matches_committed_revision("update")

    def test_settings_patch_reply_matches_its_committed_revision(self):
        self._assert_settings_reply_matches_committed_revision("patch")

    def test_automatic_subtitle_preview_keeps_custom_session_unchanged(self):
        created = self.client.post(
            "/api/v1/sessions",
            headers=self.headers,
            json={
                "name": "Japanese profile preview",
                "workflow_kind": "subtitles",
                "source_language": "en",
                "target_language": "ja",
            },
        ).get_json()
        service = WorkspaceSettingsService(self.app.extensions["pandrator"]["database"])
        service.update(
            created["id"],
            "subtitles",
            0,
            {
                "language_defaults": False,
                "max_chars_per_line": 42,
                "max_cps": 20,
                "max_lines": 1,
            },
        )
        value = service.get(created["id"], "subtitles")
        self.assertFalse(value["effective"]["language_defaults"])
        self.assertEqual(
            42, value["subtitle_profiles"]["target"]["limits"]["max_chars_per_line"]["effective"]
        )
        preview = value["subtitle_automatic_profiles"]["target"]["limits"]
        self.assertEqual(16, preview["max_chars_per_line"]["effective"])
        self.assertEqual(7, preview["max_chars_per_second"]["effective"])
        self.assertEqual(1, preview["max_lines"]["effective"])
        self.assertEqual(value["override"], service.get(created["id"], "subtitles")["override"])
        service.update(created["id"], "translation", 0, {"target_language": "zh"})
        changed = service.get(created["id"], "subtitles")
        self.assertEqual("zh", changed["subtitle_profiles"]["target"]["language"])
        self.assertEqual(
            42, changed["subtitle_profiles"]["target"]["limits"]["max_chars_per_line"]["effective"]
        )
        self.assertEqual(
            9,
            changed["subtitle_automatic_profiles"]["target"]["limits"]["max_chars_per_second"][
                "effective"
            ],
        )
        service.patch(created["id"], "subtitles", 1, {"language_defaults": True})
        self.assertEqual(
            9,
            service.get(created["id"], "subtitles")["subtitle_profiles"]["target"]["limits"][
                "max_chars_per_second"
            ]["effective"],
        )

    def test_competing_settings_replacements_cannot_both_accept_same_revision(self):
        session_id = self.client.post(
            "/api/v1/sessions",
            json={"name": "Competing settings"},
            headers=self.headers,
        ).get_json()["id"]
        database = self.app.extensions["pandrator"]["database"]
        service = WorkspaceSettingsService(database)
        service.update(session_id, "text", 0, {"max_sentence_length": 200})
        first_writing = threading.Event()
        second_started = threading.Event()
        second_finished = threading.Event()
        outcomes = {}

        def before_write(_connection, _cursor, statement, _parameters, _context, _many):
            if threading.current_thread().name == "settings-first" and statement.startswith(
                "UPDATE session_settings "
            ):
                first_writing.set()
                if not second_started.wait(30):
                    raise AssertionError("The competing writer did not start.")
                # Without serialization the second writer can commit here.
                # With BEGIN IMMEDIATE it waits until this transaction finishes.
                second_finished.wait(1)

        def write(name, length):
            try:
                if name == "second":
                    if not first_writing.wait(30):
                        raise AssertionError("The first writer never reached its update.")
                    second_started.set()
                outcomes[name] = service.update(
                    session_id, "text", 1, {"max_sentence_length": length}
                )
            except Exception as error:
                outcomes[name] = error
            finally:
                if name == "second":
                    second_finished.set()

        first = threading.Thread(target=write, args=("first", 222), name="settings-first")
        second = threading.Thread(target=write, args=("second", 333), name="settings-second")
        event.listen(database.engine, "before_cursor_execute", before_write)
        try:
            first.start()
            second.start()
            first.join(30)
            second.join(30)
            self.assertFalse(
                first.is_alive() or second.is_alive(), "Settings writers did not finish."
            )
        finally:
            event.remove(database.engine, "before_cursor_execute", before_write)
        self.assertIsInstance(outcomes["first"], dict)
        self.assertIsInstance(outcomes["second"], RevisionConflict)
        current = service.get(session_id, "text")
        self.assertEqual(2, current["revision"])
        self.assertEqual({"max_sentence_length": 222}, current["override"])
        with database.session() as reader:
            history = list(
                reader.scalars(
                    select(SessionSettingHistory).where(
                        SessionSettingHistory.session_id == session_id,
                    )
                )
            )
            self.assertEqual(1, len(history))
            self.assertEqual({"max_sentence_length": 200}, history[0].value_json)

    def test_wizard_visibility_is_revisioned_and_history_is_retained(self):
        missing = self.client.get("/api/v1/settings/wizard")
        self.assertEqual(missing.status_code, 404)
        created = self.client.put(
            "/api/v1/settings/wizard",
            json={"value": {"visible": False, "version": 1, "setup_completed": False}},
            headers={**self.headers, "If-Match": '"0"'},
        )
        self.assertEqual(created.status_code, 200)
        self.assertEqual(created.headers["ETag"], '"1"')
        conflict = self.client.put(
            "/api/v1/settings/wizard",
            json={"value": {"visible": True}},
            headers={**self.headers, "If-Match": '"0"'},
        )
        self.assertEqual(conflict.status_code, 409)
        updated = self.client.put(
            "/api/v1/settings/wizard",
            json={"value": {"visible": True, "version": 2, "setup_completed": True}},
            headers={**self.headers, "If-Match": '"1"'},
        )
        self.assertEqual(updated.get_json()["revision"], 2)
        database = self.app.extensions["pandrator"]["database"]
        with database.session() as session:
            workspace_id = initial_personal_workspace(session).id
            history_count = session.scalar(
                select(func.count())
                .select_from(WorkspaceSettingHistory)
                .where(
                    WorkspaceSettingHistory.workspace_id == workspace_id,
                    WorkspaceSettingHistory.key == "wizard",
                )
            )
            self.assertEqual(history_count, 1)

    def test_session_settings_patch_preserves_override_fields_and_put_replaces(self):
        session_id = self.client.post(
            "/api/v1/sessions",
            json={"name": "Partial settings", "workflow_kind": "voiceover"},
            headers=self.headers,
        ).get_json()["id"]
        original = {
            "performance_enabled": True,
            "casting_enabled": True,
            "service": "audio_cpp",
            "model": "qwen3_tts_1_7b_customvoice_q8_0",
            "voice": "Kobo",
            "audio_cpp_seed": 17,
            "audio_cpp_model_settings": {"temperature": 0.4},
        }
        created = self.client.put(
            f"/api/v1/sessions/{session_id}/settings/tts",
            json={"value": original},
            headers={**self.headers, "If-Match": '"0"'},
        )
        self.assertEqual(200, created.status_code, created.get_json())

        patched = self.client.patch(
            f"/api/v1/sessions/{session_id}/settings/tts",
            json={"value": {"performance_enabled": False}},
            headers={
                **self.headers,
                "If-Match": '"1"',
                "Idempotency-Key": "settings-patch-1",
            },
        )
        self.assertEqual(200, patched.status_code, patched.get_json())
        self.assertEqual(2, patched.get_json()["revision"])
        expected = {**original, "performance_enabled": False, "voice_mode_version": 1}
        expected["speaker"] = "Kobo"
        # The model is stored under both its names, so neither can go stale.
        expected["xtts_model"] = original["model"]
        self.assertEqual(expected, patched.get_json()["override"])

        replay = self.client.patch(
            f"/api/v1/sessions/{session_id}/settings/tts",
            json={"value": {"performance_enabled": False}},
            headers={
                **self.headers,
                "If-Match": '"1"',
                "Idempotency-Key": "settings-patch-1",
            },
        )
        self.assertEqual(200, replay.status_code, replay.get_json())
        self.assertEqual("true", replay.headers["Idempotency-Replayed"])
        self.assertEqual(2, replay.get_json()["revision"])

        conflict = self.client.patch(
            f"/api/v1/sessions/{session_id}/settings/tts",
            json={"value": {"voice": "stale"}},
            headers={
                **self.headers,
                "If-Match": '"1"',
                "Idempotency-Key": "settings-patch-2",
            },
        )
        self.assertEqual(409, conflict.status_code, conflict.get_json())
        current = self.client.get(
            f"/api/v1/sessions/{session_id}/settings/tts",
            headers=self.headers,
        ).get_json()
        self.assertEqual(2, current["revision"])
        self.assertEqual(expected, current["override"])

        reset = self.client.put(
            f"/api/v1/sessions/{session_id}/settings/tts",
            json={"value": {"voice": "reset"}},
            headers={**self.headers, "If-Match": '"2"'},
        )
        self.assertEqual(200, reset.status_code, reset.get_json())
        self.assertEqual(
            {"voice": "reset", "speaker": "reset", "voice_mode_version": 1},
            reset.get_json()["override"],
        )
        database = self.app.extensions["pandrator"]["database"]
        with database.session() as session:
            self.assertEqual(
                3,
                session.scalar(select(func.count()).select_from(SessionSettingHistory)),
            )

        rejected = self.client.patch(
            f"/api/v1/sessions/{session_id}/settings/tts",
            json={"value": {"api_key": "secret"}},
            headers={**self.headers, "If-Match": '"3"'},
        )
        self.assertEqual(422, rejected.status_code, rejected.get_json())

    def test_mix_levels_outside_their_range_are_refused(self):
        session_id = self.client.post(
            "/api/v1/sessions",
            json={"name": "Mix levels", "workflow_kind": "voiceover"},
            headers=self.headers,
        ).get_json()["id"]
        session_url = f"/api/v1/sessions/{session_id}/settings/output"
        for send, url in (
            (self.client.put, session_url),
            (self.client.patch, session_url),
            (self.client.put, "/api/v1/settings/defaults.output"),
        ):
            for value in (18, -31, "-18", True):
                with self.subTest(method=send.__name__, url=url, value=value):
                    refused = send(
                        url,
                        json={"value": {"mix_voice_lufs": value}},
                        headers={**self.headers, "If-Match": '"0"'},
                    )
                    self.assertEqual(422, refused.status_code, refused.get_json())
                    self.assertIn("from -30 to -8", refused.get_data(as_text=True))

    def test_mix_levels_stored_outside_their_range_load_in_range_and_can_be_saved(self):
        session_id = self.client.post(
            "/api/v1/sessions",
            json={"name": "Old mix levels", "workflow_kind": "audiobook"},
            headers=self.headers,
        ).get_json()["id"]
        database = self.app.extensions["pandrator"]["database"]
        with database.session() as session:
            session.add(
                SessionSetting(
                    session_id=session_id,
                    section="output",
                    value_json={"mix_voice_lufs": 18, "title": "Before"},
                    revision=1,
                )
            )
            session.add(
                WorkspaceSetting(
                    workspace_id=initial_personal_workspace(session).id,
                    key="defaults.output",
                    value_json={"mix_source_gain_db": 40},
                    revision=1,
                )
            )
        url = f"/api/v1/sessions/{session_id}/settings/output"
        loaded = self.client.get(url, headers=self.headers).get_json()
        self.assertEqual(-8, loaded["override"]["mix_voice_lufs"])
        self.assertEqual(-8, loaded["effective"]["mix_voice_lufs"])
        self.assertEqual(12, loaded["effective"]["mix_source_gain_db"])
        defaults = self.client.get("/api/v1/defaults/output", headers=self.headers).get_json()
        self.assertEqual(12, defaults["value"]["mix_source_gain_db"])

        saved = self.client.patch(
            url,
            json={"value": {"title": "After"}},
            headers={**self.headers, "If-Match": '"1"'},
        )
        self.assertEqual(200, saved.status_code, saved.get_json())
        self.assertEqual("After", saved.get_json()["override"]["title"])

    def test_mix_levels_stored_as_text_do_not_block_another_change(self):
        session_id = self.client.post(
            "/api/v1/sessions",
            json={"name": "Text mix levels", "workflow_kind": "audiobook"},
            headers=self.headers,
        ).get_json()["id"]
        with self.app.extensions["pandrator"]["database"].session() as session:
            session.add(
                SessionSetting(
                    session_id=session_id,
                    section="output",
                    value_json={
                        "mix_voice_lufs": "-18",
                        "mix_source_gain_db": "loud",
                        "mix_voice_gain_db": 10**400,
                    },
                    revision=1,
                )
            )
            # The mix used 0 dB for what it could not read, not this level.
            session.add(
                WorkspaceSetting(
                    workspace_id=initial_personal_workspace(session).id,
                    key="defaults.output",
                    value_json={"mix_source_gain_db": 12},
                    revision=1,
                )
            )
        url = f"/api/v1/sessions/{session_id}/settings/output"
        loaded = self.client.get(url, headers=self.headers).get_json()
        kept = {"mix_voice_lufs": -18, "mix_source_gain_db": 0, "mix_voice_gain_db": 0}
        self.assertEqual(kept, loaded["override"])
        self.assertEqual(0, loaded["effective"]["mix_source_gain_db"])
        saved = self.client.patch(
            url,
            json={"value": {"title": "After"}},
            headers={**self.headers, "If-Match": '"1"'},
        )
        self.assertEqual(200, saved.status_code, saved.get_json())
        self.assertEqual({**kept, "title": "After"}, saved.get_json()["override"])

    def test_output_defaults_must_be_an_object(self):
        for value in ([], "loud", 3):
            with self.subTest(value=value):
                refused = self.client.put(
                    "/api/v1/settings/defaults.output",
                    json={"value": value},
                    headers={**self.headers, "If-Match": '"0"'},
                )
                self.assertEqual(422, refused.status_code, refused.get_json())
                self.assertIn("must be an object", refused.get_data(as_text=True))

    def test_session_settings_patch_aliases_nested_values_and_literal_null(self):
        session_id = self.client.post(
            "/api/v1/sessions",
            json={"name": "Settings merge semantics", "workflow_kind": "voiceover"},
            headers=self.headers,
        ).get_json()["id"]
        url = f"/api/v1/sessions/{session_id}/settings/tts"
        original = {
            "voice": "Kore",
            "audio_cpp_seed": 17,
            "audio_cpp_model_settings": {"temperature": 0.4, "top_p": 0.9},
        }
        created = self.client.put(
            url, json={"value": original}, headers={**self.headers, "If-Match": '"0"'}
        )
        self.assertEqual(200, created.status_code, created.get_json())
        response = self.client.patch(
            url,
            json={
                "value": {
                    "speaker": "Puck",
                    "audio_cpp_seed": None,
                    "audio_cpp_model_settings": {"temperature": 0.2},
                }
            },
            headers={**self.headers, "If-Match": '"1"'},
        )
        self.assertEqual(200, response.status_code, response.get_json())
        self.assertEqual(
            {
                "voice": "Puck",
                "speaker": "Puck",
                "audio_cpp_seed": None,
                "audio_cpp_model_settings": {"temperature": 0.2},
                "voice_mode_version": 1,
            },
            response.get_json()["override"],
        )
        self.assertNotIn("service", response.get_json()["override"])
        self.assertIn("service", response.get_json()["effective"])

    def test_stt_settings_engine_aliases_are_canonicalized_on_patch_and_replace(self):
        for index, alias in enumerate(("engine", "stt_engine", "stt_backend")):
            with self.subTest(alias=alias):
                session_id = self.client.post(
                    "/api/v1/sessions",
                    json={"name": f"STT alias {alias}"},
                    headers=self.headers,
                ).get_json()["id"]
                url = f"/api/v1/sessions/{session_id}/settings/stt"
                initial = self.client.put(
                    url,
                    json={"value": {"stt_engine": "whisper"}},
                    headers={**self.headers, "If-Match": '"0"'},
                )
                self.assertEqual(200, initial.status_code, initial.get_json())

                patched = self.client.patch(
                    url,
                    json={"value": {alias: "parakeet"}},
                    headers={
                        **self.headers,
                        "If-Match": '"1"',
                        "Idempotency-Key": f"stt-alias-patch-{index}",
                    },
                )
                self.assertEqual(200, patched.status_code, patched.get_json())
                self.assertEqual("parakeet", patched.get_json()["override"]["stt_engine"])
                self.assertEqual("parakeet", patched.get_json()["effective"]["stt_engine"])
                self.assertNotIn("engine", patched.get_json()["override"])
                self.assertNotIn("stt_backend", patched.get_json()["override"])

                replaced = self.client.put(
                    url,
                    json={"value": {alias: "moss"}},
                    headers={**self.headers, "If-Match": '"2"'},
                )
                self.assertEqual(200, replaced.status_code, replaced.get_json())
                self.assertEqual({"stt_engine": "moss"}, replaced.get_json()["override"])
                self.assertEqual("moss", replaced.get_json()["effective"]["stt_engine"])

    def test_stt_settings_reject_conflicts_and_unknown_keys_with_hint(self):
        session_id = self.client.post(
            "/api/v1/sessions",
            json={"name": "Invalid STT settings"},
            headers=self.headers,
        ).get_json()["id"]
        url = f"/api/v1/sessions/{session_id}/settings/stt"

        conflict = self.client.put(
            url,
            json={"value": {"engine": "parakeet", "stt_engine": "whisper"}},
            headers={**self.headers, "If-Match": '"0"'},
        )
        self.assertEqual(422, conflict.status_code, conflict.get_json())
        self.assertIn("Conflicting STT engine settings", str(conflict.get_json()))

        typo = self.client.patch(
            url,
            json={"value": {"stt_engnie": "parakeet"}},
            headers={
                **self.headers,
                "If-Match": '"0"',
                "Idempotency-Key": "stt-settings-typo",
            },
        )
        self.assertEqual(422, typo.status_code, typo.get_json())
        self.assertIn("Unknown STT settings key", str(typo.get_json()))
        self.assertIn("stt_engine", str(typo.get_json()))

    def test_legacy_stt_subtitle_fields_survive_read_and_resave(self):
        session_id = self.client.post(
            "/api/v1/sessions",
            json={"name": "Legacy combined settings"},
            headers=self.headers,
        ).get_json()["id"]
        database = self.app.extensions["pandrator"]["database"]
        with database.immediate_session() as db:
            db.add(
                SessionSetting(
                    session_id=session_id,
                    section="stt",
                    revision=1,
                    value_json={
                        "original_language": "uk-UA",
                        "subtitle_max_chars_per_line": 37,
                        "subtitle_min_duration_ms": 900,
                        "legacy_stt_hint": "retain",
                    },
                )
            )
        service = WorkspaceSettingsService(database)
        initial = service.get(session_id, "stt")
        self.assertEqual("uk-UA", initial["effective"]["stt_language"])
        self.assertNotIn("original_language", initial["override"])
        subtitles = service.get(session_id, "subtitles")
        self.assertEqual(37, subtitles["effective"]["max_chars_per_line"])
        self.assertFalse(subtitles["effective"]["language_defaults"])
        self.assertEqual(0, subtitles["revision"], "A read must not migrate records.")
        saved = service.patch(session_id, "stt", 1, {"stt_language": "pl"})
        self.assertEqual({"stt_language": "pl", "legacy_stt_hint": "retain"}, saved["override"])
        migrated = service.get(session_id, "subtitles")
        self.assertEqual(1, migrated["revision"])
        self.assertEqual(37, migrated["override"]["max_chars_per_line"])
        self.assertEqual(900, migrated["override"]["min_duration_ms"])
        with database.session() as db:
            history = db.scalar(
                select(SessionSettingHistory).where(
                    SessionSettingHistory.session_id == session_id,
                    SessionSettingHistory.section == "stt",
                )
            )
            self.assertEqual("uk-UA", history.value_json["original_language"])

    def test_canonical_settings_win_over_stored_legacy_aliases(self):
        session_id = self.client.post(
            "/api/v1/sessions",
            json={"name": "Canonical settings"},
            headers=self.headers,
        ).get_json()["id"]
        database = self.app.extensions["pandrator"]["database"]
        with database.immediate_session() as db:
            db.add(
                SessionSetting(
                    session_id=session_id,
                    section="stt",
                    revision=1,
                    value_json={
                        "original_language": "ja",
                        "stt_language": "pl",
                        "subtitle_max_chars_per_line": 37,
                    },
                )
            )
            db.add(
                SessionSetting(
                    session_id=session_id,
                    section="subtitles",
                    revision=1,
                    value_json={
                        "max_chars_per_line": 42,
                        "language_defaults": True,
                    },
                )
            )
        service = WorkspaceSettingsService(database)
        self.assertEqual("pl", service.get(session_id, "stt")["effective"]["stt_language"])
        service.patch(session_id, "stt", 1, {"original_language": "uk-UA"})
        self.assertEqual("uk-UA", service.get(session_id, "stt")["effective"]["stt_language"])
        subtitles = service.get(session_id, "subtitles")
        self.assertEqual(42, subtitles["effective"]["max_chars_per_line"])
        self.assertTrue(subtitles["effective"]["language_defaults"])
        self.assertEqual(1, subtitles["revision"])

    def test_conflicting_source_aliases_and_stale_save_are_atomic(self):
        session_id = self.client.post(
            "/api/v1/sessions",
            json={"name": "Atomic STT save"},
            headers=self.headers,
        ).get_json()["id"]
        url = f"/api/v1/sessions/{session_id}/settings/stt"
        rejected = self.client.put(
            url,
            json={
                "value": {
                    "stt_language": "pl",
                    "original_language": "ja",
                    "subtitle_max_chars_per_line": 37,
                }
            },
            headers={**self.headers, "If-Match": '"0"'},
        )
        self.assertEqual(422, rejected.status_code, rejected.get_json())
        self.assertIn("Conflicting source languages", str(rejected.get_json()))
        saved = self.client.put(
            url, json={"value": {"stt_language": "pl"}}, headers={**self.headers, "If-Match": '"0"'}
        )
        self.assertEqual(200, saved.status_code, saved.get_json())
        stale = self.client.put(
            url,
            json={"value": {"subtitle_max_chars_per_line": 37}},
            headers={**self.headers, "If-Match": '"0"'},
        )
        self.assertEqual(409, stale.status_code, stale.get_json())
        subtitles = self.client.get(f"/api/v1/sessions/{session_id}/settings/subtitles").get_json()
        self.assertEqual(0, subtitles["revision"])

    def test_global_legacy_stt_fields_migrate_without_losing_defaults(self):
        database = self.app.extensions["pandrator"]["database"]
        with database.immediate_session() as db:
            workspace_id = initial_personal_workspace(db).id
            row = db.get(WorkspaceSetting, (workspace_id, "defaults.stt"))
            legacy = {
                "original_language": "uk-UA",
                "subtitle_max_chars_per_line": 37,
                "subtitle_min_duration_ms": 900,
                "legacy_stt_hint": "retain",
            }
            if row is None:
                db.add(
                    WorkspaceSetting(
                        workspace_id=workspace_id,
                        key="defaults.stt",
                        value_json=legacy,
                        revision=1,
                    )
                )
            else:
                row.value_json = legacy
                row.revision = 1
        before = self.client.get("/api/v1/defaults/stt").get_json()
        self.assertEqual("uk-UA", before["effective"]["stt_language"])
        self.assertEqual(
            37,
            self.client.get("/api/v1/defaults/subtitles").get_json()["effective"][
                "max_chars_per_line"
            ],
        )
        response = self.client.put(
            "/api/v1/settings/defaults.stt",
            json={"value": {**before["value"], "stt_threads": 2}},
            headers={**self.headers, "If-Match": '"1"'},
        )
        self.assertEqual(200, response.status_code, response.get_json())
        self.assertEqual("retain", response.get_json()["value"]["legacy_stt_hint"])
        after = self.client.get("/api/v1/defaults/subtitles").get_json()
        self.assertEqual(1, after["revision"])
        self.assertEqual(37, after["value"]["max_chars_per_line"])
        self.assertFalse(after["value"]["language_defaults"])
        invalid = self.client.put(
            "/api/v1/settings/defaults.stt",
            json={"value": {"new_typo": True}},
            headers={**self.headers, "If-Match": '"2"'},
        )
        self.assertEqual(422, invalid.status_code, invalid.get_json())

    def test_stt_settings_accept_catalogue_and_runtime_fields(self):
        session_id = self.client.post(
            "/api/v1/sessions",
            json={"name": "Known STT fields"},
            headers=self.headers,
        ).get_json()["id"]
        response = self.client.put(
            f"/api/v1/sessions/{session_id}/settings/stt",
            json={
                "value": {
                    "stt_engine": "azure_mai_transcribe_2",
                    "stt_compute_backend": "cpu",
                    "qwen_asr_backend": "cpu",
                    "qwen_aligner_backend": "cpu",
                    "crispasr_cache_dir": "/tmp/crispasr-cache",
                    "stt_cloud_max_chunk_seconds": 5_400,
                    "stt_cloud_chunk_search_seconds": 300,
                    "stt_cloud_min_silence_ms": 1_500,
                }
            },
            headers={**self.headers, "If-Match": '"0"'},
        )
        self.assertEqual(200, response.status_code, response.get_json())
        self.assertEqual(
            "azure_mai_transcribe_2",
            response.get_json()["effective"]["stt_engine"],
        )

    def test_stt_settings_patch_preserves_legacy_fields_and_migrates_engine_alias(self):
        database = self.app.extensions["pandrator"]["database"]
        cases = (
            (
                {"engine": "parakeet", "stt_engine": "whisper", "legacy_stt_hint": "keep"},
                "whisper",
            ),
            ({"engine": "parakeet", "legacy_stt_hint": "keep"}, "parakeet"),
        )
        for index, (legacy_value, expected_engine) in enumerate(cases):
            with self.subTest(legacy_value=legacy_value):
                session_id = self.client.post(
                    "/api/v1/sessions",
                    json={"name": f"Legacy STT settings {index}"},
                    headers=self.headers,
                ).get_json()["id"]
                with database.immediate_session() as session:
                    session.add(
                        SessionSetting(
                            session_id=session_id,
                            section="stt",
                            value_json=legacy_value,
                            revision=1,
                        )
                    )

                response = self.client.patch(
                    f"/api/v1/sessions/{session_id}/settings/stt",
                    json={"value": {"stt_language": "pl"}},
                    headers={
                        **self.headers,
                        "If-Match": '"1"',
                        "Idempotency-Key": f"stt-legacy-patch-{index}",
                    },
                )
                self.assertEqual(200, response.status_code, response.get_json())
                override = response.get_json()["override"]
                self.assertEqual(expected_engine, override["stt_engine"])
                self.assertEqual("keep", override["legacy_stt_hint"])
                self.assertNotIn("engine", override)

    def test_removed_settings_keys_are_ignored_not_refused(self):
        removed = {
            "text": {
                "llm_processing_enabled": True,
                "llm_multi_stage": True,
                "combined_prompt": "Older prompt",
                "first_prompt": "Older first prompt",
                "second_prompt": "Older second prompt",
                "third_prompt": "Older third prompt",
            },
            "subtitles": {"boundary_correction_enabled": True},
            "correction": {"web_research_source_chars": 4321},
            "translation": {"web_research_source_chars": 4322},
            "tts": {
                "use_external_server": True,
                "external_server_url": "http://127.0.0.1:9/v1",
                "fishs2_chunk_length": 240,
                "fishs2_latency": "normal",
                "fishs2_normalize": False,
                "fishs2_prosody_volume": 4.5,
                "fishs2_normalize_loudness": False,
                "kokoro_default_voices": {"en": "bf_alice"},
            },
            "output": {"mix_audio_bitrate": "320k"},
        }
        for section, value in removed.items():
            with self.subTest(section=section):
                created = self.client.post(
                    "/api/v1/sessions",
                    json={"name": f"Removed {section} settings"},
                    headers=self.headers,
                )
                self.assertEqual(201, created.status_code, created.get_json())
                session_id = created.get_json()["id"]
                current = self.client.get(
                    f"/api/v1/sessions/{session_id}/settings/{section}",
                    headers=self.headers,
                ).get_json()
                self.assertFalse(set(value) & set(current["builtin"]))
                saved = self.client.put(
                    f"/api/v1/sessions/{session_id}/settings/{section}",
                    json={"value": value},
                    headers={
                        **self.headers,
                        "If-Match": f'"{current["revision"]}"',
                    },
                )
                self.assertEqual(200, saved.status_code, saved.get_json())

    def test_generation_prompt_has_an_empty_tts_default(self):
        payload = self.client.get("/api/v1/defaults/tts").get_json()["builtin"]

        self.assertEqual("", payload["generation_prompt"])

    def test_early_repair_thresholds_are_exposed_and_validate_saved_values(self):
        key = "speech_block_early_repair_min_shortfall_ms"
        defaults = self.client.get("/api/v1/defaults/tts").get_json()["builtin"]
        self.assertEqual(1000, defaults[key])
        session_id = self.client.post(
            "/api/v1/sessions",
            json={"name": "Repair settings", "workflow_kind": "voiceover"},
            headers=self.headers,
        ).get_json()["id"]
        for endpoint in (
            f"/api/v1/sessions/{session_id}/settings/tts",
            "/api/v1/settings/defaults.tts",
        ):
            for invalid in (0, True, "1000", 100.5, 60001):
                response = self.client.put(
                    endpoint,
                    json={"value": {key: invalid}},
                    headers={**self.headers, "If-Match": '"0"'},
                )
                self.assertEqual(422, response.status_code, response.get_json())
            response = self.client.put(
                endpoint, json={"value": {key: 750}}, headers={**self.headers, "If-Match": '"0"'}
            )
            self.assertEqual(200, response.status_code, response.get_json())

    def test_tts_catalogue_distinguishes_required_and_keyless_credentials(self):
        catalogue = self.client.get("/api/v1/services/tts").get_json()
        services = {item["id"]: item for item in catalogue["services"]}
        profiles = {item["id"]: item for item in catalogue["profiles"]}

        self.assertFalse(services["xtts"]["credential_required"])
        self.assertTrue(services["xtts"]["supports_dynamic_catalog"])
        self.assertTrue(services["xtts"]["supports_model_upload"])
        self.assertFalse(services["voxcpm"]["credential_required"])
        self.assertTrue(services["openai"]["credential_required"])
        self.assertFalse(services["openai"]["credential_configured"])
        self.assertTrue(profiles["azure-openai-v1"]["credential_required"])
        self.assertFalse(profiles["pandrator-xtts2-api"]["credential_required"])

    def test_batch_credential_resolution_preserves_precedence_and_fallbacks(self):
        database = self.app.extensions["pandrator"]["database"]
        paths = self.app.extensions["pandrator"]["paths"]
        with database.session() as session:
            session.add(
                StoredCredential(
                    workspace_id=initial_personal_workspace(session).id,
                    key=tts_credential_key("elevenlabs"),
                    label="ElevenLabs",
                    secret_value="direct-secret",
                )
            )
            session.add(
                StoredCredential(
                    workspace_id=initial_personal_workspace(session).id,
                    key=shared_provider_credential_key("openai"),
                    label="Shared OpenAI",
                    secret_value="shared-secret",
                )
            )
            session.add(
                StoredCredential(
                    workspace_id=initial_personal_workspace(session).id,
                    key=tts_credential_key("openai"),
                    label="Direct OpenAI",
                    secret_value="direct-openai-secret",
                )
            )
        inputs = [
            (
                "elevenlabs",
                database_reference(tts_credential_key("elevenlabs")),
                "",
                False,
            ),
            (
                "openai",
                database_reference(tts_credential_key("openai")),
                "",
                True,
            ),
            ("voxcpm", "env:PANDRATOR_BATCH_TEST_KEY", "", False),
            ("chatterbox", database_reference("tts:missing"), "", False),
        ]
        with mock.patch.dict(
            os.environ,
            {"PANDRATOR_BATCH_TEST_KEY": "environment-secret"},
        ):
            resolved = resolve_provider_credentials(database, paths, inputs)
            resolved_values = [item.resolved_value() for item in resolved]
            statuses = [
                {
                    "credential_configured": item.configured,
                    "credential_source": item.source,
                }
                for item in resolved
            ]

        self.assertEqual(
            ["direct-secret", "shared-secret", "environment-secret", ""],
            resolved_values,
        )
        self.assertEqual(
            [
                {"credential_configured": True, "credential_source": "database"},
                {"credential_configured": True, "credential_source": "database"},
                {"credential_configured": True, "credential_source": "environment"},
                {"credential_configured": False, "credential_source": "none"},
            ],
            statuses,
        )

    def test_tts_catalogue_batches_credential_selects(self):
        catalogue_service = self.app.extensions["pandrator"]["tts_catalogue"]
        bridge = self.app.extensions["pandrator"]["manager_bridge"]
        database = self.app.extensions["pandrator"]["database"]
        statements: list[str] = []

        def count_selects(_connection, _cursor, statement, _parameters, _context, _executemany):
            if statement.lstrip().upper().startswith("SELECT"):
                statements.append(statement)

        event.listen(database.engine, "before_cursor_execute", count_selects)
        try:
            with mock.patch.object(bridge, "inventory", return_value={"status": {}}):
                payload, _revision = catalogue_service.snapshot()
        finally:
            event.remove(database.engine, "before_cursor_execute", count_selects)

        self.assertEqual(14, len(payload["services"]))
        # Keep five catalogue data reads and six fixed ownership reads bounded.
        # The settings snapshot validates its workspace after catalogue admission.
        # Credential batches separately prove that ownership reads do not grow per item.
        ownership_statements = [
            statement
            for statement in statements
            if any(
                f"from {table}" in statement.lower()
                for table in ("users", "workspaces", "workspace_memberships")
            )
        ]
        self.assertLessEqual(len(ownership_statements), 6)
        self.assertLessEqual(len(statements) - len(ownership_statements), 5)
        self.assertEqual(1, sum("from voices" in statement.lower() for statement in statements))
        self.assertEqual(1, sum("stored_credentials" in statement for statement in statements))

    def test_tts_catalogue_does_not_inherit_another_workspace_credential_status(self):
        extension = self.app.extensions["pandrator"]
        with extension["database"].session() as session:
            workspace = Workspace(kind="team", name="Credential status fixture")
            session.add(workspace)
            upsert_credential(
                session,
                shared_provider_credential_key("openai"),
                "Synthetic solo fixture",
                "synthetic-solo-status",
            )
        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch.object(
                extension["manager_bridge"], "inventory", return_value={"status": {}}
            ),
        ):
            solo, _ = extension["tts_catalogue"].snapshot()
            team, _ = extension["tts_catalogue"].snapshot(workspace_id=workspace.id)
        solo_openai = next(item for item in solo["services"] if item["id"] == "openai")
        team_openai = next(item for item in team["services"] if item["id"] == "openai")
        self.assertTrue(solo_openai["credential_configured"])
        self.assertFalse(team_openai["credential_configured"])

    def test_tts_refresh_enriches_online_services_concurrently_with_aligned_keys(self):
        catalogue_service = self.app.extensions["pandrator"]["tts_catalogue"]
        services = [{"id": "one"}, {"id": "two"}, {"id": "three"}]
        barrier = threading.Barrier(len(services))
        state_lock = threading.Lock()
        active = 0
        max_active = 0
        seen_keys: dict[str, str] = {}

        def enrich(service, *, api_key):
            nonlocal active, max_active
            with state_lock:
                active += 1
                max_active = max(max_active, active)
                seen_keys[service["id"]] = api_key
            try:
                barrier.wait(timeout=5)
                if service["id"] == "two":
                    raise TtsProviderError(
                        "two",
                        "catalog",
                        "catalog failed",
                        retryable=False,
                    )
                return {"models": [api_key]}
            finally:
                with state_lock:
                    active -= 1

        with (
            mock.patch.object(
                catalogue_service.providers,
                "health",
                return_value=TtsHealth(True, True),
            ),
            mock.patch.object(
                catalogue_service.providers,
                "enrich_catalog",
                side_effect=enrich,
            ),
        ):
            catalogue_service._refresh(
                services,
                resolved_api_keys=["key-one", "key-two", "key-three"],
            )

        self.assertGreaterEqual(max_active, 2)
        self.assertEqual(
            {"one": "key-one", "two": "key-two", "three": "key-three"},
            seen_keys,
        )
        self.assertEqual(["key-one"], services[0]["models"])
        self.assertTrue(services[1]["online"])
        self.assertTrue(services[1]["available"])
        self.assertFalse(services[1]["catalogue"]["complete"])
        self.assertEqual("catalog failed", services[1]["catalogue"]["error"])
        self.assertEqual(["key-three"], services[2]["models"])

    def test_tts_api_key_is_extracted_from_settings_and_never_returned(self):
        secret = "speech-secret-value"
        response = self.client.put(
            "/api/v1/settings/services.tts",
            json={
                "value": {
                    "provider_configs": [
                        {
                            "id": "openai",
                            "name": "OpenAI",
                            "api_key": secret,
                            "credential_configured": True,
                            "credential_source": "request",
                        }
                    ]
                }
            },
            headers={**self.headers, "If-Match": '"0"'},
        )
        self.assertEqual(200, response.status_code, response.get_json())
        self.assertNotIn(secret, json.dumps(response.get_json()))
        fetched = self.client.get("/api/v1/settings/services.tts").get_json()
        self.assertNotIn(secret, json.dumps(fetched))
        catalogue = self.client.get("/api/v1/services/tts").get_json()
        self.assertNotIn(secret, json.dumps(catalogue))
        openai = next(item for item in catalogue["services"] if item["id"] == "openai")
        self.assertTrue(openai["credential_configured"])
        self.assertEqual("database", openai["credential_source"])

        database = self.app.extensions["pandrator"]["database"]
        with database.session() as session:
            workspace_id = initial_personal_workspace(session).id
            setting = session.get(WorkspaceSetting, (workspace_id, "services.tts"))
            self.assertNotIn("api_key", json.dumps(setting.value_json))
            self.assertNotIn("credential_configured", json.dumps(setting.value_json))
            self.assertNotIn("credential_source", json.dumps(setting.value_json))
            stored = session.get(
                StoredCredential,
                (initial_personal_workspace(session).id, shared_provider_credential_key("openai")),
            )
            self.assertEqual(secret, stored.secret_value)
            stored_value = dict(setting.value_json)
        hydrated = hydrate_tts_settings(
            database,
            self.app.extensions["pandrator"]["paths"],
            {**stored_value, "service": "OpenAI"},
        )
        from pandrator.logic import tts_handler

        runtime_service = tts_handler.get_service_config(hydrated, "openai")
        self.assertEqual(secret, runtime_service["api_key"])
        self.assertEqual("", runtime_service["api_key_env"])

        cleared_value = fetched["value"]
        cleared_value["provider_configs"][0]["clear_api_key"] = True
        cleared = self.client.put(
            "/api/v1/settings/services.tts",
            json={"value": cleared_value},
            headers={**self.headers, "If-Match": '"1"'},
        )
        self.assertEqual(200, cleared.status_code, cleared.get_json())
        with database.session() as session:
            self.assertIsNone(
                session.get(
                    StoredCredential,
                    (
                        initial_personal_workspace(session).id,
                        shared_provider_credential_key("openai"),
                    ),
                )
            )

    def test_openai_key_saved_for_llm_is_reused_by_tts(self):
        secret = "one-openai-key"
        provider = self.client.post(
            "/api/v1/providers",
            json={"provider_key": "openai", "label": "OpenAI", "api_key": secret},
            headers=self.headers,
        )
        self.assertEqual(201, provider.status_code, provider.get_json())
        catalogue = self.client.get("/api/v1/services/tts").get_json()
        openai = next(item for item in catalogue["services"] if item["id"] == "openai")
        self.assertTrue(openai["credential_configured"])

        database = self.app.extensions["pandrator"]["database"]
        hydrated = hydrate_tts_settings(
            database,
            self.app.extensions["pandrator"]["paths"],
            {"service": "OpenAI"},
        )
        from pandrator.logic import tts_handler

        self.assertEqual(secret, tts_handler.get_service_config(hydrated, "openai")["api_key"])

    def test_tts_environment_reference_is_verified_and_persisted_without_value(self):
        setting = {
            "provider_configs": [
                {
                    "id": "voxcpm",
                    "name": "VoxCPM",
                    "credential_backend": "environment",
                    "credential_reference": "PANDRATOR_VOXCPM_TEST_KEY",
                }
            ]
        }
        with mock.patch.dict(os.environ, {"PANDRATOR_VOXCPM_TEST_KEY": ""}):
            rejected = self.client.put(
                "/api/v1/settings/services.tts",
                json={"value": setting},
                headers={**self.headers, "If-Match": '"0"'},
            )
        self.assertEqual(422, rejected.status_code)
        self.assertEqual(
            404,
            self.client.get("/api/v1/settings/services.tts").status_code,
        )

        secret = "voxcpm-environment-secret"
        with mock.patch.dict(
            os.environ,
            {"PANDRATOR_VOXCPM_TEST_KEY": secret},
        ):
            saved = self.client.put(
                "/api/v1/settings/services.tts",
                json={"value": setting},
                headers={**self.headers, "If-Match": '"0"'},
            )
            self.assertEqual(200, saved.status_code, saved.get_json())
            self.assertNotIn(secret, json.dumps(saved.get_json()))
            service = next(
                item
                for item in self.client.get("/api/v1/services/tts").get_json()["services"]
                if item["id"] == "voxcpm"
            )
            self.assertEqual("environment", service["credential_backend"])
            self.assertEqual("environment", service["credential_source"])
            self.assertEqual(
                "PANDRATOR_VOXCPM_TEST_KEY",
                service["credential_reference"],
            )
            database = self.app.extensions["pandrator"]["database"]
            hydrated = hydrate_tts_settings(
                database,
                self.app.extensions["pandrator"]["paths"],
                {
                    **saved.get_json()["value"],
                    "service": "VoxCPM",
                },
            )
            from pandrator.logic import tts_handler

            runtime = tts_handler.get_service_config(hydrated, "voxcpm")
            self.assertEqual(
                "PANDRATOR_VOXCPM_TEST_KEY",
                runtime["api_key_env"],
            )
            self.assertEqual("", runtime["api_key"])

    def test_managed_tts_binding_is_typed_and_does_not_change_the_default(self):
        default_before = self.client.get("/api/v1/services/tts").get_json()["default_service"]
        saved = self.client.put(
            "/api/v1/settings/services.tts",
            json={
                "value": {
                    "provider_configs": [
                        {
                            "id": "xtts",
                            "name": "XTTS",
                            "api_base": "http://external.example.test:8020",
                            "connection_mode": "managed_local",
                            "managed_service_id": "tts.xtts",
                        }
                    ]
                }
            },
            headers={**self.headers, "If-Match": '"0"'},
        )
        self.assertEqual(200, saved.status_code, saved.get_json())
        stored = saved.get_json()["value"]["provider_configs"][0]
        self.assertEqual("managed_local", stored["connection_mode"])
        self.assertEqual("tts.xtts", stored["managed_service_id"])
        self.assertEqual(
            default_before,
            self.client.get("/api/v1/services/tts").get_json()["default_service"],
        )

        rejected = self.client.put(
            "/api/v1/settings/services.tts",
            json={
                "value": {
                    "provider_configs": [
                        {
                            **stored,
                            "managed_service_id": "tts.chatterbox",
                        }
                    ]
                }
            },
            headers={**self.headers, "If-Match": '"1"'},
        )
        self.assertEqual(422, rejected.status_code)

    def test_managed_tts_endpoint_is_resolved_at_execution_time(self):
        class FakeManager:
            @staticmethod
            def managed_service(service_id):
                self.assertEqual("tts.xtts", service_id)
                return {
                    "id": service_id,
                    "endpoint": "http://127.0.0.1:9123",
                    "health": {"state": "healthy"},
                }

        database = self.app.extensions["pandrator"]["database"]
        hydrated = hydrate_tts_settings(
            database,
            self.app.extensions["pandrator"]["paths"],
            {
                "service": "XTTS",
                "provider_configs": [
                    {
                        "id": "xtts",
                        "connection_mode": "managed_local",
                        "managed_service_id": "tts.xtts",
                        "api_base": "http://external.example.test:8020",
                    }
                ],
            },
            manager_bridge=FakeManager(),
        )
        self.assertEqual(
            "http://127.0.0.1:9123",
            hydrated["xtts_base_url"],
        )
        from pandrator.logic import tts_handler

        runtime = tts_handler.get_service_config(hydrated, "xtts")
        self.assertEqual("http://127.0.0.1:9123", runtime["api_base"])

    def test_unconfigured_manager_tts_service_uses_managed_endpoint_at_runtime(self):
        class FakeManager:
            configured = True

            @staticmethod
            def managed_service(service_id):
                self.assertEqual("tts.fish_speech", service_id)
                return {
                    "id": service_id,
                    "endpoint": "http://127.0.0.1:9125",
                    "health": {"state": "healthy"},
                }

        database = self.app.extensions["pandrator"]["database"]
        hydrated = hydrate_tts_settings(
            database,
            self.app.extensions["pandrator"]["paths"],
            {"service": "FishS2"},
            manager_bridge=FakeManager(),
        )
        self.assertEqual(
            "http://127.0.0.1:9125",
            hydrated["fishs2_base_url"],
        )
        from pandrator.logic import tts_handler

        runtime = tts_handler.get_service_config(hydrated, "fishs2")
        self.assertEqual("managed_local", runtime["connection_mode"])
        self.assertEqual("http://127.0.0.1:9125", runtime["api_base"])

    def test_saved_legacy_external_tts_endpoint_is_not_replaced_by_manager(self):
        class UnexpectedManager:
            configured = True

            @staticmethod
            def managed_service(_service_id):
                raise AssertionError("Explicit external endpoint was replaced")

        database = self.app.extensions["pandrator"]["database"]
        hydrated = hydrate_tts_settings(
            database,
            self.app.extensions["pandrator"]["paths"],
            {
                "service": "FishS2",
                "provider_configs": [
                    {
                        "id": "fishs2",
                        "api_base": "http://speech.example.test:9022",
                    }
                ],
            },
            manager_bridge=UnexpectedManager(),
        )
        from pandrator.logic import tts_handler

        runtime = tts_handler.get_service_config(hydrated, "fishs2")
        self.assertEqual("http://speech.example.test:9022", runtime["api_base"])
        self.assertNotIn("fishs2_base_url", hydrated)

    def test_unconfigured_manager_tts_service_is_projected_into_catalogue(self):
        inventory = {
            "status": {"configuration_revision": 5},
            "components": [
                {
                    "definition": {
                        "id": "fish_speech",
                        "supported_actions": [
                            "install",
                            "update",
                            "repair",
                            "remove",
                            "start",
                            "stop",
                        ],
                    },
                    "inspection": {"state": "present"},
                }
            ],
            "services": [
                {
                    "id": "tts.fish_speech",
                    "endpoint": "http://127.0.0.1:9235",
                    "health": {"state": "healthy"},
                    "process": {"pid": 43},
                }
            ],
        }
        bridge = self.app.extensions["pandrator"]["manager_bridge"]
        bridge.descriptor_path = Path(self.temporary.name) / "manager" / "connection.json"
        with mock.patch.object(bridge, "inventory", return_value=inventory):
            catalogue = self.client.get("/api/v1/services/tts").get_json()

        fish = next(service for service in catalogue["services"] if service["id"] == "fishs2")
        self.assertEqual("managed_local", fish["connection_mode"])
        self.assertEqual("http://127.0.0.1:9235", fish["api_base"])
        self.assertEqual("tts.fish_speech", fish["managed_service_id"])
        self.assertEqual([], catalogue["value"].get("provider_configs", []))

    def test_unresolved_managed_service_never_probes_legacy_fallback(self):
        catalogue = self.app.extensions["pandrator"]["tts_catalogue"]
        services = [
            {
                "id": "fishs2",
                "connection_mode": "managed_local",
                "api_base": "http://127.0.0.1:8020",
                "availability_reason": "Pandrator Manager is unavailable.",
            }
        ]
        with mock.patch.object(
            catalogue.providers,
            "health",
            side_effect=AssertionError("Legacy fallback was probed"),
        ):
            catalogue._refresh(services, resolved_api_keys=["ignored"])
        self.assertFalse(services[0]["online"])
        self.assertFalse(services[0]["available"])
        self.assertEqual(
            "Pandrator Manager is unavailable.",
            services[0]["availability_reason"],
        )

    def test_tts_catalogue_projects_manager_state_without_persisting_endpoint(self):
        saved = self.client.put(
            "/api/v1/settings/services.tts",
            json={
                "value": {
                    "provider_configs": [
                        {
                            "id": "xtts",
                            "name": "XTTS",
                            "api_base": "http://external.example.test:8020",
                            "connection_mode": "managed_local",
                            "managed_service_id": "tts.xtts",
                        }
                    ]
                }
            },
            headers={**self.headers, "If-Match": '"0"'},
        )
        self.assertEqual(200, saved.status_code, saved.get_json())
        inventory = {
            "status": {"configuration_revision": 4},
            "components": [
                {
                    "definition": {
                        "id": "xtts",
                        "supported_actions": [
                            "install",
                            "update",
                            "repair",
                            "remove",
                            "start",
                            "stop",
                        ],
                    },
                    "inspection": {"state": "present"},
                }
            ],
            "services": [
                {
                    "id": "tts.xtts",
                    "endpoint": "http://127.0.0.1:9234",
                    "health": {"state": "healthy"},
                    "process": {"pid": 42},
                }
            ],
        }
        bridge = self.app.extensions["pandrator"]["manager_bridge"]
        with mock.patch.object(bridge, "inventory", return_value=inventory):
            catalogue = self.client.get("/api/v1/services/tts").get_json()
        xtts = next(service for service in catalogue["services"] if service["id"] == "xtts")
        self.assertEqual("managed_local", xtts["connection_mode"])
        self.assertEqual("http://127.0.0.1:9234", xtts["api_base"])
        self.assertEqual("present", xtts["manager_component_state"])
        self.assertEqual("healthy", xtts["manager_service"]["health"]["state"])
        self.assertTrue(catalogue["manager"]["available"])

        persisted = self.client.get("/api/v1/settings/services.tts").get_json()["value"][
            "provider_configs"
        ][0]
        self.assertEqual(
            "http://external.example.test:8020",
            persisted["api_base"],
        )

    def test_generic_settings_reject_inline_credentials_but_allow_token_counts(self):
        rejected = self.client.put(
            "/api/v1/settings/custom",
            json={"value": {"api_key": "secret"}},
            headers={**self.headers, "If-Match": '"0"'},
        )
        self.assertEqual(422, rejected.status_code)
        allowed = self.client.put(
            "/api/v1/settings/custom",
            json={"value": {"max_tokens": 2048}},
            headers={**self.headers, "If-Match": '"0"'},
        )
        self.assertEqual(200, allowed.status_code, allowed.get_json())


if __name__ == "__main__":
    unittest.main()
