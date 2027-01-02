import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from sqlalchemy import select

from pandrator.web.accounts.auth import BootstrapTokenStore
from pandrator.web.api import create_app
from pandrator.web.artifacts.artifact_lineage import artifact_ancestor_ids
from pandrator.web.db.models import (
    Artifact,
    ArtifactEdge,
    Document,
    DocumentRevision,
    Job,
    OutcomePlan,
    SessionRecord,
    SessionSetting,
    SessionSource,
)
from pandrator.web.ownership.job_identity import job_creation_ownership
from pandrator.web.sessions import fork_file_preparation, session_forks
from tests.web_test_support import prepare_web_test_data_root

SRT = "1\n00:00:00,000 --> 00:00:01,000\n{}\n"


class WebSessionForkTests(unittest.TestCase):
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
        csrf = self.client.post("/api/v1/auth/bootstrap", json={"token": token}).get_json()[
            "csrf_token"
        ]
        self.headers = {"X-CSRF-Token": csrf}
        response = self.client.post(
            "/api/v1/sessions",
            json={
                "name": "Branchable subtitles",
                "workflow_kind": "voiceover",
                "source_language": "en",
                "target_language": "pl",
                "included_stages": [
                    "transcribe",
                    "correct",
                    "translate",
                    "generate_audio",
                    "export",
                ],
            },
            headers=self.headers,
        )
        self.assertEqual(201, response.status_code, response.get_json())
        self.record = response.get_json()
        extension = self.app.extensions["pandrator"]
        self.database = extension["database"]
        self.paths = extension["paths"]
        self.artifacts = extension["artifacts"]
        self.handlers = extension["workflow_handlers"]
        self.library = extension["source_library"]
        self.session_dir = self.paths.sessions / self.record["storage_key"]

        source_path = self.session_dir / "source.mp4"
        source_path.write_bytes(b"source media")
        self.source = self.artifacts.register(
            source_path,
            kind="source",
            role="upload",
            session_id=self.record["id"],
            metadata={"original_filename": "source.mp4"},
        )
        asset = self.library.ensure_for_artifact(
            self.source.id,
            display_name="source.mp4",
            kind="mp4",
        )
        self.library.attach(self.record["id"], asset.id)

        self.transcription = self._checkpoint("transcription", "Hello", self.source)
        self.correction = self._checkpoint("correction", "Hello!", self.transcription)
        self.translation = self._checkpoint("translation", "Cześć!", self.correction)
        downstream_path = self.session_dir / "assembled.wav"
        downstream_path.write_bytes(b"generated audio")
        self.artifacts.register(
            downstream_path,
            kind="audio",
            role="assembled_audio",
            session_id=self.record["id"],
            parent_ids=[self.translation.id],
        )
        with self.database.session() as session:
            session.add(
                SessionSetting(
                    session_id=self.record["id"],
                    section="translation",
                    value_json={
                        "reasoning_effort": "high",
                        "source_artifact_id": self.correction.id,
                    },
                )
            )
            session.add(
                OutcomePlan(
                    session_id=self.record["id"],
                    value_json={
                        "version": 1,
                        "workflow_kind": "voiceover",
                        "inputs": {"generation": "translation"},
                        "transformations": {"translate": True},
                        "deliverables": {"voiceover": True},
                    },
                )
            )
            job = Job(
                kind="export.create",
                session_id=self.record["id"],
                status="succeeded",
            )
            ownership = job_creation_ownership(session, session_id=self.record["id"])
            job.workspace_id = ownership.workspace_id
            job.project_id = ownership.project_id
            session.add(job)

    def tearDown(self):
        self.database.dispose()
        self.temporary.cleanup()

    def _checkpoint(
        self,
        role: str,
        text: str,
        parent: Artifact,
        *,
        session_id: str | None = None,
        session_dir: Path | None = None,
    ) -> Artifact:
        session_id = session_id or self.record["id"]
        session_dir = session_dir or self.session_dir
        path = session_dir / f"{role}.srt"
        path.write_text(SRT.format(text), encoding="utf-8")
        artifact = self.artifacts.register(
            path,
            kind="srt",
            role=role,
            session_id=session_id,
            parent_ids=[parent.id],
            metadata={"language": "pl" if role == "translation" else "en"},
        )
        self.handlers.subtitles.store_srt_document(
            session_id,
            artifact,
            role,
            language="pl" if role == "translation" else "en",
            parent_artifact=parent if role != "transcription" else None,
        )
        return artifact

    def test_translation_fork_copies_the_checkpoint_path_but_not_later_work(self):
        current = self.client.get(f"/api/v1/sessions/{self.record['id']}").get_json()
        mode_update = self.client.patch(
            f"/api/v1/sessions/{self.record['id']}",
            json={"interface_mode": "advanced"},
            headers={**self.headers, "If-Match": f'"{current["revision"]}"'},
        )
        self.assertEqual(200, mode_update.status_code, mode_update.get_json())
        headers = {
            **self.headers,
            "Idempotency-Key": "translation-fork-retry-key",
        }
        response = self.client.post(
            f"/api/v1/sessions/{self.record['id']}/forks",
            json={
                "checkpoint_artifact_id": self.translation.id,
                "name": "Polish alternative",
            },
            headers=headers,
        )
        self.assertEqual(201, response.status_code, response.get_json())
        forked = response.get_json()
        self.assertEqual("advanced", forked["interface_mode"])
        self.assertEqual(
            ["transcription", "correction", "translation"],
            forked["copied_stages"],
        )

        replay = self.client.post(
            f"/api/v1/sessions/{self.record['id']}/forks",
            json={
                "checkpoint_artifact_id": self.translation.id,
                "name": "Polish alternative",
            },
            headers=headers,
        )
        self.assertEqual(201, replay.status_code, replay.get_json())
        self.assertEqual("true", replay.headers["Idempotency-Replayed"])
        self.assertEqual(forked["id"], replay.get_json()["id"])

        with self.database.session() as session:
            roles = list(
                session.scalars(
                    select(Artifact.role)
                    .where(Artifact.session_id == forked["id"])
                    .order_by(Artifact.created_at)
                ).all()
            )
            self.assertEqual(["transcription", "correction", "translation"], roles)
            cloned_translation = session.get(Artifact, forked["checkpoint_artifact_id"])
            self.assertNotEqual(self.translation.id, cloned_translation.id)
            self.assertEqual(
                self.translation.id,
                cloned_translation.metadata_json["forked_from_artifact_id"],
            )

            self.assertTrue(self.paths.managed_path(cloned_translation.relative_path).is_file())
            documents = list(
                session.scalars(
                    select(Document)
                    .where(Document.session_id == forked["id"])
                    .order_by(Document.created_at)
                ).all()
            )
            self.assertEqual(
                ["transcription", "correction", "translation"],
                [item.stage for item in documents],
            )
            self.assertEqual(
                {"reasoning_effort": "high"},
                session.get(SessionSetting, (forked["id"], "translation")).value_json,
            )
            self.assertEqual(
                "translation",
                session.get(OutcomePlan, forked["id"]).value_json["inputs"]["generation"],
            )
            original_source = session.scalar(
                select(SessionSource).where(
                    SessionSource.session_id == self.record["id"],
                    SessionSource.is_current.is_(True),
                )
            )
            fork_source = session.scalar(
                select(SessionSource).where(SessionSource.session_id == forked["id"])
            )
            self.assertNotEqual(original_source.id, fork_source.id)
            self.assertEqual(original_source.source_asset_id, fork_source.source_asset_id)
            self.assertIsNone(session.scalar(select(Job).where(Job.session_id == forked["id"])))

        workflow = self.client.get(f"/api/v1/sessions/{forked['id']}/workflow").get_json()
        stages = {item["key"]: item for item in workflow["stages"]}
        self.assertEqual(
            forked["checkpoint_artifact_id"],
            stages["translate"]["selected_artifact_id"],
        )
        self.assertEqual("completed", stages["translate"]["status"])
        self.assertEqual("ready", stages["generate_audio"]["status"])

    def test_manual_fork_can_choose_an_interface_mode(self):
        forks = self.app.extensions["pandrator"]["session_forks"]
        with self.database.session() as session:
            with self.assertRaisesRegex(ValueError, "Interface mode"):
                forks.fork_in_session(
                    session,
                    self.record["id"],
                    self.translation.id,
                    interface_mode="compact",
                )
        response = self.client.post(
            f"/api/v1/sessions/{self.record['id']}/forks",
            json={
                "checkpoint_artifact_id": self.translation.id,
                "name": "Advanced alternative",
                "interface_mode": "advanced",
            },
            headers={
                **self.headers,
                "Idempotency-Key": "manual-fork-interface-mode-key",
            },
        )
        self.assertEqual(201, response.status_code, response.get_json())
        self.assertEqual("advanced", response.get_json()["interface_mode"])

    def test_correction_fork_accepts_child_translation(self):
        response = self.client.post(
            f"/api/v1/sessions/{self.record['id']}/forks",
            json={"checkpoint_artifact_id": self.correction.id},
            headers=self.headers,
        )
        self.assertEqual(201, response.status_code, response.get_json())
        forked = response.get_json()
        self.assertEqual(["transcription", "correction"], forked["copied_stages"])
        with self.database.session() as session:
            roles = set(
                session.scalars(
                    select(Artifact.role).where(Artifact.session_id == forked["id"])
                ).all()
            )
            child_correction_id = session.scalar(
                select(Artifact.id).where(
                    Artifact.session_id == forked["id"],
                    Artifact.role == "correction",
                )
            )
            child_storage_key = session.get(SessionRecord, forked["id"]).storage_key
            child_setting_value = dict(
                session.get(
                    SessionSetting,
                    (forked["id"], "translation"),
                ).value_json
            )
        self.assertEqual({"transcription", "correction"}, roles)
        self.assertEqual({"reasoning_effort": "high"}, child_setting_value)

        child_correction, _path = self.artifacts.resolve(child_correction_id)
        child_translation = self._checkpoint(
            "translation",
            "Dzień dobry!",
            child_correction,
            session_id=forked["id"],
            session_dir=self.paths.sessions / child_storage_key,
        )
        with self.database.session() as session:
            self.assertIsNotNone(
                session.get(ArtifactEdge, (child_correction.id, child_translation.id))
            )

        workflow = self.client.get(f"/api/v1/sessions/{forked['id']}/workflow").get_json()
        stages = {item["key"]: item for item in workflow["stages"]}
        self.assertEqual("completed", stages["translate"]["status"])
        self.assertEqual("ready", stages["generate_audio"]["status"])

    def test_artifact_ancestor_ids_follows_edges_and_recorded_sources(self):
        rendered_path = self.session_dir / "edited.mp4"
        rendered_path.write_bytes(b"edited media")
        rendered = self.artifacts.register(
            rendered_path,
            kind="mp4",
            role="media_edit_media",
            session_id=self.record["id"],
            metadata={"source_artifact_id": self.translation.id},
        )
        with self.database.session() as session:
            from_translation = artifact_ancestor_ids(session, self.translation.id)
            from_render = artifact_ancestor_ids(session, rendered.id)
        self.assertIn(self.translation.id, from_translation)
        self.assertLessEqual(
            {self.correction.id, self.transcription.id},
            from_translation,
        )
        # Metadata ancestry and registered edges are walked together.
        self.assertLessEqual(
            {
                rendered.id,
                self.translation.id,
                self.correction.id,
                self.transcription.id,
            },
            from_render,
        )
        self.assertNotIn(rendered.id, from_translation)

    def test_non_checkpoint_artifacts_are_rejected(self):
        response = self.client.post(
            f"/api/v1/sessions/{self.record['id']}/forks",
            json={"checkpoint_artifact_id": self.transcription.id},
            headers=self.headers,
        )
        self.assertEqual(422, response.status_code, response.get_json())
        self.assertEqual("validation_error", response.get_json()["error"]["code"])

    def test_fork_copies_attribution_only_from_the_revision_it_reads(self):
        with self.database.session() as session:
            translation_artifact = session.get(Artifact, self.translation.id)
            correction_artifact = session.get(Artifact, self.correction.id)
            foreign_revision_id = correction_artifact.metadata_json["revision_id"]
            foreign_revision = session.get(DocumentRevision, foreign_revision_id)
            foreign_revision.attribution_json = {
                "actor": {
                    "user_id": "someone-else",
                    "via": "browser",
                    "token_id": None,
                },
                "on_behalf_of": None,
                "note": "attributed to a revision this text did not come from",
            }
            # The translation artifact now points at a correction revision: the
            # text lookup rejects it and reads the SRT file instead.
            metadata = dict(translation_artifact.metadata_json)
            metadata["revision_id"] = foreign_revision_id
            translation_artifact.metadata_json = metadata

        response = self.client.post(
            f"/api/v1/sessions/{self.record['id']}/forks",
            json={
                "checkpoint_artifact_id": self.translation.id,
                "name": "Imported subtitles",
            },
            headers={**self.headers, "Idempotency-Key": "fork-attribution-key"},
        )
        self.assertEqual(201, response.status_code, response.get_json())
        with self.database.session() as session:
            copied = session.get(Artifact, response.get_json()["checkpoint_artifact_id"])
            copied_revision = session.get(DocumentRevision, copied.metadata_json["revision_id"])
            self.assertIsNone(copied_revision.attribution_json)

    def _branch(self):
        return self.client.post(
            f"/api/v1/sessions/{self.record['id']}/forks",
            json={"checkpoint_artifact_id": self.translation.id},
            headers=self.headers,
        )

    def _folders(self) -> set[str]:
        return {path.name for path in self.paths.sessions.iterdir()}

    def test_others_can_save_while_the_files_of_a_branch_are_read(self):
        read = []
        real = fork_file_preparation.sha256_file

        def read_while_another_saves(path):
            read.append(Path(path).name)
            with closing(sqlite3.connect(self.paths.database, timeout=0)) as other:
                other.execute("BEGIN IMMEDIATE")
                other.execute("ROLLBACK")
            return real(path)

        with (
            mock.patch.object(fork_file_preparation, "sha256_file", read_while_another_saves),
            mock.patch.object(session_forks, "sha256_file", side_effect=AssertionError),
        ):
            answer = self._branch()

        self.assertEqual(201, answer.status_code, answer.get_json())
        self.assertEqual(3, len(read))
        # The branch goes on using the film itself, so nobody reads it again.
        self.assertNotIn("source.mp4", read)

    def test_a_text_that_changes_while_its_files_are_read_is_not_branched(self):
        before = self._folders()
        materialize = fork_file_preparation._PreparedForkFiles.materialize

        def change_after(prepared):
            materialize(prepared)
            with self.database.session() as session:
                session.get(Artifact, self.correction.id).state = "stale"

        with mock.patch.object(
            fork_file_preparation._PreparedForkFiles, "materialize", change_after
        ):
            answer = self._branch()

        self.assertEqual(409, answer.status_code, answer.get_json())
        self.assertEqual(before, self._folders())
        with self.database.session() as session:
            self.assertEqual(1, len(session.scalars(select(SessionRecord)).all()))

    def test_a_missing_file_is_named_and_leaves_nothing_behind(self):
        before = self._folders()
        self.paths.managed_path(self.correction.relative_path).unlink()

        answer = self._branch()

        self.assertEqual(409, answer.status_code, answer.get_json())
        self.assertEqual("checkpoint_missing", answer.get_json()["error"]["code"])
        self.assertIn("correction file is missing", answer.get_json()["error"]["message"])
        self.assertEqual(before, self._folders())

        gone = FileNotFoundError(2, "No such file or directory", "/home/somebody/data/talk.srt")
        with mock.patch.object(
            fork_file_preparation._PreparedForkFiles, "materialize", side_effect=gone
        ):
            message = self._branch().get_json()["error"]["message"]
        self.assertEqual("A file of this project is missing: talk.srt", message)


if __name__ == "__main__":
    unittest.main()
