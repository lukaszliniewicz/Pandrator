import importlib.util
import random
from difflib import SequenceMatcher
from pathlib import Path

import pytest

SOURCE = Path(__file__).parents[1] / "packaging" / "cdifflib" / "cdifflib.py"


def _stand_in():
    spec = importlib.util.spec_from_file_location("pandrator_cdifflib_stand_in", SOURCE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.CSequenceMatcher


def _pairs():
    words = "the a of price is twenty one five dollars doctor st street in".split()
    generator = random.Random(1)
    for length in (0, 1, 3, 12, 60, 250):
        for _ in range(4):
            first = [generator.choice(words) for _ in range(length)]
            second = [word for word in first if generator.random() > 0.2]
            second += [generator.choice(words) for _ in range(generator.randrange(4))]
            yield first, second


def _results(matcher, first, second):
    # The arguments nemo_text_processing passes.
    instance = matcher(None, first, second, autojunk=False)
    return (
        [tuple(block) for block in instance.get_matching_blocks()],
        instance.get_opcodes(),
        instance.ratio(),
    )


def test_stand_in_answers_like_difflib():
    matcher = _stand_in()
    for first, second in _pairs():
        assert _results(matcher, first, second) == _results(SequenceMatcher, first, second)


def test_stand_in_answers_like_the_c_library_where_installed():
    compiled = pytest.importorskip("cdifflib")
    matcher = _stand_in()
    for first, second in _pairs():
        assert _results(matcher, first, second) == _results(
            compiled.CSequenceMatcher, first, second
        )
