"""One finished speech service catalogue is shared per distinct input build."""

import copy
import json
from datetime import date

import pytest

from pandrator.logic import tts_service_catalogue as catalogue
from pandrator.logic.frozen import FrozenDict, FrozenList, freeze

_INPUT_VALUES = {
    "openai_audio_endpoints_json": json.dumps([
        {"name": "Fixture Legacy", "base_url": "http://fixture.invalid", "models": ["m"]},
    ]),
    "provider_configs": [
        {"id": "fixture-provider", "api_base": "http://fixture.invalid", "models": ["m"]},
    ],
    "service_configs": [{"id": "xtts", "api_base": "http://fixture.invalid"}],
}


def count_builds(monkeypatch):
    """Count catalogue builds through the templates every build starts from."""
    calls: list[int] = []
    original = catalogue._default_service_config_templates

    def counted(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(catalogue, "_default_service_config_templates", counted)
    return calls


def holds_frozen(value) -> bool:
    if isinstance(value, (FrozenDict, FrozenList)):
        return True
    if isinstance(value, tuple):
        return any(holds_frozen(item) for item in value)
    return False


def test_two_equal_lookups_build_once_and_share_only_the_heavy_fields(monkeypatch):
    catalogue.clear_service_catalogue_memo()
    builds = count_builds(monkeypatch)
    settings = {"service": "xtts"}

    first = catalogue.get_service_config(settings, "audio_cpp")
    second = catalogue.get_service_config(settings, "audio_cpp")

    assert type(first) is dict and type(second) is dict
    assert first is not second
    assert first == second
    for field in catalogue._SHARED_READ_ONLY_FIELDS:
        if field in first:
            assert isinstance(first[field], (FrozenDict, FrozenList))
            assert first[field] is second[field]
    # Everything else is each caller's own copy.
    assert first["models"] is not second["models"]
    first["models"].append("changed-model")
    assert "changed-model" not in second["models"]
    assert catalogue.get_service_config(settings, "audio_cpp") == second
    assert len(builds) == 1


def test_an_input_change_builds_again_and_an_unread_setting_does_not(monkeypatch):
    catalogue.clear_service_catalogue_memo()
    builds = count_builds(monkeypatch)
    assert catalogue.get_service_config({}, "xtts") is not None
    assert len(builds) == 1

    # A voice never feeds the merge, so it cannot change the built catalogue.
    assert catalogue.get_service_config({"voice": "fixture-voice"}, "xtts") is not None
    assert len(builds) == 1

    for key in catalogue._CATALOGUE_INPUT_KEYS:
        assert catalogue.get_service_config({key: _INPUT_VALUES[key]}, "xtts") is not None
    assert len(builds) == 1 + len(catalogue._CATALOGUE_INPUT_KEYS)


def test_a_different_day_builds_again(monkeypatch):
    class MovingDate(date):
        current = date(2026, 10, 7)

        @classmethod
        def today(cls):
            return cls.current

    monkeypatch.setattr(catalogue, "date", MovingDate)
    catalogue.clear_service_catalogue_memo()
    builds = count_builds(monkeypatch)

    first = catalogue.get_service_config({}, "gemini")
    assert catalogue.get_service_config({}, "gemini") == first
    assert len(builds) == 1

    MovingDate.current = date(2026, 10, 8)

    assert catalogue.get_service_config({}, "gemini") == first
    assert len(builds) == 2


def test_every_service_reads_the_same_record_however_it_is_looked_up():
    catalogue.clear_service_catalogue_memo()
    settings = {}
    listed = {row["id"]: row for row in catalogue.get_service_configs(settings)}
    request_cache: dict = {}

    for service_id, listed_row in listed.items():
        uncached = catalogue.get_service_config(settings, service_id)
        cached = catalogue.get_service_config(settings, service_id, request_cache)
        assert uncached == listed_row
        assert cached == listed_row


def test_the_memo_never_holds_more_than_sixteen_builds():
    catalogue.clear_service_catalogue_memo()

    for index in range(20):
        settings = {"service_configs": [{"id": "xtts", "api_base": f"http://fixture{index}.invalid"}]}
        assert catalogue.get_service_config(settings, "xtts") is not None
        assert len(catalogue._service_catalogue_memo) <= catalogue._SERVICE_CATALOGUE_MEMO_SIZE

    assert len(catalogue._service_catalogue_memo) == catalogue._SERVICE_CATALOGUE_MEMO_SIZE
    assert catalogue._SERVICE_CATALOGUE_MEMO_SIZE == 16


def test_clearing_the_memo_builds_again(monkeypatch):
    catalogue.clear_service_catalogue_memo()
    builds = count_builds(monkeypatch)
    settings = {"service_configs": [{"id": "xtts", "api_base": "http://fixture.invalid"}]}

    assert catalogue.get_service_config(settings, "xtts") is not None
    catalogue.clear_service_catalogue_memo()
    assert catalogue.get_service_config(settings, "xtts") is not None

    assert len(builds) == 2


@pytest.mark.parametrize("field", ["id", "name", "model_catalog"])
def test_a_projection_is_a_plain_dict_over_the_selected_keys(field):
    catalogue.clear_service_catalogue_memo()
    record = catalogue.get_service_config({}, "audio_cpp", {"service": "audio_cpp"})
    projected = catalogue.get_service_config(
        {}, "audio_cpp", {"service": "audio_cpp"}, _fields=frozenset({field})
    )

    assert type(projected) is dict
    assert set(projected) == ({field} & set(record))
    assert projected == {key: record[key] for key in projected}
    if field in catalogue._SHARED_READ_ONLY_FIELDS:
        assert projected[field] is record[field]


def test_a_selected_model_body_is_a_plain_copy_of_the_matching_rows():
    catalogue.clear_service_catalogue_memo()
    record = catalogue.get_service_config({}, "audio_cpp")
    model_id = str(record["default_model"])
    projected = catalogue.get_service_config(
        {},
        "audio_cpp",
        _fields=frozenset({"model_catalog"}),
        _model_catalog_id=model_id,
    )

    assert type(projected["model_catalog"]) is list
    assert projected["model_catalog"]
    row = projected["model_catalog"][0]
    assert type(row) is dict
    assert row["id"] == model_id
    row["nested"] = {"changed": True}
    assert record["model_catalog"][0] is not row


def test_looked_up_records_are_plain_outside_the_four_shared_fields():
    """The point of P-2b: no read-only subclass reaches the application."""
    catalogue.clear_service_catalogue_memo()
    settings = {}
    listed = {row["id"]: row for row in catalogue.get_service_configs(settings)}

    for service_id in listed:
        record = catalogue.get_service_config(settings, service_id)
        assert type(record) is dict, service_id
        for key, value in record.items():
            if key in catalogue._SHARED_READ_ONLY_FIELDS:
                continue
            assert not holds_frozen(value), (service_id, key)

    # The four heavy fields are the shared values of the one build.
    first = catalogue.get_service_config(settings, "audio_cpp")
    second = catalogue.get_service_config(settings, "audio_cpp")
    assert first is not second
    for field in catalogue._SHARED_READ_ONLY_FIELDS:
        assert isinstance(first[field], (FrozenDict, FrozenList))
        assert first[field] is second[field]


def frozen_catalogue_settings():
    """A job's settings whose provider record carries frozen catalogue fields."""
    return {
        "provider_configs": [
            {
                "id": "audio_cpp",
                "api_base": "http://fixture.invalid",
                "model_catalog": freeze(
                    [{"id": "fixture-model", "family": "qwen3_tts", "nested": {"rows": [1]}}]
                ),
                "voice_metadata": freeze(
                    {"fixture-model": {"voice_id": "fixture-voice", "labels": ["a"]}}
                ),
                "expressive_capabilities": freeze(
                    {"fixture-model": {"styles": ["neutral"]}}
                ),
                "voice_catalogues": freeze({"fixture-model": ["fixture-voice"]}),
            }
        ],
        "service_configs": [],
    }


def _frozen_values(settings):
    record = settings["provider_configs"][0]
    return [record[field] for field in catalogue._SHARED_READ_ONLY_FIELDS if field in record]


def _count_dumps_of(monkeypatch, values):
    """Count the JSON dumps whose argument is one of ``values``."""
    dumps: list[object] = []
    original = json.dumps

    def counted(value, *args, **kwargs):
        if any(value is item for item in values):
            dumps.append(value)
        return original(value, *args, **kwargs)

    monkeypatch.setattr(json, "dumps", counted)
    return dumps


def test_frozen_catalogue_inputs_are_dumped_once_and_still_match_the_thawed_records(
    monkeypatch,
):
    catalogue.clear_service_catalogue_memo()
    builds = count_builds(monkeypatch)
    settings = frozen_catalogue_settings()
    frozen = _frozen_values(settings)
    assert len(frozen) == 4
    dumps = _count_dumps_of(monkeypatch, frozen)

    first = catalogue.get_service_config(settings, "audio_cpp")
    second = catalogue.get_service_config(settings, "audio_cpp")

    assert first == second
    assert len(builds) == 1
    # Each frozen value is digested once, however often its key is asked for.
    assert len(dumps) == len(frozen)

    # A plain field of the record is part of the key, so it builds again.
    changed = frozen_catalogue_settings()
    changed["provider_configs"][0]["api_base"] = "http://fixture2.invalid"
    catalogue.get_service_config(changed, "audio_cpp")
    assert len(builds) == 2

    # The same settings thawed give equal records: the key differs, the answer does not.
    thawed = copy.deepcopy(settings)
    assert not holds_frozen(thawed["provider_configs"][0]["voice_metadata"])
    assert catalogue.get_service_config(thawed, "audio_cpp") == first
    assert len(builds) == 3


def count_keyings(monkeypatch):
    """Count the catalogue keys actually hashed, through their one walk."""
    calls: list[int] = []
    original = catalogue._keyable

    def counted(value):
        # The walk recurses through this name; only the top call is a key.
        if isinstance(value, dict) and set(value) == set(catalogue._CATALOGUE_INPUT_KEYS):
            calls.append(1)
        return original(value)

    monkeypatch.setattr(catalogue, "_keyable", counted)
    return calls


def test_a_request_cache_hashes_the_same_catalogue_inputs_once(monkeypatch):
    settings = {"service": "xtts", **copy.deepcopy(_INPUT_VALUES)}
    expected = catalogue._service_config_cache_key(settings)
    keyings = count_keyings(monkeypatch)
    cache: dict = {}

    # A block's own settings share the request's catalogue inputs.
    per_block = [{**settings, "voice": f"voice-{index}"} for index in range(5)]
    keys = [catalogue._service_config_cache_key(item, cache) for item in per_block]

    assert keys == [expected] * 5
    assert len(keyings) == 1
    # Without a request cache every call hashes, as before.
    catalogue._service_config_cache_key(settings)
    catalogue._service_config_cache_key(settings)
    assert len(keyings) == 3


def test_equal_inputs_that_are_other_objects_are_hashed_again_and_agree(monkeypatch):
    settings = {"service": "xtts", **copy.deepcopy(_INPUT_VALUES)}
    keyings = count_keyings(monkeypatch)
    cache: dict = {}

    first = catalogue._service_config_cache_key(settings, cache)
    equal = catalogue._service_config_cache_key(copy.deepcopy(settings), cache)
    changed = copy.deepcopy(settings)
    changed["provider_configs"][0]["api_base"] = "http://fixture2.invalid"
    other = catalogue._service_config_cache_key(changed, cache)

    assert equal == first
    assert other != first
    assert len(keyings) == 3


def test_the_request_memo_keeps_the_eight_newest_inputs(monkeypatch):
    variants = []
    for index in range(10):
        values = copy.deepcopy(_INPUT_VALUES)
        values["provider_configs"][0]["api_base"] = f"http://fixture{index}.invalid"
        variants.append(values)
    cache: dict = {}
    for values in variants:
        catalogue._service_config_cache_key(values, cache)
    remembered = cache[catalogue._INPUTS_KEY_MEMO]
    assert len(remembered) == catalogue._INPUTS_KEY_MEMO_SIZE == 8
    # Newest first, holding the inputs themselves so no id is reused.
    assert remembered[0][0][1] is variants[-1]["provider_configs"]

    keyings = count_keyings(monkeypatch)
    catalogue._service_config_cache_key(variants[-1], cache)
    catalogue._service_config_cache_key(variants[2], cache)
    assert len(keyings) == 0
    catalogue._service_config_cache_key(variants[0], cache)
    assert len(keyings) == 1
