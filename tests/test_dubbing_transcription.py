import io
import json
import sys
import tempfile
import threading
import time
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import Mock, patch

import pytest

from pandrator.logic.dubbing import crispasr, srt_utils, stt_backends, transcription

# What a stand-in for CrispASR answers when it is asked for the pauses: the recording is
# then given to the engine as it is.
NO_SPEECH_FOUND = SimpleNamespace(stdout=b"", stderr=b"")

SAMPLE_SRT = """1
00:00:00,000 --> 00:00:01,000
Hello friend
"""


def _crisp_json(words=None):
    words = words or [
        {"text": "Hello", "offsets": {"from": 0, "to": 400}},
        {"text": "friend.", "offsets": {"from": 420, "to": 900}},
    ]
    return {
        "crispasr": {
            "backend": "whisper",
            "model": "ggml-large-v3.bin",
            "language": "en",
        },
        "transcription": [
            {
                "offsets": {"from": 0, "to": 900},
                "text": "Hello friend.",
                "words": words,
            }
        ],
    }


def _long_crisp_json(seconds=240):
    segments = []
    for start in range(0, seconds * 1000, 10_000):
        end = start + 10_000
        segments.append(
            {
                "offsets": {"from": start, "to": end},
                "text": f"segment at {start}",
                "words": [{"text": f"segment at {start}", "offsets": {"from": start, "to": end}}],
            }
        )
    return {
        "crispasr": {
            "backend": "parakeet",
            "model": "parakeet-tdt-0.6b-v3.gguf",
            "language": "en",
        },
        "transcription": segments,
    }


pytestmark = pytest.mark.usefixtures("home_without_models")


class CrispASRTranscriptionTests(unittest.TestCase):
    def test_vad_export_command_passes_raw_output_as_flag_value(self):
        command = crispasr.build_vad_export_command(
            "normalized.wav",
            "vad.json",
            {"crispasr_vad_enabled": True},
            executable="crispasr",
        )

        raw_flag = command.index("--vad-export-raw")
        self.assertEqual(command[raw_flag + 1], "vad.json")
        self.assertNotIn("-of", command)
        self.assertIn("-f", command)

    @pytest.mark.usefixtures("host_model_acquisition")
    def test_windows_prefetch_downloads_selected_model_atomically(self):
        requested = {}

        class Download(io.BytesIO):
            headers: ClassVar[dict[str, str]] = {"Content-Length": "11"}

        def opener(request, timeout):
            requested["url"] = request.full_url
            requested["accept"] = request.headers["Accept"]
            requested["timeout"] = timeout
            return Download(b"model-bytes")

        with (
            tempfile.TemporaryDirectory() as cache_dir,
            patch.object(
                crispasr.platform,
                "system",
                return_value="Windows",
            ),
        ):
            path = crispasr._prefetch_windows_model(
                {
                    "stt_engine": "whisper",
                    "stt_model_quantization": "f16",
                    "crispasr_cache_dir": cache_dir,
                },
                opener=opener,
            )

            self.assertEqual(path, Path(cache_dir) / "ggml-large-v3.bin")
            self.assertEqual(path.read_bytes(), b"model-bytes")
            self.assertFalse(list(Path(cache_dir).glob("*.part-*")))

        self.assertEqual(
            requested["url"],
            "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-large-v3.bin",
        )
        self.assertEqual(requested["accept"], "application/octet-stream")
        self.assertEqual(requested["timeout"], 60)

    def test_windows_prefetch_reuses_existing_nonempty_model(self):
        with (
            tempfile.TemporaryDirectory() as cache_dir,
            patch.object(
                crispasr.platform,
                "system",
                return_value="Windows",
            ),
        ):
            existing = Path(cache_dir) / "parakeet-tdt-0.6b-v3-q4_k.gguf"
            existing.write_bytes(b"cached")
            opener = Mock(side_effect=AssertionError("download should not run"))

            path = crispasr._prefetch_windows_model(
                {
                    "stt_engine": "parakeet",
                    "stt_model_quantization": "q4_k",
                    "crispasr_cache_dir": cache_dir,
                },
                opener=opener,
            )

            self.assertEqual(path, existing)
            opener.assert_not_called()

    def test_linux_prefetch_reuses_cached_parakeet_and_vad_paths(self):
        with tempfile.TemporaryDirectory() as cache_dir:
            model_path = Path(cache_dir) / "parakeet-tdt-0.6b-v3-q4_k.gguf"
            vad_model_path = Path(cache_dir) / "ggml-silero-v6.2.0.bin"
            model_path.write_bytes(b"cached-parakeet")
            vad_model_path.write_bytes(b"cached-vad")
            settings = {
                "stt_engine": "parakeet",
                "stt_model_quantization": "q4_k",
                "stt_language": "en",
                "crispasr_vad_enabled": True,
                "crispasr_vad_model": "silero",
                "crispasr_cache_dir": cache_dir,
            }
            opener = Mock(side_effect=AssertionError("Linux cache hit must not download"))
            with patch.object(crispasr.platform, "system", return_value="Linux"):
                resolved_model = crispasr._prefetch_windows_model(settings, opener=opener)
                resolved_vad = crispasr._prefetch_windows_vad_model(settings, opener=opener)

            command = crispasr.build_command(
                "audio.wav",
                "output",
                settings,
                executable="crispasr-test",
                model_path=resolved_model,
                vad_model_path=resolved_vad,
            )

        self.assertEqual(resolved_model, model_path)
        self.assertEqual(resolved_vad, vad_model_path)
        self.assertEqual(command[command.index("-m") + 1], str(model_path))
        self.assertEqual(command[command.index("--vad-model") + 1], str(vad_model_path))
        self.assertNotIn("--hf-repo", command)
        opener.assert_not_called()

    def test_linux_prefetch_misses_ignore_absent_and_empty_cache_files(self):
        with tempfile.TemporaryDirectory() as cache_dir:
            (Path(cache_dir) / "parakeet-tdt-0.6b-v3-q4_k.gguf").touch()
            (Path(cache_dir) / "ggml-silero-v6.2.0.bin").touch()
            settings = {
                "stt_engine": "parakeet",
                "stt_model_quantization": "q4_k",
                "stt_language": "en",
                "crispasr_vad_enabled": True,
                "crispasr_vad_model": "silero",
                "crispasr_cache_dir": cache_dir,
            }
            opener = Mock(side_effect=AssertionError("Linux cache miss must not download"))
            with patch.object(crispasr.platform, "system", return_value="Linux"):
                model_path = crispasr._prefetch_windows_model(settings, opener=opener)
                vad_model_path = crispasr._prefetch_windows_vad_model(settings, opener=opener)

            command = crispasr.build_command(
                "audio.wav",
                "output",
                settings,
                executable="crispasr-test",
                model_path=model_path,
                vad_model_path=vad_model_path,
            )

        self.assertIsNone(model_path)
        self.assertIsNone(vad_model_path)
        self.assertIn("--hf-repo", command)
        self.assertIn("parakeet-tdt-0.6b-v3-q4_k.gguf", command)
        self.assertNotIn("--vad-model", command)
        opener.assert_not_called()

    @pytest.mark.usefixtures("host_model_acquisition")
    def test_windows_prefetch_downloads_the_vad_companion(self):
        class Download(io.BytesIO):
            headers: ClassVar[dict[str, str]] = {"Content-Length": "9"}

        with (
            tempfile.TemporaryDirectory() as cache_dir,
            patch.object(
                crispasr.platform,
                "system",
                return_value="Windows",
            ),
        ):
            path = crispasr._prefetch_windows_vad_model(
                {
                    "stt_engine": "whisper",
                    "crispasr_vad_enabled": True,
                    "crispasr_cache_dir": cache_dir,
                },
                opener=lambda *_args, **_kwargs: Download(b"vad-model"),
            )

            self.assertEqual(path, Path(cache_dir) / "ggml-silero-v6.2.0.bin")
            self.assertEqual(path.read_bytes(), b"vad-model")

    @pytest.mark.usefixtures("host_model_acquisition")
    def test_windows_prefetch_downloads_the_default_moss_ctc_aligner(self):
        class Download(io.BytesIO):
            headers: ClassVar[dict[str, str]] = {"Content-Length": "7"}

        with (
            tempfile.TemporaryDirectory() as cache_dir,
            patch.object(
                crispasr.platform,
                "system",
                return_value="Windows",
            ),
        ):
            path = crispasr._prefetch_windows_moss_aligner(
                {
                    "stt_engine": "moss",
                    "moss_ctc_alignment_enabled": True,
                    "crispasr_cache_dir": cache_dir,
                },
                opener=lambda *_args, **_kwargs: Download(b"aligner"),
            )

            self.assertEqual(path, Path(cache_dir) / "canary-ctc-aligner-q4_k.gguf")
            self.assertEqual(path.read_bytes(), b"aligner")

    def test_caption_ctc_uses_existing_cache_path_without_auto_download(self):
        commands = []

        def fake_run(command, **_kwargs):
            commands.append(command)
            output = Path(command[command.index("--align-output") + 1])
            output.write_text("[]", encoding="utf-8")
            return SimpleNamespace(stdout=b"", stderr=b"")

        with tempfile.TemporaryDirectory() as temp_dir:
            cache_dir = Path(temp_dir) / "cache"
            cache_dir.mkdir()
            aligner = cache_dir / "canary-ctc-aligner-q4_k.gguf"
            aligner.write_bytes(b"cached-aligner")
            output = Path(temp_dir) / "alignment.json"
            (Path(temp_dir) / "cue.txt").write_text("Hello world.", encoding="utf-8")

            crispasr.run_ctc_alignment(
                Path(temp_dir) / "cue.wav",
                Path(temp_dir) / "cue.txt",
                output,
                {"crispasr_cache_dir": str(cache_dir)},
                executable="crispasr-test",
                run_func=fake_run,
            )

        self.assertEqual(len(commands), 1)
        self.assertEqual(commands[0][commands[0].index("-am") + 1], str(aligner))
        self.assertNotIn("--auto-download", commands[0])

    def test_transcribe_uses_prefetched_model_without_forcing_a_second_download(self):
        commands = []

        def fake_run(command, **_kwargs):
            commands.append(command)
            if "--vad-export-raw" in command:
                return NO_SPEECH_FOUND
            output_base = Path(command[command.index("-of") + 1])
            Path(f"{output_base}.srt").write_text(SAMPLE_SRT, encoding="utf-8")
            Path(f"{output_base}.json").write_text(json.dumps(_crisp_json()), encoding="utf-8")
            return SimpleNamespace(stdout=b"", stderr=b"")

        with tempfile.TemporaryDirectory() as temp_dir:
            model_path = Path(temp_dir) / "cache" / "ggml-large-v3.bin"
            model_path.parent.mkdir()
            model_path.write_bytes(b"cached-model")
            vad_model_path = model_path.parent / "ggml-silero-v6.2.0.bin"
            vad_model_path.write_bytes(b"vad-model")
            with (
                patch.object(
                    crispasr,
                    "_prefetch_windows_model",
                    return_value=model_path,
                ),
                patch.object(
                    crispasr,
                    "_prefetch_windows_vad_model",
                    return_value=vad_model_path,
                ),
                patch.object(
                    crispasr,
                    "_prefetch_windows_moss_aligner",
                    return_value=None,
                ),
            ):
                crispasr.transcribe(
                    Path(temp_dir) / "audio.wav",
                    session_dir=temp_dir,
                    output_name="audio",
                    settings={
                        "stt_engine": "whisper",
                        "stt_language": "en",
                        "crispasr_cache_dir": str(model_path.parent),
                    },
                    executable="crispasr-test",
                    run_func=fake_run,
                )

        detector, recognition = commands
        self.assertNotIn("--hf-repo", recognition)
        self.assertEqual(recognition[recognition.index("-m") + 1], str(model_path))
        for command in (detector, recognition):
            self.assertEqual(command[command.index("--vad-model") + 1], str(vad_model_path))

    @pytest.mark.usefixtures("host_model_acquisition")
    def test_local_crispasr_honors_cancel_event(self):
        cancel_event = threading.Event()
        timer = threading.Timer(0.1, cancel_event.set)
        started = time.monotonic()
        with (
            tempfile.TemporaryDirectory() as temp_dir,
            patch.object(crispasr, "_prefetch_windows_model", return_value=None),
            patch.object(crispasr, "_prefetch_windows_vad_model", return_value=None),
            patch.object(crispasr, "_prefetch_windows_moss_aligner", return_value=None),
            patch.object(
                crispasr,
                "build_command",
                return_value=[sys.executable, "-c", "import time; time.sleep(5)"],
            ),
        ):
            timer.start()
            try:
                with self.assertRaisesRegex(Exception, "canceled"):
                    crispasr.transcribe(
                        Path(temp_dir) / "audio.wav",
                        session_dir=temp_dir,
                        output_name="audio",
                        settings={"stt_engine": "parakeet"},
                        cancel_event=cancel_event,
                    )
            finally:
                timer.cancel()
        self.assertLess(time.monotonic() - started, 2.0)

    def test_legacy_backend_names_migrate_to_crispasr_engines(self):
        self.assertEqual(stt_backends.normalize_stt_backend("whisperx"), "whisper")
        self.assertEqual(stt_backends.normalize_stt_backend("parakeet_onnx"), "parakeet")
        self.assertEqual(crispasr.normalize_engine("parakeet-tdt-0.6b-v3"), "parakeet")
        self.assertEqual(crispasr.normalize_engine("moss-transcribe-diarize-0.9b"), "moss")

    @pytest.mark.usefixtures("host_model_acquisition")
    def test_moss_command_uses_long_energy_chunks_and_q8(self):
        command = crispasr.build_command(
            "audio.wav",
            "output",
            {
                "stt_engine": "moss",
                "stt_compute_backend": "vulkan",
                "crispasr_vad_enabled": True,
                "diarization_enabled": True,
            },
            executable="crispasr-test",
        )

        self.assertEqual(command[command.index("--backend") + 1], "moss-diarize")
        self.assertIn("moss-transcribe-diarize-0.9b-q8_0.gguf", command)
        self.assertEqual(command[command.index("--chunk-seconds") + 1], "120")
        self.assertEqual(command[command.index("--chunk-overlap") + 1], "0")
        self.assertNotIn("--vad", command)
        self.assertEqual(command[command.index("--diarize-method") + 1], "sortformer")
        self.assertNotIn("-am", command)

        overlapped = crispasr.build_command(
            "audio.wav",
            "output",
            {"stt_engine": "moss", "moss_chunk_overlap_seconds": 1.5},
            executable="crispasr-test",
        )
        self.assertEqual(overlapped[overlapped.index("--chunk-overlap") + 1], "1.5")

        align = crispasr.build_moss_alignment_command(
            "turn.wav",
            "turn.txt",
            "turn.json",
            {"stt_engine": "moss", "stt_compute_backend": "vulkan"},
            executable="crispasr-test",
        )
        self.assertIn("--align-only", align)
        self.assertEqual(align[align.index("-am") + 1], "auto")
        self.assertEqual(align[align.index("--align-granularity") + 1], "word")
        self.assertEqual(align[align.index("--gpu-backend") + 1], "vulkan")

        local_aligner = crispasr.build_moss_alignment_command(
            "turn.wav",
            "turn.txt",
            "turn.json",
            {"stt_engine": "moss"},
            executable="crispasr-test",
            aligner_model_path="C:/cache/canary-ctc-aligner-q4_k.gguf",
        )
        self.assertEqual(
            local_aligner[local_aligner.index("-am") + 1],
            "C:/cache/canary-ctc-aligner-q4_k.gguf",
        )
        self.assertNotIn("--auto-download", local_aligner)

    def test_whisper_command_pins_f16_large_v3_and_dtw(self):
        command = crispasr.build_command(
            "audio.wav",
            "output",
            {
                "stt_engine": "whisper",
                "stt_language": "Polish",
                "stt_compute_backend": "vulkan",
                "stt_compute_device": 1,
                "crispasr_vad_enabled": True,
                "crispasr_vad_threshold": 0.42,
                "crispasr_vad_min_speech_ms": 300,
                "crispasr_vad_min_silence_ms": 450,
                "crispasr_vad_max_speech_seconds": 90,
                "crispasr_vad_speech_pad_ms": 50,
            },
            executable="crispasr-test",
        )

        self.assertEqual(command[0], "crispasr-test")
        self.assertIn("ggerganov/whisper.cpp:ggml-large-v3.bin", command)
        self.assertIn("ggml-large-v3.bin", command)
        self.assertIn("-dtw", command)
        self.assertEqual(command[command.index("-dtw") + 1], "large.v3")
        self.assertEqual(command[command.index("--gpu-backend") + 1], "vulkan")
        self.assertEqual(command[command.index("--device") + 1], "1")
        self.assertEqual(command[command.index("-l") + 1], "pl")
        self.assertEqual(command[command.index("--vad-threshold") + 1], "0.42")
        self.assertEqual(command[command.index("--vad-min-silence-duration-ms") + 1], "450")

    def test_parakeet_command_pins_unquantized_v3_and_native_timing(self):
        command = crispasr.build_command(
            "audio.wav",
            "output",
            {
                "stt_engine": "parakeet",
                "stt_compute_backend": "auto",
                "crispasr_vad_enabled": False,
            },
            executable="crispasr-test",
        )

        self.assertIn("cstr/parakeet-tdt-0.6b-v3-GGUF:parakeet-tdt-0.6b-v3.gguf", command)
        self.assertNotIn("q4", " ".join(command).lower())
        self.assertNotIn("-dtw", command)
        self.assertNotIn("--gpu-backend", command)
        self.assertNotIn("--vad", command)
        self.assertIn("-ojf", command)

    def test_model_specific_quantization_and_advanced_decoder_controls_are_forwarded(
        self,
    ):
        parakeet = crispasr.build_command(
            "audio.wav",
            "output",
            {
                "stt_engine": "parakeet",
                "stt_model_quantization": "q4_k",
                "stt_threads": 6,
                "stt_chunk_seconds": 120,
                "stt_chunk_overlap_seconds": 2.5,
                "stt_hotwords": "Pandrator,CrispASR",
                "stt_lid_backend": "ecapa",
                "stt_beam_size": 4,
                "parakeet_decoder": "maes",
                "crispasr_vad_enabled": True,
                "crispasr_vad_model": "firered",
            },
            executable="crispasr-test",
        )
        self.assertIn("parakeet-tdt-0.6b-v3-q4_k.gguf", parakeet)
        self.assertEqual(parakeet[parakeet.index("--threads") + 1], "6")
        self.assertEqual(parakeet[parakeet.index("--chunk-seconds") + 1], "120")
        self.assertEqual(parakeet[parakeet.index("--chunk-overlap") + 1], "2.5")
        self.assertEqual(parakeet[parakeet.index("--hotwords") + 1], "Pandrator,CrispASR")
        self.assertEqual(parakeet[parakeet.index("--lid-backend") + 1], "ecapa")
        self.assertEqual(parakeet[parakeet.index("--beam-size") + 1], "4")
        self.assertEqual(parakeet[parakeet.index("--parakeet-decoder") + 1], "maes")
        self.assertEqual(parakeet[parakeet.index("--vad-model") + 1], "firered")

        whisper = crispasr.build_command(
            "audio.wav",
            "output",
            {"stt_engine": "whisper", "stt_model_quantization": "q5_0"},
            executable="crispasr-test",
        )
        self.assertIn("ggml-large-v3-q5_0.bin", whisper)

    def test_legacy_parakeet_lid_selection_behaves_as_whisper(self):
        with tempfile.TemporaryDirectory() as cache_dir:
            tiny = Path(cache_dir) / "ggml-tiny.bin"
            tiny.write_bytes(b"tiny")
            settings = {
                "stt_engine": "whisper",
                "stt_language": "auto",
                "stt_lid_backend": "parakeet",
                "crispasr_cache_dir": cache_dir,
            }
            legacy = crispasr.build_command(
                "audio.wav", "output", settings, executable="crispasr-test"
            )
            whisper = crispasr.build_command(
                "audio.wav",
                "output",
                {**settings, "stt_lid_backend": "whisper"},
                executable="crispasr-test",
            )

        self.assertNotIn("--lid-backend", legacy)
        self.assertEqual(legacy[legacy.index("--lid-model") + 1], str(tiny))
        self.assertEqual(legacy, whisper)

    def test_vad_model_filename_alias_becomes_the_native_keyword(self):
        # Readiness reports a filename alias such as firered-vad.gguf as ready,
        # but CrispASR reads --vad-model as a path and would fail to open it.
        for alias, keyword in (
            ("firered-vad.gguf", "firered"),
            ("marblenet-vad.gguf", "marblenet"),
            ("whisper-vad-asmr-q4_k.gguf", "whisper-vad"),
        ):
            with self.subTest(alias=alias):
                command = crispasr.build_command(
                    "audio.wav",
                    "output",
                    {
                        "stt_engine": "parakeet",
                        "crispasr_vad_enabled": True,
                        "crispasr_vad_model": alias,
                    },
                    executable="crispasr-test",
                )
                self.assertEqual(keyword, command[command.index("--vad-model") + 1])

    def test_unsupported_quantization_falls_back_to_engine_f16(self):
        command = crispasr.build_command(
            "audio.wav",
            "output",
            {"stt_engine": "whisper", "stt_model_quantization": "q4_k"},
            executable="crispasr-test",
        )
        self.assertIn("ggml-large-v3.bin", command)
        self.assertNotIn("ggml-large-v3-q4_k.bin", command)

    def test_vad_zero_values_are_forwarded_instead_of_replaced_by_defaults(self):
        command = crispasr.build_command(
            "audio.wav",
            "output",
            {
                "stt_engine": "parakeet",
                "crispasr_vad_enabled": True,
                "crispasr_vad_threshold": 0,
                "crispasr_vad_min_speech_ms": 0,
                "crispasr_vad_min_silence_ms": 0,
                "crispasr_vad_speech_pad_ms": 0,
            },
            executable="crispasr-test",
        )

        self.assertEqual(command[command.index("--vad-threshold") + 1], "0.0")
        self.assertEqual(command[command.index("--vad-min-speech-duration-ms") + 1], "0")
        self.assertEqual(command[command.index("--vad-min-silence-duration-ms") + 1], "0")
        self.assertEqual(command[command.index("--vad-speech-pad-ms") + 1], "0")

    def test_phrase_hints_go_to_whisper_prompt_and_qwen_hotwords(self):
        settings = {
            "stt_hotwords": "Pandrator, CrispASR\nFoxnose",
            "whisper_prompt": "Use technical names.",
        }
        whisper = crispasr.build_command(
            "audio.wav",
            "output",
            {**settings, "stt_engine": "whisper"},
            executable="crispasr-test",
        )
        self.assertNotIn("--hotwords", whisper)
        self.assertEqual(
            whisper[whisper.index("--prompt") + 1],
            "Use technical names.; Pandrator, CrispASR, Foxnose",
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            model = Path(temp_dir) / "qwen3-asr-0.6b-q8_0.gguf"
            model.write_bytes(b"model")
            qwen = crispasr.build_command(
                "audio.wav",
                "output",
                {**settings, "stt_engine": "qwen3"},
                model_path=model,
                aligner_model_path="canary-ctc-aligner",
                executable="crispasr-test",
            )
        self.assertEqual(
            qwen[qwen.index("--hotwords") + 1],
            "Pandrator, CrispASR\nFoxnose",
        )
        moss = crispasr.build_command(
            "audio.wav",
            "output",
            {**settings, "stt_engine": "moss"},
            executable="crispasr-test",
        )
        self.assertNotIn("--hotwords", moss)
        self.assertNotIn("--prompt", moss)

    def test_foxnose_speakers_are_numbered_by_first_appearance(self):
        payload = {
            "transcription": [
                {
                    "offsets": {"from": 0, "to": 1000},
                    "text": "(speaker 2) First line.",
                    "speaker": "(speaker 2)",
                    "words": [
                        {
                            "text": "First",
                            "offsets": {"from": 0, "to": 400},
                            "speaker": "(speaker 2)",
                        },
                        {
                            "text": "line.",
                            "offsets": {"from": 400, "to": 1000},
                            "speaker": "(speaker 2)",
                        },
                    ],
                },
                {
                    "offsets": {"from": 1000, "to": 2000},
                    "text": "Second line.",
                    "speaker": "(speaker 0)",
                    "words": [
                        {
                            "text": "Second",
                            "offsets": {"from": 1000, "to": 1500},
                            "speaker": "(speaker 0)",
                        },
                        {
                            "text": "line.",
                            "offsets": {"from": 1500, "to": 2000},
                            "speaker": "(speaker ?)",
                        },
                    ],
                },
                {
                    "offsets": {"from": 2000, "to": 3000},
                    "text": "(speaker ?) Unclear line.",
                    "speaker": "(speaker ?)",
                },
            ]
        }

        crispasr.normalize_speakers(payload)
        segments = payload["transcription"]

        self.assertEqual(
            [segment["speaker"] for segment in segments],
            ["(speaker 1)", "(speaker 2)", ""],
        )
        self.assertEqual(segments[0]["text"], "First line.")
        self.assertEqual(segments[2]["text"], "Unclear line.")
        self.assertEqual(
            [word["speaker"] for word in segments[0]["words"]],
            ["(speaker 1)", "(speaker 1)"],
        )
        self.assertEqual(
            [word["speaker"] for word in segments[1]["words"]],
            ["(speaker 2)", ""],
        )
        self.assertEqual(
            crispasr.normalize_speaker_srt(
                "1\n00:00:00,000 --> 00:00:01,000\n(speaker 5) Hello\n\n"
                "2\n00:00:01,000 --> 00:00:02,000\n(speaker ?) Goodbye\n"
            ),
            "1\n00:00:00,000 --> 00:00:01,000\nHello\n\n"
            "2\n00:00:01,000 --> 00:00:02,000\nGoodbye\n",
        )

    @pytest.mark.usefixtures("host_model_acquisition")
    def test_transcription_records_the_method_and_renumbers_speakers(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            base = root / "out_crispasr"

            def fake_run(command, **_kwargs):
                Path(f"{base}.srt").write_text(
                    "1\n00:00:00,000 --> 00:00:01,000\n(speaker 9) Hello\n",
                    encoding="utf-8",
                )
                Path(f"{base}.json").write_text(
                    json.dumps(
                        {
                            "crispasr": {
                                "backend": "parakeet",
                                "language": "en",
                            },
                            "transcription": [
                                {
                                    "offsets": {"from": 0, "to": 1000},
                                    "text": "(speaker 9) Hello",
                                    "speaker": "(speaker 9)",
                                    "words": [
                                        {
                                            "text": "Hello",
                                            "offsets": {"from": 0, "to": 1000},
                                            "speaker": "(speaker 9)",
                                        }
                                    ],
                                }
                            ],
                        }
                    ),
                    encoding="utf-8",
                )
                return SimpleNamespace(stdout=b"", stderr=b"")

            result = crispasr.transcribe(
                "audio.wav",
                session_dir=root,
                output_name="out",
                settings={
                    "stt_engine": "parakeet",
                    "stt_language": "en",
                    "diarization_enabled": True,
                    "crispasr_vad_enabled": False,
                    "stt_chunk_seconds": 30,
                },
                executable="crispasr-test",
                run_func=fake_run,
            )
            metadata = json.loads(Path(result.word_timestamps_path).read_text(encoding="utf-8"))
            self.assertEqual(metadata["metadata"]["diarization_method"], "sortformer")
            self.assertEqual(metadata["crispasr"]["diarization_method"], "sortformer")
            self.assertEqual(metadata["transcription"][0]["speaker"], "(speaker 1)")
            self.assertEqual(metadata["transcription"][0]["words"][0]["speaker"], "(speaker 1)")
            self.assertTrue(
                Path(result.srt_path).read_text(encoding="utf-8").strip().endswith("Hello")
            )

    def test_nonempty_transcript_without_words_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            metadata = Path(temp_dir) / "output.json"
            metadata.write_text(
                json.dumps(
                    {
                        "transcription": [
                            {
                                "text": "Words are missing.",
                                "offsets": {"from": 0, "to": 500},
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(crispasr.CrispASRError, "did not return word timestamps"):
                crispasr._validate_word_timestamps(metadata)
            crispasr._validate_word_timestamps(metadata, require_words=False)

    def test_moss_validation_rejects_a_partially_aligned_transcript(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            metadata = Path(temp_dir) / "output.json"
            metadata.write_text(
                json.dumps(
                    {
                        "transcription": [
                            {
                                "text": "Aligned.",
                                "words": [
                                    {
                                        "text": "Aligned.",
                                        "offsets": {"from": 0, "to": 500},
                                    }
                                ],
                            },
                            {"text": "This must not disappear."},
                        ]
                    }
                ),
                encoding="utf-8",
            )

            with self.assertRaisesRegex(crispasr.CrispASRError, "segment 2"):
                crispasr._validate_word_timestamps(
                    metadata,
                    require_words_per_segment=True,
                )

    @pytest.mark.usefixtures("host_model_acquisition")
    def test_moss_ctc_alignment_crops_with_padding_and_preserves_speaker(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            audio = root / "audio.wav"
            with wave.open(str(audio), "wb") as target:
                target.setnchannels(1)
                target.setsampwidth(2)
                target.setframerate(16000)
                target.writeframes(b"\0\0" * (16000 * 3))
            metadata = root / "moss.json"
            metadata.write_text(
                json.dumps(
                    {
                        "crispasr": {"backend": "moss-diarize"},
                        "transcription": [
                            {
                                "text": "Hello there.",
                                "speaker": "(Speaker 2) ",
                                "offsets": {"from": 1000, "to": 2000},
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            def fake_align(command, **_kwargs):
                self.assertIn("--align-only", command)
                Path(command[command.index("--align-output") + 1]).write_text(
                    json.dumps(
                        [
                            {"word": "Hello", "start": 0.6, "end": 0.9},
                            {"word": "there.", "start": 1.0, "end": 1.4},
                        ]
                    ),
                    encoding="utf-8",
                )
                return SimpleNamespace(stdout=b"", stderr=b"")

            crispasr._align_moss_segments(
                audio,
                metadata,
                {"moss_ctc_padding_seconds": 0.5, "stt_compute_backend": "cpu"},
                executable="crispasr-test",
                run_func=fake_align,
            )
            result = json.loads(metadata.read_text(encoding="utf-8"))["transcription"][0]

        self.assertEqual(result["id"], "moss-1")
        self.assertEqual([word["text"] for word in result["words"]], ["Hello", "there."])
        self.assertEqual(result["words"][0]["offsets"], {"from": 1100, "to": 1400})
        self.assertEqual(result["words"][1]["offsets"], {"from": 1500, "to": 1900})
        self.assertTrue(all(word["speaker"] == "(Speaker 2)" for word in result["words"]))

    def test_runtime_probe_reports_compiled_compute_backends(self):
        version_output = """=== build info ===
  version       : 0.8.20
  ggml backends : vulkan cpu
"""
        result = stt_backends.probe_crispasr_runtime(
            environ={"CRISPASR_EXECUTABLE": "C:/tools/crispasr.exe"},
            path_exists=lambda path: str(path).replace("\\", "/") == "C:/tools/crispasr.exe",
            run_func=lambda *_args, **_kwargs: SimpleNamespace(stdout=version_output, stderr=""),
        )

        self.assertTrue(result.installed)
        self.assertEqual(result.version, "0.8.20")
        self.assertEqual(result.compute_backends, ("vulkan", "cpu"))

    @pytest.mark.usefixtures("host_model_acquisition")
    def test_transcribe_source_writes_srt_and_word_metadata(self):
        commands = []

        def fake_run(command, **_kwargs):
            commands.append(command)
            if Path(command[0]).name.lower().startswith("ffmpeg"):
                Path(command[-1]).write_bytes(b"wav")
                return SimpleNamespace(stderr=b"")
            if "--vad-export-raw" in command:
                return NO_SPEECH_FOUND
            output_base = Path(command[command.index("-of") + 1])
            Path(f"{output_base}.srt").write_text(SAMPLE_SRT, encoding="utf-8")
            Path(f"{output_base}.json").write_text(json.dumps(_crisp_json()), encoding="utf-8")
            return SimpleNamespace(stdout=b"", stderr=b"")

        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "meeting.v2.final.mp4"
            source.write_bytes(b"video")
            result = transcription.transcribe_source_file_with_metadata(
                temp_dir,
                source,
                {
                    "stt_engine": "whisper",
                    "stt_compute_backend": "cpu",
                    "subtitle_merge_threshold": -1,
                },
                run_func=fake_run,
            )

            self.assertTrue(Path(result.srt_path).is_file())
            self.assertTrue(Path(result.word_timestamps_path).is_file())
            self.assertEqual(result.engine, "whisper")
            self.assertEqual(result.compute_backend, "cpu")
            self.assertIn("--vad-export-raw", commands[1])
            self.assertIn("-dtw", commands[2])
            segments = srt_utils.parse_srt(Path(result.srt_path).read_text(encoding="utf-8"))
            self.assertEqual(segments[0].text, "Hello friend.")
            self.assertGreaterEqual(segments[0].end_ms - segments[0].start_ms, 833)

    @pytest.mark.usefixtures("host_model_acquisition")
    def test_transcribe_source_records_a_mixed_language_check(self):
        from pandrator.logic.dubbing import stt_language_detection

        def fake_run(command, **_kwargs):
            if Path(command[0]).name.lower().startswith("ffmpeg"):
                Path(command[-1]).write_bytes(b"wav")
                return SimpleNamespace(stderr=b"")
            if "--detect-language" in command:
                window = Path(command[command.index("-f") + 1]).stem
                code = "de" if window.endswith(("2", "3")) else "pl"
                report = f"whisper_full_with_state: auto-detected language: {code} (p = 0.900000)\n"
                return SimpleNamespace(stdout=b"", stderr=report.encode())
            if "--vad-export-raw" in command:
                return NO_SPEECH_FOUND
            output_base = Path(command[command.index("-of") + 1])
            Path(f"{output_base}.srt").write_text(SAMPLE_SRT, encoding="utf-8")
            Path(f"{output_base}.json").write_text(json.dumps(_long_crisp_json()), encoding="utf-8")
            return SimpleNamespace(stdout=b"", stderr=b"")

        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "meeting.wav"
            source.write_bytes(b"normalized-wav")
            with (
                patch.object(
                    stt_language_detection,
                    "probe_crispasr_runtime",
                    return_value=stt_backends.CrispASRRuntimeStatus(
                        True, "fake-crispasr", "0.8.40", ("cpu",), "ready"
                    ),
                ),
                patch.object(
                    stt_language_detection.crispasr_qwen_assets,
                    "ensure_asset",
                    return_value=Path(temp_dir) / "ggml-tiny.bin",
                ),
                self.assertLogs("pandrator.logic.dubbing.transcription", level="WARNING") as logs,
            ):
                result = transcription.transcribe_source_file_with_metadata(
                    temp_dir,
                    source,
                    {
                        "stt_engine": "parakeet",
                        "stt_language": "en",
                        "stt_compute_backend": "cpu",
                        "subtitle_merge_threshold": -1,
                    },
                    source_is_normalized=True,
                    run_func=fake_run,
                )

            payload = json.loads(Path(result.word_timestamps_path).read_text(encoding="utf-8"))
            block = payload["metadata"]["language_check"]
            self.assertEqual(len(block["windows"]), 4)
            self.assertEqual(block["languages"], {"pl": 2, "de": 2})
            self.assertTrue(block["mixed"])
            self.assertIn("Polish", block["message"])
            self.assertIn("German", block["message"])
            self.assertEqual(result.routing["language_check"], block)
            self.assertTrue(any("Parts of this recording" in line for line in logs.output))

    @pytest.mark.usefixtures("host_model_acquisition")
    def test_a_language_check_cut_short_by_its_budget_says_so(self):
        from pandrator.logic.dubbing import stt_language_detection

        def fake_run(command, **_kwargs):
            if Path(command[0]).name.lower().startswith("ffmpeg"):
                Path(command[-1]).write_bytes(b"wav")
                return SimpleNamespace(stderr=b"")
            if "--vad-export-raw" in command:
                return NO_SPEECH_FOUND
            output_base = Path(command[command.index("-of") + 1])
            Path(f"{output_base}.srt").write_text(SAMPLE_SRT, encoding="utf-8")
            Path(f"{output_base}.json").write_text(json.dumps(_long_crisp_json()), encoding="utf-8")
            return SimpleNamespace(stdout=b"", stderr=b"")

        def first_two(_audio, windows, **_kwargs):
            # As if the budget ran out after two windows.
            return [
                stt_language_detection.WindowLanguageDetection(start, end, "pl", 0.9)
                for start, end in windows[:2]
            ]

        def first_failed(_audio, windows, **_kwargs):
            # The first detection failed and used up the budget.
            return [stt_language_detection.WindowLanguageDetection(*windows[0])]

        runtime = stt_backends.CrispASRRuntimeStatus(
            True, "fake-crispasr", "0.8.40", ("cpu",), "ready"
        )
        cases = (
            (first_two, None, 2),
            (first_failed, "language_detection_failed", 3),
            (lambda *_args, **_kwargs: [], "language_check_budget_exhausted", 4),
        )
        for detect, reason, skipped in cases:
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as temp_dir:
                source = Path(temp_dir) / "meeting.wav"
                source.write_bytes(b"normalized-wav")
                with (
                    patch.object(
                        stt_language_detection,
                        "prepare_detector",
                        return_value=(runtime, Path(temp_dir) / "ggml-tiny.bin"),
                    ),
                    patch.object(
                        stt_language_detection, "detect_window_languages", side_effect=detect
                    ),
                ):
                    result = transcription.transcribe_source_file_with_metadata(
                        temp_dir,
                        source,
                        {
                            "stt_engine": "parakeet",
                            "stt_language": "en",
                            "stt_compute_backend": "cpu",
                            "subtitle_merge_threshold": -1,
                        },
                        source_is_normalized=True,
                        run_func=fake_run,
                    )
                block = json.loads(Path(result.word_timestamps_path).read_text(encoding="utf-8"))[
                    "metadata"
                ]["language_check"]
                # The windows not reached are counted whatever the outcome.
                self.assertEqual(block["skipped_windows"], skipped)
                if reason is None:
                    self.assertEqual(len(block["windows"]), 2)
                    self.assertFalse(block["mixed"])
                else:
                    self.assertEqual(
                        block,
                        {"status": "unavailable", "reason": reason, "skipped_windows": skipped},
                    )
                self.assertTrue(Path(result.srt_path).is_file())

    @pytest.mark.usefixtures("host_model_acquisition")
    def test_the_language_check_model_is_fetched_before_recognition(self):
        from pandrator.logic.dubbing import stt_language_detection

        events = []
        runtime = stt_backends.CrispASRRuntimeStatus(
            True, "fake-crispasr", "0.8.40", ("cpu",), "ready"
        )

        def fake_run(command, **_kwargs):
            if Path(command[0]).name.lower().startswith("ffmpeg"):
                Path(command[-1]).write_bytes(b"wav")
                return SimpleNamespace(stderr=b"")
            if "--vad-export-raw" in command:
                return NO_SPEECH_FOUND
            events.append("recognition")
            output_base = Path(command[command.index("-of") + 1])
            Path(f"{output_base}.srt").write_text(SAMPLE_SRT, encoding="utf-8")
            Path(f"{output_base}.json").write_text(json.dumps(_long_crisp_json()), encoding="utf-8")
            return SimpleNamespace(stdout=b"", stderr=b"")

        def prepared(_settings, **kwargs):
            kwargs["on_download"]()
            events.append("model")
            return runtime, Path("prepared.bin")

        def unavailable(_settings, **_kwargs):
            events.append("model")
            raise OSError("network unreachable")

        def detect(_audio, windows, **kwargs):
            events.append(("detect", kwargs["model"], kwargs["runtime_status"]))
            return [
                stt_language_detection.WindowLanguageDetection(start, end, "en", 0.9)
                for start, end in windows
            ]

        for prepare in (prepared, unavailable):
            with self.subTest(prepare=prepare.__name__), tempfile.TemporaryDirectory() as temp_dir:
                events.clear()
                progress = []
                source = Path(temp_dir) / "meeting.wav"
                source.write_bytes(b"normalized-wav")
                with (
                    patch.object(stt_language_detection, "prepare_detector", side_effect=prepare),
                    patch.object(
                        stt_language_detection, "detect_window_languages", side_effect=detect
                    ),
                ):
                    result = transcription.transcribe_source_file_with_metadata(
                        temp_dir,
                        source,
                        {
                            "stt_engine": "parakeet",
                            "stt_language": "en",
                            "stt_compute_backend": "cpu",
                            "subtitle_merge_threshold": -1,
                        },
                        source_is_normalized=True,
                        run_func=fake_run,
                        progress_callback=lambda _value, detail=None, seen=progress: seen.append(
                            detail
                        ),
                    )
                block = json.loads(Path(result.word_timestamps_path).read_text(encoding="utf-8"))[
                    "metadata"
                ]["language_check"]
                if prepare is prepared:
                    # Fetched before recognition, then used as it was.
                    self.assertEqual(
                        events, ["model", "recognition", ("detect", Path("prepared.bin"), runtime)]
                    )
                    self.assertIn("Downloading the language check model", progress)
                    self.assertLess(
                        progress.index("Downloading the language check model"),
                        progress.index("Running speech recognition"),
                    )
                    self.assertFalse(block["mixed"])
                else:
                    # Nothing is fetched after recognition when it failed.
                    self.assertEqual(events, ["model", "recognition"])
                    self.assertEqual(
                        block, {"status": "unavailable", "reason": "network unreachable"}
                    )
                self.assertTrue(Path(result.srt_path).is_file())

    @pytest.mark.usefixtures("host_model_acquisition")
    def test_a_recording_too_short_to_check_never_fetches_the_detector(self):
        # Nothing is checked under two minutes, so a recording known to be
        # shorter skips the 77 MB download; a long one still fetches it.
        import wave

        from pandrator.logic.dubbing import stt_language_detection

        runtime = stt_backends.CrispASRRuntimeStatus(
            True, "fake-crispasr", "0.8.40", ("cpu",), "ready"
        )

        def fake_run(command, **_kwargs):
            if Path(command[0]).name.lower().startswith("ffmpeg"):
                Path(command[-1]).write_bytes(b"wav")
                return SimpleNamespace(stderr=b"")
            if "--vad-export-raw" in command:
                return NO_SPEECH_FOUND
            output_base = Path(command[command.index("-of") + 1])
            Path(f"{output_base}.srt").write_text(SAMPLE_SRT, encoding="utf-8")
            Path(f"{output_base}.json").write_text(
                json.dumps(_long_crisp_json(30)), encoding="utf-8"
            )
            return SimpleNamespace(stdout=b"", stderr=b"")

        for seconds, fetched in ((30, False), (130, True)):
            with self.subTest(seconds=seconds), tempfile.TemporaryDirectory() as temp_dir:
                source = Path(temp_dir) / "meeting.wav"
                with wave.open(str(source), "wb") as target:
                    target.setnchannels(1)
                    target.setsampwidth(1)
                    target.setframerate(1000)
                    target.writeframes(b"\x80" * (seconds * 1000))
                with patch.object(
                    stt_language_detection,
                    "prepare_detector",
                    return_value=(runtime, Path("prepared.bin")),
                ) as prepare:
                    result = transcription.transcribe_source_file_with_metadata(
                        temp_dir,
                        source,
                        {
                            "stt_engine": "parakeet",
                            "stt_language": "en",
                            "stt_compute_backend": "cpu",
                            "subtitle_merge_threshold": -1,
                        },
                        source_is_normalized=True,
                        run_func=fake_run,
                    )
                self.assertEqual(prepare.called, fetched)
                if not fetched:
                    block = json.loads(
                        Path(result.word_timestamps_path).read_text(encoding="utf-8")
                    )["metadata"]["language_check"]
                    self.assertEqual(
                        block, stt_language_detection.summarize_language_check([], used="en")
                    )

    @pytest.mark.usefixtures("host_model_acquisition")
    def test_transcribe_source_survives_an_unavailable_language_check(self):
        from pandrator.logic.dubbing import stt_language_detection

        # The detector is ready, so the failure comes from the detection that
        # runs after recognition, whether or not CrispASR is installed here.
        runtime = stt_backends.CrispASRRuntimeStatus(
            True, "fake-crispasr", "0.8.40", ("cpu",), "ready"
        )

        def fake_run(command, **_kwargs):
            if Path(command[0]).name.lower().startswith("ffmpeg"):
                Path(command[-1]).write_bytes(b"wav")
                return SimpleNamespace(stderr=b"")
            if "--vad-export-raw" in command:
                return NO_SPEECH_FOUND
            output_base = Path(command[command.index("-of") + 1])
            Path(f"{output_base}.srt").write_text(SAMPLE_SRT, encoding="utf-8")
            Path(f"{output_base}.json").write_text(json.dumps(_long_crisp_json()), encoding="utf-8")
            return SimpleNamespace(stdout=b"", stderr=b"")

        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "meeting.wav"
            source.write_bytes(b"normalized-wav")
            with (
                patch.object(
                    stt_language_detection,
                    "prepare_detector",
                    return_value=(runtime, Path("prepared.bin")),
                ),
                patch.object(
                    stt_language_detection,
                    "detect_window_languages",
                    side_effect=stt_language_detection.LanguageDetectionError(
                        "language_detection_failed:RuntimeError"
                    ),
                ) as detect,
            ):
                result = transcription.transcribe_source_file_with_metadata(
                    temp_dir,
                    source,
                    {
                        "stt_engine": "parakeet",
                        "stt_language": "en",
                        "stt_compute_backend": "cpu",
                        "subtitle_merge_threshold": -1,
                    },
                    source_is_normalized=True,
                    run_func=fake_run,
                )

            self.assertTrue(detect.called)
            payload = json.loads(Path(result.word_timestamps_path).read_text(encoding="utf-8"))
            self.assertEqual(
                payload["metadata"]["language_check"],
                {
                    "status": "unavailable",
                    "reason": "language_detection_failed:RuntimeError",
                },
            )
            self.assertTrue(Path(result.srt_path).is_file())

    @pytest.mark.usefixtures("host_model_acquisition")
    def test_a_failure_choosing_check_windows_leaves_the_transcription_whole(self):
        from pandrator.logic.dubbing import stt_language_detection

        def fake_run(command, **_kwargs):
            if Path(command[0]).name.lower().startswith("ffmpeg"):
                Path(command[-1]).write_bytes(b"wav")
                return SimpleNamespace(stderr=b"")
            if "--vad-export-raw" in command:
                return NO_SPEECH_FOUND
            output_base = Path(command[command.index("-of") + 1])
            Path(f"{output_base}.srt").write_text(SAMPLE_SRT, encoding="utf-8")
            Path(f"{output_base}.json").write_text(json.dumps(_long_crisp_json()), encoding="utf-8")
            return SimpleNamespace(stdout=b"", stderr=b"")

        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "meeting.wav"
            source.write_bytes(b"normalized-wav")
            with patch.object(
                stt_language_detection,
                "select_language_check_windows",
                side_effect=OverflowError("cannot convert float infinity to integer"),
            ):
                result = transcription.transcribe_source_file_with_metadata(
                    temp_dir,
                    source,
                    {
                        "stt_engine": "parakeet",
                        "stt_language": "en",
                        "stt_compute_backend": "cpu",
                        "subtitle_merge_threshold": -1,
                    },
                    source_is_normalized=True,
                    run_func=fake_run,
                )

            payload = json.loads(Path(result.word_timestamps_path).read_text(encoding="utf-8"))
            self.assertEqual(
                payload["metadata"]["language_check"],
                {
                    "status": "unavailable",
                    "reason": "cannot convert float infinity to integer",
                },
            )
            self.assertTrue(Path(result.srt_path).is_file())

    def test_transcribe_source_reports_composed_overlap_trimming(self):
        words_payload = {
            "schema": "pandrator.transcript.v1",
            "segments": [
                {
                    "id": "a",
                    "start_ms": 0,
                    "end_ms": 3000,
                    "speaker": "A",
                    "text": "alpha bravo charlie",
                    "words": [
                        {"text": "alpha", "start_ms": 0, "end_ms": 900},
                        {"text": "bravo", "start_ms": 950, "end_ms": 1800},
                        {"text": "charlie", "start_ms": 1850, "end_ms": 3000},
                    ],
                },
                {
                    "id": "b",
                    "start_ms": 2840,
                    "end_ms": 5200,
                    "speaker": "B",
                    "text": "delta echo foxtrot",
                    "words": [
                        {"text": "delta", "start_ms": 2840, "end_ms": 3600},
                        {"text": "echo", "start_ms": 3650, "end_ms": 4300},
                        {"text": "foxtrot", "start_ms": 4350, "end_ms": 5200},
                    ],
                },
            ],
        }

        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "overlap.wav"
            source.write_bytes(b"normalized-wav")
            words_path = Path(temp_dir) / "overlap_words.json"
            words_path.write_text(json.dumps(words_payload), encoding="utf-8")
            stub = crispasr.CrispASRTranscriptionResult(
                srt_path=str(Path(temp_dir) / "overlap.srt"),
                word_timestamps_path=str(words_path),
                engine="parakeet",
                compute_backend="cpu",
            )
            with patch.object(transcription, "transcribe", return_value=stub) as native:
                result = transcription.transcribe_source_file_with_metadata(
                    temp_dir,
                    source,
                    {"stt_engine": "parakeet", "stt_language": "en"},
                    source_is_normalized=True,
                )

            native.assert_called_once()
            self.assertEqual(1, result.overlaps_clamped)
            self.assertEqual(0, result.overlaps_unresolved)
            cues = srt_utils.parse_srt(Path(result.srt_path).read_text(encoding="utf-8"))
            self.assertEqual([0, 2840], [cue.start_ms for cue in cues])
            self.assertEqual([2760, 5200], [cue.end_ms for cue in cues])

    def test_untimed_qwen_preserves_native_srt_and_records_routing_and_isolation(self):
        from pandrator.logic.dubbing import qwen_asr

        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "filipino.wav"
            with wave.open(str(source), "wb") as audio:
                audio.setnchannels(1)
                audio.setsampwidth(2)
                audio.setframerate(16000)
                audio.writeframes(b"\0\0" * 16000)
            words_path = Path(temp_dir) / "filipino_words.json"
            words_path.write_text(
                json.dumps(
                    {
                        "crispasr": {"backend": "qwen3", "language": "fil"},
                        "transcription": [{"text": "Kumusta ka.", "words": []}],
                    }
                ),
                encoding="utf-8",
            )
            native_srt = Path(temp_dir) / "filipino.srt"
            native_srt.write_text("recognizer-owned subtitle\n", encoding="utf-8")
            qwen_result = crispasr.CrispASRTranscriptionResult(
                srt_path=str(native_srt),
                word_timestamps_path=str(words_path),
                engine="qwen3",
                compute_backend="cpu",
            )
            isolation = {
                "method": "bs_roformer",
                "model": "test-model",
                "status": "completed",
                "model_id": "bs_roformer_viperx_1297",
                "family": "bs_roformer",
                "cli_family": "audio_cpp",
                "revision": "abc123",
                "sha256": "f" * 64,
                "size_bytes": 123456,
                "backend": "cuda",
                "requested_backend": "cuda",
                "threads": 6,
            }
            with (
                patch.object(
                    transcription,
                    "apply_vocal_isolation",
                    return_value=(str(source), isolation),
                ),
                patch.object(qwen_asr, "transcribe", return_value=qwen_result) as qwen,
                patch.object(
                    transcription,
                    "compose_from_transcript_json",
                    side_effect=AssertionError("untimed output must not compose SRT"),
                ),
                patch.object(
                    transcription,
                    "postprocess_transcribed_srt",
                    side_effect=AssertionError("untimed output must not postprocess SRT"),
                ),
            ):
                result = transcription.transcribe_source_file_with_metadata(
                    temp_dir,
                    source,
                    {
                        "stt_engine": "qwen3",
                        "stt_language": "fil",
                        "transcription_vocal_isolation": "bs_roformer",
                    },
                    source_is_normalized=True,
                    require_word_timestamps=False,
                )

            qwen.assert_called_once()
            self.assertIs(qwen.call_args.kwargs["require_word_timestamps"], False)
            self.assertEqual(str(native_srt), result.srt_path)
            self.assertEqual("recognizer-owned subtitle\n", native_srt.read_text())
            self.assertFalse(result.routing["require_word_timestamps"])
            self.assertEqual(["transcript_json"], result.routing["metadata_requirements"])
            metadata = json.loads(words_path.read_text(encoding="utf-8"))["metadata"]
            self.assertEqual("qwen3", metadata["stt_routing"]["engine"])
            self.assertFalse(metadata["stt_routing"]["require_word_timestamps"])
            self.assertEqual(
                "bs_roformer", metadata["vocal_isolation"]["transcription_vocal_isolation"]
            )
            isolation_metadata = metadata["vocal_isolation"]
            for key in (
                "model_id",
                "family",
                "cli_family",
                "revision",
                "sha256",
                "size_bytes",
                "backend",
                "requested_backend",
                "threads",
            ):
                self.assertEqual(isolation[key], isolation_metadata[key])
            self.assertEqual(str(source), isolation_metadata["original_audio_retained"])

    def test_timed_qwen_auto_detects_before_validating_alignment_coverage(self):
        from pandrator.logic.dubbing import qwen_asr

        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "automatic.wav"
            with wave.open(str(source), "wb") as audio:
                audio.setnchannels(1)
                audio.setsampwidth(2)
                audio.setframerate(16000)
                audio.writeframes(b"\0\0" * 16000)
            detector = Mock(return_value=SimpleNamespace(language="fil", confidence=0.99))
            dispatch = Mock(side_effect=AssertionError("unsupported timing must stop dispatch"))
            with patch.object(qwen_asr, "transcribe", dispatch):
                with self.assertRaisesRegex(
                    qwen_asr.QwenASRError, "unsupported_qwen_timestamps:fil"
                ):
                    transcription.transcribe_source_file_with_metadata(
                        temp_dir,
                        source,
                        {"stt_engine": "qwen3", "stt_language": "automatic"},
                        source_is_normalized=True,
                        language_detector=detector,
                    )

            detector.assert_called_once()
            dispatch.assert_not_called()

    def test_transcribe_source_dispatches_cloud_after_ffmpeg_normalization(self):
        calls = []

        def fake_run(command, **_kwargs):
            calls.append(command)
            Path(command[-1]).write_bytes(b"wav")
            return SimpleNamespace(stderr=b"")

        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "meeting.mp4"
            source.write_bytes(b"video")
            words_path = Path(temp_dir) / "meeting_words.json"
            words_path.write_text(
                json.dumps(
                    {
                        "schema": "pandrator.transcript.v1",
                        "source_format": "azure-speech-fast-transcription",
                        "segments": [
                            {
                                "id": "azure-1",
                                "start_ms": 0,
                                "end_ms": 900,
                                "text": "Hello friend.",
                                "words": [
                                    {"text": "Hello", "start_ms": 0, "end_ms": 400},
                                    {"text": "friend.", "start_ms": 450, "end_ms": 900},
                                ],
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            srt_path = Path(temp_dir) / "meeting.srt"
            srt_path.write_text("", encoding="utf-8")
            cloud_result = crispasr.CrispASRTranscriptionResult(
                srt_path=str(srt_path),
                word_timestamps_path=str(words_path),
                engine="azure_mai_transcribe_1_5",
                compute_backend="remote",
            )
            with patch.object(
                transcription.cloud_stt, "transcribe", return_value=cloud_result
            ) as cloud:
                result = transcription.transcribe_source_file_with_metadata(
                    temp_dir,
                    source,
                    {"stt_engine": "azure_mai_transcribe_1_5"},
                    run_func=fake_run,
                )

            cloud.assert_called_once()
            self.assertEqual(result.engine, "azure_mai_transcribe_1_5")
            self.assertEqual(result.compute_backend, "remote")
            self.assertEqual(len(calls), 1)
            self.assertEqual(Path(cloud.call_args.args[0]).suffix, ".wav")

    def test_transcribe_source_reuses_a_pre_normalized_evidence_clip(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "evidence.wav"
            source.write_bytes(b"normalized-wav")
            words_path = Path(temp_dir) / "evidence_words.json"
            words_path.write_text(
                json.dumps(
                    {
                        "schema": "pandrator.transcript.v1",
                        "source_format": "azure-speech-fast-transcription",
                        "segments": [
                            {
                                "id": "azure-1",
                                "start_ms": 0,
                                "end_ms": 900,
                                "text": "Hello friend.",
                                "words": [
                                    {"text": "Hello", "start_ms": 0, "end_ms": 400},
                                    {"text": "friend.", "start_ms": 450, "end_ms": 900},
                                ],
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            result_stub = crispasr.CrispASRTranscriptionResult(
                srt_path=str(Path(temp_dir) / "evidence.srt"),
                word_timestamps_path=str(words_path),
                engine="azure_mai_transcribe_2",
                compute_backend="remote",
            )
            run = Mock(side_effect=AssertionError("FFmpeg must not normalize twice"))
            with patch.object(
                transcription.cloud_stt, "transcribe", return_value=result_stub
            ) as cloud:
                result = transcription.transcribe_source_file_with_metadata(
                    temp_dir,
                    source,
                    {"stt_engine": "azure_mai_transcribe_2"},
                    run_func=run,
                    source_is_normalized=True,
                )

            run.assert_not_called()
            cloud.assert_called_once()
            self.assertEqual(cloud.call_args.args[0], str(source))
            self.assertEqual(result.engine, "azure_mai_transcribe_2")

    @pytest.mark.usefixtures("host_model_acquisition")
    def test_missing_full_json_is_a_hard_failure(self):
        def fake_run(command, **_kwargs):
            if "--vad-export-raw" in command:
                return NO_SPEECH_FOUND
            output_base = Path(command[command.index("-of") + 1])
            Path(f"{output_base}.srt").write_text(SAMPLE_SRT, encoding="utf-8")
            return SimpleNamespace(stdout=b"", stderr=b"")

        with (
            tempfile.TemporaryDirectory() as temp_dir,
            self.assertRaisesRegex(crispasr.CrispASRError, "both SRT and full JSON"),
        ):
            crispasr.transcribe(
                Path(temp_dir) / "audio.wav",
                session_dir=temp_dir,
                output_name="audio",
                settings={"stt_engine": "parakeet"},
                executable="crispasr-test",
                run_func=fake_run,
            )


if __name__ == "__main__":
    unittest.main()


@pytest.mark.parametrize("engine", ["whisper", "parakeet", "qwen3"])
def test_speakers_are_told_apart_by_nemotron(engine, tmp_path):
    model_path = None
    if engine == "qwen3":
        model_path = tmp_path / "qwen3-asr-0.6b-q8_0.gguf"
        model_path.write_bytes(b"model")
    command = crispasr.build_command(
        "audio.wav",
        "output",
        {
            "stt_engine": engine,
            "diarization_enabled": True,
            "aligner_model_path": "canary-ctc-aligner",
        },
        model_path=model_path,
        aligner_model_path="canary-ctc-aligner",
        executable="crispasr-test",
    )

    index = command.index("--diarize")
    assert command[index : index + 5] == [
        "--diarize",
        "--diarize-method",
        "sortformer",
        "--diarize-model",
        "auto",
    ]
    assert command.count("--diarize") == 1


def _speakers(tmp_path, seconds, **settings):
    audio = tmp_path / f"{seconds}.wav"
    with wave.open(str(audio), "wb") as target:
        target.setparams((1, 1, 1000, 0, "NONE", ""))
        target.writeframes(bytes(seconds * 1000))
    command = crispasr.build_command(audio, "output", settings, executable="crispasr-test")
    if "--diarize" not in command:
        return None
    index = command.index("--diarize-method")
    return command[index + 1], command[index + 2], Path(command[index + 3]).name


@pytest.mark.usefixtures("host_model_acquisition")
def test_moss_counts_alone_only_where_one_piece_is_all_there_is(tmp_path, monkeypatch):
    monkeypatch.setenv("CRISPASR_CACHE_DIR", str(tmp_path))
    nemotron = ("sortformer", "--diarize-model", "auto")
    assert _speakers(tmp_path, 119, stt_engine="moss") is None
    assert _speakers(tmp_path, 121, stt_engine="moss") == nemotron
    assert _speakers(tmp_path, 119, stt_engine="moss", moss_max_chunk_seconds=60) == nemotron
    assert _speakers(tmp_path, 119, stt_engine="moss", moss_vad_enabled=True) == nemotron
    # A file that is there is named, so that nothing has to be fetched.
    (tmp_path / crispasr.NEMOTRON_DIARIZATION_ARTIFACT.filename).write_bytes(b"model")
    found = _speakers(tmp_path, 121, stt_engine="moss", diarization_method="foxnose")
    assert found == (*nemotron[:2], crispasr.NEMOTRON_DIARIZATION_ARTIFACT.filename)


def test_without_the_right_to_fetch_the_model_a_run_works_as_before(tmp_path, monkeypatch):
    monkeypatch.setenv("CRISPASR_CACHE_DIR", str(tmp_path))
    assert _speakers(tmp_path, 121, stt_engine="moss") is None
    # Neither model is there: the run is refused with the usual sentence.
    asked = {"stt_engine": "parakeet", "diarization_enabled": True}
    assert _speakers(tmp_path, 5, **asked) == ("sortformer", "--diarize-model", "auto")
    embedder = crispasr.FOXNOSE_EMBEDDER_ARTIFACT.filename
    (tmp_path / embedder).write_bytes(b"model")
    assert _speakers(tmp_path, 5, **asked) == ("foxnose", "--diarize-embedder", embedder)


def test_a_larger_group_takes_the_method_that_looks_for_more_than_eight(tmp_path, monkeypatch):
    monkeypatch.setenv("CRISPASR_CACHE_DIR", str(tmp_path))
    asked = {"stt_engine": "parakeet", "diarization_enabled": True}
    large = {**asked, "diarization_method": "foxnose"}
    assert _speakers(tmp_path, 5, **large) == ("foxnose", "--diarize-embedder", "auto")
    assert _speakers(tmp_path, 5, stt_engine="parakeet", diarization_method="foxnose") is None

    def limit(settings):
        command = crispasr.build_command("audio.wav", "output", settings, executable="crispasr")
        option = "--diarize-max-speakers"
        return int(command[command.index(option) + 1]) if option in command else None

    # CrispASR stops at eight unless it is told.
    assert limit(large) > 8
    (tmp_path / crispasr.FOXNOSE_EMBEDDER_ARTIFACT.filename).write_bytes(b"model")
    assert limit(asked) is None
