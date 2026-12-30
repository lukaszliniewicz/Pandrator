"""Regression coverage for generation-audio identity and fail-closed reuse."""

import json
import tempfile
import threading
import unittest
import uuid
import wave
from contextlib import contextmanager
from datetime import timedelta
from unittest.mock import patch

from pydub import AudioSegment
from sqlalchemy import event, func, select

from pandrator.web.accounts.auth import BootstrapTokenStore
from pandrator.web.api import create_app
from pandrator.web.cast import plan_blocks
from pandrator.web.db.models import (
    Artifact,
    AudioTake,
    GenerationRun,
    GenerationSegment,
    Job,
    Voice,
    VoiceSample,
    generation_run_takes_table,
    utcnow,
)
from pandrator.web.plans.generation_audio_identity import (
    IDENTITY_KEY,
    AudioIdentityContext,
    identity_for_storage,
    plan_audio_identities,
)
from pandrator.web.projects.identity import initial_personal_workspace
from pandrator.web.providers.tts_providers import TtsBatchResult, TtsCapabilities
from tests.web_test_support import assemblies_of

# Vertex AI's native TTS limit, in UTF-8 bytes of input plus instructions. The
# route is configured in the run override below; nothing is sent anywhere.
VERTEX_ROUTE = {
    "id": "vertex_ai",
    "name": "vertex_ai",
    "provider": "vertex_ai",
    "api_key": "fixture-key",
    "vertex_project": "project/fixture",
    "vertex_location": "global",
    "default_model": "gemini-2.5-flash-preview-tts",
    "default_voice": "Kore",
}
VERTEX_MODEL = "gemini-2.5-flash-preview-tts"
# 14,999 bytes: accepted by the interface and frozen cleanly, because nothing
# compiles at the freeze, and refused only when the block itself is compiled.
OVERLONG_TEXT = " ".join(["word"] * 3000)

# Default TTS and audio settings from the 0.22 base tree (joined-0.22),
# including the retired TTS defaults that take hashes still cover.
_OLD_TTS_DEFAULTS = {
    "casting_enabled": False,
    "chatterbox_cfg_weight": 0.5,
    "chatterbox_exaggeration": 0.5,
    "chatterbox_min_p": 0.05,
    "chatterbox_norm_loudness": True,
    "chatterbox_repetition_penalty": 1.2,
    "chatterbox_temperature": 0.8,
    "chatterbox_top_k": 1000,
    "chatterbox_top_p": 0.95,
    "do_sample": True,
    "elevenlabs_voice_settings": {},
    "enable_text_splitting": True,
    "external_server_url": "",
    "fishs2_chunk_length": 200,
    "fishs2_latency": "balanced",
    "fishs2_max_new_tokens": None,
    "fishs2_min_tokens_before_end": None,
    "fishs2_n_threads": None,
    "fishs2_normalize": True,
    "fishs2_normalize_loudness": True,
    "fishs2_prosody_volume": 0,
    "fishs2_temperature": 0.7,
    "fishs2_top_k": None,
    "fishs2_top_p": 0.7,
    "fishs2_verbose": None,
    "generation_prompt": "",
    "gpt_cond_chunk_len": 4,
    "gpt_cond_len": 12,
    "kokoro_default_voices": {"en": "af_heart"},
    "language": "en",
    "length_penalty": 1.0,
    "max_attempts": 10,
    "max_ref_len": 12,
    "model": "",
    "num_beams": 1,
    "openai_audio_endpoint": "",
    "openai_audio_instructions": "",
    "overlap_wav_len": 1024,
    "performance_allow_vocalizations": False,
    "performance_context_after": 1,
    "performance_context_before": 2,
    "performance_context_max_chars": 4000,
    "performance_enabled": False,
    "repetition_penalty": 5.0,
    "retry_timeout_seconds": 900,
    "service": "audio_cpp",
    "silero_sample_rate": 48000,
    "silero_stress_mode": "auto",
    "sound_norm_refs": False,
    "speech_analysis_preferences": {},
    "speech_block_continuation_threshold_ms": 3000,
    "speech_block_early_repair_enabled": False,
    "speech_block_early_repair_min_advance_ms": 1000,
    "speech_block_early_repair_min_child_span_ms": 1000,
    "speech_block_early_repair_min_shortfall_ms": 1000,
    "speech_block_early_repair_min_shortfall_percent": 20,
    "speech_block_generation_mode": "passage",
    "speech_block_max_chars": 220,
    "speech_block_max_internal_gap_ms": 4000,
    "speech_block_merge_threshold": 1500,
    "speech_block_min_chars": 10,
    "speech_block_regroup_enabled": False,
    "speech_block_regroup_max_boundary_shift_ms": 500,
    "speech_block_regroup_max_gap_ms": 300,
    "speech_block_regroup_max_mismatch_ms": 500,
    "speech_block_regroup_max_mismatch_percent": 15,
    "speech_block_regroup_max_passages": 3,
    "speed": 1.0,
    "stream_chunk_size": 100,
    "temperature": 0.75,
    "top_k": 50,
    "top_p": 0.85,
    "tts_batch_size": 10,
    "tts_concurrent_requests": 1,
    "tts_context_mode": "off",
    "use_external_server": False,
    "voice": "",
    "voice_mode_version": 0,
    "voxcpm_cfg_value": 1.5,
    "voxcpm_denoise": False,
    "voxcpm_inference_timesteps": 15,
    "voxcpm_max_len": 4096,
    "voxcpm_min_len": 2,
    "voxcpm_normalize": False,
    "voxcpm_retry_badcase": True,
    "voxcpm_retry_badcase_max_times": 3,
    "voxcpm_retry_badcase_ratio_threshold": 6.0,
    "voxtral_chunk": False,
    "voxtral_chunk_silence_ms": 0,
    "voxtral_euler_steps": 8,
    "voxtral_level_audio": False,
    "voxtral_max_chunk_chars": 500,
    "voxtral_max_frames": 1024,
    "voxtral_strip_diacritics": False,
    "voxtral_strip_quotes": False,
    "xtts_send_do_sample": False,
    "xtts_send_enable_text_splitting": False,
    "xtts_send_gpt_cond_chunk_len": False,
    "xtts_send_gpt_cond_len": False,
    "xtts_send_length_penalty": False,
    "xtts_send_max_ref_len": False,
    "xtts_send_num_beams": False,
    "xtts_send_overlap_wav_len": False,
    "xtts_send_repetition_penalty": False,
    "xtts_send_sound_norm_refs": False,
    "xtts_send_stream_chunk_size": False,
    "xtts_send_temperature": False,
    "xtts_send_top_k": False,
    "xtts_send_top_p": False,
}
_OLD_AUDIO_DEFAULTS = {
    "audio_verification_mode": "off",
    "chapter_silence_ms": 3000,
    "chapter_title_silence_ms": 1750,
    "clause_silence_ms": 83,
    "fade_enabled": False,
    "fade_in_ms": 0,
    "fade_out_ms": 0,
    "in_segment_voice_change_silence_ms": 100,
    "paragraph_silence_ms": 700,
    "sentence_silence_ms": 250,
    "synchronization_delay_ms": 800,
    "synchronization_min_block_gap_ms": 100,
    "synchronization_sentence_gap_ms": 100,
    "synchronization_slowdown_enabled": True,
    "synchronization_speed": 1.15,
    "synchronization_trim_silence": True,
    "trailing_breath_removal_enabled": False,
    "voice_change_silence_ms": 0,
}


class GenerationAudioIdentityTests(unittest.TestCase):
    def test_retry_policy_changes_preserve_audio_compatibility(self):
        from pandrator.web.plans.generation_audio_identity import _material_settings

        tts = {"service": "Silero", "model": "v3_en", "voice": "en_0", "language": "en"}
        original = _material_settings({"tts": {**tts, "max_attempts": 5}})
        changed = _material_settings(
            {
                "tts": {
                    **tts,
                    "max_attempts": 10,
                    "retry_timeout_seconds": 600,
                }
            }
        )
        self.assertEqual(original, changed)

    def test_cast_pause_changes_preserve_raw_identity_and_new_policy_marker(self):
        from pandrator.web.cast.generation_controls import save_generation_controls
        from pandrator.web.plans.generation_audio_identity import _material_settings
        from pandrator.web.settings.settings_policy import stable_hash as _hash

        session_id, _, segment_ids = self._create_case([{"text": "First quiet line."}])
        with self.database.session() as session:
            save_generation_controls(
                session,
                session_id,
                expected_revision=0,
                characters=[],
                cast={"narrator": {"voice": "Kore"}},
            )
        identities = []
        for pause in (100, 300):
            snapshot = self._resolved(
                session_id,
                {
                    "tts": {
                        "service": "gemini",
                        "model": "gemini-2.5-flash-tts",
                        "voice": "Kore",
                        "casting_enabled": True,
                    },
                    "audio": {
                        "in_segment_voice_change_silence_ms": pause,
                        "voice_change_silence_ms": pause,
                        "paragraph_silence_ms": pause,
                    },
                },
            )
            with self.database.session() as session:
                identities.append(
                    AudioIdentityContext(session, snapshot).for_segment(
                        plan_blocks.block_by_id(session, segment_ids[0])
                    )
                )
        self.assertEqual(identities[0], identities[1])
        self.assertIn("performance_request_hash", identities[0])
        # Legacy cast hashes were lists with optional baked silence values.
        self.assertNotEqual(_hash([]), identities[0]["performance_request_hash"])
        self.assertEqual(
            _material_settings(
                {"tts": {"service": "Silero"}, "audio": {"in_segment_voice_change_silence_ms": 100}}
            ),
            _material_settings(
                {"tts": {"service": "Silero"}, "audio": {"in_segment_voice_change_silence_ms": 300}}
            ),
        )

    def test_transient_identity_copy_policy_preserves_frozen_and_unfrozen_identity_bytes(self):
        from copy import deepcopy

        from pandrator.web.cast.generation_controls import save_generation_controls
        from pandrator.web.plans.generation_performance_snapshot import (
            freeze_generation_performance_snapshot,
        )

        session_id, revision_id, segment_ids = self._create_case(
            [{"text": "First quiet line."}, {"text": "Second quiet line."}],
            name="identity-copy-policy",
        )
        with self.database.session() as session:
            save_generation_controls(
                session,
                session_id,
                expected_revision=0,
                characters=[],
                cast={"narrator": {"voice": "Kore"}},
            )
        snapshot = self._resolved(
            session_id,
            {
                "tts": {
                    "service": "gemini",
                    "model": "gemini-2.5-flash-tts",
                    "voice": "Kore",
                    "casting_enabled": True,
                },
                "audio": {"voice_change_silence_ms": 0},
            },
        )
        original = deepcopy(snapshot)
        with self.database.session() as session:
            segments = [plan_blocks.block_by_id(session, segment_id) for segment_id in segment_ids]
            frozen = deepcopy(snapshot)
            freeze_generation_performance_snapshot(session, revision_id, frozen)
            for source in (snapshot, frozen):
                before = deepcopy(source)
                ordinary = AudioIdentityContext(session, source)
                with patch.object(ordinary, "_copy_inspection_settings", side_effect=deepcopy):
                    expected = [ordinary.for_segment(segment) for segment in segments]
                optimized = AudioIdentityContext(session, source)
                actual = [optimized.for_segment(segment) for segment in segments]
                self.assertEqual(
                    json.dumps(expected, sort_keys=True), json.dumps(actual, sort_keys=True)
                )
                self.assertEqual(source, before)
        self.assertEqual(snapshot, original)

    def test_material_settings_memo_uses_complete_input_and_isolates_results(self):
        from pandrator.web.plans import generation_audio_identity

        context = object.__new__(AudioIdentityContext)
        context._service_config_cache = {}
        context._material_settings_cache = {}
        with patch.object(
            generation_audio_identity,
            "_material_settings",
            side_effect=lambda snapshot, _cache: {
                "provider": {"config": snapshot["tts"]["provider_configs"][0]["value"]}
            },
        ) as material:
            first_settings = {"provider_configs": [{"value": "one"}], "voice": "A"}
            first = context._memoized_material_settings(first_settings)
            first["provider"]["config"] = "mutated"
            self.assertEqual(
                context._memoized_material_settings(first_settings)["provider"]["config"],
                "one",
            )
            self.assertEqual(material.call_count, 1)
            context._memoized_material_settings(
                {"provider_configs": [{"value": "one"}], "voice": "B"}
            )
            context._memoized_material_settings(
                {"provider_configs": [{"value": "two"}], "voice": "A"}
            )
            self.assertEqual(material.call_count, 3)

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        bootstrap = BootstrapTokenStore()
        token = bootstrap.issue()
        self.app = create_app(
            data_root=self.temporary.name,
            testing=True,
            bootstrap_tokens=bootstrap,
        )
        self.client = self.app.test_client()
        self.headers = {
            "X-CSRF-Token": self.client.post(
                "/api/v1/auth/bootstrap", json={"token": token}
            ).get_json()["csrf_token"]
        }
        self.services = self.app.extensions["pandrator"]
        self.database = self.services["database"]
        self.generation = self.services["generation"]
        self.handlers = self.services["workflow_handlers"]
        self.addCleanup(self.database.dispose)

    def _create_case(self, segments=None, *, name="Audio identity"):
        created = self.client.post(
            "/api/v1/sessions",
            json={"name": f"{name} {uuid.uuid4().hex[:8]}", "workflow_kind": "audiobook"},
            headers=self.headers,
        )
        self.assertEqual(201, created.status_code, created.get_json())
        session_id = created.get_json()["id"]
        plan = self.generation.create_plan(
            session_id,
            source_revision_id=None,
            settings={},
            segments=segments
            or [
                {"text": "One"},
                {"text": "Two"},
                {"text": "Three"},
            ],
        )
        with self.database.session() as session:
            ids = list(
                session.scalars(
                    select(GenerationSegment.id)
                    .where(GenerationSegment.plan_revision_id == plan["active_revision_id"])
                    .order_by(GenerationSegment.ordinal)
                )
            )
        return session_id, plan["active_revision_id"], ids

    @staticmethod
    def _override(**tts):
        return {
            "tts": {
                "service": "openai",
                "model": "model-a",
                "voice": "voice-a",
                "language": "en",
                "temperature": 0.75,
                "speed": 1.0,
                "tts_batch_size": 1,
                **tts,
            }
        }

    def _resolved(self, session_id, override):
        snapshot, _ = self.services["workspace_settings"].resolve(session_id, run_override=override)
        return snapshot

    def _wave_path(self, label):
        directory = self.services["paths"].uploads / "generation-audio-identity"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{label}-{uuid.uuid4().hex}.wav"
        with wave.open(str(path), "wb") as output:
            output.setnchannels(1)
            output.setsampwidth(2)
            output.setframerate(16000)
            output.writeframes(b"\x00\x00" * 1600)
        return path

    def _seed_takes(
        self,
        session_id,
        segment_ids,
        override,
        *,
        include_identity=True,
    ):
        snapshot = self._resolved(session_id, override)
        with self.database.session() as session:
            context = AudioIdentityContext(session, snapshot)
            expected = {
                segment.id: context.for_segment(segment)
                for segment in session.scalars(
                    select(GenerationSegment).where(GenerationSegment.id.in_(segment_ids))
                )
            }
        take_ids = {}
        for segment_id in segment_ids:
            metadata = {IDENTITY_KEY: expected[segment_id]} if include_identity else {}
            artifact = self.services["artifacts"].register(
                self._wave_path(segment_id),
                kind="audio",
                role="generation_take",
                session_id=session_id,
                metadata=metadata,
            )
            with self.database.session() as session:
                segment = plan_blocks.block_by_id(session, segment_id)
                segment.status = "completed"
                take = AudioTake(
                    generation_segment_id=segment_id,
                    artifact_id=artifact.id,
                    status="completed",
                    is_active=True,
                    duration_ms=100,
                )
                session.add(take)
                session.flush()
                take_ids[segment_id] = take.id
        return take_ids

    def _start_stale(self, session_id, override):
        return self.generation.start(
            session_id,
            run_override=override,
            stale_only=True,
        )

    def _listed_takes(self, run_id):
        """The takes this run keeps, by block."""
        with self.database.session() as session:
            return dict(
                session.execute(
                    select(
                        generation_run_takes_table.c.block_id,
                        generation_run_takes_table.c.take_id,
                    ).where(generation_run_takes_table.c.run_id == run_id)
                ).all()
            )

    def _job_segment_ids(self, job_id):
        with self.database.session() as session:
            return session.get(Job, job_id).payload_json["segment_ids"]

    def test_completed_take_is_kept_while_missing_block_is_requested(self):
        session_id, _revision_id, segment_ids = self._create_case()
        take_ids = self._seed_takes(session_id, segment_ids[:1], self._override())

        result = self._start_stale(session_id, self._override())

        self.assertEqual(segment_ids[1:], self._job_segment_ids(result["job_id"]))
        # The run keeps the completed take without copying it: it lists it.
        self.assertEqual(
            {segment_ids[0]: take_ids[segment_ids[0]]},
            self._listed_takes(result["id"]),
        )
        with self.database.session() as session:
            self.assertEqual(
                0,
                session.scalar(
                    select(func.count())
                    .select_from(AudioTake)
                    .where(AudioTake.generation_run_id == result["id"])
                ),
            )

    def test_voice_change_makes_all_completed_takes_stale(self):
        session_id, _revision_id, segment_ids = self._create_case()
        self._seed_takes(session_id, segment_ids, self._override())

        changed = self._override(voice="voice-b")
        result = self._start_stale(session_id, changed)

        self.assertCountEqual(segment_ids, self._job_segment_ids(result["job_id"]))
        with self.database.session() as session:
            self.assertEqual(
                0,
                session.scalar(
                    select(AudioTake.id).where(AudioTake.generation_run_id == result["id"]).limit(1)
                )
                is not None,
            )

    def test_audio_setting_changes_request_every_affected_completed_block(self):
        for label, changed in (
            ("model", {"model": "model-b"}),
            ("temperature", {"temperature": 0.9}),
            ("speed", {"speed": 1.2}),
        ):
            with self.subTest(label=label):
                session_id, _revision_id, segment_ids = self._create_case(name=label)
                base = self._override()
                self._seed_takes(session_id, segment_ids, base)
                result = self._start_stale(session_id, self._override(**changed))
                self.assertCountEqual(segment_ids, self._job_segment_ids(result["job_id"]))

    def test_language_change_only_stales_blocks_following_session_language(self):
        session_id, _revision_id, segment_ids = self._create_case(
            [
                {"text": "Inherited language"},
                {"text": "Explicit English", "language": "en"},
                {"text": "Explicit Polish", "language": "pl"},
            ]
        )
        base = self._override(language="en")
        self._seed_takes(session_id, segment_ids, base)

        result = self._start_stale(session_id, self._override(language="pl"))

        self.assertEqual([segment_ids[0]], self._job_segment_ids(result["job_id"]))
        self.assertEqual({segment_ids[1], segment_ids[2]}, set(self._listed_takes(result["id"])))

    def test_per_segment_voice_override_keeps_effective_voice_reusable(self):
        session_id, _revision_id, segment_ids = self._create_case(
            [
                {"text": "Pinned voice", "voice": "fixed-voice"},
                {"text": "Missing"},
            ]
        )
        self._seed_takes(
            session_id, segment_ids[:1], self._override(voice="voice-a", voice_mode_version=0)
        )

        result = self._start_stale(
            session_id, self._override(voice="voice-b", voice_mode_version=0)
        )

        self.assertEqual([segment_ids[1]], self._job_segment_ids(result["job_id"]))
        self.assertEqual({segment_ids[0]}, set(self._listed_takes(result["id"])))

    def test_strict_single_identity_ignores_stored_and_alternate_voice_assignments(self):
        session_id, revision_id, _ids = self._create_case()
        snapshot = self._resolved(
            session_id, self._override(voice_mode_version=1, casting_enabled=False)
        )
        snapshot["selected_segment_override"] = {
            "tts": {"voice": "ignored-alternate", "casting_enabled": True}
        }
        with self.database.session() as session:
            context = AudioIdentityContext(session, snapshot)
            plain = GenerationSegment(
                id="plain", plan_revision_id=revision_id, ordinal=0, text="Hello"
            )
            assigned = GenerationSegment(
                id="assigned",
                plan_revision_id=revision_id,
                ordinal=1,
                text="Hello",
                voice="ignored-block",
                voice_id="ignored-managed",
            )
            with patch(
                "pandrator.web.cast.generation_cast_runtime.resolve_binding",
                side_effect=AssertionError("Inactive binding was resolved"),
            ):
                expected = context.for_segment(plain)
                actual = context.for_segment(assigned)
            self.assertEqual(expected, actual)
            self.assertNotIn("performance_error", actual)

    def test_analysis_preferences_do_not_invalidate_recorded_audio(self):
        from pandrator.web.plans.generation_audio_identity import _material_settings

        first = self._override(
            voice_mode_version=1,
            speech_analysis_preferences={"speakers": {"instructions": "First draft"}},
        )
        second = self._override(
            voice_mode_version=1,
            speech_analysis_preferences={"speakers": {"instructions": "Different guidance"}},
        )
        self.assertEqual(_material_settings(first), _material_settings(second))

    def test_topology_split_regenerates_children_and_reuses_untouched_block(self):
        session_id, revision_id, segment_ids = self._create_case(
            [{"text": "Split this block"}, {"text": "Untouched"}]
        )
        self._seed_takes(session_id, segment_ids, self._override())
        response = self.client.post(
            f"/api/v1/sessions/{session_id}/generation-plan/topology/batch",
            json={
                "expected_revision_id": revision_id,
                "operations": [
                    {
                        "action": "split",
                        "segment_id": segment_ids[0],
                        "boundary": {"after_text": "Split"},
                    }
                ],
            },
            headers={
                **self.headers,
                "If-Match": f'"{revision_id}"',
                "Idempotency-Key": uuid.uuid4().hex,
            },
        )
        self.assertEqual(201, response.status_code, response.get_json())
        split = response.get_json()
        children = split["lineage"][segment_ids[0]]
        untouched_id = split["lineage"][segment_ids[1]][0]

        result = self._start_stale(session_id, self._override())

        self.assertCountEqual(children, self._job_segment_ids(result["job_id"]))
        # The untouched block is kept as the block it is, with its own take.
        self.assertEqual({untouched_id}, set(self._listed_takes(result["id"])))

    def test_replaced_managed_voice_sample_hash_prevents_reuse(self):
        session_id, _revision_id, segment_ids = self._create_case(
            [{"text": "Voice sample", "voice": "Display voice"}]
        )
        sample_one_path = self._wave_path("voice-sample-one")
        sample_one = self.services["artifacts"].register(
            sample_one_path,
            kind="audio",
            role="voice_sample",
            session_id=session_id,
        )
        assert sample_one.workspace_id is not None
        with self.database.session() as session:
            voice = Voice(
                workspace_id=sample_one.workspace_id,
                name="Display voice",
                metadata_json={
                    "providers": {"openai": {"voice_id": "provider-voice", "status": "ready"}}
                },
            )
            session.add(voice)
            session.flush()
            sample = VoiceSample(
                workspace_id=voice.workspace_id,
                voice_id=voice.id,
                artifact_id=sample_one.id,
                transcript="sample",
                transcript_reviewed=True,
            )
            session.add(sample)
            segment = plan_blocks.block_by_id(session, segment_ids[0])
            segment.voice_id = voice.id
        base = self._override(voice="Display voice")
        self._seed_takes(session_id, segment_ids, base)
        sample_two = self.services["artifacts"].register(
            self._wave_path("voice-sample-two"),
            kind="audio",
            role="voice_sample_replacement",
            session_id=session_id,
        )
        with self.database.session() as session:
            sample = session.scalar(select(VoiceSample).where(VoiceSample.voice_id == voice.id))
            sample.artifact_id = sample_two.id

        result = self._start_stale(session_id, base)

        self.assertEqual(segment_ids, self._job_segment_ids(result["job_id"]))

    def test_linked_voice_reuse_follows_only_the_effective_reference(self):
        session_id, _revision_id, segment_ids = self._create_case()
        samples = []
        with self.database.session() as session:
            voice = Voice(
                workspace_id=initial_personal_workspace(session).id,
                name="Linked voice",
                metadata_json={
                    "providers": {
                        "audio_cpp": {
                            "resource_kind": "linked_reference",
                            "status": "ready",
                            "voice_id": "linked-voice",
                        }
                    }
                },
            )
            session.add(voice)
            session.flush()
            voice_id = voice.id
            voice_workspace_id = voice.workspace_id
        for index in range(2):
            artifact = self.services["artifacts"].register(
                self._wave_path(f"sample-{index}"),
                kind="audio",
                role=f"voice_sample_{index}",
                session_id=session_id,
            )
            with self.database.session() as session:
                assert artifact.workspace_id == voice_workspace_id
                sample = VoiceSample(
                    workspace_id=voice_workspace_id,
                    voice_id=voice_id,
                    artifact_id=artifact.id,
                    created_at=utcnow() - timedelta(days=1 - index),
                )
                session.add(sample)
                session.flush()
                samples.append(sample.id)
        override = self._override(
            service="audio_cpp", model="qwen3_tts_1_7b_base_q8_0", voice="linked-voice"
        )
        self._seed_takes(session_id, segment_ids[:1], override)
        snapshot = self._resolved(session_id, override)
        before = self.handlers.voice_references.prepare_audio_cpp(snapshot["tts"])
        # Editing an unused older reference must not discard current audio.
        with self.database.session() as session:
            old = session.get(VoiceSample, samples[0])
            old.transcript = "Unused replacement transcript"
            old.transcript_reviewed = True
            artifact = session.get(Artifact, old.artifact_id)
            artifact.content_hash = "different-unused-sample-hash"
        prepared = self.generation.prepare_start(session_id, run_override=override, stale_only=True)
        try:
            self.assertEqual(segment_ids[1:], prepared["requested_segment_ids"])
            after = self.handlers.voice_references.prepare_audio_cpp(snapshot["tts"])
            self.assertEqual(before["audio_cpp_voice_ref_hash"], after["audio_cpp_voice_ref_hash"])
        finally:
            self.generation.cleanup_prepared_start(prepared)
        # A queued run retains its admitted reference. Later library edits
        # change current compatibility while its frozen identities stay stable.
        queued = self._start_stale(session_id, override)
        with self.database.session() as session:
            newest = session.get(VoiceSample, samples[1])
            newest.transcript = "A changed reviewed reference"
            newest.transcript_reviewed = True
        live_snapshot = self._resolved(session_id, override)
        with self.database.session() as session:
            run = session.get_one(GenerationRun, queued["id"])
            frozen = run.settings_snapshot_json
            self.assertIsNotNone(frozen["tts"]["_project_speech_input"])
            frozen_identities = plan_audio_identities(session, run.plan_revision_id, frozen)
            stored = frozen["generation_audio_identities"]
            # A stale-only run stores the identities of the blocks it renders,
            # from the same frozen snapshot.
            self.assertEqual(
                {segment_id: frozen_identities[segment_id] for segment_id in stored},
                stored,
            )
            live_identities = plan_audio_identities(session, run.plan_revision_id, live_snapshot)
            for segment_id in segment_ids:
                self.assertNotEqual(
                    frozen_identities[segment_id]["source_voice_reference_hash"],
                    live_identities[segment_id]["voice_reference_hash"],
                )

    def test_output_settings_do_not_change_reuse(self):
        session_id, _revision_id, segment_ids = self._create_case()
        override = self._override()
        self._seed_takes(session_id, segment_ids[:1], override)
        changed = {
            **override,
            "output": {"format": "mp3", "mix_voice_gain_db": -5},
            "audio": {"sentence_silence_ms": 500, "synchronization_delay_ms": 1200},
        }
        prepared = self.generation.prepare_start(session_id, run_override=changed, stale_only=True)
        self.assertEqual(segment_ids[1:], prepared["requested_segment_ids"])

    def test_trim_silence_setting_stays_out_of_the_take_identity(self):
        from pandrator.web.plans.generation_audio_identity import _material_settings

        session_id, _revision_id, _segment_ids = self._create_case()
        snapshot = self._resolved(session_id, self._override())
        self.assertIs(True, snapshot["audio"]["synchronization_trim_silence"])
        flipped = {
            **snapshot,
            "audio": {**snapshot["audio"], "synchronization_trim_silence": False},
        }

        # Assembly-time trimming must not invalidate existing takes: the key is
        # a built-in audio default, so it stays out of the material settings.
        self.assertEqual(_material_settings(snapshot), _material_settings(flipped))

    def test_legacy_take_identity_is_playable_but_not_reused(self):
        session_id, _revision_id, segment_ids = self._create_case()
        self._seed_takes(
            session_id,
            segment_ids,
            self._override(),
            include_identity=False,
        )

        result = self._start_stale(session_id, self._override())

        self.assertCountEqual(segment_ids, self._job_segment_ids(result["job_id"]))
        with self.database.session() as session:
            self.assertEqual(
                0,
                session.scalar(
                    select(AudioTake.id).where(AudioTake.generation_run_id == result["id"]).limit(1)
                )
                is not None,
            )

    def test_history_reports_audio_identity_staleness_without_new_plan_revision(self):
        session_id, revision_id, segment_ids = self._create_case()
        self._seed_takes(session_id, segment_ids, {})
        current = self.client.get(
            f"/api/v1/sessions/{session_id}/settings/tts",
            headers=self.headers,
        ).get_json()
        changed = self.client.put(
            f"/api/v1/sessions/{session_id}/settings/tts",
            json={"value": {**current["effective"], "model": "model-b"}},
            headers={**self.headers, "If-Match": f'"{current["revision"]}"'},
        )
        self.assertEqual(200, changed.status_code, changed.get_json())

        history = self.client.get(
            f"/api/v1/sessions/{session_id}/generation-plan/revisions",
            headers=self.headers,
        ).get_json()
        item = history["items"][0]
        self.assertEqual(revision_id, history["active_revision_id"])
        self.assertEqual(0, item["reusable_segment_count"])
        self.assertEqual(len(segment_ids), item["stale_segment_count"])
        self.assertEqual(len(segment_ids), item["audio_settings_stale_segment_count"])
        self.assertEqual(0, item["audio_identity_unknown_segment_count"])

    def test_ordinary_workflow_generation_persists_identity_in_each_take(self):
        session_id, _revision_id, segment_ids = self._create_case()
        prepared_path = self.services["paths"].uploads / "ordinary-prepared.json"
        prepared_path.write_text(
            json.dumps([{"text": "One"}, {"text": "Two"}, {"text": "Three"}]),
            encoding="utf-8",
        )
        source = self.services["artifacts"].register(
            prepared_path,
            kind="json",
            role="prepared_text",
            session_id=session_id,
        )
        settings = self._override()["tts"]
        calls = []

        def synthesize(text, _settings, **_kwargs):
            calls.append(text)
            return AudioSegment.silent(duration=20)

        capabilities = TtsCapabilities(batch_synthesis=False, streaming_batch=False)
        with (
            patch.object(
                self.handlers.tts_providers,
                "synthesize",
                side_effect=synthesize,
            ),
            patch.object(
                self.handlers.tts_providers,
                "synthesis_capabilities",
                return_value=capabilities,
            ),
        ):
            result = self.handlers._run_reviewable_generation(
                {
                    "session_id": session_id,
                    "source_artifact_id": source.id,
                    "settings": settings,
                },
                lambda *_: None,
                threading.Event(),
                resolved_snapshot=self._resolved(session_id, self._override()),
            )

        self.assertEqual("completed", result["status"])
        self.assertEqual(["One", "Two", "Three"], calls)
        with self.database.session() as session:
            run = session.get(GenerationRun, result["generation_run_id"])
            expected = run.settings_snapshot_json["generation_audio_identities"]
            takes = list(
                session.scalars(
                    select(AudioTake).where(
                        AudioTake.generation_run_id == result["generation_run_id"]
                    )
                )
            )
            self.assertEqual(set(segment_ids), {take.generation_segment_id for take in takes})
            for take in takes:
                artifact = session.get(Artifact, take.artifact_id)
                # The frozen run keeps the legacy hashes; stamped takes do not.
                self.assertIn(
                    "legacy_settings_hashes",
                    expected[take.generation_segment_id],
                )
                self.assertEqual(
                    identity_for_storage(expected[take.generation_segment_id]),
                    artifact.metadata_json[IDENTITY_KEY],
                )

        with self.assertRaisesRegex(ValueError, "no missing or stale"):
            self.generation.prepare_start(
                session_id, run_override=self._override(), stale_only=True
            )
        changed = self.generation.prepare_start(
            session_id, run_override=self._override(voice="voice-b"), stale_only=True
        )
        self.assertCountEqual(segment_ids, changed["requested_segment_ids"])

    def test_retired_defaults_keep_take_settings_hashes(self):
        from pandrator.web.plans.generation_audio_identity import (
            _material_settings,
            settings_source_material_diff,
        )
        from pandrator.web.settings.settings_policy import stable_hash

        retired = {
            "use_external_server": True,
            "external_server_url": "http://127.0.0.1:9/v1",
            "fishs2_chunk_length": 240,
            "fishs2_latency": "normal",
            "fishs2_normalize": False,
            "fishs2_prosody_volume": 4.5,
            "fishs2_normalize_loudness": False,
            "kokoro_default_voices": {"en": "bf_alice"},
        }
        retired_keys = set(retired)

        def identity_hash(snapshot):
            material = _material_settings(snapshot)
            return stable_hash({"tts": material, "rvc": snapshot.get("rvc") or {}})

        old_default = {
            "tts": {
                **_OLD_TTS_DEFAULTS,
                "service": "kokoro",
                "voice": "af_heart",
            },
            "audio": dict(_OLD_AUDIO_DEFAULTS),
            "rvc": {},
        }
        new_default = {
            **old_default,
            "tts": {
                key: value for key, value in old_default["tts"].items() if key not in retired_keys
            },
        }
        # Literal hashes computed with the 0.22 base tree (joined-0.22)
        # before the retired TTS defaults were removed.
        default_hash = "424d8962c5106929411492b53c40c9d2b15723c1d53b340166fc53341eedd186"
        changed_hash = "85375a77d888de1bce5fdf87108b3f52a45f581e1f88733efb575c10b7f6c665"
        audio_cpp_hash = "ce1c9acd4e6a28cd590edf857f08d814e737e341bbb9695fe1cf6ca885af276a"
        self.assertEqual(default_hash, identity_hash(old_default))
        self.assertEqual(default_hash, identity_hash(new_default))

        changed = {
            **old_default,
            "tts": {**old_default["tts"], **retired},
        }
        self.assertEqual(changed_hash, identity_hash(changed))

        model = "qwen3_tts_1_7b_base_q8_0"
        audio_cpp = {
            "tts": {
                **_OLD_TTS_DEFAULTS,
                "service": "audio_cpp",
                "model": model,
                "voice": "af_heart",
                "audio_cpp_model_settings": {
                    model: {"temperature": 0.8},
                    "voxcpm2_q8_0": {"temperature": 0.1},
                },
                "audio_cpp_temperature": 0.2,
                "audio_cpp_options": {"top_p": 0.1},
                "speed": 1.4,
            },
            "audio": dict(_OLD_AUDIO_DEFAULTS),
            "rvc": {},
        }
        self.assertEqual(audio_cpp_hash, identity_hash(audio_cpp))

        flat = {
            **new_default,
            "tts": {
                **new_default["tts"],
                "llm_processing_enabled": True,
                "llm_multi_stage": True,
                "combined_prompt": "An old prompt.",
                "first_prompt": "An old first prompt.",
                "second_prompt": "An old second prompt.",
                "third_prompt": "An old third prompt.",
                "mix_audio_bitrate": "320k",
                "web_research_source_chars": 4321,
                "boundary_correction_enabled": True,
            },
        }
        self.assertEqual(default_hash, identity_hash(flat))

        diff = settings_source_material_diff(
            {
                **new_default["tts"],
                **retired,
                "generation_prompt": "Different delivery.",
            },
            new_default["tts"],
        )
        self.assertEqual(
            {
                "generation_prompt": {
                    "run": "Different delivery.",
                    "current": "",
                }
            },
            diff,
        )

    def test_resolved_stored_retired_tts_values_reach_material_settings(self):
        from pandrator.web.plans.generation_audio_identity import _material_settings

        session_id, _revision_id, _segment_ids = self._create_case(name="Retired TTS values")
        retired = {
            "use_external_server": True,
            "external_server_url": "http://127.0.0.1:9/v1",
            "fishs2_chunk_length": 240,
            "fishs2_latency": "normal",
            "fishs2_normalize": False,
            "fishs2_prosody_volume": 4.5,
            "fishs2_normalize_loudness": False,
            "kokoro_default_voices": {"en": "bf_alice"},
        }
        self._persist_tts(
            session_id,
            {"service": "kokoro", "voice": "af_heart", **retired},
        )
        snapshot = self._resolved(session_id, None)
        material = _material_settings(snapshot)
        for key, value in retired.items():
            self.assertEqual(value, snapshot["tts"][key])
            self.assertEqual(value, material[key])

    def test_take_with_the_literal_old_audio_identity_is_reusable(self):
        from pandrator.web.plans.generation_audio_identity import IDENTITY_KEY

        session_id, _revision_id, segment_ids = self._create_case(
            [{"text": "One"}, {"text": "Two"}],
            name="Old audio identity",
        )
        model = "qwen3_tts_1_7b_base_q8_0"
        override = {
            "tts": {
                "service": "audio_cpp",
                "model": model,
                "voice": "af_heart",
                "audio_cpp_model_settings": {model: {"temperature": 0.8}},
                "audio_cpp_temperature": 0.2,
                "audio_cpp_options": {"top_p": 0.1},
                "speed": 1.4,
            }
        }
        old_hash = "ce1c9acd4e6a28cd590edf857f08d814e737e341bbb9695fe1cf6ca885af276a"
        snapshot = self._resolved(session_id, override)
        with self.database.session() as session:
            context = AudioIdentityContext(session, snapshot)
            expected = context.for_segment(plan_blocks.block_by_id(session, segment_ids[0]))
            self.assertEqual(old_hash, expected["settings_hash"])
        seeded = self._seed_takes(session_id, segment_ids[:1], override)
        with self.database.session() as session:
            take = session.get(AudioTake, seeded[segment_ids[0]])
            artifact = session.get(Artifact, take.artifact_id)
            metadata = dict(artifact.metadata_json or {})
            identity = dict(metadata[IDENTITY_KEY])
            identity["settings_hash"] = old_hash
            metadata[IDENTITY_KEY] = identity
            artifact.metadata_json = metadata

        result = self._start_stale(session_id, override)
        self.assertEqual([segment_ids[1]], self._job_segment_ids(result["job_id"]))
        self.assertEqual({segment_ids[0]}, set(self._listed_takes(result["id"])))

    def test_removed_settings_stored_by_older_version_leave_plan_and_run_current(self):
        import io
        import re

        from pandrator.web.db.models import GenerationPlan, OutcomePlan, SessionRecord
        from pandrator.web.settings.global_settings import GlobalSettingsService

        removed = {
            "text": {
                "enable_nemo_normalization": False,
                "llm_processing_enabled": True,
                "llm_multi_stage": True,
                "combined_prompt": "Older combined prompt.",
                "first_prompt": "Older first prompt.",
                "second_prompt": "Older second prompt.",
                "third_prompt": "Older third prompt.",
            },
            "subtitles": {"boundary_correction_enabled": True},
            "correction": {"web_research_source_chars": 4321},
            "translation": {"web_research_source_chars": 4322},
            "tts": {
                "service": "openai",
                "model": "model-a",
                "voice": "voice-a",
                "language": "en",
                "tts_batch_size": 1,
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
        workspace_service = self.services["workspace_settings"]
        defaults_service = GlobalSettingsService(self.database, self.services["paths"])
        srt = "1\n00:00:01,000 --> 00:00:03,000\nFirst cue.\n\n2\n00:00:04,000 --> 00:00:06,000\nSecond cue.\n"
        capabilities = TtsCapabilities(batch_synthesis=False, streaming_batch=False)

        def new_session(kind):
            created = self.client.post(
                "/api/v1/sessions",
                json={
                    "name": f"Removed settings {kind} {uuid.uuid4().hex[:8]}",
                    "workflow_kind": kind,
                    "source_language": "en",
                },
                headers=self.headers,
            )
            self.assertEqual(201, created.status_code, created.get_json())
            return created.get_json()["id"]

        def store_removed_keys(session_id):
            for section, values in removed.items():
                current_defaults = defaults_service.defaults(section)
                defaults_service.replace(
                    f"defaults.{section}", values, str(current_defaults["revision"])
                )
                current = workspace_service.get(session_id, section)
                workspace_service.update(session_id, section, current["revision"], values)
            with self.database.session() as session:
                stored = session.get(SessionRecord, session_id)
                self.assertIsNotNone(stored)

        def run_generation(session_id, source_artifact_id, revision_id):
            resolved, _hash = workspace_service.resolve(session_id)

            def synthesize(_text, _settings, **_kwargs):
                return AudioSegment.silent(duration=20)

            with (
                patch.object(self.handlers.tts_providers, "synthesize", side_effect=synthesize),
                patch.object(
                    self.handlers.tts_providers,
                    "synthesis_capabilities",
                    return_value=capabilities,
                ),
            ):
                return self.handlers._run_reviewable_generation(
                    {
                        "session_id": session_id,
                        "source_artifact_id": source_artifact_id,
                        "settings": dict(resolved["tts"]),
                        "speech_plan_revision_id": revision_id,
                    },
                    lambda *_: None,
                    threading.Event(),
                    resolved_snapshot=resolved,
                )

        def active_state(session_id):
            with self.database.session() as session:
                plan = session.scalar(
                    select(GenerationPlan).where(GenerationPlan.session_id == session_id)
                )
                blocks = list(
                    session.scalars(
                        select(GenerationSegment)
                        .where(GenerationSegment.plan_revision_id == plan.active_revision_id)
                        .order_by(GenerationSegment.ordinal)
                    )
                )
                block_ids = [block.id for block in blocks]
                takes = {
                    segment_id: sorted(
                        session.scalars(
                            select(AudioTake.id).where(
                                AudioTake.generation_segment_id == segment_id,
                                AudioTake.is_active.is_(True),
                            )
                        )
                    )
                    for segment_id in block_ids
                }
            return plan.active_revision_id, block_ids, takes

        for kind in ("audiobook", "voiceover"):
            with self.subTest(workflow_kind=kind):
                session_id = new_session(kind)
                store_removed_keys(session_id)

                if kind == "audiobook":
                    with self.database.session() as session:
                        record = session.get(SessionRecord, session_id)
                        directory = self.services["paths"].sessions / record.storage_key
                    directory.mkdir(parents=True, exist_ok=True)

                    def add_clean_text(name, directory=directory, session_id=session_id):
                        path = directory / name
                        path.write_text(
                            "The river runs quietly past the old mill. The bell rings at noon.",
                            encoding="utf-8",
                        )
                        return self.services["artifacts"].register(
                            path,
                            kind="text",
                            role="clean_text",
                            session_id=session_id,
                        )

                    def prepare(session_id=session_id):
                        clean = add_clean_text(f"source-{uuid.uuid4().hex}.txt")
                        payload = dict(
                            self.services["workflows"]
                            .resolve_stage(session_id, "prepare_text")
                            .payload
                        )
                        payload["source_artifact_id"] = clean.id
                        with patch(
                            "pandrator.logic.sentence_segmenter.split_text",
                            side_effect=lambda text: re.split(r"(?<=[.!?])\s+", text),
                        ):
                            result = self.handlers.prepare_text(
                                payload, lambda *_: None, threading.Event()
                            )
                        artifact, _path = self.services["artifacts"].resolve(result["artifact_id"])
                        return result["generation_plan_revision_id"], artifact.id

                    revision_id, source_artifact_id = prepare()
                else:
                    with self.database.immediate_session() as session:
                        outcome = session.get(OutcomePlan, session_id)
                        if outcome is None:
                            outcome = OutcomePlan(session_id=session_id, value_json={})
                            session.add(outcome)
                        outcome.value_json = {
                            **dict(outcome.value_json or {}),
                            "inputs": {"generation": "source"},
                        }
                    upload = self.client.post(
                        "/api/v1/uploads",
                        data={
                            "file": (io.BytesIO(srt.encode()), "source.srt"),
                            "session_id": session_id,
                        },
                        headers=self.headers,
                    )
                    self.assertEqual(201, upload.status_code, upload.get_json())

                    def prepare(session_id=session_id):
                        state = self.client.get(
                            f"/api/v1/sessions/{session_id}/generation-plan/status",
                            headers=self.headers,
                        ).get_json()
                        response = self.client.post(
                            f"/api/v1/sessions/{session_id}/generation-plan/prepare",
                            json={
                                "expected_revision": state["session_revision"],
                                "expected_plan_revision_id": state["selected_revision_id"],
                                "source_artifact_id": state["current_input"]["artifact_id"],
                            },
                            headers={
                                **self.headers,
                                "Idempotency-Key": uuid.uuid4().hex,
                            },
                        )
                        self.assertEqual(200, response.status_code, response.get_json())
                        return (
                            response.get_json()["selected_revision_id"],
                            state["current_input"]["artifact_id"],
                        )

                    revision_id, source_artifact_id = prepare()

                if kind == "voiceover":
                    generated = run_generation(session_id, source_artifact_id, revision_id)
                else:
                    generated = run_generation(session_id, source_artifact_id, revision_id)
                self.assertEqual("completed", generated["status"])
                if kind == "audiobook":
                    freshness = {
                        entry["stage"]: entry
                        for entry in self.handlers.prerequisite_freshness(
                            session_id, "generate_audio"
                        )
                    }
                    prepared_entry = freshness["prepare_text"]
                    self.assertTrue(prepared_entry["settings_match"])
                    self.assertTrue(prepared_entry["source_match"])
                    self.assertEqual([], prepared_entry["changed_fields"])
                else:
                    self.assertEqual(
                        [],
                        self.handlers.settings_mismatches(session_id, "generate_audio"),
                    )
                revision_history = self.client.get(
                    f"/api/v1/sessions/{session_id}/generation-plan/revisions",
                    headers=self.headers,
                ).get_json()
                active = next(item for item in revision_history["items"] if item["is_active"])
                self.assertEqual(0, active["stale_segment_count"])
                self.assertEqual(active["active_segment_count"], active["reusable_segment_count"])
                run_history = self.client.get(
                    f"/api/v1/sessions/{session_id}/generation-plan/revisions",
                    query_string={"generation_run_id": generated["generation_run_id"]},
                    headers=self.headers,
                ).get_json()
                run_active = next(item for item in run_history["items"] if item["is_active"])
                self.assertEqual(0, run_active["stale_segment_count"])
                self.assertEqual(
                    run_active["active_segment_count"],
                    run_active["reusable_segment_count"],
                )
                with self.assertRaisesRegex(ValueError, "no missing or stale"):
                    self.generation.prepare_start(session_id, stale_only=True)

                _revision_id, block_ids, takes = active_state(session_id)
                self.assertTrue(block_ids)
                self.assertTrue(any(takes.values()))
                prepare()
                _new_revision, new_block_ids, new_takes = active_state(session_id)
                self.assertEqual(block_ids, new_block_ids)
                self.assertEqual(takes, new_takes)

    def test_worker_persists_identity_and_resume_regenerates_unknown_take(self):
        session_id, _revision_id, segment_ids = self._create_case()
        override = self._override()
        result = self.generation.start(session_id, run_override=override)
        calls = []

        def synthesize(text, _settings, **_kwargs):
            calls.append(text)
            return AudioSegment.silent(duration=20)

        capabilities = TtsCapabilities(batch_synthesis=False, streaming_batch=False)
        with (
            patch.object(
                self.handlers.tts_providers,
                "synthesize",
                side_effect=synthesize,
            ),
            patch.object(
                self.handlers.tts_providers,
                "synthesis_capabilities",
                return_value=capabilities,
            ),
        ):
            generated = self.handlers.run_generation(
                {"generation_run_id": result["id"]},
                lambda *_: None,
                threading.Event(),
            )
        self.assertEqual("completed", generated["status"])
        with self.database.session() as session:
            run = session.get(GenerationRun, result["id"])
            expected = run.settings_snapshot_json["generation_audio_identities"]
            takes = list(
                session.scalars(
                    select(AudioTake).where(AudioTake.generation_run_id == result["id"])
                )
            )
            for take in takes:
                artifact = session.get(Artifact, take.artifact_id)
                self.assertEqual(
                    identity_for_storage(expected[take.generation_segment_id]),
                    artifact.metadata_json[IDENTITY_KEY],
                )
                if take.generation_segment_id == segment_ids[0]:
                    artifact.metadata_json = {
                        key: value
                        for key, value in (artifact.metadata_json or {}).items()
                        if key != IDENTITY_KEY
                    }
            run.status = "paused"
            run.pause_requested = False

        calls.clear()
        with (
            patch.object(
                self.handlers.tts_providers,
                "synthesize",
                side_effect=synthesize,
            ),
            patch.object(
                self.handlers.tts_providers,
                "synthesis_capabilities",
                return_value=capabilities,
            ),
        ):
            resumed = self.handlers.run_generation(
                {
                    "generation_run_id": result["id"],
                    "operation": "resume",
                    "segment_ids": [],
                },
                lambda *_: None,
                threading.Event(),
            )
        self.assertEqual("completed", resumed["status"])
        self.assertEqual(2, resumed["skipped"])
        self.assertEqual(1, resumed["generated"])
        self.assertEqual(["One"], calls)

    def test_grouped_preparation_reports_progress_and_validates_identities_once(self):
        from pandrator.web.plans import generation_audio_identity

        segments = [{"text": f"Grouped line {index}."} for index in range(30)]
        session_id, _revision_id, segment_ids = self._create_case(
            segments, name="grouped-preparation-progress"
        )
        started = self.generation.start(session_id, run_override=self._override(tts_batch_size=32))
        progress_events = []
        batch_starts = []
        capabilities = TtsCapabilities(
            batch_synthesis=True,
            streaming_batch=True,
            max_batch_size=32,
        )

        def start_batch(items, **_kwargs):
            batch_starts.append([item[0] for item in items])
            self.assertEqual("Preparing speech requests: 30 of 30", progress_events[-1][1])
            self.assertEqual(2, identity_context.call_count)
            return iter(
                TtsBatchResult(id=segment_id, audio=AudioSegment.silent(duration=20))
                for segment_id, _text, _settings in items
            )

        with (
            patch.object(
                self.handlers.tts_providers,
                "synthesis_capabilities",
                return_value=capabilities,
            ),
            patch.object(
                self.handlers,
                "_start_streaming_tts_batch",
                side_effect=start_batch,
            ),
            patch.object(
                generation_audio_identity,
                "plan_audio_identities",
                wraps=generation_audio_identity.plan_audio_identities,
            ) as identity_planner,
            patch.object(
                generation_audio_identity,
                "AudioIdentityContext",
                wraps=generation_audio_identity.AudioIdentityContext,
            ) as identity_context,
        ):
            result = self.handlers.run_generation(
                {"generation_run_id": started["id"]},
                lambda value, detail=None: progress_events.append((value, detail)),
                threading.Event(),
            )

        self.assertEqual("completed", result["status"])
        self.assertEqual([segment_ids], batch_starts)
        preparation_events = [
            (value, detail)
            for value, detail in progress_events
            if str(detail or "").startswith("Preparing speech requests:")
        ]
        self.assertEqual(
            [
                "Preparing speech requests: 0 of 30",
                "Preparing speech requests: 25 of 30",
                "Preparing speech requests: 30 of 30",
            ],
            [detail for _value, detail in preparation_events],
        )
        self.assertEqual({0.0}, {value for value, _detail in preparation_events})
        self.assertEqual(2, identity_planner.call_count)
        self.assertEqual(
            set(segment_ids),
            set(identity_planner.call_args_list[-1].kwargs["segment_ids"]),
        )

    def test_grouped_preparation_detects_identity_change_before_provider_start(self):
        from pandrator.web.plans import generation_audio_identity

        session_id, _revision_id, segment_ids = self._create_case(
            [{"text": "First."}, {"text": "Second."}, {"text": "Third."}],
            name="grouped-preparation-identity-change",
        )
        started = self.generation.start(session_id, run_override=self._override(tts_batch_size=3))
        capabilities = TtsCapabilities(
            batch_synthesis=True,
            streaming_batch=True,
            max_batch_size=3,
        )

        def mutate_voice(value, detail=None):
            if detail == "Preparing speech requests: 0 of 3":
                with self.database.session() as session:
                    plan_blocks.block_by_id(session, segment_ids[0]).language = "pl"

        with (
            patch.object(
                self.handlers.tts_providers,
                "synthesis_capabilities",
                return_value=capabilities,
            ),
            patch.object(self.handlers, "_start_streaming_tts_batch") as start_batch,
            patch.object(
                generation_audio_identity,
                "plan_audio_identities",
                wraps=generation_audio_identity.plan_audio_identities,
            ) as identity_planner,
        ):
            with self.assertRaisesRegex(ValueError, "changed during generation"):
                self.handlers.run_generation(
                    {"generation_run_id": started["id"]},
                    mutate_voice,
                    threading.Event(),
                )

        start_batch.assert_not_called()
        self.assertEqual(2, identity_planner.call_count)

    def test_grouped_preparation_pause_and_cancel_return_before_provider_start(self):
        capabilities = TtsCapabilities(
            batch_synthesis=True,
            streaming_batch=True,
            max_batch_size=3,
        )
        for requested_status in ("paused", "canceled"):
            with self.subTest(status=requested_status):
                session_id, _revision_id, _segment_ids = self._create_case(
                    [{"text": f"Line {index}."} for index in range(30)],
                    name=f"grouped-preparation-{requested_status}",
                )
                started = self.generation.start(
                    session_id, run_override=self._override(tts_batch_size=3)
                )
                cancel_event = threading.Event()

                def interrupt_preparation(
                    _value,
                    detail=None,
                    requested_status=requested_status,
                    cancel_event=cancel_event,
                    run_id=started["id"],
                ):
                    if detail != "Preparing speech requests: 25 of 30":
                        return
                    if requested_status == "canceled":
                        cancel_event.set()
                    else:
                        with self.database.session() as session:
                            session.get(GenerationRun, run_id).pause_requested = True

                with (
                    patch.object(
                        self.handlers.tts_providers,
                        "synthesis_capabilities",
                        return_value=capabilities,
                    ),
                    patch.object(self.handlers, "_start_streaming_tts_batch") as start_batch,
                ):
                    result = self.handlers.run_generation(
                        {"generation_run_id": started["id"]},
                        interrupt_preparation,
                        cancel_event,
                    )

                self.assertEqual(requested_status, result["status"])
                self.assertEqual(0, result["generated"])
                start_batch.assert_not_called()
                with self.database.session() as session:
                    self.assertEqual(
                        requested_status,
                        session.get(GenerationRun, started["id"]).status,
                    )

    def test_serial_identity_guard_still_runs_before_each_synthesis(self):
        session_id, _revision_id, segment_ids = self._create_case(
            [{"text": "First."}, {"text": "Second."}],
            name="serial-generation-identity-guard",
        )
        started = self.generation.start(session_id, run_override=self._override())
        calls = []

        def synthesize(text, _settings, **_kwargs):
            calls.append(text)
            if len(calls) == 1:
                with self.database.session() as session:
                    plan_blocks.block_by_id(session, segment_ids[1]).language = "pl"
            return AudioSegment.silent(duration=20)

        with (
            patch.object(
                self.handlers.tts_providers,
                "synthesis_capabilities",
                return_value=TtsCapabilities(batch_synthesis=False, streaming_batch=False),
            ),
            patch.object(self.handlers.tts_providers, "synthesize", side_effect=synthesize),
        ):
            with self.assertRaisesRegex(ValueError, "changed during generation"):
                self.handlers.run_generation(
                    {"generation_run_id": started["id"]},
                    lambda *_args: None,
                    threading.Event(),
                )

        self.assertEqual(["First."], calls)

    def test_cast_identity_guard_still_runs_before_synthesis(self):
        from pandrator.web.cast.generation_controls import save_generation_controls

        session_id, _revision_id, segment_ids = self._create_case(
            [{"text": "A narrated line.", "speaker": "Narrator"}],
            name="cast-generation-identity-guard",
        )
        with self.database.session() as session:
            save_generation_controls(
                session,
                session_id,
                expected_revision=0,
                characters=[],
                cast={"narrator": {"voice": "Kore"}},
            )
        override = {
            "tts": {
                "service": "gemini",
                "model": "gemini-2.5-flash-tts",
                "voice": "Kore",
                "casting_enabled": True,
            }
        }
        started = self.generation.start(session_id, run_override=override)
        calls = []
        changed = False

        def mutate_segment_language(settings, *, workspace_id):
            nonlocal changed
            assert workspace_id
            if not changed:
                changed = True
                with self.database.session() as session:
                    plan_blocks.block_by_id(session, segment_ids[0]).language = "pl"
            return settings

        with (
            patch.object(
                self.handlers.tts_providers,
                "synthesis_capabilities",
                return_value=TtsCapabilities(batch_synthesis=False, streaming_batch=False),
            ),
            patch.object(
                self.handlers.voice_references,
                "prepare_audio_cpp",
                side_effect=mutate_segment_language,
            ),
            patch.object(
                self.handlers.tts_providers,
                "synthesize",
                side_effect=lambda *_args, **_kwargs: (
                    calls.append("synthesized") or AudioSegment.silent(duration=20)
                ),
            ),
        ):
            with self.assertRaisesRegex(ValueError, "changed during generation"):
                self.handlers.run_generation(
                    {"generation_run_id": started["id"]},
                    lambda *_args: None,
                    threading.Event(),
                )

        self.assertTrue(changed)
        self.assertEqual([], calls)

    def _job_payload(self, job_id):
        with self.database.session() as session:
            return dict(session.get(Job, job_id).payload_json or {})

    @contextmanager
    def _identity_changed_for(self, segment_id):
        """Give one block's identity another voice reference hash, in the job only."""
        real = AudioIdentityContext.for_segment

        def for_segment(context, segment):
            identity = real(context, segment)
            if segment.id != segment_id:
                return identity
            return {**identity, "voice_reference_hash": "0" * 64}

        with patch.object(AudioIdentityContext, "for_segment", new=for_segment):
            yield

    def _run_job(self, payload, *, calls, progress=None):
        """Run the queued job against the stubbed speech engine."""
        capabilities = TtsCapabilities(batch_synthesis=False, streaming_batch=False)

        def synthesize(text, _settings, **_kwargs):
            calls.append(text)
            return AudioSegment.silent(duration=20)

        with (
            patch.object(self.handlers.tts_providers, "synthesize", side_effect=synthesize),
            patch.object(
                self.handlers.tts_providers,
                "synthesis_capabilities",
                return_value=capabilities,
            ),
        ):
            return self.handlers.run_generation(
                payload, progress or (lambda *_args: None), threading.Event()
            )

    def _assert_plan_signature_still_matches(self, run_id, revision_id):
        from pandrator.web.plans.speech_plan_context import signature_matches

        with self.database.session() as session:
            snapshot = session.get(GenerationRun, run_id).settings_snapshot_json or {}
            self.assertTrue(
                signature_matches(session, revision_id, snapshot.get("speech_plan_signature"))
            )

    def _adopt_performance_plan(self, session_id, revision_id):
        """Adopt a speaker plan, so the run stores the plan signature it proves."""
        base = f"/api/v1/sessions/{session_id}/performance-plans"
        created = self.client.post(
            base,
            json={
                "expected_plan_revision_id": revision_id,
                "annotation_format": "xml",
            },
            headers={**self.headers, "Idempotency-Key": str(uuid.uuid4())},
        )
        self.assertEqual(201, created.status_code, created.get_json())
        plan = created.get_json()
        adopted = self.client.post(
            f"{base}/{plan['id']}/adopt",
            json={"expected_version": plan["version"], "accept_unanalysed": True},
            headers={**self.headers, "Idempotency-Key": str(uuid.uuid4())},
        )
        self.assertEqual(200, adopted.status_code, adopted.get_json())
        self.assertEqual("adopted", adopted.get_json()["status"])

    def test_a_missing_only_run_ignores_a_kept_blocks_changed_identity(self):
        session_id, revision_id, segment_ids = self._create_case()
        self._adopt_performance_plan(session_id, revision_id)
        kept = self._seed_takes(session_id, segment_ids[:-1], self._override())
        started = self.generation.start(
            session_id, run_override=self._override(), missing_only=True
        )
        self._assert_plan_signature_still_matches(started["id"], revision_id)
        calls = []
        with self._identity_changed_for(segment_ids[0]):
            finished = self._run_job(self._job_payload(started["job_id"]), calls=calls)
        self.assertEqual("completed", finished["status"])
        self.assertEqual(["Three"], calls)
        # The kept takes stay this run's audio and the blocks' selection.
        self.assertEqual(sorted(kept.items()), sorted(self._listed_takes(started["id"]).items()))
        with self.database.session() as session:
            for take_id in kept.values():
                self.assertTrue(session.get(AudioTake, take_id).is_active)

    def test_a_stale_only_run_ignores_a_kept_blocks_changed_identity(self):
        session_id, revision_id, segment_ids = self._create_case()
        self._adopt_performance_plan(session_id, revision_id)
        kept = self._seed_takes(session_id, segment_ids, self._override())
        with self.database.session() as session:
            plan_blocks.block_by_id(session, segment_ids[-1]).status = "ready"
        started = self.generation.start(session_id, run_override=self._override(), stale_only=True)
        self._assert_plan_signature_still_matches(started["id"], revision_id)
        calls = []
        with self._identity_changed_for(segment_ids[0]):
            finished = self._run_job(self._job_payload(started["job_id"]), calls=calls)
        self.assertEqual("completed", finished["status"])
        self.assertEqual(["Three"], calls)
        self.assertEqual(
            sorted({key: kept[key] for key in segment_ids[:-1]}.items()),
            sorted(self._listed_takes(started["id"]).items()),
        )
        with self.database.session() as session:
            for segment_id in segment_ids[:-1]:
                self.assertTrue(session.get(AudioTake, kept[segment_id]).is_active)

    def test_a_missing_only_run_fails_when_a_rendered_blocks_identity_changed(self):
        session_id, revision_id, segment_ids = self._create_case()
        self._adopt_performance_plan(session_id, revision_id)
        self._seed_takes(session_id, segment_ids[:-1], self._override())
        started = self.generation.start(
            session_id, run_override=self._override(), missing_only=True
        )
        self._assert_plan_signature_still_matches(started["id"], revision_id)
        calls = []
        with (
            self._identity_changed_for(segment_ids[-1]),
            self.assertRaisesRegex(
                ValueError,
                "A voice reference changed after generation was queued",
            ),
        ):
            self._run_job(self._job_payload(started["job_id"]), calls=calls)
        self.assertEqual([], calls)

    def test_a_full_run_fails_when_any_blocks_identity_changed(self):
        session_id, revision_id, segment_ids = self._create_case()
        self._adopt_performance_plan(session_id, revision_id)
        started = self.generation.start(session_id, run_override=self._override())
        self._assert_plan_signature_still_matches(started["id"], revision_id)
        calls = []
        with (
            self._identity_changed_for(segment_ids[1]),
            self.assertRaisesRegex(
                ValueError,
                "A voice reference changed after generation was queued",
            ),
        ):
            self._run_job(self._job_payload(started["job_id"]), calls=calls)
        self.assertEqual([], calls)

    def test_a_paused_missing_only_run_resumes_past_a_kept_blocks_changed_identity(self):
        session_id, revision_id, segment_ids = self._create_case()
        self._adopt_performance_plan(session_id, revision_id)
        kept = self._seed_takes(session_id, segment_ids[:1], self._override())
        started = self.generation.start(
            session_id, run_override=self._override(), missing_only=True
        )
        calls = []

        def pause_after_first_block(_value, detail=None):
            if str(detail or "") != "Generated passage 2 of 3":
                return
            with self.database.session() as session:
                session.get(GenerationRun, started["id"]).pause_requested = True

        first = self._run_job(
            self._job_payload(started["job_id"]),
            calls=calls,
            progress=pause_after_first_block,
        )
        self.assertEqual("paused", first["status"])
        self.assertEqual(1, first["generated"])
        resumed = self.generation.resume(started["id"])
        payload = self._job_payload(resumed["job_id"])
        self.assertEqual("resume", payload["operation"])
        calls.clear()
        with self._identity_changed_for(segment_ids[0]):
            finished = self._run_job(payload, calls=calls)
        self.assertEqual("completed", finished["status"])
        self.assertEqual(1, finished["generated"])
        with self.database.session() as session:
            stored = session.get(GenerationRun, started["id"]).settings_snapshot_json
        # The run froze the two blocks it renders and says so.
        self.assertEqual(sorted(segment_ids[1:]), stored["performance_snapshot"]["scope"])
        self.assertEqual(sorted(kept.items()), sorted(self._listed_takes(started["id"]).items()))
        with self.database.session() as session:
            for take_id in kept.values():
                self.assertTrue(session.get(AudioTake, take_id).is_active)

    def _partial_book(self, name):
        """A four-block audiobook with an adopted speaker plan, nothing rendered."""
        session_id, revision_id, segment_ids = self._create_case(
            [{"text": f"Frozen line {index}."} for index in range(4)],
            name=name,
        )
        self._adopt_performance_plan(session_id, revision_id)
        return session_id, revision_id, segment_ids

    def test_a_start_of_some_blocks_stores_only_the_blocks_it_renders(self):
        """A partial start narrows both per-block maps and keeps the rest whole."""
        from copy import deepcopy

        session_id, _revision, segment_ids = self._partial_book("partial-store")
        override = self._override(performance_enabled=True, tts_context_mode="both")
        rendered = [segment_ids[1], segment_ids[2]]
        # The two blocks the start keeps already have their audio.
        self._seed_takes(session_id, [segment_ids[0], segment_ids[3]], self._override())
        whole = self.generation.prepare_start(session_id, run_override=override)
        try:
            annotated = deepcopy(whole["frozen_snapshot"]["performance_snapshot"]["annotations"])
        finally:
            self.generation.cleanup_prepared_start(whole)
        started = self.generation.start(session_id, run_override=override, segment_ids=rendered)
        calls = []
        finished = self._run_job(self._job_payload(started["job_id"]), calls=calls)
        # An explicit start lists none of the takes it keeps, so this run
        # covers two of the four blocks and finishes partial.
        self.assertEqual("partial", finished["status"])
        with self.database.session() as session:
            stored = deepcopy(session.get(GenerationRun, started["id"]).settings_snapshot_json)
            takes = list(
                session.scalars(
                    select(AudioTake).where(
                        AudioTake.generation_run_id == started["id"],
                    )
                )
            )
        cast = stored["generation_control_snapshot"]
        self.assertEqual(set(rendered), set(cast["segments"]))
        self.assertEqual(sorted(rendered), cast["scope"])
        performance = stored["performance_snapshot"]
        self.assertEqual(sorted(rendered), performance["scope"])
        self.assertEqual(
            {key: value for key, value in annotated.items() if key in rendered},
            performance["annotations"],
        )
        # The pause map and the context units stay whole.
        self.assertEqual(set(segment_ids), set(stored["speech_boundaries"]))
        context = stored["semantic_context_snapshot"]
        self.assertEqual(set(segment_ids), {unit["id"] for unit in context["units"]})
        self.assertNotIn("targets", context)
        self.assertEqual(set(rendered), set(stored["generation_audio_identities"]))
        self.assertEqual(
            sorted(rendered),
            sorted(take.generation_segment_id for take in takes),
        )
        self.assertEqual({"completed"}, {take.status for take in takes})

    def test_a_partial_start_freezes_its_blocks_as_a_whole_start_does(self):
        """The oracle: one start of every block and one of two, compared."""
        from copy import deepcopy

        session_id, _revision, segment_ids = self._partial_book("partial-oracle")
        override = self._override(performance_enabled=True, tts_context_mode="both")
        rendered = [segment_ids[1], segment_ids[2]]
        whole = self.generation.prepare_start(session_id, run_override=override)
        partial = self.generation.prepare_start(
            session_id, run_override=override, segment_ids=rendered
        )
        try:
            every = deepcopy(whole["frozen_snapshot"])
            some = deepcopy(partial["frozen_snapshot"])
        finally:
            self.generation.cleanup_prepared_start(whole)
            self.generation.cleanup_prepared_start(partial)
        for identifier in rendered:
            self.assertEqual(
                every["generation_control_snapshot"]["segments"][identifier],
                some["generation_control_snapshot"]["segments"][identifier],
            )
            self.assertEqual(
                every["performance_snapshot"]["annotations"][identifier],
                some["performance_snapshot"]["annotations"][identifier],
            )
        self.assertEqual(every["speech_boundaries"], some["speech_boundaries"])
        self.assertEqual(every["semantic_context_snapshot"], some["semantic_context_snapshot"])
        whole_cast = every["generation_control_snapshot"]
        partial_cast = some["generation_control_snapshot"]
        narrowed = {"segments", "scope", "resolved_bindings"}
        self.assertEqual(
            {key: value for key, value in whole_cast.items() if key not in narrowed},
            {key: value for key, value in partial_cast.items() if key not in narrowed},
        )
        # The partial start holds the shared resolutions its blocks use, and
        # each is the whole start's. This book pins none, so the map is empty.
        for key, value in partial_cast["resolved_bindings"].items():
            self.assertEqual(whole_cast["resolved_bindings"][key], value)
        whole_performance = every["performance_snapshot"]
        partial_performance = some["performance_snapshot"]
        narrowed = {"annotations", "scope"}
        self.assertEqual(
            {key: value for key, value in whole_performance.items() if key not in narrowed},
            {key: value for key, value in partial_performance.items() if key not in narrowed},
        )

    def test_a_start_of_every_block_stores_a_whole_unscoped_snapshot(self):
        """A start that names every block is a start of every block."""
        from copy import deepcopy

        session_id, _revision, segment_ids = self._partial_book("every-block")
        override = self._override(performance_enabled=True)
        # Nothing is rendered yet, so missing-only names every block.
        missing = self.generation.start(session_id, run_override=override, missing_only=True)
        # And an explicit start listing every ID.
        listed = self.generation.start(
            session_id, run_override=override, segment_ids=list(segment_ids)
        )
        for run in (missing, listed):
            with self.database.session() as session:
                stored = deepcopy(session.get(GenerationRun, run["id"]).settings_snapshot_json)
            cast = stored["generation_control_snapshot"]
            self.assertNotIn("scope", cast)
            self.assertEqual(set(segment_ids), set(cast["segments"]))
            performance = stored["performance_snapshot"]
            self.assertNotIn("scope", performance)
            self.assertEqual(set(segment_ids), set(performance["annotations"]))

    def test_an_assembly_of_a_partial_run_puts_the_whole_books_pauses(self):
        """Assembly reads the pause map, which a narrowed start stores whole."""
        session_id, _revision, segment_ids = self._partial_book("assembly-pauses")
        override = self._override(performance_enabled=True)
        rendered = [segment_ids[1], segment_ids[2]]
        # The two blocks the start keeps already have their audio.
        self._seed_takes(session_id, [segment_ids[0], segment_ids[3]], self._override())
        whole = self.generation.prepare_start(session_id, run_override=override)
        try:
            boundaries = whole["frozen_snapshot"]["speech_boundaries"]
            expected = [boundaries[identifier]["silence_after_ms"] for identifier in segment_ids]
        finally:
            self.generation.cleanup_prepared_start(whole)
        started = self.generation.start(session_id, run_override=override, missing_only=True)
        calls = []
        finished = self._run_job(self._job_payload(started["job_id"]), calls=calls)
        self.assertEqual("completed", finished["status"])
        with self.database.session() as session:
            stored = session.get(GenerationRun, started["id"]).settings_snapshot_json
        self.assertEqual(sorted(rendered), stored["generation_control_snapshot"]["scope"])
        queued = assemblies_of(self.generation).create(
            session_id,
            generation_run_id=started["id"],
            run_override={"output": {"format": "wav"}},
        )
        result = self.handlers.assemble_generation_output(
            {"output_assembly_id": queued["id"]}, lambda *_: None, threading.Event()
        )
        with self.database.session() as session:
            takes = session.get(Artifact, result["artifact_id"]).metadata_json["takes"]
        pauses = [item["silence_after_ms"] for item in takes]
        # Every block but the last takes the pause the pause map gives it.
        self.assertEqual(expected[:-1], pauses[:-1])
        self.assertEqual(0, pauses[-1])

    def test_a_job_decodes_the_frozen_context_windows_once(self):
        from pandrator.web.cast.generation_controls import save_generation_controls
        from pandrator.web.plans import generation_performance_snapshot

        session_id, _revision_id, segment_ids = self._create_case(
            [{"text": f"Directed line {index}."} for index in range(5)],
            name="shared-context-windows",
        )
        with self.database.session() as session:
            save_generation_controls(
                session,
                session_id,
                expected_revision=0,
                characters=[],
                cast={"narrator": {"voice": "Kore"}},
            )
        override = {
            "tts": {
                "service": "gemini",
                "model": "gemini-2.5-flash-tts",
                "voice": "Kore",
                "casting_enabled": True,
                "generation_prompt": "Restrained narration",
                "tts_context_mode": "both",
            }
        }
        started = self.generation.start(session_id, run_override=override)
        decoded = []
        real = generation_performance_snapshot.frozen_semantic_contexts

        def count_decode(snapshot):
            decoded.append(snapshot)
            return real(snapshot)

        calls = []
        with patch.object(
            generation_performance_snapshot, "frozen_semantic_contexts", count_decode
        ):
            finished = self._run_job(self._job_payload(started["job_id"]), calls=calls)
        self.assertEqual("completed", finished["status"])
        self.assertEqual(len(segment_ids), len(calls))
        self.assertEqual(1, len(decoded))

    def test_a_job_reads_the_run_snapshot_as_often_however_many_blocks_it_renders(self):
        """One run row's snapshot per job, not per rendered block."""

        def snapshot_reads(rendered):
            session_id, _revision_id, segment_ids = self._create_case(
                [{"text": f"Counted line {index}."} for index in range(4)],
                name=f"snapshot-reads-{rendered}",
            )
            started = self.generation.start(
                session_id,
                run_override=self._override(),
                segment_ids=segment_ids[:rendered],
            )
            statements: list[str] = []
            engine = self.database.engine

            def record(_connection, _cursor, statement, _params, _context, _many):
                statements.append(statement)

            event.listen(engine, "before_cursor_execute", record)
            try:
                finished = self._run_job(self._job_payload(started["job_id"]), calls=[])
            finally:
                event.remove(engine, "before_cursor_execute", record)
            # The status is the run's own accounting; the subject is the reads.
            self.assertIn(finished["status"], {"completed", "partial"})
            self.assertEqual(rendered, finished["generated"])
            return sum("settings_snapshot_json" in statement for statement in statements)

        self.assertEqual(snapshot_reads(1), snapshot_reads(4))

    def test_attempt_catalogue_reuse_keeps_identity_checks_fresh_and_isolated(self):
        from pandrator.web.cast.generation_controls import save_generation_controls

        override = {
            "tts": {
                "service": "gemini",
                "model": "gemini-2.5-flash-tts",
                "voice": "Kore",
                "casting_enabled": True,
            }
        }

        def start_case(name):
            session_id, _revision_id, segment_ids = self._create_case(
                [{"text": "A narrated line.", "speaker": "Narrator"}], name=name
            )
            with self.database.session() as session:
                save_generation_controls(
                    session,
                    session_id,
                    expected_revision=0,
                    characters=[],
                    cast={"narrator": {"voice": "Kore"}},
                )
            return self.generation.start(session_id, run_override=override), segment_ids[0]

        started, segment_id = start_case("attempt-catalogue-first")
        checks = []
        calls = []
        original_init = AudioIdentityContext.__init__

        def observe_identity(identity, *args, **kwargs):
            original_init(identity, *args, **kwargs)
            if kwargs.get("_service_config_cache") is not None:
                checks.append((identity, kwargs["_service_config_cache"]))

        def synthesize(*_args, **_kwargs):
            calls.append("synthesized")
            if len(calls) == 1:
                with self.database.session() as session:
                    plan_blocks.block_by_id(session, segment_id).language = "pl"
            return AudioSegment.silent(duration=20)

        with (
            patch.object(AudioIdentityContext, "__init__", new=observe_identity),
            patch.object(
                self.handlers.tts_providers,
                "synthesis_capabilities",
                return_value=TtsCapabilities(batch_synthesis=False, streaming_batch=False),
            ),
            patch.object(self.handlers.tts_providers, "synthesize", side_effect=synthesize),
        ):
            with self.assertRaisesRegex(ValueError, "changed during generation"):
                self.handlers.run_generation(
                    {"generation_run_id": started["id"]},
                    lambda *_args: None,
                    threading.Event(),
                )
            self.assertEqual(["synthesized"], calls)
            self.assertGreaterEqual(len(checks), 2)
            self.assertEqual(len(checks), len({id(identity) for identity, _cache in checks}))
            first_cache = checks[0][1]
            self.assertTrue(all(cache is first_cache for _identity, cache in checks))
            with self.database.session() as session:
                self.assertEqual(
                    [],
                    list(
                        session.scalars(
                            select(AudioTake).where(AudioTake.generation_segment_id == segment_id)
                        )
                    ),
                )
            checks.clear()
            next_run, _next_segment_id = start_case("attempt-catalogue-next")
            completed = self.handlers.run_generation(
                {"generation_run_id": next_run["id"]},
                lambda *_args: None,
                threading.Event(),
            )
            self.assertEqual("completed", completed["status"])
            self.assertGreaterEqual(len(checks), 2)
            self.assertTrue(all(cache is checks[0][1] for _identity, cache in checks))
            self.assertIsNot(first_cache, checks[0][1])

    def test_enabling_casting_stales_earlier_takes(self):
        from pandrator.web.plans.generation_audio_identity import take_reuse_reason

        session_id, revision_id, segment_ids = self._create_case()
        self._seed_takes(session_id, segment_ids, self._override())
        current = self.client.get(
            f"/api/v1/sessions/{session_id}/settings/tts",
            headers=self.headers,
        ).get_json()
        changed = self.client.put(
            f"/api/v1/sessions/{session_id}/settings/tts",
            json={"value": {**current["effective"], "casting_enabled": True}},
            headers={**self.headers, "If-Match": f'"{current["revision"]}"'},
        )
        self.assertEqual(200, changed.status_code, changed.get_json())

        history = self.client.get(
            f"/api/v1/sessions/{session_id}/generation-plan/revisions",
            headers=self.headers,
        ).get_json()
        item = next(row for row in history["items"] if row["id"] == revision_id)
        self.assertEqual(0, item["reusable_segment_count"])
        self.assertEqual(len(segment_ids), item["stale_segment_count"])
        with self.database.session() as session:
            snapshot, _ = self.services["workspace_settings"].resolve(session_id)
            context = AudioIdentityContext(session, snapshot)
            for segment_id in segment_ids:
                segment = plan_blocks.block_by_id(session, segment_id)
                take = next(
                    item
                    for item in session.scalars(
                        select(AudioTake).where(
                            AudioTake.generation_segment_id == segment_id,
                            AudioTake.is_active.is_(True),
                        )
                    )
                )
                artifact = session.get(Artifact, take.artifact_id)
                self.assertNotEqual(
                    "reusable",
                    take_reuse_reason(segment, take, artifact, context.for_segment(segment)),
                )

    def _persist_tts(self, session_id, values):
        """Persist a TTS selection so the current settings match the seeded run."""
        current = self.client.get(
            f"/api/v1/sessions/{session_id}/settings/tts", headers=self.headers
        ).get_json()
        saved = self.client.put(
            f"/api/v1/sessions/{session_id}/settings/tts",
            json={"value": {**current["override"], **values}},
            headers={**self.headers, "If-Match": f'"{current["revision"]}"'},
        )
        self.assertEqual(200, saved.status_code, saved.get_json())

    def test_review_counts_each_reuse_bucket_separately(self):
        from pandrator.web.plans.generation_audio_identity import IDENTITY_KEY as key

        session_id, _revision_id, segment_ids = self._create_case(
            [{"text": f"Block {index}"} for index in range(7)]
        )
        self._persist_tts(session_id, self._override()["tts"])
        seeded = self._seed_takes(session_id, segment_ids[:6], self._override())
        artifacts = {}
        with self.database.session() as session:
            for segment_id in segment_ids[:6]:
                take = session.get(AudioTake, seeded[segment_id])
                artifacts[segment_id] = session.get(Artifact, take.artifact_id)
            # One take of each settings-changed kind, one unknown identity, and
            # one take that never completed. The seventh block has no take.
            changes = {
                segment_ids[1]: ("settings_hash", "different-model-or-delivery"),
                segment_ids[2]: ("voice_reference_hash", "different-voice-reference"),
                segment_ids[3]: ("performance_request_hash", "different-context"),
            }
            for segment_id, (field, value) in changes.items():
                metadata = dict(artifacts[segment_id].metadata_json or {})
                metadata[key] = {**metadata[key], field: value}
                artifacts[segment_id].metadata_json = metadata
            unknown = dict(artifacts[segment_ids[4]].metadata_json or {})
            unknown.pop(key)
            artifacts[segment_ids[4]].metadata_json = unknown
            session.get(AudioTake, seeded[segment_ids[5]]).status = "failed"

        history = self.client.get(
            f"/api/v1/sessions/{session_id}/generation-plan/revisions",
            headers=self.headers,
        ).get_json()
        item = history["items"][0]

        self.assertEqual("current_settings", history["reuse_basis"])
        self.assertEqual("current_settings", item["reuse_basis"])
        self.assertEqual(7, item["active_segment_count"])
        self.assertEqual(1, item["reusable_segment_count"])
        self.assertEqual(1, item["generation_settings_changed_segment_count"])
        self.assertEqual(1, item["voice_reference_changed_segment_count"])
        self.assertEqual(1, item["performance_changed_segment_count"])
        self.assertEqual(3, item["settings_changed_segment_count"])
        # The alias still means "settings changed", not "everything stale".
        self.assertEqual(
            item["settings_changed_segment_count"],
            item["audio_settings_stale_segment_count"],
        )
        self.assertEqual(2, item["not_generated_segment_count"])
        self.assertEqual(1, item["identity_unknown_segment_count"])
        self.assertEqual(
            item["identity_unknown_segment_count"],
            item["audio_identity_unknown_segment_count"],
        )
        self.assertEqual(6, item["stale_segment_count"])
        self.assertEqual(
            item["active_segment_count"] - item["reusable_segment_count"],
            item["settings_changed_segment_count"]
            + item["not_generated_segment_count"]
            + item["identity_unknown_segment_count"],
        )

    def test_selected_run_review_agrees_with_its_segment_rows(self):
        from pandrator.web.generation.generation_review import revision_history
        from pandrator.web.plans.generation_audio_identity import IDENTITY_KEY as key

        session_id, revision_id, segment_ids = self._create_case(
            [{"text": f"Block {index}"} for index in range(3)]
        )
        override = self._override()
        self._persist_tts(session_id, override["tts"])
        seeded = self._seed_takes(session_id, segment_ids, override)
        frozen = self._resolved(session_id, override)
        with self.database.session() as session:
            run = GenerationRun(
                session_id=session_id,
                plan_revision_id=revision_id,
                status="completed",
                sequence_number=1,
                settings_snapshot_json=frozen,
            )
            session.add(run)
            session.flush()
            run_id = run.id
            # The seeded takes belong to the run, as a real run's takes do.
            for take_id in seeded.values():
                session.get(AudioTake, take_id).generation_run_id = run_id
            take = session.get(AudioTake, seeded[segment_ids[1]])
            artifact = session.get(Artifact, take.artifact_id)
            metadata = dict(artifact.metadata_json or {})
            metadata[key] = {**metadata[key], "settings_hash": "different-take"}
            artifact.metadata_json = metadata
        # Current settings drift after the run froze; only the run's own basis
        # may decide reuse for a run review.
        current = self.client.get(
            f"/api/v1/sessions/{session_id}/settings/tts", headers=self.headers
        ).get_json()
        saved = self.client.put(
            f"/api/v1/sessions/{session_id}/settings/tts",
            json={"value": {**current["effective"], "model": "model-b"}},
            headers={**self.headers, "If-Match": f'"{current["revision"]}"'},
        )
        self.assertEqual(200, saved.status_code, saved.get_json())

        history = revision_history(self.database, session_id, generation_run_id=run_id)
        item = history["items"][0]
        self.assertEqual("selected_run", history["reuse_basis"])
        self.assertEqual("selected_run", item["reuse_basis"])
        self.assertEqual(2, item["reusable_segment_count"])
        self.assertEqual(1, item["generation_settings_changed_segment_count"])
        self.assertEqual(1, item["stale_segment_count"])

        rows = self.client.get(
            f"/api/v1/sessions/{session_id}/generation-segments",
            query_string={
                "generation_run_id": run_id,
                "plan_revision_id": revision_id,
            },
            headers=self.headers,
        ).get_json()
        reasons = {row["id"]: row["audio_reuse_reason"] for row in rows["items"]}
        self.assertEqual(3, len(reasons))
        self.assertEqual("generation_settings_changed", reasons[segment_ids[1]])
        self.assertEqual(
            item["reusable_segment_count"],
            sum(1 for reason in reasons.values() if reason == "reusable"),
        )
        self.assertEqual(
            item["generation_settings_changed_segment_count"],
            sum(1 for reason in reasons.values() if reason == "generation_settings_changed"),
        )
        self.assertEqual(
            item["stale_segment_count"],
            sum(1 for reason in reasons.values() if reason != "reusable"),
        )
        # Without a selected run the same review reports current settings.
        current_basis = revision_history(self.database, session_id)
        self.assertEqual("current_settings", current_basis["reuse_basis"])

    def test_cast_reassignment_stales_frozen_takes(self):
        from copy import deepcopy

        from pandrator.web.cast.generation_cast_runtime import freeze_cast_snapshot
        from pandrator.web.cast.generation_controls import (
            get_generation_controls,
            save_generation_controls,
        )
        from pandrator.web.plans.generation_audio_identity import take_reuse_reason
        from pandrator.web.plans.generation_performance_snapshot import performance_runtime_settings

        session_id, revision_id, segment_ids = self._create_case(
            [
                {"text": "The night was cold and dark.", "speaker": "Scrooge"},
                {"text": "Another quiet line.", "speaker": "Narrator"},
            ],
            name="cast-reassignment",
        )
        base = {
            "tts": {
                "service": "gemini",
                "model": "gemini-2.5-flash-tts",
                "voice": "Kore",
                "casting_enabled": True,
            }
        }
        with self.database.session() as session:
            save_generation_controls(
                session,
                session_id,
                expected_revision=0,
                characters=[
                    {
                        "id": "c-scrooge",
                        "display_name": "Scrooge",
                        "voice_category": "male",
                    }
                ],
                cast={
                    "narrator": {"voice": "Kore"},
                    "characters": {"c-scrooge": {"voice": "Puck"}},
                    "source_speakers": {"Scrooge": {"voice": "Puck"}},
                },
            )
        snapshot = self._resolved(session_id, base)
        self.assertTrue(performance_runtime_settings(snapshot).get("casting_enabled"))
        with self.database.session() as session:
            frozen = deepcopy(snapshot)
            freeze_cast_snapshot(
                session, revision_id, frozen, performance_runtime_settings(snapshot)
            )
            context = AudioIdentityContext(session, frozen)
            identities = {
                segment.id: context.for_segment(segment)
                for segment in session.scalars(
                    select(GenerationSegment).where(GenerationSegment.id.in_(segment_ids))
                )
            }
        for segment_id in segment_ids:
            artifact = self.services["artifacts"].register(
                self._wave_path(segment_id),
                kind="audio",
                role="generation_take",
                session_id=session_id,
                metadata={IDENTITY_KEY: identities[segment_id]},
            )
            with self.database.session() as session:
                segment = plan_blocks.block_by_id(session, segment_id)
                segment.status = "completed"
                session.add(
                    AudioTake(
                        generation_segment_id=segment_id,
                        artifact_id=artifact.id,
                        status="completed",
                        is_active=True,
                        duration_ms=100,
                    )
                )
        with self.database.session() as session:
            controls = get_generation_controls(session, session_id)
            save_generation_controls(
                session,
                session_id,
                expected_revision=controls["revision"],
                cast={
                    "narrator": {"voice": "Kore"},
                    "characters": {"c-scrooge": {"voice": "Fenrir"}},
                    "source_speakers": {"Scrooge": {"voice": "Fenrir"}},
                },
            )
        reassigned = self._resolved(session_id, base)
        with self.database.session() as session:
            frozen = deepcopy(reassigned)
            freeze_cast_snapshot(
                session, revision_id, frozen, performance_runtime_settings(reassigned)
            )
            context = AudioIdentityContext(session, frozen)
            changed = {
                segment.id: context.for_segment(segment)
                for segment in session.scalars(
                    select(GenerationSegment).where(GenerationSegment.id.in_(segment_ids))
                )
            }
        self.assertNotEqual(identities, changed)
        with self.database.session() as session:
            for segment_id, expect_reusable in (
                (segment_ids[0], False),
                (segment_ids[1], True),
            ):
                segment = plan_blocks.block_by_id(session, segment_id)
                take = session.scalar(
                    select(AudioTake).where(
                        AudioTake.generation_segment_id == segment_id,
                        AudioTake.is_active.is_(True),
                    )
                )
                artifact = session.get(Artifact, take.artifact_id)
                self.assertEqual(
                    "reusable",
                    take_reuse_reason(segment, take, artifact, identities[segment_id]),
                    "unchanged cast must stay reusable (no false stale)",
                )
                self.assertEqual(
                    expect_reusable,
                    take_reuse_reason(segment, take, artifact, changed[segment_id]) == "reusable",
                    "reassigned character voice must stale only its own speaker",
                )

    def test_frozen_per_segment_bindings_survive_shared_identity_cache(self):
        from copy import deepcopy

        from pandrator.web.cast.generation_cast_runtime import (
            cast_resolution_key,
            freeze_cast_snapshot,
            resolve_binding,
        )
        from pandrator.web.cast.generation_controls import save_generation_controls
        from pandrator.web.plans.generation_performance_snapshot import performance_runtime_settings

        session_id, revision_id, segment_ids = self._create_case(
            [
                {"text": "First quiet line."},
                {"text": "Second quiet line."},
            ],
            name="shared-cache",
        )
        base = {
            "tts": {
                "service": "gemini",
                "model": "gemini-2.5-flash-tts",
                "voice": "Kore",
                "casting_enabled": True,
            }
        }
        with self.database.session() as session:
            save_generation_controls(
                session,
                session_id,
                expected_revision=0,
                characters=[],
                cast={"narrator": {"voice": "Kore"}},
            )
        snapshot = self._resolved(session_id, base)
        with self.database.session() as session:
            frozen = deepcopy(snapshot)
            settings = performance_runtime_settings(snapshot)
            freeze_cast_snapshot(session, revision_id, frozen, settings)
            # Simulate an in-place voice edit after the freeze: the frozen
            # per-segment binding differs while the raw triple stays shared.
            other = {"voice": "AltVoice"}
            frozen["generation_control_snapshot"]["segments"][segment_ids[1]]["voice_binding"] = (
                other
            )
            frozen["generation_control_snapshot"]["resolved_bindings"][
                cast_resolution_key(other, f"segment:{segment_ids[1]}", schema_version=2)
            ] = resolve_binding(session, other, settings)
            context = AudioIdentityContext(session, frozen)
            segments = {
                segment.id: segment
                for segment in session.scalars(
                    select(GenerationSegment).where(GenerationSegment.id.in_(segment_ids))
                )
            }
            first = context.for_segment(segments[segment_ids[0]])
            second = context.for_segment(segments[segment_ids[1]])
            self.assertNotEqual(first, second)
            fresh = AudioIdentityContext(session, deepcopy(frozen))
            self.assertEqual(second, fresh.for_segment(segments[segment_ids[1]]))
            self.assertEqual(first, fresh.for_segment(segments[segment_ids[0]]))

    def test_revision_history_counts_a_kept_block_as_the_live_view_does(self):
        from copy import deepcopy

        from pandrator.web.cast.generation_cast_runtime import freeze_cast_snapshot
        from pandrator.web.cast.generation_controls import save_generation_controls
        from pandrator.web.generation.generation_review import revision_history
        from pandrator.web.plans.generation_performance_snapshot import performance_runtime_settings
        from tests.web_test_support import narrow_stored_run

        session_id, revision_id, segment_ids = self._create_case(
            [{"text": f"Cast line {index}."} for index in range(4)],
            name="narrow-history",
        )
        base = {
            "tts": {
                "service": "gemini",
                "model": "gemini-2.5-flash-tts",
                "voice": "Kore",
                "casting_enabled": True,
            }
        }
        self._persist_tts(session_id, base["tts"])
        with self.database.session() as session:
            save_generation_controls(
                session,
                session_id,
                expected_revision=0,
                characters=[{"id": "c-scrooge", "display_name": "Scrooge"}],
                cast={
                    "narrator": {"voice": "Kore"},
                    "characters": {"c-scrooge": {"voice": "Puck"}},
                },
            )
        snapshot = self._resolved(session_id, base)
        with self.database.session() as session:
            frozen = deepcopy(snapshot)
            freeze_cast_snapshot(
                session, revision_id, frozen, performance_runtime_settings(snapshot)
            )
            context = AudioIdentityContext(session, frozen)
            identities = {
                segment.id: context.for_segment(segment)
                for segment in session.scalars(
                    select(GenerationSegment).where(GenerationSegment.id.in_(segment_ids))
                )
            }
            run = GenerationRun(
                session_id=session_id,
                plan_revision_id=revision_id,
                status="completed",
                sequence_number=1,
                settings_snapshot_json=frozen,
            )
            session.add(run)
            session.flush()
            run_id = run.id
        for segment_id in segment_ids:
            artifact = self.services["artifacts"].register(
                self._wave_path(segment_id),
                kind="audio",
                role="generation_take",
                session_id=session_id,
                metadata={IDENTITY_KEY: identities[segment_id]},
            )
            with self.database.session() as session:
                plan_blocks.block_by_id(session, segment_id).status = "completed"
                session.add(
                    AudioTake(
                        generation_segment_id=segment_id,
                        artifact_id=artifact.id,
                        status="completed",
                        is_active=True,
                        duration_ms=100,
                    )
                )

        def counters(item):
            return {
                key: value
                for key, value in item.items()
                if key.endswith("_count")
                and key != "segment_count"
                and key != "active_segment_count"
            }

        live = counters(revision_history(self.database, session_id)["items"][0])
        assert live["reusable_segment_count"] == len(segment_ids), live
        # Stored whole, the run agrees with the live plan.
        assert (
            counters(
                revision_history(self.database, session_id, generation_run_id=run_id)["items"][0]
            )
            == live
        )

        original = narrow_stored_run(self.database, run_id, segment_ids[:2])
        try:
            # Cut to the two blocks it froze, the run still counts the rest as
            # the live plan does, rather than as an unknown identity.
            assert (
                counters(
                    revision_history(self.database, session_id, generation_run_id=run_id)["items"][
                        0
                    ]
                )
                == live
            )
            # A later change of the session's own delivery setting moves the
            # live view only: the cut run and the whole one keep counting every
            # block reusable, because a block they did not freeze is judged
            # under their own settings, with the cast and the speaker plan as
            # they are now.
            self._persist_tts(session_id, {**base["tts"], "generation_prompt": "Read quietly."})
            assert (
                counters(revision_history(self.database, session_id)["items"][0])[
                    "reusable_segment_count"
                ]
                == 0
            )
            assert (
                counters(
                    revision_history(self.database, session_id, generation_run_id=run_id)["items"][
                        0
                    ]
                )
                == live
            )
        finally:
            with self.database.session() as session:
                session.get_one(GenerationRun, run_id).settings_snapshot_json = original
        # Stored whole, the run counts the same blocks as before.
        assert (
            counters(
                revision_history(self.database, session_id, generation_run_id=run_id)["items"][0]
            )
            == live
        )

    # A block that fails to compile after a clean freeze keeps its failure for
    # itself. One block over the route's request limit is the only per-block
    # compile failure a person can produce that the freeze does not catch
    # first: the interface accepts the text, the freeze parses markup without
    # compiling, and only the block's own compile refuses it.

    @staticmethod
    def _vertex_override(*, prompt="Read warmly."):
        tts = {
            "service": "vertex_ai",
            "model": VERTEX_MODEL,
            "xtts_model": VERTEX_MODEL,
            "voice": "Kore",
            "language": "en",
            "provider_configs": [dict(VERTEX_ROUTE)],
        }
        if prompt is not None:
            tts["generation_prompt"] = prompt
        return {"tts": tts}

    def _overlong_case(self, *, name="overlong-block"):
        """Six blocks where only block 3 (index 2) is over the route's limit."""
        texts = [f"Block {index} line." for index in range(6)]
        texts[2] = OVERLONG_TEXT
        session_id, revision_id, segment_ids = self._create_case(
            [{"text": text} for text in texts], name=name
        )
        return session_id, revision_id, segment_ids, texts

    def _run_identities(self, run_id):
        with self.database.session() as session:
            run = session.get(GenerationRun, run_id)
            return dict(run.settings_snapshot_json["generation_audio_identities"])

    def _rendered_identity(self, segment_id):
        with self.database.session() as session:
            take = session.scalar(
                select(AudioTake).where(
                    AudioTake.generation_segment_id == segment_id,
                    AudioTake.status == "completed",
                )
            )
            self.assertIsNotNone(take, "block has no completed take")
            artifact = session.get(Artifact, take.artifact_id)
            return dict((artifact.metadata_json or {}).get(IDENTITY_KEY) or {})

    def _segment_statuses(self, segment_ids):
        with self.database.session() as session:
            return [
                plan_blocks.block_by_id(session, segment_id).status for segment_id in segment_ids
            ]

    def test_only_the_overlong_block_is_stored_unavailable(self):
        """The start stores real hashes for every block but the overlong one.

        Block 3 alone is over the route's limit, so block 3 alone is stored as
        ``unavailable`` with its own error. Blocks 4 to 6 come after it in
        ordinal order and compile for themselves, as the job's per-block check
        (a fresh context per block) computes them.
        """
        session_id, _revision_id, segment_ids, _texts = self._overlong_case()
        result = self.generation.start(session_id, run_override=self._vertex_override())
        self.assertEqual("queued", result["status"])
        stored = self._run_identities(result["id"])
        self.assertEqual(set(segment_ids), set(stored))
        failing = segment_ids[2]
        self.assertEqual("unavailable", stored[failing]["performance_request_hash"])
        self.assertIn("maximum is 8000 bytes", stored[failing]["performance_error"])
        for segment_id in (segment_ids[0], segment_ids[1], *segment_ids[3:]):
            self.assertNotEqual("unavailable", stored[segment_id]["performance_request_hash"])
            self.assertNotIn("performance_error", stored[segment_id])

    def test_a_run_renders_the_block_after_the_failing_one(self):
        """Block 4's own check passes against the start's stored hash, and it renders.

        The run-level pass and the start's pass are the same pass over the
        whole revision, so they agree; block 4's per-block check compares two
        real hashes and continues. Only block 3's take is non-reusable.
        """
        session_id, _revision_id, segment_ids, texts = self._overlong_case(name="overlong-run")
        result = self.generation.start(session_id, run_override=self._vertex_override())
        calls = []
        capabilities = TtsCapabilities(batch_synthesis=False, streaming_batch=False)

        def synthesize(text, _settings, **_kwargs):
            calls.append(text)
            return AudioSegment.silent(duration=20)

        with (
            patch.object(self.handlers.tts_providers, "synthesize", side_effect=synthesize),
            patch.object(
                self.handlers.tts_providers,
                "synthesis_capabilities",
                return_value=capabilities,
            ),
        ):
            finished = self.handlers.run_generation(
                self._job_payload(result["job_id"]),
                lambda *_args: None,
                threading.Event(),
            )
        self.assertEqual(texts, calls)
        self.assertEqual("completed", finished["status"])
        self.assertEqual(["completed"] * 6, self._segment_statuses(segment_ids))
        self.assertNotEqual(
            "unavailable",
            self._rendered_identity(segment_ids[3])["performance_request_hash"],
        )
        self.assertEqual(
            "unavailable",
            self._rendered_identity(segment_ids[2])["performance_request_hash"],
        )

    def test_a_grouped_run_stores_real_hashes_after_the_failing_block(self):
        """A grouped batch never runs the per-block check, so the stored hashes decide.

        The batch's one identity pass agrees with the start's, and each later
        block is stamped with its own identity: only block 3's take is
        non-reusable.
        """
        session_id, _revision_id, segment_ids, _texts = self._overlong_case(name="overlong-grouped")
        result = self.generation.start(session_id, run_override=self._vertex_override())
        payload = self._job_payload(result["job_id"])
        capabilities = TtsCapabilities(batch_synthesis=True, streaming_batch=True, max_batch_size=8)
        synthesized = []

        def start_batch(items, **_kwargs):
            synthesized.extend(item[0] for item in items)
            return iter(
                TtsBatchResult(id=segment_id, audio=AudioSegment.silent(duration=20))
                for segment_id, _text, _settings in items
            )

        with (
            patch.object(
                self.handlers.tts_providers,
                "synthesis_capabilities",
                return_value=capabilities,
            ),
            patch.object(self.handlers, "_start_streaming_tts_batch", side_effect=start_batch),
        ):
            finished = self.handlers.run_generation(payload, lambda *_args: None, threading.Event())
        self.assertEqual(6, len(synthesized))
        self.assertEqual("completed", finished["status"])
        self.assertEqual(["completed"] * 6, self._segment_statuses(segment_ids))
        for segment_id in segment_ids[3:]:
            self.assertNotEqual(
                "unavailable",
                self._rendered_identity(segment_id)["performance_request_hash"],
            )
        self.assertEqual(
            "unavailable",
            self._rendered_identity(segment_ids[2])["performance_request_hash"],
        )

    def test_a_failed_freeze_marks_every_block_unavailable(self):
        """A freeze that fails belongs to the revision, not to one block.

        There is then nothing for any block to compile against, so every block
        is stored with the revision's failure, whatever its own text is.
        """
        from pandrator.web.plans import generation_performance_snapshot

        session_id, _revision_id, segment_ids, _texts = self._overlong_case(name="failed-freeze")
        snapshot = self._resolved(session_id, self._vertex_override())
        message = "This revision cannot be frozen for performance."
        with self.database.session() as session:
            blocks = [plan_blocks.block_by_id(session, segment_id) for segment_id in segment_ids]
            with patch.object(
                generation_performance_snapshot,
                "freeze_generation_performance_snapshot",
                side_effect=ValueError(message),
            ):
                context = AudioIdentityContext(session, snapshot)
                identities = [context.for_segment(block) for block in blocks]
        for identity in identities:
            self.assertEqual("unavailable", identity["performance_request_hash"])
            self.assertEqual(message, identity["performance_error"])


if __name__ == "__main__":
    unittest.main()
