"""Reading book files that Pandrator handles outside its native parsers."""

from __future__ import annotations

import re
import subprocess
import threading
from pathlib import Path
from typing import Any

from .cancellable_process import ProcessCancelled, run_cancellable

CALIBRE_URL = "https://calibre-ebook.com"
CONVERSION_TIMEOUT_SECONDS = 1800.0
_PATH_TOKEN = re.compile(r"(?:[A-Za-z]:[\\/]|[/\\~])[^\s'\"]+")


def extract_text_from_epub_with_left_out(
    epub_path: str, remove_footnotes: bool = False, filter_citations: bool = True, *,
    epub_table_mode: str = "headers", epub_image_mode: str = "descriptions",
) -> tuple[str, list]:
    """Extract EPUB text together with the list of passages left out."""
    from .source_cleaning.deterministic import extract_epub_with_diagnostics

    result = extract_epub_with_diagnostics(
        epub_path,
        remove_footnotes=remove_footnotes,
        filter_citations=filter_citations,
        epub_table_mode=epub_table_mode,
        epub_image_mode=epub_image_mode,
    )
    return result.require_text(), list(result.left_out)


def _converter_detail(text: str | None) -> str:
    """The end of the converter's own message, without folders of this computer."""
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    detail = " ".join(lines[-3:])
    detail = _PATH_TOKEN.sub("", detail)
    detail = " ".join(detail.split())
    return detail[:300]


def convert_doc_to_text(
    doc_path: str,
    output_txt_path: str,
    *,
    cancel_event: threading.Event | Any | None = None,
    timeout: float = CONVERSION_TIMEOUT_SECONDS,
) -> str | None:
    """Convert a DOCX or MOBI file with Calibre's ebook-convert.

    Returns None on success, or a sentence for the person explaining what went
    wrong and what to do. Cancellation raises InterruptedError.
    """
    name = Path(doc_path).name
    try:
        run_cancellable(
            ["ebook-convert", doc_path, output_txt_path],
            cancel_event=cancel_event,
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except ProcessCancelled:
        raise InterruptedError("Reading the file was canceled.") from None
    except FileNotFoundError:
        return (
            "Pandrator needs Calibre to read DOCX and MOBI files. "
            f"Install it from {CALIBRE_URL} and try again."
        )
    except subprocess.TimeoutExpired:
        return (
            f"Calibre took more than 30 minutes to read {name}. "
            "Try again with a smaller file."
        )
    except subprocess.CalledProcessError as error:
        detail = _converter_detail(error.stderr or error.stdout)
        if detail:
            return (
                f"Calibre could not read {name}: {detail} "
                f"Check the file, or update Calibre from {CALIBRE_URL} and try again."
            )
        return f"Calibre could not read {name}. Check the file and try again."
    return None
