"""Pinned multilingual projects keep independently editable language sessions."""

from __future__ import annotations

import tempfile
import unittest
from unittest.mock import patch

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from pandrator.web.accounts.auth import BootstrapTokenStore
from pandrator.web.accounts.identity import initial_personal_workspace
from pandrator.web.api import create_app
from pandrator.web.db.models import (
    Artifact,
    Job,
    OutcomePlan,
    SessionRecord,
    SessionSetting,
    TranslationProjectBranch,
    WorkspaceSetting,
)
from pandrator.web.languages.translation_projects import (
    TranslationProjectConflict,
    create_branches_in_session,
    create_project_in_session,
    get_project,
    get_session_project,
)
from pandrator.web.ownership.job_identity import job_creation_ownership
from pandrator.web.settings.settings_policy import RevisionConflict
from pandrator.web.settings.workspace_settings import WorkspaceSettingsService
from tests.web_test_support import prepare_web_test_data_root


class TranslationProjectServiceTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        prepare_web_test_data_root(self.temporary.name)
        bootstrap = BootstrapTokenStore()
        token = bootstrap.issue()
        self.app = create_app(
            data_root=self.temporary.name, testing=True, bootstrap_tokens=bootstrap
        )
        self.client = self.app.test_client()
        csrf = self.client.post("/api/v1/auth/bootstrap", json={"token": token}).get_json()[
            "csrf_token"
        ]
        self.headers = {"X-CSRF-Token": csrf}
        extension = self.app.extensions["pandrator"]
        self.database = extension["database"]
        self.paths = extension["paths"]
        self.sessions = extension["sessions"]
        self.forks = extension["session_forks"]
        self.artifacts = extension["artifacts"]
        self.source = self.sessions.create(
            "Reviewed source",
            workflow_kind="subtitles",
            source_language="en",
            included_stages=["correct", "translate", "export"],
        )
        directory = self.paths.sessions / self.source.storage_key
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "correction.srt"
        path.write_text("1\n00:00:00,000 --> 00:00:01,000\nHello.\n", encoding="utf-8")
        self.checkpoint = self.artifacts.register(
            path,
            kind="srt",
            role="correction",
            session_id=self.source.id,
            metadata={"language": "en"},
        )

    def tearDown(self):
        self.database.dispose()
        self.temporary.cleanup()

    def _create_project(self):
        with self.database.immediate_session() as db:
            return create_project_in_session(
                db,
                self.source.id,
                self.checkpoint.id,
                "Languages",
                self.source.revision,
                paths=self.paths,
            )

    def test_session_list_projects_preserves_independent_navigation(self):
        project = self._create_project()["project"]
        self._create_branches(
            project["id"],
            project["revision"],
            [{"target_language": "ja"}, {"target_language": "de"}],
        )
        response = self.client.get("/api/v1/sessions").get_json()
        grouped = [item for item in response["items"] if item.get("translation_project")]
        self.assertEqual(len(grouped), 3)
        self.assertEqual({item["translation_project"]["id"] for item in grouped}, {project["id"]})
        self.assertEqual(
            {item["translation_project"]["role"] for item in grouped}, {"source", "branch"}
        )
        for item in grouped:
            self.assertEqual(self.client.get(f"/api/v1/sessions/{item['id']}").status_code, 200)

    def _create_branches(self, project_id, revision, targets):
        directories = []
        try:
            with self.database.immediate_session() as db:
                return create_branches_in_session(
                    db,
                    project_id,
                    revision,
                    targets,
                    session_forks=self.forks,
                    paths=self.paths,
                    created_directories=directories,
                )
        except Exception:
            import shutil

            for directory in directories:
                shutil.rmtree(directory, ignore_errors=True)
            raise

    def test_branches_follow_language_defaults_and_allow_custom_mode(self):
        settings = WorkspaceSettingsService(self.database)
        self.source = self.sessions.update(
            self.source.id,
            self.source.revision,
            {"interface_mode": "advanced"},
        )
        custom = {
            "language_defaults": False,
            "max_chars_per_line": 42,
            "max_cps": 20,
            "max_lines": 1,
            "min_duration_ms": 900,
        }
        settings.update(self.source.id, "subtitles", 0, custom)
        aliases = {
            "subtitle_language_defaults": False,
            "subtitle_max_chars_per_line": 42,
            "subtitle_max_cps": 20,
        }
        with self.database.session() as db:
            db.add(SessionSetting(session_id=self.source.id, section="stt", value_json=aliases))
        project = self._create_project()["project"]
        branches = self._create_branches(
            project["id"],
            project["revision"],
            [{"target_language": lang} for lang in ("ja", "zh", "ko", "de")],
        )["project"]["branches"]
        self.assertEqual(custom, settings.get(self.source.id, "subtitles")["override"])
        for branch, caps in zip(branches, ((16, 7), (16, 9), (16, 12), (60, 20)), strict=True):
            sid = branch["session_id"]
            payload = settings.get(sid, "subtitles")
            limits = payload["subtitle_profiles"]["target"]["limits"]
            self.assertTrue(payload["effective"]["language_defaults"])
            self.assertEqual(
                caps,
                (
                    limits["max_chars_per_line"]["effective"],
                    limits["max_chars_per_second"]["effective"],
                ),
            )
            self.assertEqual(1, payload["effective"]["max_lines"])
            self.assertEqual(900, payload["effective"]["min_duration_ms"])
            with self.database.session() as db:
                self.assertEqual(
                    aliases, db.get(SessionSetting, (self.source.id, "stt")).value_json
                )
                child_stt = db.get(SessionSetting, (sid, "stt")).value_json
                self.assertTrue(set(aliases).isdisjoint(child_stt))
                self.assertEqual("advanced", db.get(SessionRecord, sid).interface_mode)
        sid = branches[0]["session_id"]
        payload = settings.get(sid, "subtitles")
        settings.patch(
            sid,
            "subtitles",
            payload["revision"],
            {"language_defaults": False, "max_chars_per_line": 13, "max_cps": 4},
        )
        translation = settings.get(sid, "translation")
        settings.patch(sid, "translation", translation["revision"], {"target_language": "ko"})
        payload = settings.get(sid, "subtitles")
        limits = payload["subtitle_profiles"]["target"]["limits"]
        self.assertEqual(
            (13, 4),
            (
                limits["max_chars_per_line"]["effective"],
                limits["max_chars_per_second"]["effective"],
            ),
        )
        settings.patch(sid, "subtitles", payload["revision"], {"language_defaults": True})
        limits = settings.get(sid, "subtitles")["subtitle_profiles"]["target"]["limits"]
        self.assertEqual(
            (16, 12),
            (
                limits["max_chars_per_line"]["effective"],
                limits["max_chars_per_second"]["effective"],
            ),
        )

    def test_explicit_carry_freezes_effective_global_custom_limits(self):
        with self.database.session() as db:
            workspace_id = initial_personal_workspace(db).id
            db.add(
                WorkspaceSetting(
                    workspace_id=workspace_id,
                    key="defaults.subtitles",
                    value_json={"max_chars_per_line": 42, "max_cps": 15, "max_lines": 1},
                )
            )
        settings = WorkspaceSettingsService(self.database)
        source_effective = settings.get(self.source.id, "subtitles")["effective"]
        self.assertFalse(source_effective["language_defaults"])
        project = self._create_project()["project"]
        branches = self._create_branches(
            project["id"],
            project["revision"],
            [
                {"target_language": "ja"},
                {"target_language": "ko", "carry_source_subtitle_settings": True},
            ],
        )["project"]["branches"]
        automatic = settings.get(branches[0]["session_id"], "subtitles")
        self.assertTrue(automatic["effective"]["language_defaults"])
        self.assertEqual(
            7,
            automatic["subtitle_profiles"]["target"]["limits"]["max_chars_per_second"]["effective"],
        )
        carried_sid = branches[1]["session_id"]
        self.assertEqual(source_effective, settings.get(carried_sid, "subtitles")["override"])
        with self.database.session() as db:
            workspace_id = initial_personal_workspace(db).id
            db.get(WorkspaceSetting, (workspace_id, "defaults.subtitles")).value_json = {
                "max_chars_per_line": 38,
                "max_cps": 18,
            }
        carried = settings.get(carried_sid, "subtitles")
        self.assertFalse(carried["effective"]["language_defaults"])
        self.assertEqual(42, carried["effective"]["max_chars_per_line"])
        self.assertEqual(15, carried["effective"]["max_cps"])
        self.assertEqual(
            38, settings.get(self.source.id, "subtitles")["effective"]["max_chars_per_line"]
        )

    def test_two_languages_pin_same_source_and_keep_settings_separate(self):
        project = self._create_project()["project"]
        result = self._create_branches(
            project["id"],
            project["revision"],
            [{"target_language": "PL"}, {"target_language": "de_DE"}],
        )["project"]
        self.assertEqual(2, result["revision"])
        self.assertEqual(["pl", "de-de"], [row["target_language"] for row in result["branches"]])
        self.assertEqual(
            ["ready", "ready"], [row["translation_status"] for row in result["branches"]]
        )
        with self.database.session() as db:
            source = db.get(SessionRecord, self.source.id)
            self.assertEqual(self.source.revision, source.revision)
            self.assertEqual("subtitles", source.workflow_kind)
            for branch in result["branches"]:
                record = db.get(SessionRecord, branch["session_id"])
                checkpoint = db.get(Artifact, branch["source_checkpoint_artifact_id"])
                setting = db.get(SessionSetting, (record.id, "translation"))
                outcome = db.get(OutcomePlan, record.id)
                self.assertEqual(branch["target_language"], record.target_language)
                self.assertEqual(self.checkpoint.content_hash, checkpoint.content_hash)
                self.assertEqual(self.checkpoint.content_hash, branch["source_content_hash"])
                self.assertEqual(checkpoint.id, setting.value_json["source_artifact_id"])
                self.assertTrue(setting.value_json["enabled"])
                self.assertEqual("translation", outcome.value_json["inputs"]["generation"])
                self.assertNotIn("correct", record.included_stages_json)
            first, second = [row["session_id"] for row in result["branches"]]
            db.get(SessionSetting, (first, "translation")).value_json = {"enabled": False}
        with self.database.session() as db:
            self.assertTrue(db.get(SessionSetting, (second, "translation")).value_json["enabled"])
            self.assertEqual(result["id"], get_session_project(db, first)["project"]["id"])
            self.assertEqual(result["id"], get_project(db, result["id"])["project"]["id"])
            job = Job(kind="dubbing.translate", session_id=first, status="queued")
            ownership = job_creation_ownership(db, session_id=first)
            job.workspace_id = ownership.workspace_id
            job.project_id = ownership.project_id
            db.add(job)
        with self.database.session() as db:
            branches = get_project(db, result["id"])["project"]["branches"]
            self.assertEqual(["running", "ready"], [row["translation_status"] for row in branches])

    def test_duplicate_invalid_and_revision_conflicts_leave_no_branches(self):
        project = self._create_project()["project"]
        with self.assertRaises(TranslationProjectConflict):
            self._create_project()
        for targets in (
            [{"target_language": "en"}],
            [{"target_language": "pl"}, {"target_language": "PL"}],
            [{"target_language": "bad language"}],
        ):
            with self.assertRaises((TranslationProjectConflict, ValueError)):
                self._create_branches(project["id"], 1, targets)
        with self.assertRaises(RevisionConflict):
            self._create_branches(project["id"], 2, [{"target_language": "pl"}])
        with self.database.session() as db:
            self.assertEqual([], db.scalars(select(TranslationProjectBranch)).all())

    def test_missing_and_changed_correction_rejected(self):
        with self.database.session() as db:
            self.assertEqual(
                {
                    "project": None,
                    "setup": None,
                    "setup_state": "none",
                    "setup_blocked_reason": None,
                    "correction_checkpoint_artifact_id": None,
                    "source_checkpoint_artifact_id": None,
                },
                get_session_project(db, self.source.id),
            )
        with self.assertRaises(KeyError):
            with self.database.immediate_session() as db:
                create_project_in_session(
                    db,
                    self.source.id,
                    "other-artifact",
                    "Languages",
                    1,
                    paths=self.paths,
                )
        foreign = self.sessions.create("Other source", source_language="en")
        foreign_directory = self.paths.sessions / foreign.storage_key
        foreign_directory.mkdir(parents=True, exist_ok=True)
        foreign_path = foreign_directory / "correction.srt"
        foreign_path.write_text("1\n00:00:00,000 --> 00:00:01,000\nOther.\n")
        foreign_checkpoint = self.artifacts.register(
            foreign_path, kind="srt", role="correction", session_id=foreign.id
        )
        with self.assertRaises(KeyError):
            with self.database.immediate_session() as db:
                create_project_in_session(
                    db,
                    self.source.id,
                    foreign_checkpoint.id,
                    "Languages",
                    1,
                    paths=self.paths,
                )
        project = self._create_project()["project"]
        with self.database.session() as db:
            db.get(Artifact, self.checkpoint.id).state = "stale"
        with self.assertRaises(TranslationProjectConflict):
            self._create_branches(project["id"], 1, [{"target_language": "pl"}])

    def test_project_foreign_keys_block_source_deletion(self):
        self._create_project()
        with self.assertRaises(IntegrityError):
            with self.database.immediate_session() as db:
                db.delete(db.get(SessionRecord, self.source.id))
        with self.database.session() as db:
            self.assertIsNotNone(db.get(SessionRecord, self.source.id))

    def test_session_id_in_place_of_project_id_names_the_mix_up(self):
        payload = {"expected_revision": 1, "targets": [{"target_language": "pl"}]}

        def post(resource_id, key):
            return self.client.post(
                f"/api/v1/translation-projects/{resource_id}/branches",
                json=payload,
                headers={**self.headers, "Idempotency-Key": key},
            )

        before = post(self.source.id, "session-as-project-1")
        self.assertEqual(404, before.status_code)
        self.assertIn("is a session id", before.get_json()["error"]["message"])
        self.assertIn("Create a translation project", before.get_json()["error"]["message"])

        project = self._create_project()["project"]
        after = post(self.source.id, "session-as-project-2")
        self.assertEqual(404, after.status_code)
        self.assertIn(
            f"Its translation project is {project['id']}.",
            after.get_json()["error"]["message"],
        )

        unknown = post("no-such-id", "session-as-project-3")
        self.assertEqual(
            "Translation project not found.",
            unknown.get_json()["error"]["message"],
        )

    def test_http_replay_and_failed_batch_leave_no_orphan_sessions(self):
        create_headers = {**self.headers, "Idempotency-Key": "create-project-key"}
        create_payload = {
            "checkpoint_artifact_id": self.checkpoint.id,
            "expected_revision": self.source.revision,
        }
        url = f"/api/v1/sessions/{self.source.id}/translation-project"
        response = self.client.post(url, json=create_payload, headers=create_headers)
        self.assertEqual(200, response.status_code, response.get_json())
        replay = self.client.post(url, json=create_payload, headers=create_headers)
        self.assertEqual(200, replay.status_code)
        self.assertEqual("true", replay.headers.get("Idempotency-Replayed"))
        project = response.get_json()["project"]
        branches_url = f"/api/v1/translation-projects/{project['id']}/branches"
        branch_headers = {**self.headers, "Idempotency-Key": "create-branches-key"}
        payload = {
            "expected_revision": project["revision"],
            "targets": [{"target_language": "pl"}, {"target_language": "de"}],
        }
        result = self.client.post(branches_url, json=payload, headers=branch_headers)
        self.assertEqual(200, result.status_code, result.get_json())
        replay = self.client.post(branches_url, json=payload, headers=branch_headers)
        self.assertEqual(200, replay.status_code)
        self.assertEqual("true", replay.headers.get("Idempotency-Replayed"))
        self.assertEqual(result.get_json(), replay.get_json())
        conflict = self.client.post(
            branches_url,
            json={"expected_revision": 1, "targets": [{"target_language": "fr"}]},
            headers={**self.headers, "Idempotency-Key": "stale-branches-key"},
        )
        self.assertEqual(409, conflict.status_code)
        with self.database.session() as db:
            self.assertEqual(2, len(db.scalars(select(TranslationProjectBranch)).all()))
        before_directories = {item.name for item in self.paths.sessions.iterdir()}
        original_fork = self.forks.fork_in_session
        calls = 0

        def fail_second(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise ValueError("Injected second-fork failure")
            return original_fork(*args, **kwargs)

        with patch.object(self.forks, "fork_in_session", side_effect=fail_second):
            failed = self.client.post(
                branches_url,
                json={
                    "expected_revision": 2,
                    "targets": [
                        {"target_language": "fr"},
                        {"target_language": "it"},
                    ],
                },
                headers={**self.headers, "Idempotency-Key": "failed-batch-key"},
            )
        self.assertEqual(422, failed.status_code)
        self.assertEqual(before_directories, {item.name for item in self.paths.sessions.iterdir()})
        with self.database.session() as db:
            self.assertEqual(2, len(db.scalars(select(TranslationProjectBranch)).all()))
            self.assertEqual(3, len(db.scalars(select(SessionRecord)).all()))

    def test_source_target_language_is_reserved_for_future_branches(self):
        project = self._create_project()["project"]
        with self.database.session() as db:
            db.get(SessionRecord, self.source.id).target_language = "de"
        with self.assertRaises(TranslationProjectConflict):
            self._create_branches(
                project["id"],
                project["revision"],
                [{"target_language": "de"}],
            )
        with self.database.session() as db:
            self.assertEqual([], db.scalars(select(TranslationProjectBranch)).all())

    def test_correction_selection_blocks_only_new_branches_for_transcription_pin(self):
        source = self.sessions.update(
            self.source.id,
            self.source.revision,
            {"included_stages_json": ["translate", "export"]},
        )
        directory = self.paths.sessions / source.storage_key
        transcription_path = directory / "transcription.srt"
        transcription_path.write_text(
            "1\n00:00:00,000 --> 00:00:01,000\nHello from transcription.\n",
            encoding="utf-8",
        )
        transcription = self.artifacts.register(
            transcription_path,
            kind="srt",
            role="transcription",
            session_id=source.id,
            metadata={"language": "en"},
        )
        with self.database.immediate_session() as db:
            created = create_project_in_session(
                db,
                source.id,
                transcription.id,
                "Languages",
                source.revision,
                paths=self.paths,
            )
        project = created["project"]
        branched = self._create_branches(
            project["id"], project["revision"], [{"target_language": "de"}]
        )["project"]
        existing_branch = branched["branches"][0]
        with self.database.session() as db:
            existing_record = db.get(SessionRecord, existing_branch["session_id"])
            existing_record.name = "Existing German branch work"
            retained_job = Job(
                kind="translation.test",
                session_id=existing_record.id,
                status="queued",
                payload_json={"retained": True},
            )
            ownership = job_creation_ownership(db, session_id=existing_record.id)
            retained_job.workspace_id = ownership.workspace_id
            retained_job.project_id = ownership.project_id
            db.add(retained_job)

        self.sessions.update(
            source.id,
            source.revision,
            {"included_stages_json": ["correct", "translate", "export"]},
        )
        with self.assertRaisesRegex(TranslationProjectConflict, "Refresh the project source"):
            self._create_branches(project["id"], branched["revision"], [{"target_language": "fr"}])

        with self.database.session() as db:
            branches = db.scalars(
                select(TranslationProjectBranch).where(
                    TranslationProjectBranch.project_id == project["id"]
                )
            ).all()
            self.assertEqual([existing_branch["id"]], [row.id for row in branches])
            existing_record = db.get(SessionRecord, existing_branch["session_id"])
            self.assertEqual("Existing German branch work", existing_record.name)
            self.assertEqual({"retained": True}, db.get(Job, retained_job.id).payload_json)
            stored_project = get_project(db, project["id"])["project"]
            self.assertEqual(1, len(stored_project["branches"]))

    def test_project_rename_changes_only_project_metadata_and_replays(self):
        project = self._create_project()["project"]
        branched = self._create_branches(
            project["id"], project["revision"], [{"target_language": "ja"}]
        )["project"]
        branch_id = branched["branches"][0]["session_id"]
        with self.database.session() as db:
            branch_record = db.get(SessionRecord, branch_id)
            original_branch_name = branch_record.name
            original_source_name = db.get(SessionRecord, self.source.id).name
            job = Job(
                kind="translation.test",
                session_id=branch_id,
                status="completed",
                payload_json={"retained": True},
            )
            ownership = job_creation_ownership(db, session_id=branch_id)
            job.workspace_id = ownership.workspace_id
            job.project_id = ownership.project_id
            db.add(job)
        with self.database.session() as db:
            before_settings = {
                (row.session_id, row.section): (row.value_json, row.revision)
                for row in db.scalars(select(SessionSetting)).all()
            }
            job_before = db.scalar(select(Job).where(Job.session_id == branch_id))
            job_snapshot = (job_before.id, job_before.status, job_before.payload_json)

        url = f"/api/v1/translation-projects/{project['id']}"
        payload = {"expected_revision": branched["revision"], "name": "  New title  "}
        headers = {**self.headers, "Idempotency-Key": "rename-project-title-01"}
        renamed = self.client.patch(url, json=payload, headers=headers)
        self.assertEqual(200, renamed.status_code, renamed.get_json())
        body = renamed.get_json()
        self.assertEqual("New title", body["project"]["name"])
        self.assertEqual(branched["revision"] + 1, body["project"]["revision"])
        replay = self.client.patch(url, json=payload, headers=headers)
        self.assertEqual(200, replay.status_code)
        self.assertEqual("true", replay.headers.get("Idempotency-Replayed"))
        self.assertEqual(body, replay.get_json())

        with self.database.session() as db:
            self.assertEqual(original_source_name, db.get(SessionRecord, self.source.id).name)
            self.assertEqual(original_branch_name, db.get(SessionRecord, branch_id).name)
            after_settings = {
                (row.session_id, row.section): (row.value_json, row.revision)
                for row in db.scalars(select(SessionSetting)).all()
            }
            self.assertEqual(before_settings, after_settings)
            job_after = db.get(Job, job_snapshot[0])
            self.assertEqual(
                job_snapshot,
                (job_after.id, job_after.status, job_after.payload_json),
            )

        unchanged = self.client.patch(
            url,
            json={"expected_revision": body["project"]["revision"], "name": "New title"},
            headers={**self.headers, "Idempotency-Key": "rename-project-title-02"},
        )
        self.assertEqual(200, unchanged.status_code, unchanged.get_json())
        self.assertEqual(body["project"]["revision"], unchanged.get_json()["project"]["revision"])


if __name__ == "__main__":
    unittest.main()
