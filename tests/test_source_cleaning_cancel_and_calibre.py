"""Calibre failures, cancellation during extraction, and compact cleaning reports."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pymupdf as fitz
import pytest

from pandrator.logic import file_handler, source_cleaning
from pandrator.logic.source_cleaning.models import PhaseResult, PipelineResult
from pandrator.web.accounts.execution_actor import execution_actor_scope
from pandrator.web.db import models as m
from pandrator.web.sources.workflow_source_cleaning import clean_source
from tests.test_account_authentication_integration import case as case  # noqa: F401
from tests.test_provider_workspace_access import no_network as no_network  # noqa: F401
from tests.test_source_cleaning_workspace_access import (
    _context,
    _input,
    _payload,
    _project,
)
from tests.test_source_library_workspace_http import library as library  # noqa: F401


def test_docx_without_calibre_says_what_to_install(library, monkeypatch, tmp_path):
    f, u = library, library.u
    target = _project(u.alice, u.ah, u.workspace_id)
    source, _path = _input(f, target, suffix=".docx")
    monkeypatch.setenv("PATH", str(tmp_path))
    with execution_actor_scope(None), pytest.raises(RuntimeError) as caught:
        clean_source(_context(f), _payload(target, source), lambda *_args: None, threading.Event())
    message = str(caught.value)
    assert "Calibre" in message
    assert "calibre-ebook.com" in message
    assert "DOCX" in message


def test_docx_converted_by_calibre_with_an_error_keeps_only_its_message(library, monkeypatch):
    f, u = library, library.u
    target = _project(u.alice, u.ah, u.workspace_id)
    source, _path = _input(f, target, suffix=".docx")

    def fail(command, **_kwargs):
        raise subprocess.CalledProcessError(
            1,
            command,
            stderr="ebook-convert: /home/lliniewicz/private/book.docx is encrypted\n",
        )

    monkeypatch.setattr(file_handler, "run_cancellable", fail)
    with execution_actor_scope(None), pytest.raises(RuntimeError) as caught:
        clean_source(_context(f), _payload(target, source), lambda *_args: None, threading.Event())
    message = str(caught.value)
    assert "Calibre" in message
    assert "encrypted" in message
    assert "/home/lliniewicz" not in message
    assert len(message) <= 400


def _alive(pid: int) -> bool:
    try:
        state = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return False
    return state not in {"Z", "X"}


@pytest.mark.skipif(
    os.name == "nt",
    reason="Windows starts only a real ebook-convert.exe, not a script in its place",
)
def test_docx_cancel_stops_calibre_and_its_child(library, monkeypatch, tmp_path):
    f, u = library, library.u
    target = _project(u.alice, u.ah, u.workspace_id)
    source, _path = _input(f, target, suffix=".docx")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    pid_file = tmp_path / "child.pid"
    converter = fake_bin / "ebook-convert"
    converter.write_text(
        f"#!{sys.executable}\n"
        "import pathlib, subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(child.pid))\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    converter.chmod(converter.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ['PATH']}")
    cancel = threading.Event()
    original_run = file_handler.run_cancellable

    def run_and_cancel(command, **kwargs):
        def cancel_once_started():
            deadline = time.monotonic() + 5
            while not pid_file.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            kwargs["cancel_event"].set()

        threading.Thread(target=cancel_once_started, daemon=True).start()
        return original_run(command, **kwargs)

    monkeypatch.setattr(file_handler, "run_cancellable", run_and_cancel)
    started = time.monotonic()
    with execution_actor_scope(None):
        result = clean_source(_context(f), _payload(target, source), Mock(), cancel)
    assert result == {}
    assert time.monotonic() - started < 15
    assert pid_file.exists()
    child_pid = int(pid_file.read_text(encoding="utf-8"))
    deadline = time.monotonic() + 3
    while _alive(child_pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not _alive(child_pid)


def test_pdf_extraction_cancels_at_page_three_of_300(library):
    f, u = library, library.u
    target = _project(u.alice, u.ah, u.workspace_id)
    source, source_path = _input(f, target, suffix=".pdf")
    pdf = fitz.open()
    for _ in range(300):
        page = pdf.new_page()
        page.insert_text((72, 72), "A page of ordinary text.")
    pdf.save(source_path)
    pdf.close()
    cancel = threading.Event()
    seen: list[str] = []

    def stop_on_page_three(_value, detail=None):
        if detail:
            seen.append(str(detail))
            if "page 3/300" in str(detail):
                cancel.set()

    with execution_actor_scope(None):
        result = clean_source(_context(f), _payload(target, source), stop_on_page_three, cancel)
    assert result == {}
    assert any("page 3/300" in detail for detail in seen)
    assert not any("page 4/300" in detail for detail in seen)


def test_agentic_cleaning_stores_a_pipeline_summary_not_tool_observations(library, monkeypatch):
    f, u = library, library.u
    target = _project(u.alice, u.ah, u.workspace_id)
    source, _path = _input(f, target)
    pipeline = PipelineResult(
        phases=[
            PhaseResult(
                phase_name="metadata",
                phase_description="Metadata",
                operations=[{"type": "delete"}],
                iterations=2,
                max_iterations=3,
                warnings=["Stopped early."],
                summary="Removed front matter.",
                tool_trace=[{"observation": "PRIVATE BOOK TEXT " * 100}],
                llm_calls=[{"response": "PRIVATE BOOK TEXT " * 100}],
                finish_reviews=[{"blocking_warnings": ["PRIVATE BOOK TEXT"]}],
            )
        ],
        all_operations=[{"type": "delete"}],
        total_iterations=2,
        warnings=["A warning."],
        llm_usage={"prompt_tokens": 10, "completion_tokens": 4},
    )
    monkeypatch.setattr(source_cleaning, "run_cleaning_pipeline", Mock(return_value=pipeline))
    monkeypatch.setattr(
        "pandrator.web.providers.provider_settings.build_llm_settings",
        Mock(return_value=(SimpleNamespace(), "synthetic")),
    )
    with execution_actor_scope(None):
        result = clean_source(
            _context(f),
            _payload(target, source, settings={"agentic": True, "phase_names": ["metadata"]}),
            Mock(),
            threading.Event(),
        )
    with f.case.database.snapshot_session() as unit:
        artifact = unit.get_one(m.Artifact, result["artifact_id"])
        assert "report" not in artifact.metadata_json
        assert "left_out_counts" in artifact.metadata_json
    report = result["report"]
    encoded = json.dumps(report)
    assert "PRIVATE BOOK TEXT" not in encoded
    assert report["pipeline"]["llm_usage"]["prompt_tokens"] == 10
    assert report["pipeline"]["operation_count"] == 1
    assert report["pipeline"]["phases"][0]["operation_types"] == ["delete"]
    assert report["pipeline"]["phases"][0]["warnings"] == ["Stopped early."]
    assert "audit_files" in report["pipeline"]
