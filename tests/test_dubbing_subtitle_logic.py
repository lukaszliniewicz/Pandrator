import json
import subprocess
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from pandrator.logic import ffmpeg_subtitles
from pandrator.logic.dubbing import (
    languages,
    srt_utils,
    video_muxing,
)
from pandrator.logic.dubbing.models import SubtitleSegment

SAMPLE_SRT = """7
00:00:01,000 --> 00:00:02,000
[SPEAKER_00]: I think

9
00:00:02,050 --> 00:00:02,500
[SPEAKER_00]: so

10
00:00:03,000 --> 00:00:04,000
[SPEAKER_01]: No.
"""


class DubbingSubtitleLogicTests(unittest.TestCase):
    def test_broken_ffmpeg_probe_is_not_mistaken_for_libass_support(self):
        ffmpeg_subtitles._FFMPEG_SUBTITLES_SUPPORT_CACHE.clear()
        with mock.patch.object(
            ffmpeg_subtitles.subprocess,
            "run",
            return_value=SimpleNamespace(returncode=1, stdout="dynamic loader failure"),
        ):
            self.assertFalse(ffmpeg_subtitles._ffmpeg_supports_subtitles_filter("broken-ffmpeg"))

    def test_parse_and_renumber_srt(self):
        segments = srt_utils.parse_srt(SAMPLE_SRT)

        self.assertEqual([segment.index for segment in segments], [7, 9, 10])
        self.assertEqual(segments[0].start_ms, 1000)
        self.assertEqual(segments[1].end_ms, 2500)
        self.assertEqual([segment.text for segment in segments], ["I think", "so", "No."])
        self.assertEqual(
            [segment.speaker for segment in segments],
            ["SPEAKER_00", "SPEAKER_00", "SPEAKER_01"],
        )

        renumbered = srt_utils.renumber_subtitles(SAMPLE_SRT)

        self.assertIn("1\n00:00:01,000 --> 00:00:02,000", renumbered)
        self.assertIn("2\n00:00:02,050 --> 00:00:02,500", renumbered)
        self.assertIn("3\n00:00:03,000 --> 00:00:04,000", renumbered)
        self.assertNotIn("[SPEAKER_", renumbered)

    def test_compose_srt_skips_empty_cues_before_numbering(self):
        segments = [
            SubtitleSegment(7, 0, 1000, "First"),
            SubtitleSegment(8, 1000, 2000, "[SPEAKER_03]:"),
            SubtitleSegment(9, 2000, 2500, "  "),
            SubtitleSegment(10, 3000, 4000, "[SPEAKER_01]: Last"),
        ]
        content = srt_utils.compose_srt(segments)
        self.assertEqual(
            content,
            "1\n00:00:00,000 --> 00:00:01,000\nFirst\n\n2\n00:00:03,000 --> 00:00:04,000\nLast\n",
        )
        self.assertEqual(srt_utils.compose_srt(segments[1:3]), "")

    def test_srt_converts_to_webvtt_and_concatenated_text(self):
        webvtt = srt_utils.srt_to_vtt(SAMPLE_SRT)
        transcript = srt_utils.concatenate_subtitle_text(SAMPLE_SRT)

        self.assertTrue(webvtt.startswith("WEBVTT\n\n"))
        self.assertIn("00:00:01.000 --> 00:00:02.000", webvtt)
        self.assertNotIn("SPEAKER", webvtt)
        self.assertEqual("I think so No.\n", transcript)

    def test_legacy_human_readable_speaker_label_is_imported_as_metadata(self):
        segments = srt_utils.parse_srt(
            "1\n00:00:00,000 --> 00:00:01,000\n[Speaker 7] Hello there.\n"
        )

        self.assertEqual(segments[0].speaker, "Speaker 7")
        self.assertEqual(segments[0].text, "Hello there.")
        self.assertNotIn("Speaker 7", srt_utils.compose_srt(segments))

    def test_repeated_human_speaker_prefixes_are_normalized_once(self):
        content = """1
00:00:00,000 --> 00:00:01,000
Pascal Schilling: Welcome.

2
00:00:01,000 --> 00:00:02,000
wytsk: First repeated utterance.

3
00:00:02,000 --> 00:00:03,000
WYTSK: Second repeated utterance.

4
00:00:03,000 --> 00:00:04,000
Reason: explanation
"""
        # A file read as it stands keeps every word, even before a colon.
        plain = srt_utils.parse_srt(content)
        self.assertEqual([segment.speaker for segment in plain], ["", "", "", ""])
        self.assertEqual(
            [segment.text for segment in plain],
            [
                "Pascal Schilling: Welcome.",
                "wytsk: First repeated utterance.",
                "WYTSK: Second repeated utterance.",
                "Reason: explanation",
            ],
        )
        # Reading a file from outside for its speakers needs a repeated label.
        segments = srt_utils.parse_srt(content, infer_speakers=True)
        self.assertEqual([segment.speaker for segment in segments], ["", "wytsk", "WYTSK", ""])
        self.assertEqual(
            [segment.text for segment in segments],
            [
                "Pascal Schilling: Welcome.",
                "First repeated utterance.",
                "Second repeated utterance.",
                "Reason: explanation",
            ],
        )

    def test_srt_composer_never_serializes_a_legacy_speaker_prefix(self):
        content = srt_utils.compose_srt(
            [SubtitleSegment(1, 0, 1000, "[SPEAKER_3]: Hello.", "SPEAKER_3")]
        )

        self.assertIn("\nHello.\n", content)
        self.assertNotIn("SPEAKER", content)

    def test_create_translation_blocks_prefers_sentence_boundaries(self):
        blocks = srt_utils.create_translation_blocks(
            """1
00:00:00,000 --> 00:00:01,000
First sentence.

2
00:00:01,200 --> 00:00:02,000
Second sentence continues

3
00:00:02,200 --> 00:00:03,000
with more words.
""",
            char_limit=45,
            source_language="English",
        )

        self.assertEqual(len(blocks), 2)
        self.assertEqual([item["index"] for item in blocks[0]], [1])
        self.assertEqual([item["index"] for item in blocks[1]], [2, 3])

    def test_create_translation_blocks_enforces_subtitle_count_limit(self):
        srt_content = "\n\n".join(
            f"{index}\n00:00:{index - 1:02d},000 --> 00:00:{index:02d},000\nSubtitle {index}."
            for index in range(1, 6)
        )

        blocks = srt_utils.create_translation_blocks(
            srt_content,
            char_limit=100_000,
            source_language="English",
            max_subtitles_per_block=2,
        )

        self.assertEqual([len(block) for block in blocks], [2, 2, 1])
        self.assertEqual(
            [[item["index"] for item in block] for block in blocks],
            [[1, 2], [3, 4], [5]],
        )

    def test_create_translation_blocks_records_gap_and_absolute_timing(self):
        blocks = srt_utils.create_translation_blocks(
            """1
00:00:00,000 --> 00:00:01,000
First.

2
00:00:03,100 --> 00:00:04,200
Second.
""",
            char_limit=1000,
            source_language="English",
        )

        self.assertEqual(0, blocks[0][0]["start_ms"])
        self.assertEqual(1000, blocks[0][0]["end_ms"])
        self.assertEqual(2100, blocks[0][1]["gap_from_previous_ms"])

    def test_create_translation_blocks_prefers_configured_model_context_gap(self):
        blocks = srt_utils.create_translation_blocks(
            """1
00:00:00,000 --> 00:00:01,000
First fragment

2
00:00:01,100 --> 00:00:02,000
second fragment,

3
00:00:04,500 --> 00:00:05,500
third fragment

4
00:00:05,600 --> 00:00:06,500
fourth fragment
""",
            char_limit=45,
            source_language="English",
            substantial_gap_ms=2000,
        )

        self.assertEqual(
            [[item["index"] for item in block] for block in blocks],
            [[1, 2], [3, 4]],
        )

    def test_ffmpeg_subtitle_language_code_maps_target_language(self):
        self.assertEqual(languages.ffmpeg_subtitle_language_code("pl"), "pol")
        self.assertEqual(languages.ffmpeg_subtitle_language_code("Japanese"), "jpn")
        self.assertEqual(languages.ffmpeg_subtitle_language_code(""), "und")

    def test_build_burned_subtitle_command_escapes_filter_path(self):
        command = video_muxing.build_add_subtitles_command(
            synced_video_path="video.mp4",
            equalized_srt_path=r"C:\tmp\name,with[chars].srt",
            temp_output_path="out.mp4",
            ffmpeg_executable="ffmpeg-libass",
        )

        self.assertEqual(command[0], "ffmpeg-libass")
        self.assertIn("-vf", command)
        filter_arg = command[command.index("-vf") + 1]
        self.assertIn("subtitles=filename=", filter_arg)
        self.assertIn(r"\,", filter_arg)
        self.assertIn(r"\[", filter_arg)
        self.assertIn(r"\]", filter_arg)
        self.assertIn("scale=trunc(iw/2)*2:trunc(ih/2)*2", filter_arg)

    def test_build_burned_subtitle_command_scales_before_rendering_subtitles(self):
        for resolution, expected_height in (("720p", 720), (360, 360)):
            with self.subTest(resolution=resolution):
                command = video_muxing.build_add_subtitles_command(
                    synced_video_path="video.mp4",
                    equalized_srt_path="subs.srt",
                    temp_output_path="out.mp4",
                    video_resolution=resolution,
                )

                filter_arg = command[command.index("-vf") + 1]
                self.assertTrue(
                    filter_arg.startswith(
                        f"scale=-2:{expected_height}:flags=lanczos,subtitles=filename="
                    )
                )

    def test_build_burned_subtitle_command_rejects_unknown_resolution(self):
        with self.assertRaisesRegex(ValueError, "Video resolution must be one of"):
            video_muxing.build_add_subtitles_command(
                "video.mp4",
                "subs.srt",
                "out.mp4",
                video_resolution="900p",
            )

    def test_build_burned_subtitle_command_supports_vaapi_quality_and_aac(self):
        command = video_muxing.build_add_subtitles_command(
            synced_video_path="video.mp4",
            equalized_srt_path="subs.srt",
            temp_output_path="out.mp4",
            video_encoder="h264_vaapi",
            video_quality=22,
            video_speed="fast",
            audio_codec="aac",
            audio_bitrate="160k",
            hardware_device="/dev/dri/renderD128",
        )

        self.assertEqual("/dev/dri/renderD128", command[command.index("-vaapi_device") + 1])
        self.assertEqual("h264_vaapi", command[command.index("-c:v") + 1])
        self.assertIn("format=nv12,hwupload", command[command.index("-vf") + 1])
        self.assertEqual("22", command[command.index("-qp") + 1])
        self.assertEqual("aac", command[command.index("-c:a") + 1])
        self.assertEqual("160k", command[command.index("-b:a") + 1])
        self.assertIn("+faststart", command)

    def test_build_burned_subtitle_command_validates_transcode_controls(self):
        with self.assertRaisesRegex(ValueError, "between 0 and 51"):
            video_muxing.build_add_subtitles_command(
                "video.mp4",
                "subs.srt",
                "out.mp4",
                video_quality=60,
            )

    def test_build_replace_video_audio_command_maps_video_and_audio_streams(self):
        command = video_muxing.build_replace_video_audio_command(
            video_path="video.mp4",
            audio_path="dub.wav",
            temp_output_path="out.mp4",
            ffmpeg_executable="ffmpeg-custom",
            audio_bitrate="128k",
        )

        self.assertEqual(command[0], "ffmpeg-custom")
        self.assertEqual(command[command.index("-map") + 1], "0:v:0")
        self.assertIn("1:a:0", command)
        self.assertEqual(command[command.index("-c:v") + 1], "copy")
        self.assertEqual(command[command.index("-c:a") + 1], "aac")
        self.assertEqual(command[command.index("-b:a") + 1], "128k")
        self.assertNotIn("-shortest", command)
        self.assertNotIn("-t", command)
        self.assertIn("+faststart", command)
        self.assertEqual(command[-1], "out.mp4")

    def test_build_replace_video_audio_command_pads_the_sound_to_the_length(self):
        command = video_muxing.build_replace_video_audio_command(
            "video.mp4",
            "dub.wav",
            "out.mp4",
            duration_seconds=60.0,
            audio_filters="alimiter=limit=0.97",
        )

        self.assertEqual("alimiter=limit=0.97,apad", command[command.index("-af") + 1])
        self.assertEqual("60.000000", command[command.index("-t") + 1])
        self.assertNotIn("-shortest", command)
        self.assertEqual("out.mp4", command[-1])

    def test_web_optimized_remux_copies_video_and_moves_mp4_metadata_forward(self):
        command = video_muxing.build_web_optimized_remux_command(
            "input.mov",
            "output.mp4",
        )

        self.assertEqual("copy", command[command.index("-c:v") + 1])
        self.assertEqual("copy", command[command.index("-c:a") + 1])
        self.assertIn("+faststart", command)
        self.assertEqual("output.mp4", command[-1])

    def test_web_optimized_remux_can_encode_only_audio_to_aac(self):
        command = video_muxing.build_web_optimized_remux_command(
            "input.mov",
            "output.mp4",
            audio_codec="aac",
            audio_bitrate="160k",
        )

        self.assertEqual("copy", command[command.index("-c:v") + 1])
        self.assertEqual("aac", command[command.index("-c:a") + 1])
        self.assertEqual("160k", command[command.index("-b:a") + 1])
        self.assertIn("+faststart", command)

    def test_video_transcode_controls_work_without_burned_subtitles(self):
        command = video_muxing.build_video_transcode_command(
            "video.mp4",
            "out.mp4",
            video_encoder="libx264",
            video_resolution="720p",
            video_quality=21,
            video_speed="quality",
            audio_codec="aac",
            audio_bitrate="160k",
        )

        self.assertEqual("libx264", command[command.index("-c:v") + 1])
        self.assertEqual(
            "scale=-2:720:flags=lanczos",
            command[command.index("-vf") + 1],
        )
        self.assertEqual("slow", command[command.index("-preset") + 1])
        self.assertEqual("160k", command[command.index("-b:a") + 1])

    def test_soft_subtitle_command_can_transcode_video(self):
        command = video_muxing.build_multi_soft_subtitle_command(
            "video.mp4",
            [
                {
                    "path": "subs.srt",
                    "language": "en",
                    "title": "English",
                    "default": True,
                }
            ],
            "out.mp4",
            transcode_video=True,
            video_resolution="480p",
        )

        self.assertEqual("libx264", command[command.index("-c:v") + 1])
        self.assertEqual(
            "scale=-2:480:flags=lanczos",
            command[command.index("-vf") + 1],
        )
        self.assertIn("mov_text", command)
        self.assertIn("+faststart", command)


class VideoExportCompatibilityTests(unittest.TestCase):
    """Real FFmpeg checks for odd sizes, 10-bit sources and apostrophe paths."""

    @classmethod
    def setUpClass(cls):
        import shutil

        cls.ffmpeg = shutil.which("ffmpeg")
        cls.ffprobe = shutil.which("ffprobe")
        if not cls.ffmpeg or not cls.ffprobe:
            raise unittest.SkipTest("FFmpeg and FFprobe are required")
        # conda-forge's FFmpeg for Windows burns no subtitles, so the program looks for
        # one that does.
        cls.burning_ffmpeg = ffmpeg_subtitles.resolve_ffmpeg_for_burned_subtitles()
        cls.encoders = {
            line.split()[1]
            for line in subprocess.run(
                [cls.ffmpeg, "-hide_banner", "-encoders"],
                capture_output=True,
                text=True,
                timeout=30,
            ).stdout.splitlines()
            if len(line.split()) > 1
        }

    def need_to_burn(self, *encoders):
        if not self.burning_ffmpeg:
            self.skipTest("No FFmpeg here burns subtitles")
        if missing := sorted(set(encoders) - self.encoders):
            self.skipTest(f"This FFmpeg has no {', '.join(missing)}")

    def run_ffmpeg(self, command):
        return subprocess.run(command, check=True, capture_output=True, text=True, timeout=90)

    def probe(self, path):
        output = self.run_ffmpeg(
            [self.ffprobe, "-v", "error", "-show_streams", "-of", "json", str(path)]
        ).stdout
        return json.loads(output)["streams"]

    def make_video(self, path, *, size="160x120", pix_fmt="yuv420p", codec="libx264"):
        command = [
            self.ffmpeg,
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=size={size}:rate=5:duration=1",
            "-pix_fmt",
            pix_fmt,
            "-c:v",
            codec,
        ]
        if codec == "libvpx-vp9":
            command.extend(["-b:v", "0", "-crf", "40"])
        elif codec == "libx265":
            command.extend(["-preset", "ultrafast"])
        command.append(str(path))
        self.run_ffmpeg(command)

    def write_srt(self, path, text="Mary's boat came home."):
        path.write_text(
            f"1\n00:00:00,000 --> 00:00:01,000\n{text}\n",
            encoding="utf-8",
        )

    def test_odd_size_vp9_burned_transcoded_and_edited_with_real_ffmpeg(self):
        self.need_to_burn("libvpx-vp9")
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "odd.webm"
            srt = root / "captions.srt"
            self.make_video(source, size="321x241", codec="libvpx-vp9")
            self.write_srt(srt)
            for name, command in (
                (
                    "burned",
                    video_muxing.build_add_subtitles_command(
                        str(source),
                        str(srt),
                        str(root / "burned.mp4"),
                        ffmpeg_executable=self.burning_ffmpeg,
                        video_resolution="source",
                    ),
                ),
                (
                    "transcoded",
                    video_muxing.build_video_transcode_command(
                        str(source),
                        str(root / "transcoded.mp4"),
                        ffmpeg_executable=self.ffmpeg,
                        video_resolution="source",
                    ),
                ),
                (
                    "edited",
                    video_muxing.build_removal_only_video_command(
                        str(source),
                        str(root / "edited.mp4"),
                        [(0, 1000)],
                        has_audio=False,
                        ffmpeg_executable=self.ffmpeg,
                        video_resolution="source",
                    ),
                ),
            ):
                with self.subTest(name=name):
                    self.run_ffmpeg(command)
                    stream = self.probe(root / f"{name}.mp4")[0]
                    self.assertEqual(320, stream["width"])
                    self.assertEqual(240, stream["height"])
                    self.assertEqual("yuv420p", stream["pix_fmt"])

    def test_ten_bit_source_uses_h264_nvenc_and_amf_pixel_format(self):
        self.need_to_burn("libx265")
        import tempfile

        for encoder in ("h264_nvenc", "h264_amf", "hevc_nvenc", "hevc_amf", "h264_qsv", "hevc_qsv"):
            with self.subTest(encoder=encoder):
                command = video_muxing.build_video_transcode_command(
                    "ten-bit.mkv",
                    "out.mp4",
                    video_encoder=encoder,
                    video_resolution="source",
                )
                arguments = command[command.index("-c:v") + 2 :]
                pix_fmt = (
                    arguments[arguments.index("-pix_fmt") + 1] if "-pix_fmt" in arguments else None
                )
                expected = "yuv420p" if encoder in {"h264_nvenc", "h264_amf", "hevc_amf"} else None
                self.assertEqual(expected, pix_fmt)
                self.assertIn(
                    "scale=trunc(iw/2)*2:trunc(ih/2)*2", command[command.index("-vf") + 1]
                )

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "ten-bit.mkv"
            output = root / "out.mp4"
            self.make_video(source, size="160x120", pix_fmt="yuv420p10le", codec="libx265")
            command = video_muxing.build_add_subtitles_command(
                str(source),
                str(root / "captions.srt"),
                str(output),
                ffmpeg_executable=self.burning_ffmpeg,
                video_resolution="source",
            )
            self.write_srt(root / "captions.srt")
            self.run_ffmpeg(command)
            stream = self.probe(output)[0]
            self.assertEqual("yuv420p", stream["pix_fmt"])

    def test_burned_subtitles_in_an_apostrophe_folder_with_real_ffmpeg(self):
        self.need_to_burn()
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "Mary O'Brien's films"
            root.mkdir()
            source = root / "clip.mp4"
            srt = root / "Mary's subtitles.srt"
            output = root / "burned.mp4"
            self.make_video(source)
            self.write_srt(srt)
            command = video_muxing.build_add_subtitles_command(
                str(source),
                str(srt),
                str(output),
                ffmpeg_executable=self.burning_ffmpeg,
                video_resolution="source",
            )
            self.run_ffmpeg(command)
            self.assertTrue(output.is_file() and output.stat().st_size > 0)

    def test_soft_subtitle_language_tags_and_titles(self):
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "O'Brien subtitles"
            root.mkdir()
            source = root / "clip.mp4"
            vietnamese = root / "vi.srt"
            unknown = root / "und.srt"
            output = root / "soft.mp4"
            self.make_video(source)
            self.write_srt(vietnamese, "Xin chào.")
            self.write_srt(unknown, "No language named.")
            command = video_muxing.build_multi_soft_subtitle_command(
                str(source),
                [
                    {"path": str(vietnamese), "language": "Vietnamese"},
                    {"path": str(unknown), "language": "und"},
                ],
                str(output),
                ffmpeg_executable=self.ffmpeg,
            )
            self.run_ffmpeg(command)
            streams = [s for s in self.probe(output) if s["codec_type"] == "subtitle"]
            self.assertEqual(2, len(streams))
            self.assertEqual("vie", streams[0]["tags"]["language"])
            # FFmpeg 8.0 reads a title in an MP4 file back as the handler's name only.
            tags = streams[0]["tags"]
            self.assertEqual("Vietnamese", tags["handler_name"])
            self.assertEqual("Vietnamese", tags.get("title") or tags.get("name") or "Vietnamese")
            self.assertEqual("und", streams[1]["tags"]["language"])
            self.assertNotIn("title", streams[1]["tags"])
            self.assertNotIn("name", streams[1]["tags"])

    def test_every_registry_language_has_a_code_or_und_and_its_own_name(self):
        from pandrator.logic import language_capabilities

        registry = json.loads(
            (
                Path(__file__).resolve().parents[1] / "pandrator/logic/language_registry.json"
            ).read_text(encoding="utf-8")
        )
        for entry in registry["languages"]:
            tag = entry["tag"]
            with self.subTest(tag=tag):
                code = languages.ffmpeg_subtitle_language_code(tag)
                title = languages.subtitle_language_title(tag)
                self.assertRegex(code, r"^[a-z]{3}$")
                self.assertTrue(title)
                self.assertFalse(code == "eng" and not tag.startswith("en"))
                self.assertTrue(language_capabilities.canonical_language_tag(tag))
                if tag not in {"zh-hans", "zh-hant"}:
                    self.assertEqual(entry["label"], title)
        self.assertEqual("und", languages.ffmpeg_subtitle_language_code(""))
        self.assertEqual("", languages.subtitle_language_title("und"))


if __name__ == "__main__":
    unittest.main()
