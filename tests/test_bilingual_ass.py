"""Bilingual burned-subtitle ASS output keeps every caption at its own time."""

import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from pandrator.logic.dubbing.bilingual_ass import write_bilingual_ass
from pandrator.logic.dubbing.models import SubtitleSegment
from pandrator.logic.dubbing.srt_utils import compose_srt
from pandrator.logic.dubbing.video_muxing import escape_ffmpeg_subtitles_filter_path
from pandrator.logic.ffmpeg_subtitles import resolve_ffmpeg_for_burned_subtitles


def _srt(path: Path, cues: list[SubtitleSegment]) -> str:
    path.write_text(compose_srt(cues), encoding="utf-8")
    return str(path)


def _dialogue_lines(path: Path) -> list[str]:
    content = path.read_text(encoding="utf-8-sig")
    return [
        line
        for line in content.splitlines()
        if line.startswith("Dialogue:")
    ]


def _style(path: Path, name: str) -> list[str]:
    content = path.read_text(encoding="utf-8-sig")
    line = next(row for row in content.splitlines() if row.startswith(f"Style: {name},"))
    return line.split(",")


class BilingualAssTests(unittest.TestCase):
    def test_staggered_captions_keep_their_own_times_and_tracks(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = _srt(
                root / "source.srt",
                [
                    SubtitleSegment(1, 0, 2000, "First source."),
                    SubtitleSegment(2, 2000, 4000, "Second source."),
                ],
            )
            translated = _srt(
                root / "translated.srt",
                [
                    SubtitleSegment(1, 1000, 3000, "Pierwsze tłumaczenie."),
                    SubtitleSegment(2, 3000, 5000, "Drugie tłumaczenie."),
                ],
            )
            output = Path(write_bilingual_ass(source, translated, str(root / "out.ass")))
            dialogues = _dialogue_lines(output)
            self.assertEqual(
                dialogues,
                [
                    "Dialogue: 0,0:00:00.00,0:00:02.00,Source,0,First source.",
                    "Dialogue: 1,0:00:01.00,0:00:03.00,Translation,0,Pierwsze tłumaczenie.",
                    "Dialogue: 0,0:00:02.00,0:00:04.00,Source,0,Second source.",
                    "Dialogue: 1,0:00:03.00,0:00:05.00,Translation,0,Drugie tłumaczenie.",
                ],
            )
            content = output.read_text(encoding="utf-8-sig")
            self.assertNotIn("⟷", content)
            self.assertNotIn("0:00:00.00,0:00:04.00", content)

    def test_equal_and_repeated_captions_produce_one_event_per_cue(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = _srt(
                root / "source.srt",
                [
                    SubtitleSegment(1, 0, 2000, "Again."),
                    SubtitleSegment(2, 2000, 4000, "Again."),
                ],
            )
            translated = _srt(
                root / "translated.srt",
                [
                    SubtitleSegment(1, 0, 2000, "Znowu."),
                    SubtitleSegment(2, 2000, 4000, "Znowu."),
                ],
            )
            output = Path(write_bilingual_ass(source, translated, str(root / "out.ass")))
            dialogues = _dialogue_lines(output)
            self.assertEqual(len(dialogues), 4)
            self.assertEqual(
                dialogues,
                [
                    "Dialogue: 0,0:00:00.00,0:00:02.00,Source,0,Again.",
                    "Dialogue: 1,0:00:00.00,0:00:02.00,Translation,0,Znowu.",
                    "Dialogue: 0,0:00:02.00,0:00:04.00,Source,0,Again.",
                    "Dialogue: 1,0:00:02.00,0:00:04.00,Translation,0,Znowu.",
                ],
            )

    def test_header_margins_font_sizes_and_markup_follow_the_frame_and_lines(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = _srt(
                root / "source.srt",
                [
                    SubtitleSegment(
                        1,
                        0,
                        2000,
                        '<i>Far away.</i> <b>Bold</b> <u>Under</u> '
                        '<font color="#FF0000">Red</font> {x}',
                    )
                ],
            )
            translated = _srt(
                root / "translated.srt",
                [SubtitleSegment(1, 0, 2000, "Daleko.")],
            )
            wide = Path(
                write_bilingual_ass(
                    source,
                    translated,
                    str(root / "wide.ass"),
                    frame_width=1920,
                    frame_height=1080,
                    max_lines=2,
                )
            )
            upright = Path(
                write_bilingual_ass(
                    source,
                    translated,
                    str(root / "upright.ass"),
                    frame_width=1080,
                    frame_height=1920,
                    max_lines=2,
                )
            )
            small = Path(
                write_bilingual_ass(
                    source,
                    translated,
                    str(root / "small.ass"),
                    frame_width=1280,
                    frame_height=720,
                    max_lines=1,
                )
            )
            wide_content = wide.read_text(encoding="utf-8-sig")
            self.assertIn("PlayResX: 1920\nPlayResY: 1080\nWrapStyle: 0", wide_content)
            upright_content = upright.read_text(encoding="utf-8-sig")
            self.assertIn("PlayResX: 1080\nPlayResY: 1920\nWrapStyle: 0", upright_content)
            self.assertIn("{\\i1}Far away.{\\i0} {\\b1}Bold{\\b0} {\\u1}Under{\\u0} Red \\{x\\}", wide_content)
            self.assertNotIn("<font", wide_content)
            wide_source = _style(wide, "Source")
            wide_translation = _style(wide, "Translation")
            upright_source = _style(upright, "Source")
            upright_translation = _style(upright, "Translation")
            # Sizes follow the shorter side: both 1920x1080 and 1080x1920 have 1080.
            self.assertEqual(wide_source[2], upright_source[2])
            self.assertEqual(wide_translation[2], upright_translation[2])
            self.assertEqual(wide_translation[2], "46")
            self.assertEqual(wide_source[2], "38")
            # Two lines of translation reserve 150 units above a 52 unit translation margin.
            self.assertEqual(int(wide_translation[11]), 52)
            self.assertEqual(int(wide_source[11]), 150)
            small_source = _style(small, "Source")
            small_translation = _style(small, "Translation")
            self.assertLess(int(small_translation[2]), int(wide_translation[2]))
            self.assertEqual(
                int(small_source[11]) - int(small_translation[11]),
                round(49 * 720 / 1080),
            )

    @unittest.skipUnless(resolve_ffmpeg_for_burned_subtitles(), "FFmpeg with libass is required")
    def test_rendered_frames_keep_four_lines_inside_each_frame(self):
        from PIL import Image

        with tempfile.TemporaryDirectory() as directory:
            # A name such as people have, and what FFmpeg reads as its own signs.
            root = Path(directory) / "Mary O'Brien, [old] files"
            root.mkdir()
            source_text = (
                "We walked down to the harbour,\nand the boats came back."
            )
            translation_text = (
                "Am Abend gingen wir zum Hafen,\nund die Boote kamen zurück."
            )
            source = _srt(root / "source.srt", [SubtitleSegment(1, 0, 3000, source_text)])
            translated = _srt(
                root / "translated.srt",
                [SubtitleSegment(1, 0, 3000, translation_text)],
            )
            for width, height in ((1920, 1080), (1080, 1920)):
                output = Path(
                    write_bilingual_ass(
                        source,
                        translated,
                        str(root / f"{width}x{height}.ass"),
                        frame_width=width,
                        frame_height=height,
                        max_lines=2,
                    )
                )
                frame = root / f"{width}x{height}.png"
                subprocess.run(
                    [
                        resolve_ffmpeg_for_burned_subtitles(),
                        "-y",
                        "-loglevel",
                        "error",
                        "-f",
                        "lavfi",
                        "-i",
                        f"color=c=gray:s={width}x{height}:d=3:r=5",
                        "-vf",
                        f"subtitles=filename={escape_ffmpeg_subtitles_filter_path(str(output))}",
                        "-ss",
                        "1",
                        "-frames:v",
                        "1",
                        str(frame),
                    ],
                    check=True,
                    timeout=60,
                )
                image = Image.open(frame).convert("RGB")
                self.assertEqual(image.size, (width, height))
                pixels = image.load()
                text_columns = []
                yellow_rows = set()
                white_rows = set()
                for y in range(height):
                    for x in range(width):
                        red, green, blue = pixels[x, y]
                        if abs(red - 128) < 24 and abs(green - 128) < 24 and abs(blue - 128) < 24:
                            continue
                        text_columns.append(x)
                        if red > 200 and green > 200 and blue < 90:
                            yellow_rows.add(y)
                        elif red > 200 and green > 200 and blue > 200:
                            white_rows.add(y)
                self.assertTrue(text_columns)
                self.assertGreaterEqual(min(text_columns), 10)
                self.assertLessEqual(max(text_columns), width - 10)
                self.assertTrue(yellow_rows)
                self.assertTrue(white_rows)
                # Yellow translation lies below white source and the two bands do not overlap.
                self.assertGreater(min(yellow_rows), max(white_rows))

    def test_two_thousand_five_hundred_captions_are_quick(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = _srt(
                root / "source.srt",
                [
                    SubtitleSegment(i + 1, i * 1000, i * 1000 + 900, f"Source {i}.")
                    for i in range(2500)
                ],
            )
            translated = _srt(
                root / "translated.srt",
                [
                    SubtitleSegment(i + 1, i * 1000, i * 1000 + 900, f"Tłumaczenie {i}.")
                    for i in range(2500)
                ],
            )
            started = time.perf_counter()
            output = Path(write_bilingual_ass(source, translated, str(root / "out.ass")))
            elapsed = time.perf_counter() - started
            self.assertEqual(len(_dialogue_lines(output)), 5000)
            self.assertLess(elapsed, 1.0)


def test_the_original_moves_above_two_translations_at_once(tmp_path):
    source = _srt(
        tmp_path / "source.srt",
        [SubtitleSegment(1, 0, 2000, "Yes."), SubtitleSegment(2, 4000, 5000, "No.")],
    )
    translated = _srt(
        tmp_path / "translated.srt",
        [
            SubtitleSegment(1, 0, 2000, "Tak."),
            SubtitleSegment(2, 1000, 3000, "Oczywiście,\nże tak."),
            SubtitleSegment(3, 4000, 5000, "Nie."),
        ],
    )
    output = tmp_path / "both.ass"
    write_bilingual_ass(source, translated, str(output), max_lines=2)
    rows = [line.split(",", 5) for line in _dialogue_lines(output)]
    margins = {text: int(margin) for *_times, _style_name, margin, text in rows}
    assert margins["Yes."] == 52 + 3 * 49
    assert margins["No."] == margins["Tak."] == 0


def test_only_marks_are_taken_out_of_a_caption():
    from pandrator.logic.dubbing.bilingual_ass import _ass_markup

    for caption, shown in (
        ("<i>Hi</i> <Music> 3 < 4 > 2", r"{\i1}Hi{\i0} <Music> 3 < 4 > 2"),
        ("<v Ann>One <c.yellow>two</c> <00:01.000>three", "One two three"),
        ("One<br/>two", r"One\Ntwo"),
        ("<3> you, version <1.2>", "<3> you, version <1.2>"),
    ):
        assert _ass_markup(caption) == shown


if __name__ == "__main__":
    unittest.main()
