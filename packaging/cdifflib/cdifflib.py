"""Pure Python stand-in for ``cdifflib``.

``nemo_text_processing`` 1.2.0 declares ``cdifflib``, which publishes no Linux
wheel, so a first install needed a C compiler. It imports only
``CSequenceMatcher`` (in ``text_normalization/utils_audio_based.py``), which
is ``difflib.SequenceMatcher`` with one step written in C. Pandrator does not
call that code, so the standard library's speed is enough here.
"""

from __future__ import annotations

from difflib import SequenceMatcher

__all__ = ["CSequenceMatcher", "__version__"]

__version__ = "1.2.9"


class CSequenceMatcher(SequenceMatcher):
    """``difflib.SequenceMatcher`` under the name nemo_text_processing imports."""
