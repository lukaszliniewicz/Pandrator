"""Reads the text on pictures of pages, one process for one document.

The Manager puts this file into the folder of "Text recognition", and Pandrator
starts it with the Python of that folder. It takes one page after another from
its input and ends when the input does, so nothing of it stays behind when
Pandrator stops.

A page is one line of JSON followed by the picture itself, rows of red, green
and blue bytes:

    {"page": 3, "width": 1654, "height": 2339, "language": "pl"}

Each answer is one line of JSON. The first says that the program is ready, then
there is one for each page, in the order of the pages:

    {"ready": true, "protocol": 1}
    {"page": 3, "model": "...", "lines": [{"text": "...", "box": [[x, y], ...], "confidence": 0.98}]}
    {"page": 4, "error": "..."}

It uses the network for nothing: the models lie in the folder beside it.
"""

from __future__ import annotations

import contextlib
import importlib
import json
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, BinaryIO

PROTOCOL = 1
_CHECK_TEXT = "Pandrator reads 2027"
# PaddleOCR's own limit. RapidOCR would shrink every A4 page of 200 dpi to 2000.
_LONGEST_SIDE = 4000


class UnknownLanguage(ValueError):
    """No model reads it; the text is a sentence for the person."""


class PageReader:
    """The models, each loaded with the first page that needs it."""

    def __init__(self, folder: Path) -> None:
        self._folder = folder / "models"
        self._catalogue = json.loads((folder / "models.json").read_text(encoding="utf-8"))
        self._engines: dict[str, Any] = {}

    def _recogniser(self, language: str) -> dict[str, Any]:
        wanted = str(language or "auto").strip().casefold()
        for name in (wanted, wanted.replace("_", "-").partition("-")[0]):
            for item in self._catalogue["recognition"]:
                if name in item["languages"]:
                    return item
        raise UnknownLanguage(
            f"Text recognition does not know the language {language!r}. "
            "Use auto, or a code such as pl, de, ja, ru, el, ko or ar."
        )

    def _engine(self, recogniser: dict[str, Any]) -> Any:
        engine = self._engines.get(recogniser["file"])
        if engine is None:
            rapidocr = importlib.import_module("rapidocr")
            inside = Path(str(rapidocr.__file__)).parent / "models"
            params = {
                "Global.use_cls": False,
                "Global.text_score": 0.0,
                "Global.max_side_len": _LONGEST_SIDE,
                "Global.log_level": "error",
                "Det.model_path": str(inside / self._catalogue["detection"]["file"]),
                "Rec.model_path": str(inside / recogniser["file"]),
                "Rec.lang_type": rapidocr.LangRec(recogniser["script"]),
                "Rec.ocr_version": rapidocr.OCRVersion(recogniser["version"]),
            }
            if "url" in recogniser:
                params["Rec.model_path"] = str(self._folder / recogniser["file"])
                params["Rec.rec_keys_path"] = str(self._characters(recogniser))
            engine = rapidocr.RapidOCR(params=params)
            self._engines[recogniser["file"]] = engine
        return engine

    def _characters(self, recogniser: dict[str, Any]) -> Path:
        """The characters a model knows, one in each line, as RapidOCR wants them."""
        source = self._folder / recogniser["characters"]["file"]
        prepared = source.with_suffix(".txt")
        if not prepared.is_file():
            description = importlib.import_module("yaml").safe_load(source.read_bytes())
            known = description["PostProcess"]["character_dict"]
            partial = prepared.with_suffix(".partial")
            partial.write_bytes("".join(f"{item}\n" for item in known).encode("utf-8"))
            partial.replace(prepared)
        return prepared

    def read(self, picture: Any, language: str) -> dict[str, Any]:
        recogniser = self._recogniser(language)
        # It expects the colours the other way round, as OpenCV has them.
        found = self._engine(recogniser)(picture[:, :, ::-1])
        boxes = [] if found.boxes is None else found.boxes
        return {
            "model": Path(recogniser["file"]).stem,
            "lines": [
                {
                    "text": str(text),
                    "box": [[round(float(x), 1), round(float(y), 1)] for x, y in box],
                    "confidence": round(float(score), 4),
                }
                for text, box, score in zip(
                    found.txts or (), boxes, found.scores or (), strict=True
                )
            ],
        }

    def check(self) -> str:
        """Prepare what the models need and read a line made here; the text that was read."""
        cv2 = importlib.import_module("cv2")
        numpy = importlib.import_module("numpy")
        picture = numpy.full((140, 1000, 3), 255, dtype=numpy.uint8)
        cv2.putText(picture, _CHECK_TEXT, (40, 90), cv2.FONT_HERSHEY_SIMPLEX, 2, (0, 0, 0), 3)
        for item in self._catalogue["recognition"]:
            if "characters" in item:
                self._characters(item)
        return " ".join(line["text"] for line in self.read(picture, "en")["lines"])


def _exactly(source: BinaryIO, size: int) -> bytes:
    data = source.read(size)
    if len(data) != size:
        raise EOFError("The picture of the page did not arrive whole.")
    return data


def serve(
    source: BinaryIO, answer: Callable[[dict[str, Any]], None], read: Callable[[Any, str], dict]
) -> None:
    """Answer one page after another. A page that fails is named, and the next one is read."""
    numpy = importlib.import_module("numpy")
    answer({"ready": True, "protocol": PROTOCOL})
    while header := source.readline():
        request = json.loads(header)
        width, height = int(request["width"]), int(request["height"])
        picture = numpy.frombuffer(_exactly(source, width * height * 3), dtype=numpy.uint8).reshape(
            height, width, 3
        )
        try:
            result = read(picture, str(request.get("language") or "auto"))
        except UnknownLanguage as error:
            result = {"error": str(error)}
        except Exception as error:  # noqa: BLE001 - whatever fails belongs to this page
            result = {"error": f"{type(error).__name__}: {error}"}
        answer({"page": request["page"], **result})


def main(arguments: list[str]) -> int:
    folder = Path(__file__).resolve().parent
    if os.name == "nt":
        # Where the environment keeps the libraries of its Python, which nobody activates here.
        libraries = Path(sys.prefix) / "Library" / "bin"
        if libraries.is_dir():
            os.add_dll_directory(str(libraries))
    # Only answers go to the real output: whatever a library prints goes to the errors.
    output = os.fdopen(os.dup(1), "wb")
    os.dup2(2, 1)

    def answer(message: dict[str, Any]) -> None:
        output.write(json.dumps(message, ensure_ascii=False).encode("utf-8") + b"\n")
        output.flush()

    reader = PageReader(folder)
    if arguments == ["--check"]:
        text = reader.check()
        answer({"text": text})
        return 0 if "pandrator" in text.casefold() else 1
    # Pandrator is gone when the output cannot be written to.
    with contextlib.suppress(BrokenPipeError, EOFError):
        serve(sys.stdin.buffer, answer, reader.read)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
