"""Let LiteLLM be imported on Windows without an internet connection.

LiteLLM ships the word lists that tiktoken counts tokens with. In its Windows
package they have CRLF line ends (LiteLLM issue 41855, fixed from 1.116.0 on),
so their checksum is wrong: tiktoken deletes them on the first import and
downloads them again, and without a connection the import fails.
"""

from __future__ import annotations

import logging
import os
from functools import cache
from importlib.util import find_spec
from pathlib import Path
from uuid import uuid4


def _word_list_directory() -> Path | None:
    spec = find_spec("litellm")
    for location in (spec.submodule_search_locations or ()) if spec else ():
        directory = Path(location) / "litellm_core_utils" / "tokenizers"
        if directory.is_dir():
            return directory
    return None


def _restore_line_ends(path: Path) -> None:
    with path.open("rb") as handle:
        if b"\r\n" not in handle.read(4096):
            return
    temporary = path.with_name(f"{path.name}.{uuid4().hex}.tmp")
    try:
        temporary.write_bytes(path.read_bytes().replace(b"\r\n", b"\n"))
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


@cache
def restore_litellm_word_lists() -> None:
    """Undo the changed line ends; call this before importing LiteLLM.

    A list that cannot be written is left to tiktoken, which downloads it.
    """
    try:
        directory = _word_list_directory()
        # tiktoken names its lists by the SHA-1 of their address.
        lists = [path for path in directory.iterdir() if len(path.name) == 40] if directory else []
        for path in lists:
            _restore_line_ends(path)
    except (OSError, ValueError) as error:
        logging.warning("LiteLLM's word lists could not be repaired: %s", error)
