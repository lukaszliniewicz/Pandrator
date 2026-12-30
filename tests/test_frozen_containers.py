"""Read-only catalogue containers refuse changes and copy back to plain values."""

import copy
import hashlib
import json
import pickle

import pytest

from pandrator.logic.frozen import (
    FrozenDict,
    FrozenList,
    SharingMemo,
    copy_sharing_frozen,
    freeze,
    frozen_digest,
)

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


def _settings_over_a_frozen_record():
    """A settings record that carries frozen catalogue values, and aliases one."""
    record = frozen_record()
    aliased = {"values": ["shared"]}
    value = {
        "service": "fixture",
        "provider_configs": [
            {"id": "fixture", "model_catalog": record["rows"], "api_base": "http://fixture"}
        ],
        "voice_metadata": record["nested"],
        "left": aliased,
        "right": aliased,
        "settings": {"nested": aliased},
    }
    return value, record, aliased


def test_sharing_copy_owns_the_plain_part_and_shares_the_frozen_one():
    value, record, aliased = _settings_over_a_frozen_record()

    copied = copy_sharing_frozen(value)

    assert copied == value == copy.deepcopy(value)
    # Every plain container is a new object, at every depth.
    assert type(copied) is dict
    assert type(copied["provider_configs"]) is list
    assert copied["provider_configs"][0] is not value["provider_configs"][0]
    assert type(copied["provider_configs"][0]) is dict
    assert type(copied["settings"]) is dict
    assert type(copied["settings"]["nested"]) is dict
    assert type(copied["settings"]["nested"]["values"]) is list
    # Every frozen value is the same object.
    assert copied["provider_configs"][0]["model_catalog"] is record["rows"]
    assert copied["voice_metadata"] is record["nested"]
    # Aliasing inside the plain part is kept: one copy, reachable twice.
    assert (
        copied["left"] is copied["right"] is copied["settings"]["nested"]
        and copied["left"] is not aliased
    )
    # A copy without the sharing memo still thaws at every level.
    thawed = copy.deepcopy(value)
    assert type(thawed["provider_configs"][0]["model_catalog"]) is list
    assert type(thawed["provider_configs"][0]["model_catalog"][0]) is dict
    assert type(thawed["voice_metadata"]) is dict
    assert type(thawed["voice_metadata"]["values"]) is list


def test_a_write_into_a_shared_frozen_value_raises_the_read_only_error():
    value, _record, _aliased = _settings_over_a_frozen_record()
    copied = copy_sharing_frozen(value)

    with pytest.raises(TypeError, match=READ_ONLY):
        copied["voice_metadata"]["values"].append("changed")
    with pytest.raises(TypeError, match=READ_ONLY):
        copied["provider_configs"][0]["model_catalog"].append("changed")
    with pytest.raises(TypeError, match=READ_ONLY):
        copied["provider_configs"][0]["model_catalog"][0]["labels"].append("changed")


def test_a_sharing_memo_is_a_deepcopy_memo_for_plain_values_only():
    value, record, _aliased = _settings_over_a_frozen_record()

    copied = copy.deepcopy(value, SharingMemo())

    assert copied == value
    assert copied["voice_metadata"] is record["nested"]
    assert type(copied["provider_configs"][0]) is dict


def _count_json_dumps(monkeypatch):
    calls: list[object] = []
    original = json.dumps

    def counted(value, *args, **kwargs):
        calls.append(value)
        return original(value, *args, **kwargs)

    monkeypatch.setattr(json, "dumps", counted)
    return calls


def test_frozen_digest_is_the_sorted_json_hash_of_the_plain_copy(monkeypatch):
    record = frozen_record()
    expected = hashlib.sha256(
        json.dumps(PLAIN_RECORD, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()

    assert frozen_digest(record) == expected
    assert (
        frozen_digest(record["rows"])
        == hashlib.sha256(
            json.dumps(PLAIN_RECORD["rows"], sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()
    )
    assert frozen_digest(freeze({"other": ["value"]})) != expected


def test_frozen_digest_is_computed_once_per_value(monkeypatch):
    record = frozen_record()
    calls = _count_json_dumps(monkeypatch)

    first = frozen_digest(record)
    assert calls == [record]
    assert frozen_digest(record) == first
    assert calls == [record]

    # Another value is digested on its own, not served from a global memo.
    other = freeze({"other": "value"})
    assert frozen_digest(other) != first
    assert len(calls) == 2
