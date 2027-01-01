"""An installed "Text recognition" whose models are played by a few lines of Python.

The program and its catalogue are the ones the Manager installs; only RapidOCR
is a stand-in, a file beside the program.
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import psutil

SHIPPED = Path(__file__).resolve().parents[1] / "pandrator_manager" / "text_recognition"

STAND_IN = """
import os, sys, time
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).parent
LangRec = OCRVersion = str


class RapidOCR:
    def __init__(self, params):
        self.model = Path(params["Rec.model_path"]).stem

    def __call__(self, picture):
        calls = HERE / "calls.txt"
        number = len(calls.read_text().splitlines()) if calls.exists() else 0
        with calls.open("a") as out:
            out.write(f"{os.getpid()} {self.model} {picture.shape[1]}x{picture.shape[0]}\\n")
        plan = (HERE / "plan.txt").read_text().split()
        what = plan[min(number, len(plan) - 1)]
        print("a library talks too much")
        if what == "fail":
            raise ValueError("the picture is torn")
        if what == "die":
            sys.stderr.write("out of memory\\n")
            sys.stderr.flush()
            os._exit(9)
        if what == "wait":
            (HERE / "waiting").touch()
            time.sleep(600)
        if what == "nothing":
            return SimpleNamespace(txts=None, boxes=None, scores=None)
        text = f"Pandrator narrates reading {number + 1} here and goes on."
        box = [[100, 200], [1000, 200], [1000, 240], [100, 240]]
        return SimpleNamespace(txts=(text,), boxes=[box], scores=(0.97,))
"""


def install_recognition(workspace: Path, *plan: str, **receipt: object) -> Path:
    """Put it where the Manager does. ``plan`` says what happens to each page in turn."""

    service = workspace / "Pandrator" / "services" / "text_recognition"
    slot = service / "versions" / "stand-in"
    (slot / "models").mkdir(parents=True)
    for name in ("worker.py", "models.json"):
        shutil.copy2(SHIPPED / name, slot / name)
    (slot / "rapidocr.py").write_text(STAND_IN, encoding="utf-8")
    (slot / "plan.txt").write_text(" ".join(plan or ("read",)), encoding="utf-8")
    described = {"protocol": 1, "python": sys.executable, "worker": "worker.py", **receipt}
    (slot / "install.json").write_text(json.dumps(described), encoding="utf-8")
    (service / "current.json").write_text(json.dumps({"path": str(slot)}), encoding="utf-8")
    return slot


def calls(slot: Path) -> list[list[str]]:
    """Process, model and size of each picture that was read."""

    path = slot / "calls.txt"
    return [line.split() for line in path.read_text().splitlines()] if path.exists() else []


def has_ended(process_id: str) -> bool:
    """Windows keeps an ended process in its list for a moment."""

    try:
        psutil.Process(int(process_id)).wait(timeout=10)
    except psutil.NoSuchProcess:
        pass
    except psutil.TimeoutExpired:
        return False
    return True
