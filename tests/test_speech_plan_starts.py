"""Both Generate buttons speak the same words and keeps takes with pronunciations."""

from __future__ import annotations

import tempfile
import unittest
from unittest.mock import patch

from pydub import AudioSegment
from sqlalchemy import select

from pandrator.web import models as m
from pandrator.web.api import create_app
from pandrator.web.auth import BootstrapTokenStore
from pandrator.web.jobs import Worker
from pandrator.web.pronunciations import PronunciationLibrary
from pandrator.web.speech_plan_audio_reuse import inherit_rebuilt_plan_audio


class SpeechPlanStartsTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        bootstrap = BootstrapTokenStore()
        app = create_app(
            data_root=self.temporary.name, testing=True, bootstrap_tokens=bootstrap
        )
        self.services = app.extensions["pandrator"]
        self.addCleanup(self.services["database"].dispose)
        self.client = app.test_client()
        token = bootstrap.issue()
        csrf = self.client.post(
            "/api/v1/auth/bootstrap", json={"token": token}
        ).get_json()
        self.headers = {"X-CSRF-Token": csrf["csrf_token"]}
        created = self.client.post(
            "/api/v1/sessions",
            json={"name": "Starts test", "workflow_kind": "audiobook"},
            headers=self.headers,
        )
        self.assertEqual(201, created.status_code, created.get_json())
        self.session_id = created.get_json()["id"]
        self.patch_settings("tts", {"service": "XTTS", "voice": "fixture"})
        self.patch_settings("text", {"llm_tts_optimization": False})
        self.patch_settings("audio", {"tts_service": "XTTS"})
        plan = self.client.post(
            f"/api/v1/sessions/{self.session_id}/generation-plan",
            json={"segments": [{"text": "Siobhan paid the bill.", "language": "en"}]},
            headers=self.headers,
        )
        self.assertEqual(201, plan.status_code, plan.get_json())
        self.revision_id = self.active_revision_id()
        self.counter = 0

    def patch_settings(self, section: str, value: dict) -> None:
        current = self.client.get(
            f"/api/v1/sessions/{self.session_id}/settings/{section}",
            headers=self.headers,
        ).get_json()
        response = self.client.patch(
            f"/api/v1/sessions/{self.session_id}/settings/{section}",
            json={"value": value},
            headers={**self.headers, "If-Match": f'"{current.get("revision", 0)}"'},
        )
        self.assertEqual(200, response.status_code, response.get_json())

    def active_revision_id(self) -> str:
        rows = self.client.get(
            f"/api/v1/sessions/{self.session_id}/generation-segments",
            headers=self.headers,
        ).get_json()
        return rows["active_plan_revision_id"]

    def start(self, *, with_revision: bool, via_admission: bool, run_override=None):
        payload = {"operation": "generate"}
        if with_revision:
            payload["speech_plan_revision_id"] = self.active_revision_id()
        if run_override is not None:
            payload["run_override"] = run_override
        route = (
            "generation-admissions" if via_admission else "generation-runs"
        )
        response = self.client.post(
            f"/api/v1/sessions/{self.session_id}/{route}",
            json=payload,
            headers={**self.headers, "Idempotency-Key": f"start-key-{self.counter:04d}"},
        )
        self.counter += 1
        self.assertEqual(202, response.status_code, response.get_json())
        return response.get_json()

    def drain_jobs(self) -> list[str]:
        handlers = self.services["workflow_handlers"]
        worker = Worker(self.services["jobs"], "starts-test-worker", handlers.handlers())
        spoken: list[str] = []
        with patch.object(
            handlers.tts_providers,
            "synthesize",
            side_effect=lambda text, *_a, **_k: spoken.append(text)
            or AudioSegment.silent(duration=25),
        ):
            while worker.run_once():
                pass
        return spoken

    def last_run(self) -> m.GenerationRun:
        with self.services["database"].session() as session:
            return session.scalar(
                select(m.GenerationRun)
                .where(m.GenerationRun.session_id == self.session_id)
                .order_by(m.GenerationRun.sequence_number.desc())
            )

    def test_both_routes_speak_the_same_words_for_plain_edited_and_reviewed_plans(self):
        entry = PronunciationLibrary(self.services["database"]).create(
            {
                "source_form": "Siobhan",
                "phonetic": "shivawn",
                "language": "und",
                "status": "reviewed",
            }
        )
        self.assertTrue(entry["id"])
        for state in ("plain", "edited", "reviewed"):
            with self.subTest(state=state):
                if state == "edited":
                    rows = self.client.get(
                        f"/api/v1/sessions/{self.session_id}/generation-segments",
                        headers=self.headers,
                    ).get_json()["items"]
                    block = rows[0]
                    edited = self.client.patch(
                        f"/api/v1/generation-segments/{block['id']}",
                        json={"text": "Siobhan paid the invoice."},
                        headers={**self.headers, "If-Match": f'"{block["revision"]}"'},
                    )
                    self.assertEqual(200, edited.status_code, edited.get_json())
                if state == "reviewed":
                    review = self.client.post(
                        f"/api/v1/sessions/{self.session_id}/generation-plan/review",
                        json={
                            "revision_id": self.active_revision_id(),
                            "content_signature": self.client.get(
                                f"/api/v1/sessions/{self.session_id}/generation-plan/status",
                                headers=self.headers,
                            ).get_json()["content_signature"],
                        },
                        headers={**self.headers, "Idempotency-Key": "review-key-0001"},
                    )
                    self.assertEqual(200, review.status_code, review.get_json())
                first = self.start(with_revision=True, via_admission=True)
                first_spoken = self.drain_jobs()
                first_snapshot = self.last_run().settings_snapshot_json
                second = self.start(with_revision=False, via_admission=False)
                second_spoken = self.drain_jobs()
                second_snapshot = self.last_run().settings_snapshot_json
                self.assertEqual(first_spoken, second_spoken, state)
                self.assertTrue(any("shivawn" in text for text in first_spoken), state)
                self.assertEqual(
                    bool(first_snapshot.get("speech_plan_frozen")),
                    bool(second_snapshot.get("speech_plan_frozen")),
                    state,
                )
                self.assertEqual(
                    state == "reviewed",
                    bool(first_snapshot.get("speech_plan_frozen")),
                    state,
                )
                self.assertNotEqual(first["id"], second["id"])

    def test_start_preview_reports_skipped_optimisation_for_reviewed_plan(self):
        self.patch_settings("text", {"llm_tts_optimization": True})
        status = self.client.get(
            f"/api/v1/sessions/{self.session_id}/generation-plan/status",
            headers=self.headers,
        ).get_json()
        review = self.client.post(
            f"/api/v1/sessions/{self.session_id}/generation-plan/review",
            json={
                "revision_id": self.active_revision_id(),
                "content_signature": status["content_signature"],
            },
            headers={**self.headers, "Idempotency-Key": "review-key-0002"},
        )
        self.assertEqual(200, review.status_code, review.get_json())
        preview = self.client.post(
            f"/api/v1/sessions/{self.session_id}/generation-runs/preview",
            json={"operation": "generate"},
            headers=self.headers,
        )
        self.assertEqual(200, preview.status_code, preview.get_json())
        skipped = preview.get_json()["optimization_skipped"]
        self.assertEqual("reviewed_speech_plan", skipped["code"])
        self.assertIn("reviewed", skipped["message"].lower())

    def _rebuilt_plan_reuse(self, *, text="Siobhan paid the bill.", snapshot=None):
        self.rebuild_count = getattr(self, "rebuild_count", 0) + 1
        with self.services["database"].session() as session:
            old_id = self.active_revision_id()
            broadcaster = self.services["workflow_handlers"]
            # Alternate the paragraph flag so every rebuild writes a fresh
            # block with the same words, forcing inheritance to judge the take.
            new_id, _ = broadcaster._store_generation_plan(
                self.session_id,
                [{
                    "text": text,
                    "language": "en",
                    "paragraph_break_after": self.rebuild_count % 2 == 1,
                }],
                settings={"service": "XTTS", "voice": "fixture"},
                force_new=True,
            )
            if snapshot is None:
                snapshot, _ = self.services["workspace_settings"].resolve_in_session(
                    session, self.session_id
                )
            return inherit_rebuilt_plan_audio(session, old_id, new_id, snapshot)

    def test_pronunciation_and_rebuilt_plan_keeps_the_take(self):
        PronunciationLibrary(self.services["database"]).create(
            {
                "source_form": "Siobhan",
                "phonetic": "shivawn",
                "language": "und",
                "status": "reviewed",
            }
        )
        self.start(with_revision=True, via_admission=True)
        spoken = self.drain_jobs()
        self.assertTrue(any("shivawn" in text for text in spoken))
        with self.services["database"].session() as session:
            take = session.scalar(select(m.AudioTake))
            self.assertIsNotNone(take)
            artifact = session.get(m.Artifact, take.artifact_id)
            self.assertEqual(
                "shivawn paid the bill.", artifact.metadata_json["synthesized_text"]
            )
            self.assertNotIn("pronunciation_entries", artifact.metadata_json)
        reuse = self._rebuilt_plan_reuse()
        self.assertEqual(1, reuse["reused_audio_count"])
        self.assertEqual({}, reuse["reason_counts"])

    def test_take_with_pronunciation_is_refused_when_respelling_changes(self):
        entry = PronunciationLibrary(self.services["database"]).create(
            {
                "source_form": "Siobhan",
                "phonetic": "shivawn",
                "language": "und",
                "status": "reviewed",
            }
        )
        self.start(with_revision=True, via_admission=True)
        self.drain_jobs()
        self.assertEqual(1, self._rebuilt_plan_reuse()["reused_audio_count"])

        library = PronunciationLibrary(self.services["database"])
        library.update(entry["id"], entry["revision"], {"phonetic": "shee-vawn"})
        reuse = self._rebuilt_plan_reuse()
        self.assertEqual(0, reuse["reused_audio_count"])
        self.assertEqual({"synthesized_text_changed": 1}, reuse["reason_counts"])

    def test_take_with_pronunciation_is_refused_when_setting_is_off(self):
        PronunciationLibrary(self.services["database"]).create(
            {
                "source_form": "Siobhan",
                "phonetic": "shivawn",
                "language": "und",
                "status": "reviewed",
            }
        )
        self.start(with_revision=True, via_admission=True)
        self.drain_jobs()
        self.patch_settings("text", {"apply_reviewed_pronunciations": False})
        reuse = self._rebuilt_plan_reuse()
        self.assertEqual(0, reuse["reused_audio_count"])
        self.assertEqual({"synthesized_text_changed": 1}, reuse["reason_counts"])

    def _speak_two_passages(self) -> list[str]:
        plan = self.client.post(
            f"/api/v1/sessions/{self.session_id}/generation-plan",
            json={"segments": [
                {"text": "Siobhan paid the bill.", "language": "en"},
                {"text": "The waiter thanked her.", "language": "en"},
            ]},
            headers=self.headers,
        )
        self.assertEqual(201, plan.status_code, plan.get_json())
        self.start(with_revision=True, via_admission=True)
        return self.drain_jobs()

    def _name(self, spoken: str = "shivawn", written: str = "Siobhan") -> dict:
        return PronunciationLibrary(self.services["database"]).create(
            {"source_form": written, "phonetic": spoken, "language": "und", "status": "reviewed"}
        )

    def _changed(self) -> dict:
        response = self.client.post(
            f"/api/v1/sessions/{self.session_id}/generation-runs/preview",
            json={"operation": "generate", "stale_only": True},
            headers=self.headers,
        )
        self.assertEqual(200, response.status_code, response.get_json())
        return response.get_json()

    def _reuse_reasons(self) -> list[str]:
        rows = self.client.get(
            f"/api/v1/sessions/{self.session_id}/generation-segments", headers=self.headers
        ).get_json()["items"]
        return [row["audio_reuse_reason"] for row in rows]

    def _speak_what_changed(self) -> list[str]:
        response = self.client.post(
            f"/api/v1/sessions/{self.session_id}/generation-admissions",
            json={"operation": "generate", "stale_only": True},
            headers={**self.headers, "Idempotency-Key": f"changed-key-{self.counter:04d}"},
        )
        self.counter += 1
        self.assertEqual(202, response.status_code, response.get_json())
        return self.drain_jobs()

    def test_a_pronunciation_offers_exactly_the_passages_with_the_word(self):
        self.assertEqual(
            ["Siobhan paid the bill.", "The waiter thanked her."], self._speak_two_passages()
        )
        self.assertEqual(0, self._changed()["generate_count"])

        entry = self._name()
        preview = self._changed()
        self.assertEqual(1, preview["generate_count"])
        self.assertEqual(1, preview["reasons"]["pronunciation_changed"])
        self.assertEqual(["pronunciation_changed", "reusable"], self._reuse_reasons())
        history = self.client.get(
            f"/api/v1/sessions/{self.session_id}/generation-plan/revisions", headers=self.headers
        ).get_json()
        active = next(item for item in history["items"] if item["is_active"])
        self.assertEqual(1, active["pronunciation_changed_segment_count"])
        self.assertEqual(0, active["identity_unknown_segment_count"])
        self.assertEqual(["shivawn paid the bill."], self._speak_what_changed())
        self.assertEqual(["reusable", "reusable"], self._reuse_reasons())

        library = PronunciationLibrary(self.services["database"])
        noted = library.update(entry["id"], entry["revision"], {"notes": "Irish"})
        self.assertEqual(0, self._changed()["generate_count"])
        library.update(entry["id"], noted["revision"], {"phonetic": "shee-vawn"})
        self.assertEqual(["sheevawn paid the bill."], self._speak_what_changed())

        self.patch_settings("text", {"apply_reviewed_pronunciations": False})
        self.assertEqual(["Siobhan paid the bill."], self._speak_what_changed())
        self.assertEqual(0, self._changed()["generate_count"])

    def test_recordings_from_before_the_marks_stay_current(self):
        from pandrator.web.pronunciation_marks import MARK_KEY

        self._speak_two_passages()
        with self.services["database"].immediate_session() as session:
            for artifact in session.scalars(select(m.Artifact)):
                metadata = dict(artifact.metadata_json or {})
                if metadata.pop(MARK_KEY, None) is not None:
                    artifact.metadata_json = metadata
        self._name()
        self.assertEqual(0, self._changed()["generate_count"])
        self.assertEqual(["reusable", "reusable"], self._reuse_reasons())

    def test_words_that_a_person_wrote_are_not_respelled(self):
        self._speak_two_passages()
        block = self.client.get(
            f"/api/v1/sessions/{self.session_id}/generation-segments", headers=self.headers
        ).get_json()["items"][0]
        edited = self.client.patch(
            f"/api/v1/generation-segments/{block['id']}",
            json={"optimized_text": "Siobhan has paid."},
            headers={**self.headers, "If-Match": f'"{block["revision"]}"'},
        )
        self.assertEqual(200, edited.status_code, edited.get_json())
        self.assertEqual(["Siobhan has paid."], self._speak_what_changed())
        self._name()
        self.assertEqual(0, self._changed()["generate_count"])

    def test_a_name_corrected_during_a_run_is_offered_after_it(self):
        self.start(with_revision=True, via_admission=True)
        handlers = self.services["workflow_handlers"]
        worker = Worker(self.services["jobs"], "starts-test-worker", handlers.handlers())
        spoken: list[str] = []

        def synthesize(text, *_args, **_kwargs):
            spoken.append(text)
            if len(spoken) == 1:
                self._name()
            return AudioSegment.silent(duration=25)

        with patch.object(handlers.tts_providers, "synthesize", side_effect=synthesize):
            while worker.run_once():
                pass
        self.assertEqual("completed", self.last_run().status)
        self.assertEqual(["Siobhan paid the bill."], spoken)
        self.assertEqual(1, self._changed()["reasons"]["pronunciation_changed"])

    def test_model_rewritten_take_is_not_reused_after_optimisation_is_off(self):
        from pandrator.web.tts_optimization import OptimizationUsage

        self.patch_settings("text", {"llm_tts_optimization": True})
        handlers = self.services["workflow_handlers"]
        fake_settings = {
            "llm_provider_configs": [],
            "llm_default_model": "local/test",
            "request_timeout_seconds": 30,
            "tts_optimization_model": "local/test",
        }

        def fake_optimize(*_args, **_kwargs):
            return ["Shivawn paid a bill."], OptimizationUsage()

        with (
            patch.object(
                handlers, "_with_database_llm_settings", return_value=fake_settings
            ),
            patch("pandrator.web.tts_optimization.optimize_texts", side_effect=fake_optimize),
        ):
            self.start(with_revision=True, via_admission=True)
            spoken = self.drain_jobs()
        self.assertEqual(["Shivawn paid a bill."], spoken)
        self.patch_settings("text", {"llm_tts_optimization": False})
        reuse = self._rebuilt_plan_reuse()
        self.assertEqual(0, reuse["reused_audio_count"])
        self.assertEqual({"synthesized_text_changed": 1}, reuse["reason_counts"])


def _dictionary_statements_for_reuse(block_count: int) -> tuple[int, int]:
    """Reuse takes for ``block_count`` blocks and count dictionary reads."""
    from sqlalchemy import event

    from pandrator.web import plan_blocks
    from pandrator.web.generation_audio_identity import (
        IDENTITY_KEY,
        identity_for_storage,
        plan_audio_identities,
    )

    temporary = tempfile.TemporaryDirectory()
    try:
        bootstrap = BootstrapTokenStore()
        app = create_app(
            data_root=temporary.name, testing=True, bootstrap_tokens=bootstrap
        )
        services = app.extensions["pandrator"]
        database = services["database"]
        try:
            library = PronunciationLibrary(database)
            for index in range(200):
                library.create(
                    {
                        "source_form": f"word{index:04d}",
                        "phonetic": "wurd a",
                        "language": "und",
                        "status": "reviewed",
                    }
                )
            client = app.test_client()
            csrf = client.post(
                "/api/v1/auth/bootstrap", json={"token": bootstrap.issue()}
            ).get_json()
            headers = {"X-CSRF-Token": csrf["csrf_token"]}
            session_id = client.post(
                "/api/v1/sessions",
                json={"name": f"Reuse {block_count}", "workflow_kind": "audiobook"},
                headers=headers,
            ).get_json()["id"]
            for section, value in (
                ("tts", {"service": "XTTS", "voice": "fixture"}),
                ("text", {"llm_tts_optimization": False}),
                ("audio", {"tts_service": "XTTS"}),
            ):
                current = client.get(
                    f"/api/v1/sessions/{session_id}/settings/{section}",
                    headers=headers,
                ).get_json()
                assert client.patch(
                    f"/api/v1/sessions/{session_id}/settings/{section}",
                    json={"value": value},
                    headers={**headers, "If-Match": f'"{current.get("revision", 0)}"'},
                ).status_code == 200
            handlers = services["workflow_handlers"]
            records = [
                {"text": f"word{index:04d} is here.", "language": "en"}
                for index in range(block_count)
            ]
            source_id, segment_ids = handlers._store_generation_plan(
                session_id, records, settings={"service": "XTTS", "voice": "fixture"}
            )
            audio_path = services["paths"].sessions / "reuse.wav"
            audio_path.parent.mkdir(parents=True, exist_ok=True)
            AudioSegment.silent(duration=25).export(audio_path, format="wav")
            with database.session() as session:
                record = session.get(m.SessionRecord, session_id)
                snapshot, _ = services["workspace_settings"].resolve_in_session(
                    session, session_id
                )
                identities = plan_audio_identities(session, source_id, snapshot)
                run = m.GenerationRun(
                    session_id=session_id,
                    plan_revision_id=source_id,
                    sequence_number=1,
                    operation="generate",
                    status="completed",
                    settings_snapshot_json=snapshot,
                    settings_hash="reuse-fixture",
                )
                session.add(run)
                session.flush()
                for segment_id, record in zip(segment_ids, records, strict=True):
                    plan_blocks.block_in_revision(session, source_id, segment_id).status = "completed"
                    metadata = {
                        "kind": "tts",
                        "source_text": record["text"],
                        "synthesized_text": "wurd a is here.",
                        IDENTITY_KEY: identity_for_storage(identities[segment_id]),
                    }
                    artifact = services["artifacts"].register_in_session(
                        session,
                        audio_path,
                        kind="audio",
                        role="generation_take",
                        session_id=session_id,
                        metadata=metadata,
                    )
                    session.add(
                        m.AudioTake(
                            generation_run_id=run.id,
                            generation_segment_id=segment_id,
                            artifact_id=artifact.id,
                            status="completed",
                            is_active=True,
                            settings_hash="reuse-fixture",
                        )
                    )
                session.flush()
                fresh_records = [
                    {
                        **records[index],
                        "paragraph_break_after": index % 2 == 0,
                    }
                    for index in range(block_count)
                ]
                target_id, _ = handlers._store_generation_plan(
                    session_id,
                    fresh_records,
                    settings={"service": "XTTS", "voice": "fixture"},
                    db_session=session,
                    force_new=True,
                )
                dictionary_reads: list[str] = []

                def before_cursor(_conn, _cursor, statement, *_args):
                    if "pronunciation_entries" in statement:
                        dictionary_reads.append(statement)

                event.listen(database.engine, "before_cursor_execute", before_cursor)
                try:
                    receipt = inherit_rebuilt_plan_audio(
                        session, source_id, target_id, snapshot
                    )
                finally:
                    event.remove(database.engine, "before_cursor_execute", before_cursor)
                return receipt["reused_audio_count"], len(dictionary_reads)
        finally:
            database.dispose()
    finally:
        temporary.cleanup()


class TakeReuseStatementTests(unittest.TestCase):
    def test_reuse_reads_the_dictionary_once_for_50_and_200_blocks(self):
        first_reused, first_reads = _dictionary_statements_for_reuse(50)
        second_reused, second_reads = _dictionary_statements_for_reuse(200)
        self.assertEqual(50, first_reused)
        self.assertEqual(200, second_reused)
        self.assertEqual(1, first_reads)
        self.assertEqual(first_reads, second_reads)


if __name__ == "__main__":
    unittest.main()
