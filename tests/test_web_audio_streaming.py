import json
import os
import shutil
import sys
import tempfile
import threading
import time
import tracemalloc
import unittest
import wave
from pathlib import Path
from unittest import mock

import numpy as np
from pydub import AudioSegment
from pydub.generators import Sine

from pandrator.web import audio_assembly
from pandrator.web.artifacts import ArtifactService
from pandrator.web.audio_assembly import (
    PYDUB_BACKEND,
    STREAMING_BACKEND,
    AudioAssemblyCancelled,
    AudioAssemblyPart,
    assemble_audio_plan,
    build_audio_assembly_plan,
    resolve_assembly_backend,
)
from pandrator.web.database import Database
from pandrator.web.media_process import (
    MediaProcessCancelled,
    find_first_audible_seconds,
    run_media_process,
)
from pandrator.web.sessions import SessionService
from pandrator.web.trailing_breath import apply_tail, detect_tail
from pandrator.web.waveform import WaveformCancelled, generate_waveform_peaks
from pandrator.web.workflow_handlers import WorkflowHandlers
from tests.web_test_support import prepare_web_test_data_root


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg qualification requires ffmpeg and ffprobe")
class StreamingAudioAssemblyTests(unittest.TestCase):
    def test_plan_contains_metadata_only_and_resolves_chapter_starts(self):
        plan = build_audio_assembly_plan(
            [
                AudioAssemblyPart(Path("first.wav"), 100, silence_after_ms=50),
                AudioAssemblyPart(Path("second.wav"), 200),
            ],
            output_format="wav",
            sample_rate_hz=24000,
            channels=1,
            chapters=[(0, "First"), (1, "Second")],
        )

        self.assertEqual(350, plan.expected_duration_ms)
        self.assertEqual([0, 150], [chapter.expected_start_ms for chapter in plan.chapters])
        self.assertTrue(all(isinstance(part.path, Path) for part in plan.parts))
        self.assertFalse(any(isinstance(value, AudioSegment) for part in plan.parts for value in vars(part).values()))

    def test_mixed_codecs_rates_fades_chapters_and_long_paths_stream_correctly(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            long_folder = root / ("source folder with apostrophe's " + ("x" * 90))
            long_folder.mkdir()
            first = long_folder / "first take.wav"
            second = long_folder / "second take.mp3"
            Sine(440, sample_rate=22050).to_audio_segment(duration=160).export(first, format="wav").close()
            (
                Sine(660, sample_rate=44100)
                .to_audio_segment(duration=200)
                .set_channels(2)
                .export(second, format="mp3", bitrate="128k")
                .close()
            )
            destination = root / "mixed output.wav"
            plan = build_audio_assembly_plan(
                [
                    AudioAssemblyPart(
                        first,
                        160,
                        silence_after_ms=90,
                        fade_in_ms=30,
                        fade_out_ms=30,
                    ),
                    AudioAssemblyPart(
                        second,
                        200,
                        fade_in_ms=30,
                        fade_out_ms=30,
                    ),
                ],
                output_format="wav",
                sample_rate_hz=22050,
                channels=1,
                chapters=[(0, "First"), (1, "Second")],
            )

            result = assemble_audio_plan(plan, destination)
            decoded = AudioSegment.from_wav(destination)

            self.assertEqual(STREAMING_BACKEND, result.backend)
            self.assertLessEqual(abs(result.duration_ms - 450), 20)
            self.assertLessEqual(abs(len(decoded) - 450), 20)
            self.assertLess(decoded[:5].max, decoded[60:100].max)
            self.assertLess(decoded[150:160].max, decoded[60:100].max)
            self.assertLess(decoded[175:235].max, decoded[60:100].max // 20)
            self.assertLessEqual(abs(result.chapter_starts_ms[1] - 250), 15)

    def test_fades_on_matching_wav_sources_equal_ffmpeg_without_starting_it(self):
        # rate, channels, frames, expected ms, fade in ms, fade out ms
        cases = (
            (24000, 1, 24000, 1000, 25, 30),
            (44100, 2, 4410, 100, 19, 25),
            (22050, 1, 2205, 100, 10, 11),
            (24000, 2, 1200, 50, 40, 40),  # overlapping
            (24000, 1, 1200, 50, 120, 120),  # longer than the source
            (24000, 1, 24013, 1001, 30, 50),  # recorded duration rounded up
            (24000, 1, 24013, 1000, 30, 50),  # and down
            (24000, 1, 2400, 80, 10, 20),  # recorded duration out of date
            (24000, 1, 2400, 130, 10, 60),
            (24000, 1, 2400, 0, 10, 10),  # unknown duration: no fade
            (24000, 1, 200000, 8333, 20, 4000),  # fade across several reads
        )
        random = np.random.default_rng(7)
        for case in cases:
            rate, channels, frames, expected_ms, fade_in_ms, fade_out_ms = case
            with self.subTest(case=case), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                source = root / "source.wav"
                samples = random.integers(-32768, 32768, size=(frames, channels), dtype="<i2")
                with wave.open(str(source), "wb") as writer:
                    writer.setparams((channels, 2, rate, 0, "NONE", ""))
                    writer.writeframes(samples.tobytes())
                plan = build_audio_assembly_plan(
                    [
                        AudioAssemblyPart(
                            source, expected_ms, fade_in_ms=fade_in_ms, fade_out_ms=fade_out_ms
                        )
                    ],
                    output_format="wav",
                    sample_rate_hz=rate,
                    channels=channels,
                )
                audio_assembly._normalize_part(
                    plan.parts[0], root / "ffmpeg.wav", plan.encoding,
                    ffmpeg_executable="ffmpeg", cancel_event=None,
                )
                with mock.patch.object(
                    audio_assembly, "run_media_process", side_effect=AssertionError("FFmpeg started")
                ):
                    assemble_audio_plan(plan, root / "out.wav", backend=STREAMING_BACKEND)
                with (
                    wave.open(str(root / "ffmpeg.wav")) as reference,
                    wave.open(str(root / "out.wav")) as result,
                ):
                    self.assertEqual(reference.getnframes(), result.getnframes())
                    self.assertTrue(reference.readframes(frames) == result.readframes(frames))

    def test_fades_with_breath_removal_on_matching_wav_equal_the_ffmpeg_path(self):
        rate = 24000
        t = np.arange(rate // 2) / rate
        voice = 6000 * np.sin(2 * np.pi * 180 * t)
        pause = np.zeros(rate // 4)
        noise = np.random.default_rng(73).normal(size=t.size)
        breath = np.convolve(noise, [75, 120, 75], mode="same") * np.sin(2 * np.pi * t) ** 2
        take = np.concatenate([voice, pause, breath, pause]).astype("<i2")
        expected_ms = round(take.size * 1000 / rate)
        direct_copy = audio_assembly._copy_direct_pcm_wav

        def through_ffmpeg(source, writer, **kwargs):
            # The streaming loop passes fades only for the original take, so
            # declining that call sends the take through FFmpeg first.
            if kwargs.get("fades") is not None:
                return None
            return direct_copy(source, writer, **kwargs)

        # fade in ms, fade out ms, whether the breath must be found
        for fade_in_ms, fade_out_ms, found in ((0, 0, True), (20, 30, True), (20, 400, False)):
            with (
                self.subTest(fade_in_ms=fade_in_ms, fade_out_ms=fade_out_ms),
                tempfile.TemporaryDirectory() as directory,
            ):
                root = Path(directory)
                source = root / "take.wav"
                with wave.open(str(source), "wb") as writer:
                    writer.setparams((1, 2, rate, 0, "NONE", ""))
                    writer.writeframes(take.tobytes())
                plan = build_audio_assembly_plan(
                    [
                        AudioAssemblyPart(
                            source,
                            expected_ms,
                            fade_in_ms=fade_in_ms,
                            fade_out_ms=fade_out_ms,
                            remove_breath=True,
                        )
                    ],
                    output_format="wav",
                    sample_rate_hz=rate,
                    channels=1,
                )
                with mock.patch.object(
                    audio_assembly, "run_media_process", side_effect=AssertionError("FFmpeg started")
                ):
                    direct = assemble_audio_plan(plan, root / "direct.wav", backend=STREAMING_BACKEND)
                with mock.patch.object(audio_assembly, "_copy_direct_pcm_wav", side_effect=through_ffmpeg):
                    reference = assemble_audio_plan(plan, root / "ffmpeg.wav", backend=STREAMING_BACKEND)
                if found:
                    self.assertIsNotNone(direct.breath_ranges[0])
                self.assertEqual(reference.breath_ranges, direct.breath_ranges)
                with (
                    wave.open(str(root / "ffmpeg.wav")) as expected,
                    wave.open(str(root / "direct.wav")) as result,
                ):
                    self.assertEqual(expected.getnframes(), result.getnframes())
                    self.assertTrue(
                        expected.readframes(expected.getnframes()) == result.readframes(result.getnframes())
                    )

    def test_streaming_encoder_supports_every_output_container(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.wav"
            Sine(440, sample_rate=24000).to_audio_segment(duration=180).export(
                source,
                format="wav",
            ).close()
            for output_format in ("wav", "mp3", "m4b", "opus", "flac"):
                with self.subTest(output_format=output_format):
                    plan = build_audio_assembly_plan(
                        [AudioAssemblyPart(source, 180)],
                        output_format=output_format,
                        bitrate="128k",
                        sample_rate_hz=24000,
                        channels=1,
                    )
                    destination = root / f"output.{output_format}"

                    result = assemble_audio_plan(plan, destination)

                    self.assertLessEqual(abs(result.duration_ms - 180), 1)
                    self.assertLessEqual(
                        abs(len(AudioSegment.from_file(destination)) - 180),
                        50,
                    )

    def test_thousands_of_pcm_segments_keep_python_memory_bounded(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "ten-ms.wav"
            AudioSegment.silent(duration=10, frame_rate=8000).export(source, format="wav").close()
            plan = build_audio_assembly_plan(
                [AudioAssemblyPart(source, 10) for _index in range(2000)],
                output_format="wav",
                sample_rate_hz=8000,
                channels=1,
            )
            destination = root / "twenty-seconds.wav"

            tracemalloc.start()
            result = assemble_audio_plan(plan, destination)
            _current, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()

            self.assertEqual(20000, result.duration_ms)
            self.assertLess(peak, 8 * 1024 * 1024)
            self.assertEqual(2000, len(result.part_duration_ms))
            self.assertTrue(destination.is_file())

    def test_peak_memory_does_not_follow_single_take_duration(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            peaks = []
            for duration_ms in (1000, 60000):
                source = root / f"source-{duration_ms}.wav"
                AudioSegment.silent(
                    duration=duration_ms,
                    frame_rate=8000,
                ).export(source, format="wav").close()
                plan = build_audio_assembly_plan(
                    [AudioAssemblyPart(source, duration_ms)],
                    output_format="wav",
                    sample_rate_hz=8000,
                    channels=1,
                )
                tracemalloc.start()
                assemble_audio_plan(plan, root / f"output-{duration_ms}.wav")
                _current, peak = tracemalloc.get_traced_memory()
                tracemalloc.stop()
                peaks.append(peak)

            self.assertLessEqual(peaks[1], peaks[0] + 1024 * 1024)

    def test_cancellation_removes_partial_output_and_temporary_workspace(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.wav"
            AudioSegment.silent(duration=25, frame_rate=8000).export(source, format="wav").close()
            plan = build_audio_assembly_plan(
                [AudioAssemblyPart(source, 25) for _index in range(50)],
                output_format="wav",
                sample_rate_hz=8000,
                channels=1,
            )
            destination = root / "canceled.wav"
            canceled = threading.Event()

            def progress(_fraction, _detail):
                canceled.set()

            with self.assertRaises(AudioAssemblyCancelled):
                assemble_audio_plan(
                    plan,
                    destination,
                    cancel_event=canceled,
                    progress=progress,
                )

            self.assertFalse(destination.exists())
            self.assertEqual([], list(root.glob(".assembly-stream-*")))

    def test_pydub_backend_remains_an_explicit_compatibility_switch(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.wav"
            Sine(440).to_audio_segment(duration=100).export(source, format="wav").close()
            plan = build_audio_assembly_plan(
                [AudioAssemblyPart(source, 100)],
                output_format="wav",
                sample_rate_hz=44100,
                channels=1,
            )
            destination = root / "legacy.wav"
            with mock.patch.dict(
                os.environ,
                {"PANDRATOR_AUDIO_ASSEMBLER": "pydub"},
            ):
                self.assertEqual(PYDUB_BACKEND, resolve_assembly_backend())
                result = assemble_audio_plan(plan, destination)

            self.assertEqual(PYDUB_BACKEND, result.backend)
            self.assertEqual(100, len(AudioSegment.from_wav(destination)))


class MediaCancellationTests(unittest.TestCase):
    def test_cancellable_process_stops_promptly(self):
        canceled = threading.Event()
        timer = threading.Timer(0.2, canceled.set)
        timer.start()
        started = time.monotonic()
        try:
            with self.assertRaises(MediaProcessCancelled):
                run_media_process(
                    [sys.executable, "-c", "import time; time.sleep(10)"],
                    cancel_event=canceled,
                )
        finally:
            timer.cancel()
        self.assertLess(time.monotonic() - started, 3)

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg qualification requires ffmpeg")
    def test_first_audible_detection_returns_a_short_preroll(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory, "delayed-voice.wav")
            (
                AudioSegment.silent(duration=1500, frame_rate=48000)
                + Sine(440, sample_rate=48000).to_audio_segment(duration=1000)
            ).export(source, format="wav").close()

            start = find_first_audible_seconds(source)

        self.assertGreater(start, 0.4)
        self.assertLess(start, 0.7)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg qualification requires ffmpeg and ffprobe")
class BoundedWaveformTests(unittest.TestCase):
    def test_long_stereo_waveform_memory_tracks_resolution(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "long stereo.wav"
            (
                Sine(220, sample_rate=16000)
                .to_audio_segment(duration=60000)
                .set_channels(2)
                .export(source, format="wav")
                .close()
            )

            tracemalloc.start()
            result = generate_waveform_peaks(source, max_points=256)
            _current, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()

            self.assertLessEqual(abs(result.duration_ms - 60000), 10)
            self.assertEqual(2, result.channels)
            self.assertLessEqual(len(result.points), 256)
            self.assertGreater(max(result.points), 0.8)
            self.assertLess(peak, 4 * 1024 * 1024)
            self.assertEqual([], list(root.glob(".waveform-*")))

    def test_waveform_window_reports_source_domain_and_only_decodes_window(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory, "window.wav")
            (
                AudioSegment.silent(duration=1000, frame_rate=8000)
                + Sine(440, sample_rate=8000).to_audio_segment(duration=1000)
                + AudioSegment.silent(duration=1000, frame_rate=8000)
            ).export(source, format="wav").close()

            result = generate_waveform_peaks(
                source,
                max_points=256,
                start_ms=1000,
                end_ms=2000,
            )

            self.assertLessEqual(abs(result.duration_ms - 3000), 10)
            self.assertEqual(1000, result.start_ms)
            self.assertEqual(2000, result.end_ms)
            self.assertGreater(max(result.points), 0.8)

    def test_waveform_cancellation_cleans_temporary_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.wav"
            AudioSegment.silent(duration=100, frame_rate=8000).export(source, format="wav").close()
            canceled = threading.Event()
            canceled.set()

            with self.assertRaises(WaveformCancelled):
                generate_waveform_peaks(
                    source,
                    max_points=128,
                    work_dir=root,
                    cancel_event=canceled,
                )

            self.assertEqual([], list(root.glob(".waveform-*")))


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg qualification requires ffmpeg and ffprobe")
class WaveformHandlerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.paths = prepare_web_test_data_root(self.temporary.name)
        self.database = Database(self.paths.database)
        self.record = SessionService(self.database).create(
            "Waveform",
            workflow_kind="voiceover",
        )
        self.session_dir = self.paths.sessions / self.record.storage_key
        self.session_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        self.database.dispose()
        self.temporary.cleanup()

    def test_handler_registers_compact_waveform_metadata(self):
        source_path = self.session_dir / "source stereo.wav"
        (
            Sine(440, sample_rate=16000)
            .to_audio_segment(duration=1000)
            .set_channels(2)
            .export(source_path, format="wav")
            .close()
        )
        source = ArtifactService(self.database, self.paths).register(
            source_path,
            kind="audio",
            role="source_audio",
            session_id=self.record.id,
        )

        result = WorkflowHandlers(self.database, self.paths).generate_waveform(
            {"source_artifact_id": source.id, "max_points": 256},
            lambda *_args: None,
            threading.Event(),
        )
        artifact, waveform_path = ArtifactService(self.database, self.paths).resolve(
            result["artifact_id"]
        )
        payload = json.loads(waveform_path.read_text(encoding="utf-8"))

        self.assertEqual("waveform_peaks", artifact.role)
        self.assertEqual(2, payload["channels"])
        self.assertLessEqual(len(payload["points"]), 256)
        self.assertEqual(len(payload["points"]), result["point_count"])
        self.assertEqual(8000, artifact.metadata_json["analysis_sample_rate_hz"])

    def test_handler_registers_a_separate_bounded_window_artifact(self):
        source_path = self.session_dir / "source.wav"
        Sine(440, sample_rate=16000).to_audio_segment(duration=2000).export(
            source_path, format="wav"
        ).close()
        source = ArtifactService(self.database, self.paths).register(
            source_path,
            kind="audio",
            role="source_audio",
            session_id=self.record.id,
        )

        result = WorkflowHandlers(self.database, self.paths).generate_waveform(
            {
                "source_artifact_id": source.id,
                "max_points": 256,
                "start_ms": 500,
                "end_ms": 1500,
            },
            lambda *_args: None,
            threading.Event(),
        )
        artifact, waveform_path = ArtifactService(self.database, self.paths).resolve(
            result["artifact_id"]
        )
        payload = json.loads(waveform_path.read_text(encoding="utf-8"))

        self.assertEqual("waveform_peaks_window", artifact.role)
        self.assertEqual(500, payload["start_ms"])
        self.assertEqual(1500, payload["end_ms"])
        self.assertEqual(256, artifact.metadata_json["max_points"])


class TrailingBreathTests(unittest.TestCase):
    def test_offline_preview_keeps_odd_rate_stereo_frames_aligned(self):
        from scripts import inspect_trailing_breaths

        rate = 22051
        pcm = np.tile(np.array([1000, -2000], dtype="<i2"), (rate, 1)).tobytes()
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "input.wav"
            with wave.open(str(source), "wb") as writer:
                writer.setparams((2, 2, rate, 0, "NONE", ""))
                writer.writeframes(pcm)
            with mock.patch.object(inspect_trailing_breaths, "detect_tail", return_value=(5000, 10000)):
                result = inspect_trailing_breaths.inspect_take(source, Path(folder), 1)
            with wave.open(result["comparison"], "rb") as reader:
                reader.setpos(rate + rate // 2)
                self.assertEqual(reader.readframes(100), pcm[:400])

    def test_two_bursts_form_one_tail_without_moving_the_pause(self):
        for rate in (16000, 22050, 24000):
            with self.subTest(rate=rate):
                t = np.arange(rate // 2) / rate
                voice = 6000 * np.sin(2 * np.pi * 180 * t)
                pause = np.zeros(rate // 4)
                noise = np.random.default_rng(73).normal(size=t.size)
                bursts = np.convolve(noise, [75, 120, 75], mode="same") * np.sin(4 * np.pi * t) ** 2
                take = np.concatenate([voice, pause, bursts, pause]).astype("<i2").tobytes()
                for clean in (take[:100], take[: 2 * voice.size], take[: 2 * (voice.size + pause.size)]):
                    self.assertIsNone(detect_tail(clean, rate, 1))
                bounds = detect_tail(take, rate, 1)
                assert bounds is not None
                result = apply_tail(take, rate, 1, bounds)
                self.assertEqual(len(result), len(take))
                self.assertEqual(result[: 2 * voice.size], take[: 2 * voice.size])
                self.assertFalse(any(result[round(1.6 * rate):]))

    def test_isolated_noise_and_protected_endings(self):
        rate = 24000
        t = np.arange(rate // 2) / rate
        voice = 6000 * np.sin(2 * np.pi * 180 * t)
        pause = np.zeros(rate // 4)
        noise = np.random.default_rng(73).normal(size=t.size)
        envelope = np.sin(np.pi * t * 2) ** 2
        breath = np.convolve(noise, [75, 120, 75], mode="same") * envelope
        sibilant = np.diff(noise, prepend=0) * envelope * 120

        def pcm(*parts):
            return np.concatenate(parts).astype("<i2").tobytes()

        take = pcm(voice, pause, breath, pause)
        bounds = detect_tail(take, rate, 1)
        assert bounds is not None
        self.assertGreaterEqual(bounds[0], voice.size)
        self.assertLessEqual(bounds[1], len(take) // 2)
        muted = np.frombuffer(apply_tail(take, rate, 1, bounds), "<i2")
        center = voice.size + pause.size + breath.size // 2
        np.testing.assert_array_equal(muted[center - rate // 20 : center + rate // 20], 0)
        for case, audio in {
            "attached fricative": pcm(voice, breath),
            "detached sibilant": pcm(voice, pause, sibilant),
            "short release": pcm(voice, pause, breath[:3600]),
            "quiet syllable": pcm(voice, pause, voice * envelope / 24),
            "whisper without voiced reference": pcm(noise * 4000, pause, breath),
            "loud gasp": pcm(voice, pause, breath * 15),
            "internal breath": pcm(voice, pause, breath, voice),
            "silence": pcm(pause),
        }.items():
            with self.subTest(case=case):
                self.assertIsNone(detect_tail(audio, rate, 1))

        stereo = np.repeat(np.frombuffer(take, "<i2")[:, None], 2, axis=1)
        self.assertEqual(bounds, detect_tail(stereo.tobytes(), rate, 2))
        stereo[:, 1] = 0
        self.assertIsNone(detect_tail(stereo.tobytes(), rate, 2))

    def test_a_breath_followed_by_long_silence_is_still_found(self):
        rate = 24000
        t = np.arange(rate // 2) / rate
        voice = 6000 * np.sin(2 * np.pi * 180 * t)
        pause = np.zeros(rate // 4)
        noise = np.random.default_rng(73).normal(size=t.size)
        breath = np.convolve(noise, [75, 120, 75], mode="same") * np.sin(np.pi * t * 2) ** 2
        for seconds in (0.6, 1.5):
            with self.subTest(trailing_silence=seconds):
                silence = np.zeros(round(rate * seconds))
                take = np.concatenate([voice, pause, breath, silence]).astype("<i2").tobytes()
                bounds = detect_tail(take, rate, 1)
                assert bounds is not None
                self.assertGreaterEqual(bounds[0], voice.size)
                self.assertLessEqual(bounds[1], voice.size + pause.size + breath.size + rate // 25)
                muted = np.frombuffer(apply_tail(take, rate, 1, bounds), "<i2")
                center = voice.size + pause.size + breath.size // 2
                np.testing.assert_array_equal(muted[center - rate // 20 : center + rate // 20], 0)
                self.assertEqual(muted[: voice.size].tobytes(), take[: 2 * voice.size])

    def test_stereo_ramps_are_continuous_across_chunk_boundaries(self):
        frames = np.tile(np.array([1000, -1000], dtype="<i2"), (1000, 1))
        result = b"".join(
            apply_tail(frames[i : i + 97].tobytes(), 24000, 2, (100, 900), offset=i)
            for i in range(0, len(frames), 97)
        )
        actual = np.frombuffer(result, "<i2").reshape(-1, 2)
        np.testing.assert_array_equal(actual[:101], frames[:101])
        np.testing.assert_array_equal(actual[220], [500, -500])
        np.testing.assert_array_equal(actual[340:660], 0)
        np.testing.assert_array_equal(actual, actual[::-1])
        cut = apply_tail(frames.tobytes(), 24000, 2, (100, 1000), ends_at_eof=True)
        self.assertFalse(any(cut[340 * 4:]))


if __name__ == "__main__":
    unittest.main()
