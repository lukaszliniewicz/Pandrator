import json

import pytest

from pandrator.logic.ffprobe_answer import read_ffprobe_json

ANSWER = json.dumps({"streams": [{"index": 0}], "format": {"duration": "3.0"}}, indent=4)


def test_an_answer_without_its_last_brace_is_read():
    cut_short = ANSWER.removesuffix("\n}")
    assert cut_short.endswith("    }")
    assert read_ffprobe_json(cut_short) == json.loads(ANSWER)
    assert read_ffprobe_json(cut_short.replace("\n", "\r\n").encode()) == json.loads(ANSWER)
    assert read_ffprobe_json(ANSWER + "\n") == json.loads(ANSWER)


@pytest.mark.parametrize("answer", ["", ANSWER[:40], "no such file"])
def test_anything_else_stays_an_error(answer):
    with pytest.raises(json.JSONDecodeError):
        read_ffprobe_json(answer)
