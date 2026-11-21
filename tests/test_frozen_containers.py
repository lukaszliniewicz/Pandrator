"""Read-only catalogue containers refuse changes and copy back to plain values."""

import copy
import json
import pickle

import pytest

from pandrator.logic.frozen import FrozenDict, FrozenList, freeze

READ_ONLY = "read-only"

PLAIN_RECORD = {
    "id": "audio_cpp",
    "nested": {"values": ["first", "second"]},
    "rows": [{"id": "a", "labels": ["one"]}],
    "tuple": ("kept", {"not": "frozen"}),
    "number": 2.5,
    "flag": True,
    "missing": None,
}

_DICT_MUTATIONS = {
    "__setitem__": lambda record: record.__setitem__("key", 1),
    "__delitem__": lambda record: record.__delitem__("key"),
    "clear": lambda record: record.clear(),
    "pop": lambda record: record.pop("key"),
    "popitem": lambda record: record.popitem(),
    "setdefault": lambda record: record.setdefault("missing", 1),
    "update": lambda record: record.update({"key": 1}),
    "__ior__": lambda record: record.__ior__({"key": 1}),
}

_LIST_MUTATIONS = {
    "__setitem__": lambda record: record.__setitem__(0, "changed"),
    "__delitem__": lambda record: record.__delitem__(0),
    "append": lambda record: record.append("changed"),
    "extend": lambda record: record.extend(["changed"]),
    "insert": lambda record: record.insert(0, "changed"),
    "remove": lambda record: record.remove("first"),
    "pop": lambda record: record.pop(),
    "clear": lambda record: record.clear(),
    "sort": lambda record: record.sort(),
    "reverse": lambda record: record.reverse(),
    "__iadd__": lambda record: record.__iadd__(["changed"]),
    "__imul__": lambda record: record.__imul__(2),
}


def frozen_record():
    return freeze(copy.deepcopy(PLAIN_RECORD))


@pytest.mark.parametrize("name", sorted(_DICT_MUTATIONS))
def test_every_blocked_dict_method_raises(name):
    record = frozen_record()
    with pytest.raises(TypeError, match=READ_ONLY):
        _DICT_MUTATIONS[name](record)
    assert record == PLAIN_RECORD


@pytest.mark.parametrize("name", sorted(_LIST_MUTATIONS))
def test_every_blocked_list_method_raises(name):
    values = frozen_record()["nested"]["values"]
    with pytest.raises(TypeError, match=READ_ONLY):
        _LIST_MUTATIONS[name](values)
    assert list(values) == ["first", "second"]


def test_nested_lists_and_dicts_are_frozen_at_every_level():
    record = frozen_record()
    assert isinstance(record, FrozenDict)
    assert isinstance(record["nested"], FrozenDict)
    assert isinstance(record["nested"]["values"], FrozenList)
    assert isinstance(record["rows"], FrozenList)
    assert isinstance(record["rows"][0], FrozenDict)
    assert isinstance(record["rows"][0]["labels"], FrozenList)
    # Tuples and scalars are kept exactly as they were.
    assert type(record["tuple"]) is tuple
    assert record["number"] == 2.5
    assert record["flag"] is True
    assert record["missing"] is None


def test_freeze_returns_an_already_frozen_value_unchanged():
    record = frozen_record()
    assert freeze(record) is record
    assert freeze(record["nested"]) is record["nested"]


def test_deep_copy_is_plain_equal_and_independent():
    record = frozen_record()
    copied = copy.deepcopy(record)
    assert type(copied) is dict
    assert type(copied["nested"]) is dict
    assert type(copied["nested"]["values"]) is list
    assert type(copied["rows"]) is list
    assert type(copied["rows"][0]) is dict
    assert type(copied["rows"][0]["labels"]) is list
    assert copied == record == PLAIN_RECORD
    copied["nested"]["values"].append("changed")
    copied["rows"][0]["labels"].append("changed")
    assert list(record["nested"]["values"]) == ["first", "second"]
    assert list(record["rows"][0]["labels"]) == ["one"]


def test_shallow_copy_is_a_plain_container_over_the_shared_values():
    record = frozen_record()
    shallow = copy.copy(record)
    assert type(shallow) is dict
    assert type(copy.copy(record["nested"]["values"])) is list
    assert shallow["nested"] is record["nested"]
    shallow["added"] = 1
    assert "added" not in record


def test_pickle_round_trip_returns_plain_containers():
    record = frozen_record()
    restored = pickle.loads(pickle.dumps(record))
    assert type(restored) is dict
    assert type(restored["nested"]) is dict
    assert type(restored["nested"]["values"]) is list
    assert type(restored["rows"][0]) is dict
    assert restored == record
    restored["nested"]["values"].append("changed")
    assert list(record["nested"]["values"]) == ["first", "second"]


def test_frozen_values_work_as_ordinary_dicts_and_lists():
    record = frozen_record()
    assert isinstance(record, dict)
    assert isinstance(record["nested"]["values"], list)
    assert json.dumps(record, sort_keys=True) == json.dumps(PLAIN_RECORD, sort_keys=True)
    assert dict(record) == PLAIN_RECORD
    assert {**record} == PLAIN_RECORD
    assert record == PLAIN_RECORD
    assert PLAIN_RECORD == record
    assert record.get("id") == "audio_cpp"
    assert list(record) == list(PLAIN_RECORD)
    assert record["rows"][0]["id"] == "a"
    assert [row["id"] for row in record["rows"]] == ["a"]
    assert "first" in record["nested"]["values"]
    assert len(record["nested"]["values"]) == 2
