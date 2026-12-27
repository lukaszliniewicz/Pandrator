"""Import LiteLLM without surprises: nothing is fetched and no file is read for it.

LiteLLM reads any `.env` in the folders above it, and a key found there would
enter Pandrator's environment. It also downloads its price list on each start.

On Windows it could not be imported without an internet connection: it ships the word lists that tiktoken counts tokens with. In its Windows
package they have CRLF line ends (LiteLLM issue 41855, fixed from 1.116.0 on),
so their checksum is wrong: tiktoken deletes them on the first import and
downloads them again, and without a connection the import fails.
"""

from __future__ import annotations

import logging
import os
import sys
from importlib.util import find_spec
from pathlib import Path
from uuid import uuid4


def _word_lists() -> list[Path]:
    spec = find_spec("litellm")
    return [
        path
        for location in (spec.submodule_search_locations or () if spec else ())
        for path in (Path(location) / "litellm_core_utils" / "tokenizers").iterdir()
        # tiktoken names its lists by the SHA-1 of their address.
        if len(path.name) == 40
    ]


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


def prepare_litellm_import() -> None:
    """Call this before each import of LiteLLM."""
    os.environ.setdefault("LITELLM_MODE", "PRODUCTION")
    os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    restore_litellm_word_lists()


def restore_litellm_word_lists() -> None:
    """Undo the changed line ends; call this before importing LiteLLM.

    A list that cannot be written is left to tiktoken, which downloads it.
    """
    if "litellm" in sys.modules:
        return
    try:
        lists = _word_lists()
    except (OSError, ValueError) as error:
        logging.warning("LiteLLM's word lists were not found: %s", error)
        return
    for path in lists:
        try:
            _restore_line_ends(path)
        except OSError as error:
            logging.warning("LiteLLM's word list %s could not be repaired: %s", path.name, error)
