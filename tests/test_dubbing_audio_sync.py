import inspect
import math
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from pydub import AudioSegment
from pydub.generators import Sine

from pandrator.logic.dubbing import audio_sync


class DubbingAudioSyncTests(unittest.TestCase):
    def test_audio_sync_ffmpeg_command_builders_are_deterministic(self):
        mix_filter = audio_sync.build_mix_filter_complex()
        mix = audio_sync.build_mix_audio_command(
            "original.wav",
            "amplified.wav",
            "mixed.wav",
            ffmpeg_executable="ffmpeg-bin",
        )
        self.assertIn(mix_filter, mix)
        self.assertEqual("[mixed]", mix[mix.index("-map") + 1])
        self.assertEqual("mixed.wav", mix[-1])
        self.assertIn("sidechaincompress", mix_filter)
        self.assertIn("loudnorm", mix_filter)
        self.assertIn("alimiter", mix_filter)

        preview_mix = audio_sync.build_mix_preview_command(
            "video.mp4",
            "dub.wav",
            "preview.wav",
            start_seconds=42,
            duration_seconds=12,
            ducking="very_strong",
            ffmpeg_executable="ffmpeg-bin",
        )
        self.assertEqual(2, preview_mix.count("-ss"))
        self.assertEqual("42.000", preview_mix[preview_mix.index("-ss") + 1])
        self.assertEqual("12.000", preview_mix[preview_mix.index("-t") + 1])
        self.assertTrue(
            any("threshold=0.012589" in str(item) for item in preview_mix)
        )
        self.assertEqual("preview.wav", preview_mix[-1])

        self.assertTrue(
            audio_sync.media_has_audio_stream(
                "video.mp4",
                run_func=lambda *_args, **_kwargs: SimpleNamespace(stdout="0\n"),
            )
        )
        self.assertFalse(
            audio_sync.media_has_audio_stream(
                "silent.mp4",
                run_func=lambda *_args, **_kwargs: SimpleNamespace(stdout=""),
            )
        )

    def test_audio_stream_probe_has_a_deadline(self):
        seen = {}

        def run(*_args, **kwargs):
            seen.update(kwargs)
            return SimpleNamespace(stdout="0\n")

        audio_sync.media_has_audio_stream("video.mp4", run_func=run)
        self.assertEqual(60.0, seen["timeout"])

    def test_alignment_adjustment_accounts_for_existing_drift_and_current_overrun(self):
        decision = audio_sync.alignment_adjustment(
            1200,
            1000,
            400,
            delay_start_ms=2000,
            max_speed_factor=1.5,
        )

        self.assertEqual(600, decision.available_ms)
        self.assertEqual(400, decision.drift_ms)
        self.assertEqual(0, decision.start_delay_ms)
        self.assertEqual(1.5, decision.speed_factor)

        relaxed = audio_sync.alignment_adjustment(
            400,
            1000,
            0,
            delay_start_ms=2000,
            max_speed_factor=1.15,
        )
        self.assertEqual(1.0, relaxed.speed_factor)
        self.assertEqual(420, relaxed.start_delay_ms)

    def test_tiny_overrun_keeps_natural_tempo_until_drift_needs_catchup(self):
        decision = audio_sync.alignment_adjustment(
            1005,
            1000,
            0,
            delay_start_ms=0,
            max_speed_factor=1.15,
        )

        self.assertEqual(1.0, decision.speed_factor)
        caught_up = audio_sync.alignment_adjustment(
            1005, 1000, 60, delay_start_ms=0, max_speed_factor=1.15,
        )
        self.assertGreater(caught_up.speed_factor, 1.0)
        self.assertEqual(0, caught_up.start_delay_ms)

    def test_optional_slowdown_uses_remaining_own_cue_room(self):
        baseline = audio_sync.alignment_adjustment(
            1000,
            3000,
            0,
            delay_start_ms=0,
            max_speed_factor=1.15,
        )
        disabled = audio_sync.alignment_adjustment(
            1000,
            3000,
            0,
            delay_start_ms=0,
            max_speed_factor=1.15,
            allow_slowdown=False,
            speech_window_duration_ms=3000,
        )
        self.assertEqual(baseline, disabled)

        capped = audio_sync.alignment_adjustment(
            1000,
            3000,
            0,
            delay_start_ms=0,
            max_speed_factor=1.0,
            allow_slowdown=True,
            speech_window_duration_ms=3000,
        )
        self.assertEqual(0.9, capped.speed_factor)

        intermediate = audio_sync.alignment_adjustment(
            5500,
            6000,
            0,
            delay_start_ms=0,
            max_speed_factor=1.0,
            allow_slowdown=True,
            speech_window_duration_ms=6000,
        )
        self.assertAlmostEqual(5500 / 5999, intermediate.speed_factor)

        tiny_shortfall = audio_sync.alignment_adjustment(
            1000,
            1499,
            0,
            delay_start_ms=0,
            max_speed_factor=1.0,
            allow_slowdown=True,
            speech_window_duration_ms=1499,
        )
        self.assertEqual(0.9, tiny_shortfall.speed_factor)

        for drift_ms in (1, 400):
            with self.subTest(drift_ms=drift_ms):
                carried_drift = audio_sync.alignment_adjustment(
                    1000,
                    3000,
                    drift_ms,
                    delay_start_ms=0,
                    max_speed_factor=1.0,
                    allow_slowdown=True,
                    speech_window_duration_ms=3000,
                )
                self.assertEqual(0.9, carried_drift.speed_factor)

        zero_duration = audio_sync.alignment_adjustment(
            0,
            3000,
            0,
            delay_start_ms=0,
            max_speed_factor=1.0,
            allow_slowdown=True,
            speech_window_duration_ms=3000,
        )
        self.assertEqual(1.0, zero_duration.speed_factor)

        no_own_span = audio_sync.alignment_adjustment(
            1000,
            3000,
            0,
            delay_start_ms=0,
            max_speed_factor=1.0,
            allow_slowdown=True,
        )
        self.assertEqual(1.0, no_own_span.speed_factor)

    def test_optional_slowdown_keeps_existing_start_delay(self):
        decision = audio_sync.alignment_adjustment(
            1000,
            2000,
            0,
            delay_start_ms=500,
            max_speed_factor=1.0,
            allow_slowdown=True,
            speech_window_duration_ms=2000,
        )

        self.assertEqual(500, decision.start_delay_ms)
        self.assertEqual(0.9, decision.speed_factor)

    def test_slowdown_uses_remaining_room_after_start_delay(self):
        decision = audio_sync.alignment_adjustment(
            5000,
            6000,
            0,
            delay_start_ms=800,
            max_speed_factor=1.0,
            allow_slowdown=True,
            speech_window_duration_ms=6000,
        )

        self.assertEqual(700, decision.start_delay_ms)
        self.assertAlmostEqual(5000 / 5299, decision.speed_factor)

        milder = audio_sync.alignment_adjustment(
            950,
            1000,
            0,
            delay_start_ms=0,
            max_speed_factor=1.0,
            allow_slowdown=True,
            speech_window_duration_ms=1000,
        )
        self.assertAlmostEqual(950 / 999, milder.speed_factor)
        self.assertGreater(milder.speed_factor, 0.9)

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg qualification requires ffmpeg")
    def test_slowdown_measurement_rejects_candidate_past_drift_adjusted_cue(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            sources = []
            for index, duration in enumerate((1200, 1000, 1000), start=1):
                source = Path(temp_dir, f"source-{index}.wav")
                Sine(440).to_audio_segment(duration=duration).export(source, format="wav").close()
                sources.append(source)
            blocks = [
                audio_sync.AudioAlignmentBlock("first", "First", 0, 1000, [sources[0]], [1]),
                audio_sync.AudioAlignmentBlock("second", "Second", 1000, 3000, [sources[1]], [2]),
                audio_sync.AudioAlignmentBlock("third", "Third", 5000, 6000, [sources[2]], [3]),
            ]

            diagnostics = {}
            def write_oversized_candidate(_source, destination, _factor, **_kwargs):
                AudioSegment.silent(duration=1900).export(
                    destination, format="wav"
                ).close()

            with patch.object(
                audio_sync,
                "_speed_up_wav_streaming",
                side_effect=write_oversized_candidate,
            ):
                output = audio_sync.align_audio_blocks(
                    blocks,
                    temp_dir,
                    delay_start_ms=0,
                    speed_up_percent=100,
                    sentence_gap_ms=0,
                    min_block_gap_ms=0,
                    output_path=Path(temp_dir, "rejected.wav"),
                    diagnostics=diagnostics,
                    allow_slowdown=True,
                )

            second = diagnostics["blocks"][1]
            self.assertEqual(200, second["drift_before_ms"])
            self.assertEqual(1000, second["processed_audio_ms"])
            self.assertEqual(1.0, second["requested_speed_factor"])
            self.assertEqual(0, diagnostics["slowed_block_count"])
            self.assertEqual(6000, len(AudioSegment.from_wav(output)))
            placements = [
                (item["speech_start_ms"], item["speech_end_ms"])
                for item in diagnostics["blocks"]
            ]

        # The first block's overrun pushes the second one late.
        self.assertEqual([(0, 1200), (1200, 2200), (5000, 6000)], placements)

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg qualification requires ffmpeg")
    def test_optional_slowdown_keeps_long_block_speedups_and_recovers_final_drift(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            sources = []
            for index, duration in enumerate((1200, 300, 1200), start=1):
                source = Path(temp_dir, f"source-{index}.wav")
                Sine(440).to_audio_segment(duration=duration).export(source, format="wav").close()
                sources.append(source)
            blocks = [
                audio_sync.AudioAlignmentBlock(
                    str(index),
                    str(index),
                    (index - 1) * 1000,
                    index * 1000,
                    [source],
                    [index],
                )
                for index, source in enumerate(sources, start=1)
            ]
            results = {}
            for allow_slowdown in (False, True):
                diagnostics = {}
                output = audio_sync.align_audio_blocks(
                    blocks,
                    temp_dir,
                    delay_start_ms=0,
                    speed_up_percent=115,
                    sentence_gap_ms=0,
                    output_path=Path(temp_dir, f"aligned-{allow_slowdown}.wav"),
                    diagnostics=diagnostics,
                    allow_slowdown=allow_slowdown,
                )
                results[allow_slowdown] = (
                    len(AudioSegment.from_wav(output)),
                    diagnostics,
                )

            self.assertLessEqual(
                abs(results[False][0] - results[True][0]),
                1,
            )
            disabled_details = results[False][1]["blocks"]
            enabled_details = results[True][1]["blocks"]
            self.assertEqual(1, results[True][1]["slowed_block_count"])
            self.assertEqual(
                results[False][1]["final_drift_ms"],
                results[True][1]["final_drift_ms"],
            )
            self.assertGreater(enabled_details[1]["drift_before_ms"], 0)
            self.assertGreater(enabled_details[0]["effective_speed_factor"], 1.0)
            self.assertLess(enabled_details[1]["effective_speed_factor"], 1.0)
            self.assertGreater(enabled_details[2]["effective_speed_factor"], 1.0)
            self.assertEqual(
                [disabled_details[0]["requested_speed_factor"],
                 disabled_details[2]["requested_speed_factor"]],
                [enabled_details[0]["requested_speed_factor"],
                 enabled_details[2]["requested_speed_factor"]],
            )

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg qualification requires ffmpeg")
    def test_real_optional_slowdown_preserves_pitch_and_own_cue_boundary(self):
        def estimate_frequency(audio: AudioSegment) -> float:
            mono = audio.set_channels(1)
            samples = mono.get_array_of_samples()
            crossings = sum(
                previous < 0 <= current or previous >= 0 > current
                for previous, current in zip(samples, samples[1:], strict=False)
            )
            return crossings / (2 * (len(samples) / mono.frame_rate))

        with tempfile.TemporaryDirectory() as temp_dir:
            first = Path(temp_dir, "first.wav")
            second = Path(temp_dir, "second.wav")
            Sine(440, sample_rate=48000).to_audio_segment(duration=1000).export(
                first, format="wav"
            ).close()
            Sine(660, sample_rate=48000).to_audio_segment(duration=800).export(
                second, format="wav"
            ).close()
            diagnostics = {}
            output = audio_sync.align_audio_blocks(
                [
                    audio_sync.AudioAlignmentBlock("first", "First", 0, 2000, [first], [1]),
                    audio_sync.AudioAlignmentBlock("second", "Second", 3000, 4000, [second], [2]),
                ],
                temp_dir,
                delay_start_ms=0,
                speed_up_percent=100,
                sentence_gap_ms=0,
                output_path=Path(temp_dir, "aligned.wav"),
                diagnostics=diagnostics,
                allow_slowdown=True,
            )
            aligned = AudioSegment.from_wav(output)
            first_detail = diagnostics["blocks"][0]

            self.assertLessEqual(abs(len(aligned) - 4000), 2)
            self.assertEqual(2, diagnostics["slowed_block_count"])
            self.assertEqual(2, diagnostics["speed_adjusted_block_count"])
            self.assertEqual(0.9, diagnostics["configured_min_speed_factor"])
            self.assertLessEqual(
                first_detail["processed_audio_ms"] + first_detail["start_delay_ms"],
                2000,
            )
            self.assertGreater(first_detail["processed_audio_ms"], 1000)
            self.assertGreaterEqual(diagnostics["min_effective_speed_factor"], 0.9)
            self.assertAlmostEqual(440, estimate_frequency(aligned[100:900]), delta=15)
            self.assertEqual(float("-inf"), aligned[2200:2900].max_dBFS)

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg qualification requires ffmpeg")
    def test_real_alignment_preserves_natural_audio_for_a_tiny_overrun(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir, "slightly-long.wav")
            Sine(440).to_audio_segment(duration=1005).export(source, format="wav").close()
            diagnostics = {}
            output = audio_sync.align_audio_blocks(
                [audio_sync.AudioAlignmentBlock("1", "Slight overrun", 0, 1000, [source], [1])],
                temp_dir,
                delay_start_ms=0,
                speed_up_percent=115,
                output_path=Path(temp_dir, "aligned-speed.wav"),
                diagnostics=diagnostics,
            )

            self.assertEqual(len(AudioSegment.from_wav(output)), 1005)
            self.assertEqual("subtitle_timed", diagnostics["mode"])
            self.assertEqual(0, diagnostics["speed_adjusted_block_count"])
            self.assertEqual(diagnostics["max_effective_speed_factor"], 1.0)
            self.assertEqual(5, diagnostics["final_drift_ms"])

    def test_alignment_pads_to_timeline_and_recovers_without_accumulating_shift(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            first = Path(temp_dir, "first.wav")
            second = Path(temp_dir, "second.wav")
            AudioSegment.silent(duration=450).export(first, format="wav").close()
            AudioSegment.silent(duration=300).export(second, format="wav").close()
            blocks = [
                audio_sync.AudioAlignmentBlock("2", "Second", 1100, 2000, [second], [2]),
                audio_sync.AudioAlignmentBlock("1", "First", 0, 1000, [first], [1]),
            ]

            output = audio_sync.align_audio_blocks(
                blocks,
                temp_dir,
                delay_start_ms=0,
                speed_up_percent=100,
                output_path=Path(temp_dir, "aligned.wav"),
                # Padding/recovery only: keep slowdown out of this fixture now
                # that the fitter defaults to gentle slowdown ON.
                allow_slowdown=False,
            )

            self.assertEqual(2000, len(AudioSegment.from_wav(output)))

    def test_mix_filter_can_disable_ducking_without_disabling_peak_protection(self):
        filter_graph = audio_sync.build_mix_filter_complex(ducking="off")

        self.assertNotIn("sidechaincompress", filter_graph)
        self.assertIn("duration=first", filter_graph)
        self.assertIn("alimiter", filter_graph)
        self.assertIn("level=disabled:latency=1,aresample=48000", filter_graph)

    def test_strong_ducking_is_the_default_mix_profile(self):
        filter_graph = audio_sync.build_mix_filter_complex()

        self.assertIn("threshold=0.025119", filter_graph)
        self.assertIn("ratio=12.0", filter_graph)

    def test_very_strong_ducking_has_a_distinct_lower_detector_threshold(self):
        strong = audio_sync.build_mix_filter_complex(ducking="strong")
        very_strong = audio_sync.build_mix_filter_complex(
            ducking="very_strong"
        )

        self.assertIn("threshold=0.025119", strong)
        self.assertIn("threshold=0.012589", very_strong)
        self.assertIn("ratio=20.0", very_strong)

    def test_ducking_detector_is_independent_from_audible_voice_controls(self):
        filter_graph = audio_sync.build_mix_filter_complex(
            voice_gain_db=-8,
            voice_lufs=-20,
            ducking="balanced",
        )

        self.assertIn(
            "[voice_sidechain_input]volume=4.00dB[voice_sidechain]",
            filter_graph,
        )
        self.assertIn(
            "[voice_mix_input]volume=-8.00dB[voice_mix]",
            filter_graph,
        )
        self.assertIn("detection=rms", filter_graph)
        self.assertIn("link=maximum", filter_graph)

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg qualification requires ffmpeg")
    def test_real_ducking_reduces_only_the_source_and_spaces_presets(self):
        def tone_amplitude(
            audio: AudioSegment,
            start_ms: int,
            end_ms: int,
            frequency: float,
        ) -> float:
            window = audio[start_ms:end_ms]
            samples = window.get_array_of_samples()[:: window.channels]
            count = len(samples)
            cosine = sum(
                sample
                * math.cos(
                    2 * math.pi * frequency * index / window.frame_rate
                )
                for index, sample in enumerate(samples)
            )
            sine = sum(
                sample
                * math.sin(
                    2 * math.pi * frequency * index / window.frame_rate
                )
                for index, sample in enumerate(samples)
            )
            return 2 * math.hypot(cosine, sine) / count

        with tempfile.TemporaryDirectory() as temp_dir:
            source_path = Path(temp_dir, "source.wav")
            voice_path = Path(temp_dir, "voice.wav")
            Sine(220, sample_rate=48000).to_audio_segment(
                duration=6000
            ).apply_gain(-18).set_channels(2).export(
                source_path, format="wav"
            ).close()
            voice = (
                AudioSegment.silent(duration=2000, frame_rate=48000)
                + Sine(1000, sample_rate=48000)
                .to_audio_segment(duration=2000)
                .apply_gain(-12)
                + AudioSegment.silent(duration=2000, frame_rate=48000)
            ).set_channels(2)
            voice.export(voice_path, format="wav").close()

            attenuations: dict[str, float] = {}
            for preset in (
                "off",
                "gentle",
                "balanced",
                "strong",
                "very_strong",
            ):
                output_path = Path(temp_dir, f"{preset}.wav")
                subprocess.run(
                    audio_sync.build_mix_audio_command(
                        source_path,
                        voice_path,
                        output_path,
                        ducking=preset,
                    ),
                    check=True,
                    capture_output=True,
                )
                mixed = AudioSegment.from_wav(output_path)
                before = tone_amplitude(mixed, 500, 1500, 220)
                during = tone_amplitude(mixed, 2500, 3500, 220)
                attenuations[preset] = 20 * math.log10(before / during)

            self.assertLess(attenuations["off"], 0.5)
            self.assertGreater(attenuations["gentle"], 2.0)
            self.assertGreater(
                attenuations["balanced"],
                attenuations["gentle"] + 3.0,
            )
            self.assertGreater(
                attenuations["strong"],
                attenuations["balanced"] + 3.0,
            )
            self.assertGreater(
                attenuations["very_strong"],
                attenuations["strong"] + 5.0,
            )

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg qualification requires ffmpeg")
    def test_real_mix_is_source_duration_bounded_and_peak_limited(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            original_path = Path(temp_dir, "original.wav")
            voice_path = Path(temp_dir, "voice.wav")
            mixed_path = Path(temp_dir, "mixed.wav")
            # Non-silent material exercises loudness normalization and the
            # limiter; the voice track is intentionally longer than source.
            from pydub.generators import Sine

            Sine(220).to_audio_segment(duration=1000).apply_gain(-4).export(original_path, format="wav").close()
            voice = AudioSegment.silent(duration=250) + Sine(660).to_audio_segment(duration=700).apply_gain(-8) + AudioSegment.silent(duration=550)
            voice.export(voice_path, format="wav").close()
            subprocess.run(
                audio_sync.build_mix_audio_command(
                    original_path,
                    voice_path,
                    mixed_path,
                    source_gain_db=-2,
                    voice_gain_db=0,
                    ducking="balanced",
                ),
                check=True,
                capture_output=True,
            )

            mixed = AudioSegment.from_wav(mixed_path)
            self.assertLessEqual(abs(len(mixed) - 1000), 20)
            self.assertLessEqual(mixed.max_dBFS, -1.8)

class DubbingSlowdownDefaultTests(unittest.TestCase):
    """Gentle slowdown is ON by default; catch-up and cue fit still win."""

    def test_missing_slowdown_setting_defaults_to_true(self):
        self.assertTrue(audio_sync.slowdown_enabled_from_settings({}))
        self.assertTrue(audio_sync.slowdown_enabled_from_settings(None))
        self.assertTrue(
            audio_sync.slowdown_enabled_from_settings(
                {"synchronization_slowdown_enabled": None}
            )
        )
        self.assertTrue(
            audio_sync.slowdown_enabled_from_settings(
                {"synchronization_slowdown_enabled": True}
            )
        )

    def test_explicit_false_slowdown_setting_is_preserved(self):
        self.assertFalse(
            audio_sync.slowdown_enabled_from_settings(
                {"synchronization_slowdown_enabled": False}
            )
        )

    def test_builtin_default_enables_slowdown(self):
        from pandrator.web.settings_policy import BUILTIN_DEFAULTS

        self.assertTrue(
            BUILTIN_DEFAULTS["audio"]["synchronization_slowdown_enabled"]
        )

    def test_streamed_and_legacy_fitter_default_to_slowdown_on(self):
        for function in (
            audio_sync.alignment_adjustment,
            audio_sync.align_audio_blocks,
            audio_sync._align_audio_blocks_streaming,
        ):
            with self.subTest(function=function.__name__):
                self.assertTrue(
                    inspect.signature(function)
                    .parameters["allow_slowdown"]
                    .default
                )

    def test_slowdown_accounts_for_accumulated_delay_within_own_cue(self):
        for drift_ms in (1, 400):
            with self.subTest(drift_ms=drift_ms):
                decision = audio_sync.alignment_adjustment(
                    600,
                    2000,
                    drift_ms,
                    delay_start_ms=0,
                    max_speed_factor=1.0,
                    speech_window_duration_ms=2000,
                )
                self.assertEqual(0.9, decision.speed_factor)

    def test_no_slowdown_when_audio_needs_catch_up_speed(self):
        decision = audio_sync.alignment_adjustment(
            2500,
            2000,
            0,
            delay_start_ms=0,
            max_speed_factor=1.15,
            speech_window_duration_ms=2000,
        )
        self.assertGreater(decision.speed_factor, 1.0)

    def test_slowdown_preserves_own_cue_gap_before_next_block(self):
        # The next block starts far later, but carried drift reduces the
        # 4000ms own cue to 3600ms of remaining room.
        decision = audio_sync.alignment_adjustment(
            3500,
            6000,
            400,
            delay_start_ms=0,
            max_speed_factor=1.0,
            speech_window_duration_ms=4000,
        )
        self.assertAlmostEqual(3500 / 3599, decision.speed_factor)
        self.assertGreaterEqual(decision.speed_factor, 0.9)

    def test_slowdown_respects_next_start_and_needs_remaining_own_cue_room(self):
        overlapping_next_cue = audio_sync.alignment_adjustment(
            550,
            600,
            0,
            delay_start_ms=0,
            max_speed_factor=1.0,
            speech_window_duration_ms=1000,
        )
        self.assertAlmostEqual(550 / 599, overlapping_next_cue.speed_factor)
        self.assertGreater(overlapping_next_cue.speed_factor, 0.9)

        insufficient_own_room = audio_sync.alignment_adjustment(
            800,
            5000,
            200,
            delay_start_ms=0,
            max_speed_factor=1.0,
            speech_window_duration_ms=500,
        )
        self.assertEqual(1.0, insufficient_own_room.speed_factor)

    def test_explicit_false_disables_slowdown_for_short_speech(self):
        decision = audio_sync.alignment_adjustment(
            1000,
            3000,
            0,
            delay_start_ms=0,
            max_speed_factor=1.0,
            allow_slowdown=False,
            speech_window_duration_ms=3000,
        )
        self.assertEqual(1.0, decision.speed_factor)

    def test_zero_sentence_gap_is_preserved(self):
        self.assertEqual(
            0,
            audio_sync.sentence_gap_ms_from_settings(
                {"synchronization_sentence_gap_ms": 0}
            ),
        )
        self.assertEqual(100, audio_sync.sentence_gap_ms_from_settings({}))
        self.assertEqual(
            100,
            audio_sync.sentence_gap_ms_from_settings(
                {"synchronization_sentence_gap_ms": None}
            ),
        )

    def test_minimum_block_gap_settings_default_clamp_and_explicit_zero(self):
        self.assertEqual(100, audio_sync.DEFAULT_MIN_BLOCK_GAP_MS)
        self.assertEqual(100, audio_sync.min_block_gap_ms_from_settings({}))
        for value in (None, "", "invalid"):
            with self.subTest(value=value):
                self.assertEqual(
                    100,
                    audio_sync.min_block_gap_ms_from_settings(
                        {"synchronization_min_block_gap_ms": value}
                    ),
                )
        self.assertEqual(
            0,
            audio_sync.min_block_gap_ms_from_settings(
                {"synchronization_min_block_gap_ms": 0}
            ),
        )
        self.assertEqual(
            5000,
            audio_sync.min_block_gap_ms_from_settings(
                {"synchronization_min_block_gap_ms": 6000}
            ),
        )
        self.assertEqual(
            0,
            audio_sync.min_block_gap_ms_from_settings(
                {"synchronization_min_block_gap_ms": -25}
            ),
        )


if __name__ == "__main__":
    unittest.main()
