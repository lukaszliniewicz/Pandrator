"""A plan names every service that will get the text, and asks before it is sent."""

from __future__ import annotations

from pathlib import Path

import pytest

from pandrator.web.artifacts.artifacts import ArtifactService
from pandrator.web.db.models import (
    OutcomePlan,
    Provider,
    ProviderModel,
    SessionRecord,
    SessionSetting,
)
from pandrator.web.workflow import plan_disclosures


@pytest.fixture
def planning():
    from tests.test_web_workflow_plans import WorkflowExecutionPlanTests

    case = WorkflowExecutionPlanTests("test_explicit_reuse_argument_names_the_reuse")
    case.setUp()
    try:
        yield case
    finally:
        case.tearDown()


def _save(planning, session_id, section, **values):
    with planning.extension["database"].session() as session:
        row = session.get(SessionSetting, (session_id, section))
        if row is None:
            session.add(SessionSetting(session_id=session_id, section=section, value_json=values))
        else:
            row.value_json = {**row.value_json, **values}


def _language_model(
    planning, session_id, *, base_url, key="openai", model="house-model", label="My own server"
):
    """Make one language model available and return the name a setting knows it by."""
    from pandrator.web.ownership.settings_identity import settings_workspace_id

    with planning.extension["database"].session() as session:
        provider = Provider(
            kind="llm",
            provider_key=key,
            label=label,
            enabled=True,
            base_url=base_url,
            options_json={"is_custom": True},
            workspace_id=settings_workspace_id(session, session_id=session_id),
        )
        session.add(provider)
        session.flush()
        session.add(
            ProviderModel(provider_id=provider.id, model_id=model, is_active=True, is_default=True)
        )
        return f"custom:{provider.id}/{model}"


def _outcome(planning, session_id, **transformations):
    with planning.extension["database"].session() as session:
        row = session.get(OutcomePlan, session_id)
        value = dict(row.value_json) if row else {}
        value["transformations"] = {**value.get("transformations", {}), **transformations}
        value.setdefault("inputs", {"translation": "source", "generation": "source"})
        if "translate" in transformations:
            value["inputs"] = {"translation": "source", "generation": "translation"}
        if row is None:
            session.add(OutcomePlan(session_id=session_id, value_json=value))
        else:
            row.value_json = value


def _by_section(plan):
    return {item["section"]: item for item in plan["selected_providers"]}


def test_cleaning_with_a_language_model_is_named_and_confirmed_in_a_narration_plan(planning):
    session_id, _artifact, _asset = planning._ready_session()
    _save(planning, session_id, "source_cleaning", agentic=True)

    plan = planning._plan(session_id)

    assert "source_cleaning" in _by_section(plan)
    assert "external_provider" in plan["required_confirmations"]
    assert "document_or_subtitle_text" in plan["data_categories"]
    assert "service:llm" in plan["resource_locks"]


def test_a_step_that_does_not_run_is_not_named(planning):
    session_id, _artifact, _asset = planning._ready_session()

    plan = planning._plan(session_id)

    assert "source_cleaning" not in _by_section(plan)
    assert "service:llm" not in plan["resource_locks"]


def test_a_model_on_this_computer_needs_no_confirmation(planning):
    session_id, _artifact, _asset = planning._ready_session()
    model = _language_model(planning, session_id, base_url="http://127.0.0.1:11434/v1")

    plan = planning._plan(
        session_id,
        target_stage="clean_source",
        overrides={"source_cleaning": {"agentic": True, "model_name": model}},
    )

    named = _by_section(plan)["source_cleaning"]
    assert named["base_url"] == "http://127.0.0.1:11434/v1"
    assert "house-model" in named["model"]
    assert plan["external_services"] == []
    assert "external_provider" not in plan["required_confirmations"]


def test_the_same_model_elsewhere_does(planning):
    session_id, _artifact, _asset = planning._ready_session()
    model = _language_model(planning, session_id, base_url="https://models.example.com/v1")

    plan = planning._plan(
        session_id,
        target_stage="clean_source",
        overrides={"source_cleaning": {"agentic": True, "model_name": model}},
    )

    assert [item["base_url"] for item in plan["external_services"]] == [
        "https://models.example.com/v1"
    ]
    assert "external_provider" in plan["required_confirmations"]


@pytest.mark.parametrize("override", [{"service": "openai"}, {"tts": {"service": "openai"}}])
def test_a_speech_service_chosen_for_one_run_is_the_one_named(planning, override):
    session_id, _artifact, _asset = planning._ready_session()
    # The address of another service, left in the project's settings.
    _save(planning, session_id, "tts", xtts_base_url="http://127.0.0.1:8020")

    plan = planning._plan(session_id, overrides=override)

    speech = _by_section(plan)["tts"]
    assert speech["provider"] == "openai"
    assert "127.0.0.1" not in str(speech["base_url"])
    assert "external_provider" in plan["required_confirmations"]


@pytest.mark.parametrize(
    ("correct", "translate"), [("correct", "translate"), ("correction", "translation")]
)
def test_a_translation_in_the_saved_outcome_is_planned_under_either_name(
    planning, correct, translate
):
    session_id, _artifact, _asset = planning._ready_session(workflow_kind="voiceover", suffix="srt")
    with planning.extension["database"].session() as session:
        record = session.get(SessionRecord, session_id)
        record.source_language, record.target_language = "en", "pl"
        outcome = session.get(OutcomePlan, session_id)
        value = dict(outcome.value_json) if outcome else {}
        value["transformations"] = {
            **{name: False for name in ("correct", "translate")},
            correct: True,
            translate: True,
            "generate_audio": True,
        }
        value["inputs"] = {"translation": "source", "generation": "source"}
        if outcome is None:
            session.add(OutcomePlan(session_id=session_id, value_json=value))
        else:
            outcome.value_json = value

    plan = planning._plan(session_id)

    stages = [step["stage"] for step in plan["ordered_steps"]]
    assert "correct" in stages and "translate" in stages
    assert {"correction", "translation", "tts"} <= set(_by_section(plan))
    assert "service:llm" in plan["resource_locks"]


def test_deepl_is_named_without_a_language_model(planning):
    named = plan_disclosures.step_services(
        planning.extension["database"],
        planning.extension["paths"],
        {"translate": {"backend": "deepl", "model_name": "ignored"}},
        session_id="any",
    )

    assert named == [
        {"section": "translation", "provider": "deepl", "model": None, "base_url": None}
    ]
    assert plan_disclosures.is_external(named[0])


@pytest.mark.parametrize("provider", ["xtts", "external-provider"])
@pytest.mark.parametrize(
    ("address", "external"),
    [
        ("https://8.8.8.8", True),
        ("https://[2001:4860:4860::8888]", True),
        ("http://127.0.0.1:8020", False),
        ("http://[::1]:8020", False),
        ("http://192.168.1.10:8020", False),
        ("http://localhost:8020", False),
        ("http://host.docker.internal:8020", False),
        ("https://remote.example", True),
    ],
)
def test_the_address_decides_what_leaves_this_network(provider, address, external):
    service = {"provider": provider, "base_url": address}

    assert plan_disclosures.is_external(service) is external


def test_without_an_address_the_name_decides():
    assert not plan_disclosures.is_external({"provider": "xtts"})
    assert plan_disclosures.is_external({"provider": "external"})


def test_a_broken_address_is_not_taken_for_a_local_one():
    with pytest.raises(ValueError, match="Invalid IPv6 URL"):
        plan_disclosures.is_external({"provider": "xtts", "base_url": "https://["})


def test_a_service_with_a_broken_address_is_named_without_it():
    service = plan_disclosures._service("translation", "Ours", "m", "http://[::1/v1", "openai")
    assert service == {
        "section": "translation",
        "provider": "Ours",
        "model": "m",
        "base_url": None,
        "kind": "openai",
        "classification": "unknown",
    }
    assert plan_disclosures.is_external(service)
    # Nor is one that usually runs here taken for local; no address at all says it is.
    speech = {"provider": "xtts", "model": None}
    for address, external in (("http://[::1/v1", True), ("http://h:port", True), ("", False)):
        named = plan_disclosures._service("tts", *speech.values(), address)
        assert plan_disclosures.is_external(named) is external


def test_a_run_that_names_deepl_is_named_as_deepl(planning):
    # Saved settings say a language model, this run says DeepL: execution takes DeepL.
    named = plan_disclosures.step_services(
        planning.extension["database"],
        planning.extension["paths"],
        {"translate": {"backend": "llm", "translation_backend": "deepl"}},
        session_id="any",
    )

    assert [item["provider"] for item in named] == ["deepl"]


def test_a_connection_called_local_is_judged_by_what_it_is(planning):
    session_id, _artifact, _asset = planning._ready_session()
    model = _language_model(planning, session_id, base_url="", key="gemini")
    with planning.extension["database"].session() as session:
        session.query(Provider).filter(Provider.label == "My own server").update({"label": "local"})

    plan = planning._plan(
        session_id,
        target_stage="clean_source",
        overrides={"source_cleaning": {"agentic": True, "model_name": model}},
    )

    assert _by_section(plan)["source_cleaning"]["provider"] == "local"
    assert "external_provider" in plan["required_confirmations"]


@pytest.mark.parametrize("flag", ["llm_tts_optimization", "llm_tts_document_optimization"])
@pytest.mark.parametrize("chosen", [True, False])
def test_the_saved_outcome_decides_about_optimisation_as_the_run_does(planning, flag, chosen):
    session_id, _artifact, _asset = planning._ready_session()
    _language_model(planning, session_id, base_url="https://models.example.com/v1")
    _save(planning, session_id, "text", **{flag: not chosen})
    # Saved as the pages save it, which also says which steps belong to the project.
    outcomes = planning.extension["services"].outcome_plans
    current = outcomes.get(session_id)
    current["value"]["transformations"].update(
        {"llm_tts_optimization": False, "llm_tts_document_optimization": False, flag: chosen}
    )
    outcomes.update(session_id, current["revision"], current["value"])

    plan = planning._plan(session_id)

    assert ("text" in _by_section(plan)) is chosen
    assert ("external_provider" in plan["required_confirmations"]) is chosen
    assert ("document_or_subtitle_text" in plan["data_categories"]) is chosen
    assert ("service:llm" in plan["resource_locks"]) is chosen


@pytest.mark.parametrize(("reuse", "held"), [([], True), (["translate"], False)])
def test_the_model_is_held_unless_the_translation_is_surely_reused(planning, reuse, held):
    session_id, upload, _asset = planning._ready_session(
        workflow_kind="voiceover",
        suffix="srt",
        included_stages=["translate", "generate_audio"],
    )
    with planning.extension["database"].session() as session:
        record = session.get(SessionRecord, session_id)
        record.source_language, record.target_language = "en", "pl"
    _save(planning, session_id, "tts", service="XTTS")
    _outcome(planning, session_id, translate=True, generate_audio=True)
    path = Path(planning.temporary.name) / "translation.srt"
    path.write_text("1\n00:00:00,000 --> 00:00:01,000\nCzesc\n", encoding="utf-8")
    ArtifactService(planning.extension["database"], planning.extension["paths"]).register(
        path,
        kind="srt",
        role="translation",
        session_id=session_id,
        parent_ids=[upload],
        metadata={"language": "pl"},
    )

    resolved = planning.extension["services"].workflows.resolve_stage(
        session_id, "generate_audio", {"reuse_stages": reuse} if reuse else {}
    )

    assert ("service:llm" in resolved.resource_keys) is held


def _translated_voiceover(planning):
    """A voiceover of subtitles that will be translated first."""
    session_id, _upload, _asset = planning._ready_session(
        workflow_kind="voiceover",
        suffix="srt",
        included_stages=["translate", "generate_audio"],
    )
    with planning.extension["database"].session() as session:
        record = session.get(SessionRecord, session_id)
        record.source_language, record.target_language = "en", "pl"
    _save(planning, session_id, "tts", service="XTTS")
    _outcome(planning, session_id, translate=True, generate_audio=True)
    return session_id


def test_web_research_is_named_with_the_model_that_does_it(planning):
    session_id = _translated_voiceover(planning)
    here = _language_model(planning, session_id, base_url="http://127.0.0.1:11434/v1")
    away = _language_model(
        planning,
        session_id,
        base_url="https://research.example.com/v1",
        model="researcher",
        label="Research",
    )
    choices = {"model_name": here, "web_research_model_name": away}

    def plan(**more):
        return planning._plan(
            session_id, target_stage="translate", overrides={"translation": {**choices, **more}}
        )

    quiet = plan()
    assert "web_research" not in _by_section(quiet)
    assert quiet["external_services"] == []

    named = plan(web_research_enabled=True)
    research = [item for item in named["selected_providers"] if item["section"] == "web_research"]
    assert [item["base_url"] for item in research] == [
        "https://s.jina.ai/",
        "https://research.example.com/v1",
    ]
    assert "external_provider" in named["required_confirmations"]
    assert "web_search_terms" in named["data_categories"]


def test_a_direct_narration_plan_names_the_translation_it_runs(planning):
    session_id = _translated_voiceover(planning)
    _language_model(planning, session_id, base_url="https://models.example.com/v1")

    plan = planning._plan(session_id, target_stage="generate_audio", continuation=False)

    assert "translate" in {step["stage"] for step in plan["ordered_steps"]}
    assert "translation" in _by_section(plan)
    assert "external_provider" in plan["required_confirmations"]
