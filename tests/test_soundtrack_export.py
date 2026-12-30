"""Real FFmpeg regressions for standalone soundtrack export from video sources."""

import hashlib
import json
import math
import shutil
import struct
import subprocess
import tempfile
import threading
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import func, select

from pandrator.web.accounts.auth import BootstrapTokenStore
from pandrator.web.api import create_app
from pandrator.web.db.models import Artifact
from pandrator.web.exports.soundtrack_export import (
    ensure_soundtrack_master,
    export_soundtrack_file,
    probe_soundtrack_media,
)


@unittest.skipUnless(
    shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg and FFprobe required"
)
class SoundtrackExportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        bootstrap = BootstrapTokenStore()
        self.app = create_app(data_root=self.temp.name, testing=True, bootstrap_tokens=bootstrap)
        self.addCleanup(self.app.extensions["pandrator"]["database"].dispose)
        self.client = self.app.test_client()
        # Start the token lifetime after potentially slow app setup.
        token = bootstrap.issue()
        self.headers = {
            "X-CSRF-Token": self.client.post(
                "/api/v1/auth/bootstrap", json={"token": token}
            ).get_json()["csrf_token"]
        }
        self.services = self.app.extensions["pandrator"]["services"]
        self.sid = self.client.post(
            "/api/v1/sessions",
            json={"name": "Soundtrack regression", "workflow_kind": "voiceover"},
            headers=self.headers,
        ).get_json()["id"]
        self.handlers = self.services.workflow_handlers
        self.original = self.services.paths.uploads / "recording.mp4"
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "color=black:s=64x64:r=25:d=3",
                "-f",
                "lavfi",
                "-i",
                "anullsrc=r=48000:cl=stereo",
                "-t",
                "3",
                "-c:v",
                "libx264",
                "-c:a",
                "aac",
                str(self.original),
            ],
            check=True,
            capture_output=True,
        )
        self.source = self.services.artifacts.register(
            self.original, kind="mp4", role="upload", session_id=self.sid
        )
        asset = self.services.source_library.ensure_for_artifact(
            self.source.id, display_name="recording.mp4"
        )
        self.services.source_library.attach(
            self.sid, asset["id"] if isinstance(asset, dict) else asset.id
        )
        self.speech_path = self.services.paths.uploads / "speech.wav"
        self.write_speech(self.speech_path, 2.0)
        self.speech = self.services.artifacts.register(
            self.speech_path, kind="audio", role="dubbing_audio", session_id=self.sid
        )
        self.settings = {
            "export_mode": "audio",
            "audio_mode": "mixed",
            "format": "wav",
            "subtitle_mode": "none",
            "target_language": "de",
            "mix_ducking": "strong",
            "audio_match_source_duration": True,
        }

    @staticmethod
    def write_speech(path, duration):
        rate = 48000
        with wave.open(str(path), "wb") as output:
            output.setnchannels(1)
            output.setsampwidth(2)
            output.setframerate(rate)
            output.writeframes(
                b"".join(
                    struct.pack(
                        "<h",
                        int(4000 * math.sin(2 * math.pi * 440 * index / rate))
                        if 0.5 <= index / rate <= 1.5
                        else 0,
                    )
                    for index in range(round(duration * rate))
                )
            )

    def master(self, settings=None, event=None):
        return ensure_soundtrack_master(
            self.handlers.delivery.context(),
            session_id=self.sid,
            source=self.source,
            speech=self.speech,
            audio_mode="mixed",
            settings=settings or self.settings,
            cancel_event=event or threading.Event(),
        )

    def test_dubbed_master_takes_the_speech_translation_not_the_recording(self):
        # The recording is an earlier export made from translation A and the
        # speech comes from B. A dubbed master plays only B's speech; a source
        # master plays only the recording, so it keeps A.
        from pandrator.web.db.models import Artifact

        def register_translation(name):
            path = self.services.paths.uploads / name
            path.write_text("1\n00:00:00,000 --> 00:00:00,800\nHallo.\n", encoding="utf-8")
            return self.services.artifacts.register(
                path,
                kind="srt",
                role="translation",
                session_id=self.sid,
                metadata={"language": "de"},
            )

        earlier = register_translation("earlier.srt")
        current = register_translation("current.srt")
        database = self.services.database
        with database.session() as session:
            for artifact_id, translation_id in (
                (self.source.id, earlier.id),
                (self.speech.id, current.id),
            ):
                row = session.get(Artifact, artifact_id)
                row.metadata_json = {
                    **(row.metadata_json or {}),
                    "source_translation_artifact_id": translation_id,
                }
            session.commit()
        for audio_mode, expected in (("dubbed", current.id), ("source", earlier.id)):
            with self.subTest(audio_mode=audio_mode):
                master = ensure_soundtrack_master(
                    self.handlers.delivery.context(),
                    session_id=self.sid,
                    source=self.source,
                    speech=self.speech,
                    audio_mode=audio_mode,
                    settings=self.settings,
                    cancel_event=threading.Event(),
                )
                self.assertEqual(
                    expected, master.metadata_json.get("source_translation_artifact_id")
                )

    def test_dubbed_master_does_not_fall_back_to_the_recording_translation(self):
        # The recording is an earlier export made from translation A and the
        # speech has no translation lineage: a dubbed or mixed master has none.
        from pandrator.web.db.models import Artifact

        path = self.services.paths.uploads / "earlier.srt"
        path.write_text("1\n00:00:00,000 --> 00:00:00,800\nHallo.\n", encoding="utf-8")
        earlier = self.services.artifacts.register(
            path,
            kind="srt",
            role="translation",
            session_id=self.sid,
            metadata={"language": "de"},
        )
        with self.services.database.session() as session:
            row = session.get(Artifact, self.source.id)
            row.metadata_json = {
                **(row.metadata_json or {}),
                "source_translation_artifact_id": earlier.id,
            }
            session.commit()
        for audio_mode in ("dubbed", "mixed"):
            with self.subTest(audio_mode=audio_mode):
                master = ensure_soundtrack_master(
                    self.handlers.delivery.context(),
                    session_id=self.sid,
                    source=self.source,
                    speech=self.speech,
                    audio_mode=audio_mode,
                    settings=self.settings,
                    cancel_event=threading.Event(),
                )
                self.assertIsNone(master.metadata_json.get("source_translation_artifact_id"))

    def test_every_export_reports_the_translation_it_plays(self):
        """One lineage rule across every output kind and lineage state.

        Rows: dub, mixed and source-only audio and video, and subtitles. States:
        the speech made from translation B or from none, and the recording an
        earlier export made from translation A or a plain upload. An output
        reports the translation it plays: the speech's for dub and mixed (or
        none), the recording's for source-only, the subtitle's own for
        subtitles. A later walk from the output agrees, so it never reaches
        the recording through a dub, and the recording stays a provenance
        ancestor of every media output.
        """
        from pandrator.web.artifacts.artifact_lineage import translation_lineage
        from pandrator.web.db.models import ArtifactEdge

        database = self.services.database

        def ancestors(session, artifact_id):
            seen, pending = set(), [artifact_id]
            while pending:
                current = pending.pop()
                for parent in session.scalars(
                    select(ArtifactEdge.parent_artifact_id).where(
                        ArtifactEdge.child_artifact_id == current
                    )
                ):
                    if parent not in seen:
                        seen.add(parent)
                        pending.append(parent)
            return seen

        def state(index, *, recording_from_a, speech_from_b):
            sid = self.client.post(
                "/api/v1/sessions",
                json={"name": f"Lineage table {index}", "workflow_kind": "voiceover"},
                headers=self.headers,
            ).get_json()["id"]
            folder = self.services.paths.uploads / f"lineage-{index}"
            folder.mkdir()
            recording_path = folder / "recording.mp4"
            shutil.copy2(self.original, recording_path)
            recording = self.services.artifacts.register(
                recording_path, kind="mp4", role="upload", session_id=sid
            )
            asset = self.services.source_library.ensure_for_artifact(
                recording.id, display_name="recording.mp4"
            )
            self.services.source_library.attach(
                sid, asset["id"] if isinstance(asset, dict) else asset.id
            )
            speech_path = folder / "speech.wav"
            self.write_speech(speech_path, 2.0)
            speech = self.services.artifacts.register(
                speech_path, kind="audio", role="dubbing_audio", session_id=sid
            )
            made = {}
            for name in ("earlier", "current"):
                path = folder / f"{name}.srt"
                path.write_text("1\n00:00:00,000 --> 00:00:00,800\nHallo.\n", encoding="utf-8")
                made[name] = self.services.artifacts.register(
                    path,
                    kind="srt",
                    role="translation",
                    session_id=sid,
                    metadata={"language": "de"},
                )
            stamps = []
            if recording_from_a:
                stamps.append((recording.id, made["earlier"].id))
            if speech_from_b:
                stamps.append((speech.id, made["current"].id))
            with database.session() as session:
                for artifact_id, translation_id in stamps:
                    row = session.get(Artifact, artifact_id)
                    row.metadata_json = {
                        **(row.metadata_json or {}),
                        "source_translation_artifact_id": translation_id,
                    }
                session.commit()
            return sid, recording, made["earlier"].id, made["current"].id

        base = {"target_language": "de", "mix_ducking": "strong", "subtitle_mode": "none"}
        rows = [
            (
                "dub audio",
                {"export_mode": "audio", "format": "wav", "audio_mode": "dubbing_only"},
                "speech",
            ),
            (
                "mixed audio",
                {"export_mode": "audio", "format": "wav", "audio_mode": "mixed"},
                "speech",
            ),
            (
                "source-only audio",
                {"export_mode": "audio", "format": "wav", "audio_mode": "preserve"},
                "recording",
            ),
            ("dub video", {"export_mode": "media", "audio_mode": "dubbing_only"}, "speech"),
            ("mixed video", {"export_mode": "media", "audio_mode": "mixed"}, "speech"),
            ("source-only video", {"export_mode": "media", "audio_mode": "preserve"}, "recording"),
            (
                "subtitles",
                {"export_mode": "subtitles", "subtitle_selection": "translation"},
                "subtitle",
            ),
        ]
        states = [
            (recording_from_a, speech_from_b)
            for recording_from_a in (True, False)
            for speech_from_b in (True, False)
        ]
        for index, (recording_from_a, speech_from_b) in enumerate(states):
            sid, recording, earlier_id, current_id = state(
                index, recording_from_a=recording_from_a, speech_from_b=speech_from_b
            )
            expected_by_source = {
                "speech": current_id if speech_from_b else None,
                "recording": earlier_id if recording_from_a else None,
                "subtitle": current_id,
            }
            for kind, settings, source in rows:
                with self.subTest(
                    kind=kind, recording_from_a=recording_from_a, speech_from_b=speech_from_b
                ):
                    result = self.handlers.export(
                        {"session_id": sid, "settings": {**base, **settings}},
                        lambda *_: None,
                        threading.Event(),
                    )
                    expected = expected_by_source[source]
                    self.assertTrue(result["artifact_ids"])
                    with database.session() as session:
                        for artifact_id in result["artifact_ids"]:
                            output = session.get(Artifact, artifact_id)
                            if output.kind == "srt" and source != "subtitle":
                                continue
                            reported = (output.metadata_json or {}).get(
                                "source_translation_artifact_id"
                            )
                            self.assertEqual(expected, reported, output.role)
                            walked = translation_lineage(session, output.id)
                            self.assertEqual(expected, walked[0] if walked else None, output.role)
                            if source != "subtitle":
                                self.assertIn(
                                    recording.id, ancestors(session, output.id), output.role
                                )

    def test_attached_cover_art_is_not_a_video_track(self):
        directory = Path(self.temp.name)
        for name, extra in (
            ("cover.mp4", ["-c:v", "mjpeg", "-disposition:v:0", "attached_pic"]),
            (
                "cover.mp3",
                [
                    "-c:a",
                    "libmp3lame",
                    "-c:v",
                    "mjpeg",
                    "-metadata:s:v",
                    "title=Album cover",
                    "-metadata:s:v",
                    "comment=Cover (front)",
                ],
            ),
        ):
            with self.subTest(name=name):
                path = directory / name
                subprocess.run(
                    [
                        "ffmpeg",
                        "-v",
                        "error",
                        "-y",
                        "-f",
                        "lavfi",
                        "-i",
                        "anullsrc=r=48000:cl=stereo",
                        "-f",
                        "lavfi",
                        "-i",
                        "color=black:s=64x64:r=1:d=1",
                        "-map",
                        "0:a",
                        "-map",
                        "1:v",
                        "-t",
                        "1",
                        *extra,
                        str(path),
                    ],
                    check=True,
                    capture_output=True,
                )
                info = probe_soundtrack_media(path)
                self.assertFalse(info["has_video"])
                self.assertTrue(info["has_audio"])
        real_video = probe_soundtrack_media(self.original)
        self.assertTrue(real_video["has_video"])
        self.assertTrue(real_video["has_audio"])
        self.assertFalse(real_video["hdr"])

    def test_probe_marks_hdr_video_for_the_standard_colour_depth_notice(self):
        from pandrator.web.exports.export_video import HDR_STANDARD_DEPTH_NOTE

        path = Path(self.temp.name) / "hdr.mkv"
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "color=black:s=64x64:r=5:d=1",
                "-color_primaries",
                "bt2020",
                "-color_trc",
                "smpte2084",
                "-colorspace",
                "bt2020nc",
                "-pix_fmt",
                "yuv420p10le",
                "-c:v",
                "libx265",
                "-preset",
                "ultrafast",
                str(path),
            ],
            check=True,
            capture_output=True,
        )
        info = probe_soundtrack_media(path)
        self.assertTrue(info["hdr"])
        self.assertIn("standard colour depth", HDR_STANDARD_DEPTH_NOTE)

    def test_audio_only_settings_survive_saving_with_a_video_source(self):
        endpoint = f"/api/v1/sessions/{self.sid}/settings/output"
        for audio_format in ("flac", "mp3"):
            with self.subTest(format=audio_format):
                current = self.client.get(endpoint).get_json()
                response = self.client.put(
                    endpoint,
                    json={
                        "value": {
                            "export_mode": "audio",
                            "audio_mode": "mixed",
                            "format": audio_format,
                            "bitrate": "192k",
                            "audio_match_source_duration": False,
                            "subtitle_mode": "burned",
                            "video_transcode": True,
                        }
                    },
                    headers={**self.headers, "If-Match": f'"{current["revision"]}"'},
                )
                self.assertEqual(response.status_code, 200, response.get_json())
                saved = self.client.get(endpoint).get_json()
                self.assertEqual(saved["effective"]["export_mode"], "audio")
                self.assertEqual(saved["effective"]["format"], audio_format)
                self.assertEqual(saved["effective"]["audio_mode"], "mixed")
                self.assertFalse(saved["effective"]["audio_match_source_duration"])
                # Kept for the video, without a use in an export of the sound.
                self.assertEqual(saved["override"]["subtitle_mode"], "burned")
                self.assertEqual(saved["effective"]["subtitle_mode"], "none")
                self.assertFalse(saved["effective"]["video_transcode"])

    def test_video_source_produces_only_audio_with_full_timeline_and_silence(self):
        master = self.master()
        path = self.services.paths.managed_path(master.relative_path)
        info = probe_soundtrack_media(path)
        self.assertFalse(info["has_video"])
        self.assertTrue(info["has_audio"])
        self.assertAlmostEqual(info["duration"], 3, places=3)
        raw = subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-i",
                str(path),
                "-f",
                "f32le",
                "-ac",
                "1",
                "-ar",
                "48000",
                "-",
            ],
            check=True,
            capture_output=True,
        ).stdout
        samples = struct.unpack("<" + "f" * (len(raw) // 4), raw)
        self.assertLess(max(abs(value) for value in samples[:16000]), 0.00001)
        self.assertGreater(max(abs(value) for value in samples[24000:72000]), 0.001)
        self.assertLess(max(abs(value) for value in samples[-24000:]), 0.00001)
        self.assertEqual(master.metadata_json["language"], "de")

    def test_audio_and_video_requests_reuse_the_same_lossless_master(self):
        first = self.master()
        second = self.master({**self.settings, "export_mode": "media", "format": "mp3"})
        self.assertEqual(first.id, second.id)
        with self.services.database.session() as session:
            self.assertEqual(
                session.scalar(
                    select(func.count())
                    .select_from(Artifact)
                    .where(Artifact.role == "soundtrack_master")
                ),
                1,
            )

    def test_handler_audio_mode_does_not_render_video_or_export_sidecar_subtitles(self):
        with patch(
            "pandrator.logic.dubbing.video_muxing.build_replace_video_audio_command",
            side_effect=AssertionError("must not render video"),
        ):
            result = self.handlers.export(
                {"session_id": self.sid, "settings": self.settings},
                lambda *_: None,
                threading.Event(),
            )
        self.assertEqual(len(result["artifact_ids"]), 1)
        with self.services.database.session() as session:
            artifact = session.get(Artifact, result["artifact_ids"][0])
            self.assertEqual(artifact.role, "export_mixed_audio")
            self.assertTrue(artifact.metadata_json["audio_only"])
            info = probe_soundtrack_media(self.services.paths.managed_path(artifact.relative_path))
        self.assertFalse(info["has_video"])
        self.assertAlmostEqual(info["duration"], 3, places=3)

    def test_long_speech_is_rejected_instead_of_clipped(self):
        path = self.services.paths.uploads / "too-long.wav"
        self.write_speech(path, 4)
        speech = self.services.artifacts.register(
            path, kind="audio", role="dubbing_audio", session_id=self.sid
        )
        with self.assertRaisesRegex(ValueError, "exceeds the recording"):
            ensure_soundtrack_master(
                self.handlers.delivery.context(),
                session_id=self.sid,
                source=self.source,
                speech=speech,
                audio_mode="mixed",
                settings=self.settings,
                cancel_event=threading.Event(),
            )

    def test_flac_export_preserves_master_duration_and_has_no_video(self):
        master = self.master()
        result = export_soundtrack_file(
            self.handlers.delivery.context(),
            session_id=self.sid,
            master=master,
            destination=self.services.paths.uploads / "final.flac",
            settings={**self.settings, "format": "flac"},
            cancel_event=threading.Event(),
        )
        info = probe_soundtrack_media(self.services.paths.managed_path(result.relative_path))
        self.assertFalse(info["has_video"])
        self.assertAlmostEqual(info["duration"], 3, places=3)
        self.assertEqual(result.metadata_json["soundtrack_master_id"], master.id)

    def test_the_language_is_the_one_spoken_and_not_what_an_old_master_says(self):
        master = self.master()
        with self.services.database.session() as session:
            speech_id = master.metadata_json["soundtrack"]["speech_id"]
            speech = session.get(Artifact, speech_id)
            speech.metadata_json = {**(speech.metadata_json or {}), "speech_language": "pl"}
        master.metadata_json = {**master.metadata_json, "language": "en"}
        result = export_soundtrack_file(
            self.handlers.delivery.context(),
            session_id=self.sid,
            master=master,
            destination=self.services.paths.uploads / "spoken.flac",
            settings={**self.settings, "format": "flac"},
            cancel_event=threading.Event(),
        )
        self.assertEqual("pl", result.metadata_json["audio_language"])
        self.assertEqual("generated_text", result.metadata_json["audio_language_origin"])

    def test_cancellation_does_not_publish_partial_soundtrack(self):
        event = threading.Event()
        event.set()
        with self.assertRaises(InterruptedError):
            self.master(event=event)
        with self.services.database.session() as session:
            self.assertEqual(
                session.scalar(
                    select(func.count())
                    .select_from(Artifact)
                    .where(Artifact.role == "soundtrack_master")
                ),
                0,
            )

    def _assert_source_soundtrack(self, path):
        info = probe_soundtrack_media(path)
        self.assertFalse(info["has_video"])
        self.assertTrue(info["has_audio"])
        self.assertAlmostEqual(3.0, info["duration"], places=3)
        decoded = subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-i",
                str(path),
                "-f",
                "f32le",
                "-ac",
                "1",
                "-ar",
                "48000",
                "-",
            ],
            check=True,
            capture_output=True,
        ).stdout
        self.assertEqual(3 * 48000 * 4, len(decoded))
        self.assertLess(
            max(abs(sample[0]) for sample in struct.iter_unpack("<f", decoded)), 0.000001
        )

    def test_source_only_master_uses_default_timeline_and_ignores_generated_track(self):
        masters = []
        for speech in (None, self.speech):
            with self.subTest(speech=speech.id if speech else None):
                master = ensure_soundtrack_master(
                    self.handlers.delivery.context(),
                    session_id=self.sid,
                    source=self.source,
                    speech=speech,
                    audio_mode="source",
                    settings={},
                    cancel_event=threading.Event(),
                )
                masters.append(master)
                definition = master.metadata_json["soundtrack"]
                self.assertTrue(definition["match_reference"])
                self.assertEqual(self.source.id, definition["source_id"])
                self.assertIsNone(definition["speech_id"])
                self.assertEqual(144000, definition["samples"])
        self.assertEqual(masters[0].id, masters[1].id)
        self._assert_source_soundtrack(self.services.paths.managed_path(masters[0].relative_path))

    def test_legacy_master_key_is_not_reused_for_source_but_is_for_mixed_mp4(self):
        from pandrator.web.exports.soundtrack_export import MIX_KEYS, SAMPLE_RATE

        samples = 3 * SAMPLE_RATE
        for mode in ("source", "mixed"):
            definition = {
                "version": 4,
                "source_id": self.source.id,
                "source_hash": self.source.content_hash,
                "speech_id": self.speech.id if mode == "mixed" else None,
                "speech_hash": self.speech.content_hash if mode == "mixed" else None,
                "audio_mode": mode,
                "samples": samples,
                "sample_rate": SAMPLE_RATE,
                "match_reference": True,
                "tail_extension_ms": 0,
                "mix": {key: self.settings.get(key) for key in MIX_KEYS} if mode == "mixed" else {},
            }
            legacy_key = hashlib.sha256(json.dumps(definition, sort_keys=True).encode()).hexdigest()
            legacy_path = self.services.paths.uploads / f"legacy-{mode}.wav"
            legacy_path.write_bytes(b"legacy master")
            legacy = self.services.artifacts.register(
                legacy_path,
                kind="audio",
                role="soundtrack_master",
                session_id=self.sid,
                metadata={"soundtrack_key": legacy_key},
            )
            with self.subTest(audio_mode=mode):
                master = ensure_soundtrack_master(
                    self.handlers.delivery.context(),
                    session_id=self.sid,
                    source=self.source,
                    speech=self.speech if mode == "mixed" else None,
                    audio_mode=mode,
                    settings=self.settings,
                    cancel_event=threading.Event(),
                )
                if mode == "source":
                    self.assertNotEqual(legacy.id, master.id)
                else:
                    self.assertEqual(legacy.id, master.id)

    def test_source_master_keeps_a_late_audio_start_on_the_picture_timeline(self):
        late_path = self.services.paths.uploads / "late.mkv"
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "color=black:s=64x64:r=25:d=6",
                "-f",
                "lavfi",
                "-i",
                "sine=f=440:d=2",
                "-filter_complex",
                "[1:a]asetpts=PTS+3/TB[a]",
                "-map",
                "0:v",
                "-map",
                "[a]",
                "-c:v",
                "libx264",
                "-c:a",
                "aac",
                str(late_path),
            ],
            check=True,
            capture_output=True,
        )
        late_source = self.services.artifacts.register(
            late_path, kind="mkv", role="upload", session_id=self.sid
        )
        master = ensure_soundtrack_master(
            self.handlers.delivery.context(),
            session_id=self.sid,
            source=late_source,
            speech=None,
            audio_mode="source",
            settings={},
            cancel_event=threading.Event(),
        )
        path = self.services.paths.managed_path(master.relative_path)
        decoded = subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-i",
                str(path),
                "-f",
                "f32le",
                "-ac",
                "1",
                "-ar",
                "48000",
                "-",
            ],
            check=True,
            capture_output=True,
        ).stdout
        onset = next(
            (
                index / 48000
                for index, (sample,) in enumerate(struct.iter_unpack("<f", decoded))
                if abs(sample) > 0.01
            ),
            None,
        )
        self.assertAlmostEqual(3.0, onset, delta=0.1)

    def test_source_only_handler_exports_recording_without_video_or_generated_speech(self):
        settings = {**self.settings, "audio_mode": "preserve"}
        settings.pop("audio_match_source_duration")
        with patch(
            "pandrator.logic.dubbing.video_muxing.build_replace_video_audio_command",
            side_effect=AssertionError("source soundtrack must not render video"),
        ):
            result = self.handlers.export(
                {"session_id": self.sid, "settings": settings},
                lambda *_: None,
                threading.Event(),
            )
        self.assertEqual(1, len(result["artifact_ids"]))
        with self.services.database.session() as db:
            exported = db.get(Artifact, result["artifact_ids"][0])
            self.assertEqual("export_source_audio", exported.role)
            self.assertTrue(exported.metadata_json["audio_only"])
            self.assertIsNone(exported.metadata_json["soundtrack"]["speech_id"])
            path = self.services.paths.managed_path(exported.relative_path)
        self._assert_source_soundtrack(path)
