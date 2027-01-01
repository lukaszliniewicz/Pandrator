"""Queued exports retain their selected inputs and reject invalid sources early."""

import tempfile
import threading
import unittest
import wave
from copy import deepcopy
from datetime import UTC, datetime, timedelta, timezone
from unittest import mock

from sqlalchemy import event, func, select

from pandrator.web.artifacts.artifacts import ArtifactService
from pandrator.web.artifacts.export_audio_version import (
    MESSAGE_CANDIDATE_LIMIT,
    ambiguous_versions_message,
    describe_export_audio,
    utc_iso,
)
from pandrator.web.artifacts.source_resolution import resolve_media_source
from pandrator.web.db.database import Database
from pandrator.web.db.models import (
    Artifact,
    ArtifactEdge,
    GenerationPlan,
    GenerationPlanRevision,
    GenerationRun,
    GenerationSegment,
    OutputAssembly,
    generation_revision_blocks_table,
)
from pandrator.web.generation.generation_service import GenerationService
from pandrator.web.generation.workflow_generation_finalization import finalize_generation_run
from pandrator.web.sessions.sessions import SessionService
from pandrator.web.settings.output_settings_snapshot import build_output_settings_snapshot
from pandrator.web.settings.settings_policy import stable_hash
from pandrator.web.settings.workspace_settings import WorkspaceSettingsService
from pandrator.web.sources.source_library import SourceLibraryService
from pandrator.web.subtitles.export_contract import build_export_contract
from pandrator.web.workflow.workflow_handlers import WorkflowHandlers
from tests.web_test_support import prepare_web_test_data_root


class OutputSettingsSnapshotTests(unittest.TestCase):
    def test_flat_runtime_overrides_update_resolved_output_snapshot(self):
        settings = {
            "export_mode": "subtitles",
            "subtitle_mode": "translation",
            "subtitle_format": "vtt",
            "silence_between_sentences": 500,
            "sentence_silence_ms": 100,
            "subtitle_max_lines": 3,
            "max_lines": 1,
            "subtitle_max_chars_per_line": 42,
            "max_chars_per_line": 60,
            "api_key": "must-not-be-captured",
            "xtts_model": "unrelated-tts-setting",
        }
        resolved_snapshot = {
            "output": {
                "export_mode": "media",
                "subtitle_mode": "none",
                "subtitle_format": "srt",
                "video_transcode": True,
                "resolved_marker": {"kept": True},
            },
            "audio": {
                "sentence_silence_ms": 250,
                "paragraph_silence_ms": 800,
                "resolved_marker": {"kept": True},
            },
            "subtitles": {
                "max_lines": 2,
                "max_chars_per_line": 56,
                "language_defaults": False,
                "resolved_marker": {"kept": True},
            },
        }
        original_settings = deepcopy(settings)
        original_resolved_snapshot = deepcopy(resolved_snapshot)

        snapshot = build_output_settings_snapshot(settings, resolved_snapshot)
        sections = snapshot["sections"]

        self.assertEqual("subtitles", sections["output"]["export_mode"])
        self.assertEqual("translation", sections["output"]["subtitle_mode"])
        self.assertEqual("vtt", sections["output"]["subtitle_format"])
        self.assertTrue(sections["output"]["video_transcode"])
        self.assertEqual({"kept": True}, sections["output"]["resolved_marker"])
        self.assertEqual(500, sections["audio"]["sentence_silence_ms"])
        self.assertEqual(800, sections["audio"]["paragraph_silence_ms"])
        self.assertEqual({"kept": True}, sections["audio"]["resolved_marker"])
        self.assertEqual(3, sections["subtitles"]["max_lines"])
        self.assertEqual(42, sections["subtitles"]["max_chars_per_line"])
        self.assertFalse(sections["subtitles"]["language_defaults"])
        self.assertEqual({"kept": True}, sections["subtitles"]["resolved_marker"])
        self.assertNotIn("api_key", str(sections))
        self.assertNotIn("xtts_model", str(sections))
        self.assertEqual(stable_hash(sections), snapshot["settings_hash"])
        self.assertNotEqual(
            build_output_settings_snapshot({}, resolved_snapshot)["settings_hash"],
            snapshot["settings_hash"],
        )
        # An export from before the chapter pauses still matches a project without them.
        without_pauses = deepcopy(resolved_snapshot)
        without_pauses["audio"].update(chapter_silence_ms=0, chapter_title_silence_ms=0)
        self.assertEqual(snapshot, build_output_settings_snapshot(settings, without_pauses))
        without_pauses["audio"]["chapter_silence_ms"] = 3000
        self.assertNotEqual(
            snapshot["settings_hash"],
            build_output_settings_snapshot(settings, without_pauses)["settings_hash"],
        )
        self.assertEqual(original_settings, settings)
        self.assertEqual(original_resolved_snapshot, resolved_snapshot)


class ExportInputResolutionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.paths = prepare_web_test_data_root(temporary.name)
        self.database = Database(self.paths.database)
        self.addCleanup(self.database.dispose)
        self.artifacts = ArtifactService(self.database, self.paths)
        self.sources = SourceLibraryService(self.database, self.artifacts)
        self.handlers = WorkflowHandlers(self.database, self.paths)
        self.session = SessionService(self.database).create(
            "Queued source", workflow_kind="voiceover"
        )
        self.session_dir = self.paths.sessions / self.session.storage_key
        self.session_dir.mkdir()

    def attach_audio(self, name, sample):
        path = self.session_dir / name
        with wave.open(str(path), "wb") as audio:
            audio.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            audio.writeframes(sample.to_bytes(2, "little", signed=True) * 320)
        artifact = self.artifacts.register(
            path, kind="source", role="upload", session_id=self.session.id
        )
        asset = self.sources.ensure_for_artifact(artifact.id)
        self.sources.attach(self.session.id, asset.id)
        return artifact, path

    def queued_payload(self):
        settings = {"export_mode": "media", "audio_mode": "preserve"}
        with self.database.session() as session:
            contract = build_export_contract(
                workflow_kind=self.session.workflow_kind,
                settings=settings,
                source=resolve_media_source(session, self.session.id),
            )
        return {
            "session_id": self.session.id,
            "settings": settings,
            "export_contract": contract,
        }

    def test_worker_exports_pinned_source_after_another_source_is_attached(self):
        original, original_path = self.attach_audio("original.wav", 100)
        payload = self.queued_payload()
        replacement, replacement_path = self.attach_audio("replacement.wav", 200)
        with self.database.session() as session:
            self.assertEqual(
                replacement.id, resolve_media_source(session, self.session.id).artifact.id
            )

        result = self.handlers.export(payload, mock.Mock(), threading.Event())

        self.assertEqual(1, len(result["artifact_ids"]))
        exported, output_path = self.artifacts.resolve(result["artifact_ids"][0])
        self.assertEqual(original_path.read_bytes(), output_path.read_bytes())
        self.assertNotEqual(replacement_path.read_bytes(), output_path.read_bytes())
        with self.database.session() as session:
            parents = set(
                session.scalars(
                    select(ArtifactEdge.parent_artifact_id).where(
                        ArtifactEdge.child_artifact_id == exported.id
                    )
                )
            )
        self.assertEqual({original.id}, parents)

    def test_preserve_export_ignores_irrelevant_generation_run_id(self):
        original, original_path = self.attach_audio("preserve-source.wav", 123)
        with self.database.session() as session:
            plan = GenerationPlan(session_id=self.session.id)
            session.add(plan)
            session.flush()
            revision = GenerationPlanRevision(
                plan_id=plan.id,
                revision_number=1,
                settings_json={},
                content_hash="preserve-run",
            )
            session.add(revision)
            session.flush()
            plan.active_revision_id = revision.id
            run = GenerationRun(
                session_id=self.session.id,
                plan_revision_id=revision.id,
                sequence_number=1,
                status="completed",
            )
            session.add(run)
            session.flush()
            run_id = run.id
        payload = self.queued_payload()
        payload["settings"]["generation_run_id"] = run_id

        result = self.handlers.export(payload, mock.Mock(), threading.Event())

        self.assertEqual(1, len(result["artifact_ids"]))
        exported, output_path = self.artifacts.resolve(result["artifact_ids"][0])
        self.assertEqual(original_path.read_bytes(), output_path.read_bytes())
        with self.database.session() as session:
            parents = set(
                session.scalars(
                    select(ArtifactEdge.parent_artifact_id).where(
                        ArtifactEdge.child_artifact_id == exported.id
                    )
                )
            )
        self.assertEqual({original.id}, parents)

    def assert_rejected_before_output(self, payload, message):
        with (
            mock.patch.object(self.handlers.files, "resolve_input") as resolve,
            mock.patch.object(self.handlers.artifacts, "register") as register,
            mock.patch("pandrator.web.exports.workflow_export.shutil.copy2") as copy,
            mock.patch("pandrator.web.exports.workflow_export.subprocess.run") as render,
            mock.patch("pandrator.logic.dubbing.audio_sync.media_has_audio_stream") as probe,
        ):
            with self.assertRaisesRegex(ValueError, message):
                self.handlers.export(payload, mock.Mock(), threading.Event())
        resolve.assert_not_called()
        register.assert_not_called()
        copy.assert_not_called()
        render.assert_not_called()
        probe.assert_not_called()
        self.assertFalse((self.session_dir / "exports").exists())
        with self.database.session() as session:
            self.assertEqual(
                0,
                session.scalar(
                    select(func.count()).select_from(Artifact).where(Artifact.kind == "export")
                ),
            )

    def test_worker_rejects_missing_pinned_source_before_output(self):
        self.attach_audio("original.wav", 100)
        payload = self.queued_payload()
        payload["export_contract"]["source_artifact_id"] = "missing-source"
        self.assert_rejected_before_output(payload, "source.*no longer available")

    def test_worker_rejects_changed_pinned_source_hash_before_output(self):
        artifact, _path = self.attach_audio("original.wav", 100)
        payload = self.queued_payload()
        with self.database.session() as session:
            session.get(Artifact, artifact.id).content_hash = "changed-content-hash"
        self.assert_rejected_before_output(payload, "source.*changed")

    def test_worker_rejects_malformed_contract_before_output(self):
        for malformed in ([], "contract", 1):
            with self.subTest(contract=malformed):
                self.assert_rejected_before_output(
                    {"session_id": self.session.id, "export_contract": malformed},
                    "contract is malformed",
                )

    def prepare_audiobook(self):
        self.session = SessionService(self.database).create(
            "Queued audiobook", workflow_kind="audiobook"
        )
        self.session_dir = self.paths.sessions / self.session.storage_key
        self.session_dir.mkdir()
        path = self.session_dir / "assembled.wav"
        with wave.open(str(path), "wb") as audio:
            audio.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            audio.writeframes(b"\x00\x00" * 320)
        self.artifacts.register(
            path, kind="audio", role="assembled_audio", session_id=self.session.id
        )
        return path

    def test_audiobook_rejects_incompatible_contract_before_output(self):
        self.prepare_audiobook()
        for field, value, message in (
            ("version", 999, "contract version is unsupported"),
            ("workflow_kind", "voiceover", "does not match this session workflow"),
            ("export_mode", "audio", "mode does not match its immutable export contract"),
        ):
            with self.subTest(field=field):
                payload = self.queued_payload()
                payload["export_contract"][field] = value
                self.assert_rejected_before_output(payload, message)

    def test_unpinned_single_durable_audiobook_assembly_remains_compatible(self):
        original = self.prepare_audiobook()
        with self.database.session() as session:
            artifact = session.scalar(
                select(Artifact)
                .where(
                    Artifact.session_id == self.session.id,
                    Artifact.role == "assembled_audio",
                    Artifact.state == "current",
                )
                .order_by(Artifact.created_at.desc())
            )
            self.assertIsNotNone(artifact)
            session.add(
                OutputAssembly(
                    session_id=self.session.id,
                    status="completed",
                    artifact_id=artifact.id,
                    settings_json={},
                )
            )
        payload = self.queued_payload()
        payload.pop("export_contract")
        result = self.handlers.export(payload, mock.Mock(), threading.Event())
        self.assertEqual(1, len(result["artifact_ids"]))
        _exported, output = self.artifacts.resolve(result["artifact_ids"][0])
        self.assertEqual(original.read_bytes(), output.read_bytes())

    def test_export_without_a_run_refuses_an_assembly_of_another_format(self):
        self.prepare_audiobook()
        with self.database.session() as session:
            artifact = session.scalar(
                select(Artifact).where(
                    Artifact.session_id == self.session.id,
                    Artifact.role == "assembled_audio",
                )
            )
            artifact.relative_path = artifact.relative_path.replace(
                "assembled.wav", "assembled.m4b"
            )
        payload = self.queued_payload()
        payload.pop("export_contract")
        payload["settings"]["format"] = "mp3"
        self.assert_rejected_before_output(
            payload,
            "This narration was assembled as M4B. Assemble it again to export it as MP3.",
        )
        payload["settings"]["format"] = "m4b"
        from pandrator.web.exports.export_inputs import resolve_export_inputs

        inputs = resolve_export_inputs(self.handlers, payload)
        self.assertEqual(1, len(inputs.assembled_audio_candidates))
        self.assertTrue(inputs.assembled_audio_candidates[0].relative_path.endswith(".m4b"))

    def test_unpinned_audiobook_export_rejects_ambiguous_assemblies(self):
        self.prepare_audiobook()
        second = self.session_dir / "assembled-second.wav"
        with wave.open(str(second), "wb") as audio:
            audio.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            audio.writeframes(b"\x01\x00" * 320)
        self.artifacts.register(
            second,
            kind="audio",
            role="assembled_audio",
            session_id=self.session.id,
        )
        payload = self.queued_payload()
        payload.pop("export_contract")
        self.assert_rejected_before_output(
            payload,
            "Multiple assembled audio versions are available",
        )

    def test_unpinned_export_uses_the_assembly_of_the_active_speech_plan(self):
        """A timing-only change is assembled again without a run; no run names it."""

        first = self.prepare_audiobook()
        second = self.session_dir / "assembled-current-takes.wav"
        with wave.open(str(second), "wb") as audio:
            audio.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            audio.writeframes(b"\x01\x00" * 320)
        current = self.artifacts.register(
            second,
            kind="audio",
            role="assembled_audio",
            session_id=self.session.id,
        )
        with self.database.session() as session:
            plan = GenerationPlan(session_id=self.session.id)
            session.add(plan)
            session.flush()
            revisions = []
            for number in (1, 2):
                revision = GenerationPlanRevision(
                    plan_id=plan.id,
                    revision_number=number,
                    settings_json={},
                    content_hash=f"assembly-revision-{number}",
                )
                session.add(revision)
                session.flush()
                revisions.append(revision.id)
            plan.active_revision_id = revisions[1]
            older = session.scalar(
                select(Artifact).where(
                    Artifact.session_id == self.session.id,
                    Artifact.role == "assembled_audio",
                    Artifact.id != current.id,
                )
            )
            for artifact_id in (older.id, current.id):
                session.add(
                    OutputAssembly(
                        session_id=self.session.id,
                        status="completed",
                        artifact_id=artifact_id,
                        settings_json={"plan_revision_id": revisions[1]},
                    )
                )
        payload = self.queued_payload()
        payload.pop("export_contract")
        # Two assemblies of the active plan are still a choice the caller makes.
        self.assert_rejected_before_output(
            payload,
            "Multiple assembled audio versions are available",
        )
        # An ordinary export plan keeps the exact current-assembly check even
        # when it names one of two active-plan siblings.
        self.assert_rejected_before_output(
            {**payload, "expected_assembly_artifact_id": current.id},
            "planned with is no longer current",
        )
        with self.database.session() as session:
            older_assembly = session.scalar(
                select(OutputAssembly).where(OutputAssembly.artifact_id == older.id)
            )
            older_assembly.settings_json = {"plan_revision_id": revisions[0]}
        # A plan that measured the older assembly must not render the one a
        # later timing edit made current while the export was queued.
        self.assert_rejected_before_output(
            {**payload, "expected_assembly_artifact_id": older.id},
            "planned with is no longer current",
        )
        result = self.handlers.export(
            {**payload, "expected_assembly_artifact_id": current.id},
            mock.Mock(),
            threading.Event(),
        )
        _exported, output = self.artifacts.resolve(result["artifact_ids"][0])
        self.assertEqual(second.read_bytes(), output.read_bytes())
        self.assertNotEqual(first.read_bytes(), output.read_bytes())
        # A refresh of outputs made its own assembly and asks for exactly that one.
        with self.database.session() as session:
            session.scalar(
                select(OutputAssembly).where(OutputAssembly.artifact_id == older.id)
            ).settings_json = {"plan_revision_id": revisions[1]}
        pin = {"branch_id": "branch", "translation_artifact_id": "translation"}
        for wanted, heard in ((older, first), (current, second)):
            result = self.handlers.export(
                {
                    **payload,
                    "expected_assembly_artifact_id": wanted.id,
                    "refresh_translation_pin": pin,
                },
                mock.Mock(),
                threading.Event(),
            )
            _exported, output = self.artifacts.resolve(result["artifact_ids"][0])
            self.assertEqual(heard.read_bytes(), output.read_bytes())

    def test_audiobook_exports_with_valid_contract_or_legacy_payload(self):
        original = self.prepare_audiobook()
        payload = self.queued_payload()
        for with_contract in (True, False):
            with self.subTest(with_contract=with_contract):
                if not with_contract:
                    payload.pop("export_contract")
                result = self.handlers.export(payload, mock.Mock(), threading.Event())
                self.assertEqual(1, len(result["artifact_ids"]))
                _exported, output = self.artifacts.resolve(result["artifact_ids"][0])
                self.assertEqual(original.read_bytes(), output.read_bytes())

    def add_plan_with_revisions(self, count=2):
        with self.database.session() as session:
            plan = GenerationPlan(session_id=self.session.id)
            session.add(plan)
            session.flush()
            ids = []
            for number in range(1, count + 1):
                revision = GenerationPlanRevision(
                    plan_id=plan.id,
                    revision_number=number,
                    settings_json={},
                    content_hash=f"describe-revision-{number}",
                )
                session.add(revision)
                session.flush()
                ids.append(revision.id)
            plan.active_revision_id = ids[-1]
        return ids

    def add_assembly(
        self,
        name,
        revision_id,
        *,
        minutes,
        run_number=None,
        store_revision=True,
        run_status="completed",
        recast=False,
        side=None,
        run_id=None,
    ):
        """An assembled audio artifact, its assembly and (optionally) its run.

        ``run_id`` puts the assembly on a run made earlier; ``recast`` makes a
        new run hold a recast audio version, and ``side`` stores which side of
        it the assembly was made from.
        """

        path = self.session_dir / f"{name}.wav"
        with wave.open(str(path), "wb") as audio:
            audio.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            audio.writeframes(minutes.to_bytes(2, "little", signed=True) * 320)
        artifact = self.artifacts.register(
            path, kind="audio", role="assembled_audio", session_id=self.session.id
        )
        moment = datetime(2026, 11, 21, 10, 0, tzinfo=UTC) + timedelta(minutes=minutes)
        with self.database.session() as session:
            if run_number is not None:
                run = GenerationRun(
                    session_id=self.session.id,
                    plan_revision_id=revision_id,
                    sequence_number=run_number,
                    status=run_status,
                    audio_version_json=({"version": 1, "kind": "recast"} if recast else None),
                )
                session.add(run)
                session.flush()
                run_id = run.id
            assembly = OutputAssembly(
                session_id=self.session.id,
                generation_run_id=run_id,
                status="completed",
                artifact_id=artifact.id,
                settings_json={
                    **({"plan_revision_id": revision_id} if store_revision else {}),
                    **({"audio_version_side": side} if side else {}),
                },
                created_at=moment,
            )
            session.add(assembly)
            session.flush()
            return artifact, assembly.id, run_id, path

    def new_audiobook_session(self, title):
        self.session = SessionService(self.database).create(title, workflow_kind="audiobook")
        self.session_dir = self.paths.sessions / self.session.storage_key
        self.session_dir.mkdir()

    def describe(self):
        with self.database.session() as session:
            return describe_export_audio(session, self.session.id)

    def unpinned_payload(self):
        payload = self.queued_payload()
        payload.pop("export_contract")
        return payload

    def test_export_audio_names_the_active_assembly_among_older_ones(self):
        for older_first in (True, False):
            with self.subTest(older_first=older_first):
                self.new_audiobook_session(f"Active among older {older_first}")
                revisions = self.add_plan_with_revisions()
                specs = [("older", revisions[0], 5, 1), ("active", revisions[1], 9, 2)]
                for name, revision, minutes, number in specs if older_first else reversed(specs):
                    made = self.add_assembly(name, revision, minutes=minutes, run_number=number)
                    if name == "active":
                        active = made
                description = self.describe()
                self.assertEqual("named", description["status"])
                self.assertEqual([], description["candidates"])
                version = description["version"]
                self.assertEqual(active[0].id, version["artifact_id"])
                self.assertEqual(active[1], version["assembly_id"])
                self.assertEqual(active[2], version["generation_run_id"])
                self.assertEqual(2, version["run_sequence_number"])
                self.assertEqual(revisions[1], version["plan_revision_id"])
                self.assertEqual(2, version["plan_revision_number"])
                self.assertTrue(version["active_revision"])
                # Stored times come back naive from SQLite; the field says UTC.
                self.assertEqual("2026-11-21T10:09:00+00:00", version["assembled_at"])
                result = self.handlers.export(
                    self.unpinned_payload(), mock.Mock(), threading.Event()
                )
                _exported, output = self.artifacts.resolve(result["artifact_ids"][0])
                self.assertEqual(active[3].read_bytes(), output.read_bytes())

    def test_export_audio_names_a_single_assembly_of_another_revision(self):
        self.new_audiobook_session("Single")
        revisions = self.add_plan_with_revisions()
        made = self.add_assembly("single", revisions[0], minutes=3)
        description = self.describe()
        self.assertEqual("named", description["status"])
        self.assertEqual(made[0].id, description["version"]["artifact_id"])
        self.assertFalse(description["version"]["active_revision"])
        self.assertEqual(1, description["version"]["plan_revision_number"])
        self.assertIsNone(description["version"]["generation_run_id"])
        self.assertIsNone(description["version"]["run_sequence_number"])

    def test_export_audio_lists_candidates_when_none_is_singled_out(self):
        for label, placements in (
            ("two on the active revision", ((1, 4), (1, 7))),
            ("two on others, none on the active one", ((0, 4), (0, 7))),
        ):
            with self.subTest(label):
                self.new_audiobook_session(label)
                revisions = self.add_plan_with_revisions(3 if placements[0][0] == 0 else 2)
                made = [
                    self.add_assembly(
                        f"candidate-{index}",
                        revisions[revision],
                        minutes=minutes,
                        run_number=index + 1,
                    )
                    for index, (revision, minutes) in enumerate(placements)
                ]
                description = self.describe()
                self.assertEqual("ambiguous", description["status"])
                self.assertIsNone(description["version"])
                self.assertEqual(
                    [made[1][0].id, made[0][0].id],
                    [item["artifact_id"] for item in description["candidates"]],
                )
                with self.assertRaises(ValueError) as refused:
                    self.handlers.export(self.unpinned_payload(), mock.Mock(), threading.Event())
                message = str(refused.exception)
                self.assertTrue(
                    message.startswith(
                        "Multiple assembled audio versions are available. Select a "
                        "completed audio version and export again."
                    )
                )
                for item in description["candidates"]:
                    self.assertIn(item["generation_run_id"], message)
                    self.assertIn(item["assembled_at"], message)
                    self.assertIn(f"run {item['run_sequence_number']} (", message)
                    self.assertIn(f"plan revision {item['plan_revision_number']}", message)
                self.assertLess(
                    message.index(made[1][2]),
                    message.index(made[0][2]),
                    "newest candidate first",
                )
                # Neither the description nor the refusal names a file or path.
                combined = str(description) + message
                self.assertNotIn(".wav", combined)
                self.assertNotIn(str(self.paths.sessions), combined)

    def test_refusal_lists_the_newest_candidates_and_counts_the_rest(self):
        candidates = [
            {
                "generation_run_id": f"run-{index}",
                "run_sequence_number": index,
                "assembled_at": f"2026-11-21T10:{index:02d}:00+00:00",
                "plan_revision_number": 1,
            }
            for index in range(MESSAGE_CANDIDATE_LIMIT + 2, 0, -1)
        ]
        message = ambiguous_versions_message(candidates)
        for item in candidates[:MESSAGE_CANDIDATE_LIMIT]:
            self.assertIn(f"({item['generation_run_id']})", message)
        for item in candidates[MESSAGE_CANDIDATE_LIMIT:]:
            self.assertNotIn(f"({item['generation_run_id']})", message)
        self.assertTrue(
            message.endswith("; and 2 more, which the export plan and the Output page list.")
        )
        self.assertNotIn("more", ambiguous_versions_message(candidates[:2]))

    def test_export_audio_reports_no_assembly(self):
        self.new_audiobook_session("Empty")
        self.assertEqual({"status": "none", "version": None, "candidates": []}, self.describe())

    def test_export_audio_names_legacy_audio_the_export_falls_back_to(self):
        # With no assembly, the audiobook export uses current audiobook_audio
        # (select_generated_audio); the description must not say "none".
        self.new_audiobook_session("Legacy audio")
        path = self.session_dir / "legacy.wav"
        with wave.open(str(path), "wb") as audio:
            audio.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            audio.writeframes(b"\x00\x00" * 320)
        legacy = self.artifacts.register(
            path, kind="audio", role="audiobook_audio", session_id=self.session.id
        )
        described = self.describe()
        self.assertEqual("named", described["status"])
        self.assertEqual(legacy.id, described["version"]["artifact_id"])
        self.assertIsNone(described["version"]["assembly_id"])
        self.assertIsNone(described["version"]["generation_run_id"])
        self.assertEqual([], described["candidates"])
        # A voiceover session's export falls back to dubbing_audio, not this.
        self.session = SessionService(self.database).create("Other kind", workflow_kind="voiceover")
        self.assertEqual("none", self.describe()["status"])

    def test_candidate_without_a_run_is_listed_as_no_run(self):
        self.new_audiobook_session("No run")
        revisions = self.add_plan_with_revisions()
        self.add_assembly("with-run", revisions[0], minutes=2, run_number=1)
        without_run, *_ = self.add_assembly("without-run", revisions[0], minutes=6)
        with self.assertRaises(ValueError) as refused:
            self.handlers.export(self.unpinned_payload(), mock.Mock(), threading.Event())
        # The artifact id is what removing a run-less candidate needs.
        self.assertRegex(
            str(refused.exception),
            rf"no run \(artifact {without_run.id}\), assembled .*plan revision 1",
        )

    def test_active_revision_follows_the_stored_revision_the_rule_counts(self):
        """A run on the active revision does not make an unstored assembly active."""

        self.new_audiobook_session("Unstored revision")
        revisions = self.add_plan_with_revisions()
        unstored = self.add_assembly(
            "unstored", revisions[1], minutes=8, run_number=2, store_revision=False
        )
        self.add_assembly("older", revisions[0], minutes=4, run_number=1)
        description = self.describe()
        # The rule counts only the stored revision, so nothing is singled out.
        self.assertEqual("ambiguous", description["status"])
        candidate = next(
            item for item in description["candidates"] if item["artifact_id"] == unstored[0].id
        )
        # The run still fills the revision it belongs to, but it is not "active".
        self.assertEqual(revisions[1], candidate["plan_revision_id"])
        self.assertEqual(2, candidate["plan_revision_number"])
        self.assertFalse(candidate["active_revision"])

    def finalize_regenerate_into(self, revision_id, output_run_id, *, run_number, declined=0):
        """Run a regenerate into another run and settle it as 0.16 does.

        ``finalize_generation_run`` writes the regenerate's result onto the
        output run too, so a later regenerate can leave that run ``partial``.
        """

        with self.database.session() as session:
            run = GenerationRun(
                session_id=self.session.id,
                plan_revision_id=revision_id,
                sequence_number=run_number,
                status="running",
                operation="regenerate",
                output_generation_run_id=output_run_id,
            )
            session.add(run)
            session.flush()
            run_id = run.id
        final_status, _incomplete = finalize_generation_run(
            self.database,
            run_id=run_id,
            output_run_id=output_run_id,
            plan_revision_id=revision_id,
            operation="regenerate",
            repair_requested=False,
            declined=declined,
        )
        return run_id, final_status

    def test_a_partial_run_with_a_current_assembly_is_named_but_not_exportable(self):
        """0.16: a later regenerate can leave the run an earlier one completed into partial."""

        self.new_audiobook_session("Partial output run")
        revisions = self.add_plan_with_revisions()
        made = self.add_assembly("output", revisions[1], minutes=5, run_number=3)
        first, first_status = self.finalize_regenerate_into(revisions[1], made[2], run_number=4)
        self.assertEqual("completed", first_status)
        version = self.describe()["version"]
        self.assertEqual(made[2], version["generation_run_id"])
        self.assertEqual("completed", version["run_status"])
        self.assertIs(True, version["run_exportable"])

        second, second_status = self.finalize_regenerate_into(
            revisions[1], made[2], run_number=5, declined=1
        )
        self.assertEqual("partial", second_status)
        description = self.describe()
        self.assertEqual("named", description["status"])
        version = description["version"]
        # The read names the output run, never a regenerate, and the earlier
        # regenerate stays completed while the run it wrote into is partial.
        self.assertEqual(made[2], version["generation_run_id"])
        with self.database.session() as session:
            self.assertEqual("completed", session.get(GenerationRun, first).status)
            self.assertEqual("partial", session.get(GenerationRun, second).status)
        self.assertEqual("partial", version["run_status"])
        self.assertIs(False, version["run_exportable"])
        self.assertIsNone(version["audio_version_side"])
        # Export still accepts a no-run export of that assembly; only a named
        # run is refused.
        result = self.handlers.export(self.unpinned_payload(), mock.Mock(), threading.Event())
        _exported, output = self.artifacts.resolve(result["artifact_ids"][0])
        self.assertEqual(made[3].read_bytes(), output.read_bytes())

    def test_a_completed_run_is_exportable(self):
        self.new_audiobook_session("Completed run")
        revisions = self.add_plan_with_revisions()
        self.add_assembly("done", revisions[1], minutes=5, run_number=1)
        version = self.describe()["version"]
        self.assertEqual("completed", version["run_status"])
        self.assertIs(True, version["run_exportable"])

    def test_an_assembly_without_a_run_has_null_run_fields(self):
        self.new_audiobook_session("No run fields")
        revisions = self.add_plan_with_revisions()
        self.add_assembly("no-run", revisions[1], minutes=5)
        version = self.describe()["version"]
        for key in ("run_status", "run_exportable", "audio_version_side"):
            self.assertIn(key, version)
            self.assertIsNone(version[key])

    def test_refusal_says_a_partial_candidate_cannot_be_chosen(self):
        self.new_audiobook_session("Partial candidate")
        revisions = self.add_plan_with_revisions(3)
        partial = self.add_assembly(
            "partial", revisions[0], minutes=4, run_number=1, run_status="partial"
        )
        done = self.add_assembly("done", revisions[0], minutes=7, run_number=2)
        canceled = self.add_assembly(
            "canceled", revisions[0], minutes=9, run_number=3, run_status="canceled"
        )
        description = self.describe()
        self.assertEqual("ambiguous", description["status"])
        flags = {
            item["generation_run_id"]: item["run_exportable"] for item in description["candidates"]
        }
        self.assertEqual({partial[2]: False, done[2]: True, canceled[2]: False}, flags)
        with self.assertRaises(ValueError) as refused:
            self.handlers.export(self.unpinned_payload(), mock.Mock(), threading.Event())
        message = str(refused.exception)
        self.assertTrue(
            message.startswith(
                "Multiple assembled audio versions are available. Select a "
                "completed audio version and export again."
            )
        )
        self.assertRegex(
            message,
            rf"run 1 \({partial[2]}\), partial, cannot be chosen until the run is completed, assembled",
        )
        self.assertRegex(message, rf"run 2 \({done[2]}\), assembled")
        # A canceled run can never complete, so it is not told to wait.
        self.assertRegex(
            message,
            rf"run 3 \({canceled[2]}\), canceled, cannot be chosen, assembled",
        )
        self.assertEqual(2, message.count("cannot be chosen"))
        self.assertEqual(1, message.count("until the run is completed"))

    def test_a_recast_runs_before_and_after_assemblies_are_told_apart(self):
        self.new_audiobook_session("Recast sides")
        revisions = self.add_plan_with_revisions()
        after = self.add_assembly(
            "after", revisions[1], minutes=9, run_number=2, recast=True, side="after"
        )
        before = self.add_assembly(
            "before",
            revisions[1],
            minutes=6,
            run_id=after[2],
            side="before",
        )
        description = self.describe()
        self.assertEqual("ambiguous", description["status"])
        sides = {
            item["artifact_id"]: item["audio_version_side"] for item in description["candidates"]
        }
        self.assertEqual({after[0].id: "after", before[0].id: "before"}, sides)
        for item in description["candidates"]:
            self.assertIs(True, item["run_exportable"])
        message = ambiguous_versions_message(description["candidates"])
        self.assertIn("before recast audio", message)
        self.assertIn("after recast audio", message)
        self.assertLess(message.index("after recast audio"), message.index("before recast audio"))
        self.assertNotIn("cannot be chosen", message)

    def test_revisions_that_share_blocks_name_the_active_revisions_assembly(self):
        from pandrator.web.jobs.jobs import JobQueue

        self.new_audiobook_session("Shared blocks")
        service = GenerationService(
            self.database, JobQueue(self.database), WorkspaceSettingsService(self.database)
        )
        created = service.create_plan(
            self.session.id,
            source_revision_id=None,
            segments=[{"text": f"Block {number} sentence."} for number in range(1, 4)],
        )
        older = created["active_revision_id"]
        with self.database.session() as session:
            first_block = session.scalar(
                select(GenerationSegment.id)
                .where(GenerationSegment.plan_revision_id == older)
                .order_by(GenerationSegment.ordinal)
            )
        with self.database.immediate_session() as session:
            result = service.revise_topology_in_session(
                session,
                self.session.id,
                older,
                {
                    "action": "split",
                    "segment_id": first_block,
                    "cursor": 2,
                    "text_layer": "display",
                },
            )
        newer = result["plan_revision_id"]
        with self.database.session() as session:
            self.assertEqual(
                newer,
                session.scalar(
                    select(GenerationPlan.active_revision_id).where(
                        GenerationPlan.session_id == self.session.id
                    )
                ),
            )
            shared = set(
                session.scalars(
                    select(generation_revision_blocks_table.c.block_id).where(
                        generation_revision_blocks_table.c.revision_id == older
                    )
                )
            ) & set(
                session.scalars(
                    select(generation_revision_blocks_table.c.block_id).where(
                        generation_revision_blocks_table.c.revision_id == newer
                    )
                )
            )
        # The derived revision carries blocks over rather than copying them.
        self.assertTrue(shared)
        self.add_assembly("older", older, minutes=4, run_number=1)
        active = self.add_assembly("active", newer, minutes=8, run_number=2, run_status="partial")
        description = self.describe()
        self.assertEqual("named", description["status"])
        version = description["version"]
        self.assertEqual(active[0].id, version["artifact_id"])
        self.assertEqual(newer, version["plan_revision_id"])
        self.assertTrue(version["active_revision"])
        self.assertEqual("partial", version["run_status"])
        self.assertIs(False, version["run_exportable"])

    def test_the_current_session_assembly_breaks_ties_by_id_like_the_description(self):
        from pandrator.web.workflow.workflow_plans import WorkflowExecutionPlanService

        self.new_audiobook_session("Tie")
        revisions = self.add_plan_with_revisions()
        made = self.add_assembly("tied", revisions[1], minutes=5)
        moment = datetime(2026, 11, 21, 10, 5, tzinfo=UTC)
        with self.database.session() as session:
            session.get(OutputAssembly, made[1]).created_at = moment
            # The higher id is stored first: on a tie SQLite hands back the
            # latest row, so a query that ignores ids returns the lower id.
            for assembly_id in ("ffffffff-high-id", "00000000-low-id"):
                session.add(
                    OutputAssembly(
                        id=assembly_id,
                        session_id=self.session.id,
                        status="completed",
                        artifact_id=made[0].id,
                        settings_json={"plan_revision_id": revisions[1]},
                        created_at=moment,
                    )
                )
        described = self.describe()["version"]["assembly_id"]
        statements = []

        def record(_connection, _cursor, statement, *_args):
            statements.append(statement)

        with self.database.session() as session:
            event.listen(session.get_bind(), "before_cursor_execute", record)
            try:
                chosen = WorkflowExecutionPlanService._current_session_assembly(
                    session, self.session.id
                )
            finally:
                event.remove(session.get_bind(), "before_cursor_execute", record)
            self.assertEqual("ffffffff-high-id", chosen.id)
        self.assertEqual(described, chosen.id)
        # SQLite happens to return the highest id on a tie; the ordering is
        # what keeps another database from choosing differently.
        ordered = [item for item in statements if "FROM output_assemblies" in item]
        self.assertTrue(ordered)
        for statement in ordered:
            self.assertRegex(
                " ".join(statement.split()),
                r"ORDER BY output_assemblies\.created_at DESC, output_assemblies\.id DESC",
            )

    def test_utc_iso_serves_naive_aware_and_missing_times(self):
        self.assertIsNone(utc_iso(None))
        self.assertEqual("2026-11-21T10:09:00+00:00", utc_iso(datetime(2026, 11, 21, 10, 9)))
        plus_two = timezone(timedelta(hours=2))
        self.assertEqual(
            "2026-11-21T10:09:00+00:00",
            utc_iso(datetime(2026, 11, 21, 12, 9, tzinfo=plus_two)),
        )
