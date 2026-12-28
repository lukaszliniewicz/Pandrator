"""Media tool output is decoded as UTF-8, whatever the Windows code page."""

import ast
import json
import os
import subprocess
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from pandrator.web import soundtrack_export, video_tail_fast
from tests.fake_programs import fake_program

ROOT = Path(__file__).resolve().parents[1]
TEXT_RUNNERS = frozenset(
    {
        "call",
        "Popen",
        "run",
        "run_cancellable",
        "run_func",
        "run_media_process",
        "check_call",
        "check_output",
    }
)


def _text_calls_without_encoding(root: Path):
    for path in sorted((root / "pandrator").rglob("*.py")):
        if path.name == "graphics_card.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            function = node.func
            name = (
                function.id
                if isinstance(function, ast.Name)
                else function.attr
                if isinstance(function, ast.Attribute)
                else ""
            )
            if name not in TEXT_RUNNERS:
                continue
            keywords = {keyword.arg: keyword.value for keyword in node.keywords if keyword.arg}
            text_mode = any(
                isinstance(keywords.get(key), ast.Constant) and keywords[key].value is True
                for key in ("text", "universal_newlines")
            )
            if text_mode and "encoding" not in keywords:
                yield f"{path.relative_to(root)}:{node.lineno}"


def _windows_like_run(real_run):
    def run(command, *args, **kwargs):
        if kwargs.get("text") and not kwargs.get("encoding"):
            kwargs = {**kwargs, "encoding": "cp1252"}
        return real_run(command, *args, **kwargs)

    return run


class SubprocessTextEncodingTests(unittest.TestCase):
    def test_every_text_subprocess_call_outside_graphics_probes_names_utf8(self):
        self.assertEqual([], list(_text_calls_without_encoding(ROOT)))

    def test_ffprobe_json_with_unicode_title_survives_a_cp1252_locale(self):
        with TemporaryDirectory() as directory:
            payload = {
                "streams": [{"codec_type": "audio", "duration": "1.0"}],
                "format": {
                    "duration": "1.0",
                    "tags": {"title": "Łódź — “Title”"},
                },
                "chapters": [],
            }
            ffprobe = fake_program(
                Path(directory) / "ffprobe", stdout=json.dumps(payload, ensure_ascii=False)
            )
            with (
                mock.patch.dict(os.environ, {"PANDRATOR_FFPROBE_EXE": str(ffprobe)}),
                mock.patch.object(
                    soundtrack_export.subprocess,
                    "run",
                    side_effect=_windows_like_run(subprocess.run),
                ),
            ):
                media = soundtrack_export.probe_soundtrack_media(Path("titled.wav"))
        self.assertTrue(media["has_audio"])

    def test_an_upright_phone_video_has_its_upright_size(self):
        stored = {"codec_type": "video", "width": 1920, "height": 1080, "duration": "1.0"}
        for turned, size in (
            ({}, (1920, 1080)),
            ({"tags": {"rotate": "90"}}, (1080, 1920)),
            (
                {"side_data_list": [{"side_data_type": "Display Matrix", "rotation": -90}]},
                (1080, 1920),
            ),
            (
                {"side_data_list": [{"side_data_type": "Display Matrix", "rotation": 180}]},
                (1920, 1080),
            ),
        ):
            with TemporaryDirectory() as directory, self.subTest(turned=turned):
                ffprobe = fake_program(
                    Path(directory) / "ffprobe",
                    stdout=json.dumps({"streams": [{**stored, **turned}]}),
                )
                with mock.patch.dict(os.environ, {"PANDRATOR_FFPROBE_EXE": str(ffprobe)}):
                    media = soundtrack_export.probe_soundtrack_media(Path("phone.mp4"))
                self.assertEqual(size, (media["width"], media["height"]))

    def test_tail_probe_survives_a_cp1252_locale(self):
        with TemporaryDirectory() as directory:
            ffprobe = fake_program(
                Path(directory) / "ffprobe",
                stdout='{"format":{"tags":{"title":"日本語"}}}',
            )
            with mock.patch.object(
                video_tail_fast.subprocess,
                "run",
                side_effect=_windows_like_run(subprocess.run),
            ):
                payload = video_tail_fast._run_probe(
                    str(ffprobe), [], threading.Event()
                )
        self.assertEqual("日本語", payload["format"]["tags"]["title"])


if __name__ == "__main__":
    unittest.main()
