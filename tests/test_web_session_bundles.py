import json
import tempfile
import unittest
import zipfile

from sqlalchemy import func, select

from pandrator.web.artifacts.artifacts import ArtifactService
from pandrator.web.credentials.credentials import upsert_credential
from pandrator.web.db.database import Database
from pandrator.web.db.models import Artifact, ArtifactEdge, SessionRecord
from pandrator.web.sessions.bundles import SessionBundleService
from pandrator.web.sessions.sessions import SessionService
from tests.web_test_support import prepare_web_test_data_root


class SessionBundleTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.paths = prepare_web_test_data_root(self.temporary.name)
        self.database = Database(self.paths.database)
        self.sessions = SessionService(self.database)
        self.artifacts = ArtifactService(self.database, self.paths)
        self.bundles = SessionBundleService(self.database, self.paths)

    def tearDown(self):
        self.database.dispose()
        self.temporary.cleanup()

    def test_round_trip_assigns_new_ids_and_preserves_files_and_dependencies(self):
        source_session = self.sessions.create(
            "Portable",
            workflow_kind="voiceover",
            interface_mode="simple",
            included_stages=["correct", "generate_audio"],
        )
        directory = self.paths.sessions / source_session.storage_key
        directory.mkdir()
        source_path = directory / "source.srt"
        source_path.write_text("1\n00:00:00,000 --> 00:00:01,000\nHello\n", encoding="utf-8")
        source = self.artifacts.register(
            source_path, kind="srt", role="transcription", session_id=source_session.id
        )
        corrected_path = directory / "corrected.srt"
        corrected_path.write_text("1\n00:00:00,000 --> 00:00:01,000\nHello.\n", encoding="utf-8")
        self.artifacts.register(
            corrected_path,
            kind="srt",
            role="correction",
            session_id=source_session.id,
            parent_ids=[source.id],
        )
        bundle_path = self.paths.root / "portable.pandrator-session"

        export_updates = []
        import_updates = []
        exported = self.bundles.export_bundle(
            source_session.id,
            bundle_path,
            progress_callback=lambda value, detail=None: export_updates.append((value, detail)),
        )
        with zipfile.ZipFile(bundle_path) as archive:
            manifest = json.loads(archive.read("manifest.json"))
        self.assertEqual("simple", manifest["session"]["interface_mode"])
        imported = self.bundles.import_bundle(
            bundle_path,
            name="Portable copy",
            progress_callback=lambda value, detail=None: import_updates.append((value, detail)),
        )

        self.assertEqual(exported["artifacts"], 2)
        self.assertEqual(1.0, export_updates[-1][0])
        self.assertEqual(1.0, import_updates[-1][0])
        self.assertEqual(
            sorted(value for value, _detail in export_updates),
            [value for value, _detail in export_updates],
        )
        self.assertEqual(
            sorted(value for value, _detail in import_updates),
            [value for value, _detail in import_updates],
        )
        self.assertTrue(
            any(detail == "Verified session artifact 2 of 2" for _value, detail in export_updates)
        )
        self.assertTrue(
            any(detail == "Imported session artifact 2 of 2" for _value, detail in import_updates)
        )
        self.assertNotEqual(imported["session_id"], source_session.id)
        with self.database.session() as session:
            record = session.get(SessionRecord, imported["session_id"])
            self.assertEqual(record.name, "Portable copy")
            self.assertEqual(record.interface_mode, "simple")
            self.assertEqual(record.included_stages_json, ["correct", "generate_audio"])
            imported_artifacts = list(
                session.scalars(
                    select(Artifact).where(Artifact.session_id == imported["session_id"])
                ).all()
            )
            self.assertEqual(len(imported_artifacts), 2)
            imported_ids = {item.id for item in imported_artifacts}
            edge = session.scalar(
                select(ArtifactEdge).where(ArtifactEdge.child_artifact_id.in_(imported_ids))
            )
            self.assertIn(edge.parent_artifact_id, imported_ids)
            self.assertIn(edge.child_artifact_id, imported_ids)
        for artifact in imported_artifacts:
            self.assertTrue(self.paths.managed_path(artifact.relative_path).is_file())

    def test_legacy_bundle_without_interface_mode_imports_as_advanced(self):
        legacy = self.paths.root / "legacy.pandrator-session"
        manifest = {
            "format": "pandrator-session",
            "version": 1,
            "session": {"name": "Legacy", "workflow_kind": "audiobook"},
            "artifacts": [],
            "artifact_edges": [],
        }
        with zipfile.ZipFile(legacy, "w") as archive:
            archive.writestr("manifest.json", json.dumps(manifest))

        imported = self.bundles.import_bundle(legacy)
        with self.database.session() as session:
            record = session.get(SessionRecord, imported["session_id"])
            self.assertEqual(record.interface_mode, "advanced")

    def test_checksum_failure_does_not_create_a_session(self):
        malicious = self.paths.root / "bad.pandrator-session"
        manifest = {
            "format": "pandrator-session",
            "version": 1,
            "session": {"name": "Bad", "workflow_kind": "audiobook"},
            "artifacts": [
                {
                    "source_id": "one",
                    "kind": "text",
                    "role": "upload",
                    "size_bytes": 4,
                    "sha256": "0" * 64,
                    "archive_path": "files/one/source.txt",
                }
            ],
            "artifact_edges": [],
        }
        with zipfile.ZipFile(malicious, "w") as archive:
            archive.writestr("manifest.json", json.dumps(manifest))
            archive.writestr("files/one/source.txt", b"text")
        with self.assertRaises(ValueError):
            self.bundles.import_bundle(malicious)
        with self.database.session() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(SessionRecord)), 0)

    def test_bundle_manifest_redacts_credential_metadata_and_known_values(self):
        secret = "bundle-metadata-secret"
        source_session = self.sessions.create("Secret-free bundle")
        directory = self.paths.sessions / source_session.storage_key
        directory.mkdir()
        source_path = directory / "source.txt"
        source_path.write_text("ordinary user content", encoding="utf-8")
        self.artifacts.register(
            source_path,
            kind="text",
            role="source",
            session_id=source_session.id,
            metadata={
                "api_key": secret,
                "diagnostic": f"Provider rejected {secret}",
                "safe": "preserved",
            },
        )
        with self.database.session() as session:
            upsert_credential(
                session,
                "test:bundle",
                "Bundle test",
                secret,
            )

        bundle_path = self.paths.root / "secret-free.pandrator-session"
        self.bundles.export_bundle(source_session.id, bundle_path)
        with zipfile.ZipFile(bundle_path) as archive:
            manifest_text = archive.read("manifest.json").decode("utf-8")
            manifest = json.loads(manifest_text)
        self.assertNotIn(secret, manifest_text)
        metadata = manifest["artifacts"][0]["metadata"]
        self.assertNotIn("api_key", metadata)
        self.assertEqual("Provider rejected [REDACTED]", metadata["diagnostic"])
        self.assertEqual("preserved", metadata["safe"])

    def test_path_escape_is_rejected(self):
        malicious = self.paths.root / "escape.pandrator-session"
        manifest = {
            "format": "pandrator-session",
            "version": 1,
            "session": {"name": "Escape", "workflow_kind": "audiobook"},
            "artifacts": [
                {
                    "source_id": "one",
                    "kind": "text",
                    "role": "upload",
                    "size_bytes": 4,
                    "sha256": "0" * 64,
                    "archive_path": "../escape.txt",
                }
            ],
            "artifact_edges": [],
        }
        with zipfile.ZipFile(malicious, "w") as archive:
            archive.writestr("manifest.json", json.dumps(manifest))
            archive.writestr("../escape.txt", b"text")
        with self.assertRaises(ValueError):
            self.bundles.import_bundle(malicious)
        self.assertFalse((self.paths.root.parent / "escape.txt").exists())


if __name__ == "__main__":
    unittest.main()


def test_import_strips_an_old_uuid_prefix_instead_of_stacking_one():
    import uuid as _uuid
    from pathlib import Path as _Path

    temporary = tempfile.TemporaryDirectory()
    try:
        paths = prepare_web_test_data_root(temporary.name)
        database = Database(paths.database)
        bundles = SessionBundleService(database, paths)
        sessions = SessionService(database)
        artifacts = ArtifactService(database, paths)
        source_session = sessions.create("Prefixed")
        directory = paths.sessions / source_session.storage_key
        directory.mkdir()
        old_uuid = _uuid.uuid4()
        source_path = directory / f"{old_uuid}-story.txt"
        source_path.write_text("Some text.", encoding="utf-8")
        artifacts.register(
            source_path,
            kind="text",
            role="upload",
            session_id=source_session.id,
            metadata={"original_filename": "story.txt"},
        )
        bundle_path = paths.root / "prefixed.pandrator-session"
        bundles.export_bundle(source_session.id, bundle_path)
        imported = bundles.import_bundle(bundle_path)
        with database.session() as session:
            row = session.scalar(
                select(Artifact).where(Artifact.session_id == imported["session_id"])
            )
            name = _Path(row.relative_path).name
            assert name.endswith("-story.txt")
            assert not name.startswith(str(old_uuid))
            assert name == f"{name.rsplit('-', 1)[0]}-story.txt" or "story.txt" in name
            assert str(old_uuid) not in name
        database.dispose()
    finally:
        temporary.cleanup()


def test_session_export_help_and_output_say_it_carries_files_only(monkeypatch):
    import contextlib
    import io
    from types import SimpleNamespace

    from pandrator.web import cli

    with contextlib.redirect_stdout(io.StringIO()) as help_output:
        try:
            cli.build_parser().parse_args(["session", "export", "--help"])
        except SystemExit:
            pass
    assert "files" in help_output.getvalue().lower()
    assert "work" in help_output.getvalue().lower()

    class FakeService:
        def __init__(self, database, paths):
            pass

        def export_bundle(self, session_id, destination, include_sources=True):
            return {"path": str(destination), "sha256": "a" * 64, "artifacts": 1, "version": 1}

    monkeypatch.setattr(
        cli, "_database", lambda args: (None, SimpleNamespace(dispose=lambda: None))
    )
    monkeypatch.setattr(cli, "SessionBundleService", FakeService)
    args = cli.build_parser().parse_args(
        ["--data-dir", "/nonexistent", "--json", "session", "export", "session-1", "/tmp/out"]
    )
    with contextlib.redirect_stdout(io.StringIO()) as output:
        import json as _json

        # command_session_export emits its result through _emit
        args.json = True
        assert args.handler(args) == 0
    result = _json.loads(output.getvalue())
    assert result["contents"] == "files only"
    assert "files" in result["note"] and "are not restored by an import" in result["note"]
