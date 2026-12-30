"""Shared audio identity work stays cheap on a cast plan with retained pins.

Before the change every cast span rebuilt and deep-copied the whole TTS service catalogue
(``apply_resolved_binding`` called ``resolve_capabilities`` without the
request's cache) and re-proved its retained pin against the database
(``validate_retained_cast_resolution``).  Measured on the unchanged code with the
12-segment plan below, ``plan_audio_identities`` made 11 catalogue builds
(``_default_service_config_templates``) and 271 statements for 12 segments
against 139 for 6, so statements grew by 132 for 6 more segments.  After the
change the same pass makes 1 build and 75 statements against 63 for 6.  No
wall-clock assertions: the tests count builds and statements.

The pass also repeated language and controls work per segment.  Measured with
``_count_work`` on the code before a pass remembered language support and read
the controls in place, the identity pass over 12 segments made 14
``package_metadata`` calls, 14 language-support lookups that reach
``_selected_endpoint`` and 12 deep copies of a controls mapping (7, 7 and 6 for
6 segments).  The cast freeze over the same 12 segments made 12, 12 and 25 (49
when carrying a snapshot).  Now the identity pass makes 1, 1 and 0 for 6 and
for 12 segments, and the fresh freeze makes 1, 1 and 2; a carried freeze still
stores one copy of the controls per segment and keeps the deep copies it needs.
``character_validations`` counts ``_character_model`` calls, one per character
entry: the reference pass (no memos, controls copied) validates the fixture's
three characters 14 times over 12 segments (42 calls), and the identity pass
validates them once (3 calls), also for 6.

Listing a page of segments paid for the whole plan.  Measured on the unchanged
code through ``services.generation.list_segments`` on the 12-segment plan, with
statements, ``build_render_parts`` calls and segments the cast freeze visited:
(a) ``limit=1, fields=["id"]`` made 70, 13 and 12; (b) ``limit=1`` made 74, 13
and 12; (c) the default page of all 12 made 100, 24 and 12.  The identity pass
ran for every listing and froze the cast over every segment.  Now (a) makes 24,
0 and 0 (no identity pass), (b) makes 46, 2 and 1, and (c) is unchanged at 100,
24 and 12.
"""

from __future__ import annotations

import builtins
import copy
from collections.abc import Callable, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy import event, update

from pandrator.logic import (
    audio_cpp_catalogue,
    speech_performance,
    tts_language_preflight,
    tts_service_catalogue,
)
from pandrator.web.access.contracts import AccessDenied
from pandrator.web.accounts.execution_actor import execution_actor_scope
from pandrator.web.cast import generation_cast_runtime as cast_runtime
from pandrator.web.cast import generation_controls, generation_rendering, plan_blocks, speech_inputs
from pandrator.web.db import models as m
from pandrator.web.plans import (
    generation_audio_identity,
    generation_performance_snapshot,
    performance_entries,
    performance_plans,
)
from pandrator.web.plans.generation_audio_identity import (
    IDENTITY_KEY,
    AudioIdentityContext,
    plan_audio_identities,
)
from pandrator.web.plans.generation_performance_snapshot import (
    freeze_generation_performance_snapshot,
    frozen_semantic_contexts,
    performance_runtime_settings,
    segment_performance_settings,
)
from pandrator.web.plans.performance_validity import REVIEW_MESSAGE
from pandrator.web.plans.speech_plan_workspace import freeze_speech_snapshot
from pandrator.web.projects.artifact_identity import resolve_artifact_ownership
from pandrator.web.settings.settings_policy import stable_hash
from tests.test_cast_retention_integration import cast_project as cast_project  # noqa: F401
from tests.test_evidence_access_routes import body, headers
from tests.test_project_tts_retention import case as case  # noqa: F401
from tests.test_project_tts_retention import design as design  # noqa: F401
from tests.test_project_tts_retention import no_network as no_network  # noqa: F401
from tests.test_project_tts_retention import project as project  # noqa: F401
from tests.test_project_tts_retention import retained as retained  # noqa: F401
from tests.test_voice_sample_execution_access import api_actor

# Two segments of each kind, ordered so the first six hold one of every kind.
KINDS = ["narration", "fred", "both", "wilma", "german", "uncast"] * 2


def _segment_text(kind: str, index: int) -> str:
    return f"First line {index}. Second line {index}." if kind == "both" else f"Line {index} here."


def _speech_xml(segment_id: str, kind: str, text: str) -> str | None:
    if kind == "narration":
        return None
    if kind == "both":
        first, second = text.split(". ", 1)
        inner = (
            f'<dialogue><speaker ref="fred">{first}.</speaker></dialogue> '
            f'<dialogue><speaker ref="wilma">{second}</speaker></dialogue>'
        )
    else:
        speaker = {"fred": "fred", "wilma": "wilma", "german": "fred", "uncast": "zed"}[kind]
        inner = f'<dialogue><speaker ref="{speaker}">{text}</speaker></dialogue>'
    return f'<segment id="{segment_id}">{inner}</segment>'


class Plan:
    def __init__(self, c, revision_id: str, ids: list[str], snapshot: dict[str, Any]):
        self.c = c
        self.revision_id = revision_id
        self.ids = ids
        self.snapshot = snapshot

    def run(self, session, segment_ids=None):
        return plan_audio_identities(
            session,
            self.revision_id,
            self.snapshot,
            segment_ids=segment_ids,
        )


@pytest.fixture
def varied_plan(cast_project):  # noqa: F811
    c = cast_project
    p, r = c.p, c.r
    # A character the plan can name but the cast never assigns a voice to.
    controls = body(p.r.f.users.alice.get(f"/api/v1/sessions/{p.source['id']}/generation-controls"))
    body(
        p.r.f.users.alice.put(
            f"/api/v1/sessions/{p.source['id']}/generation-controls",
            json={
                "expected_revision": controls["revision"],
                "characters": [
                    {"id": "fred", "display_name": "Fred"},
                    {"id": "wilma", "display_name": "Wilma"},
                    {"id": "zed", "display_name": "Zed"},
                ],
            },
            headers=headers(p.r.f.users.ah, "uncast-character"),
        )
    )
    texts = [_segment_text(kind, index) for index, kind in enumerate(KINDS)]
    segments = [
        {"text": text, **({"language": "de"} if kind == "german" else {})}
        for text, kind in zip(texts, KINDS, strict=True)
    ]
    plan = r.f.services.generation.create_plan(
        p.source["id"],
        source_revision_id=None,
        settings={},
        segments=segments,
    )
    ids = [row["id"] for row in r.f.services.generation.list_segments(p.source["id"])["items"]]
    assert len(ids) == len(KINDS)
    with r.f.case.database.immediate_session() as session:
        for segment_id, kind, text in zip(ids, KINDS, texts, strict=True):
            segment = plan_blocks.block_by_id(session, segment_id)
            xml = _speech_xml(segment_id, kind, text)
            if xml is not None:
                segment.speech_plan_json = {"speech_xml": xml}
    actor, _token = api_actor(r.f.case, r.f.users.alice_id, r.f.users.workspace_id)
    with execution_actor_scope(actor), r.f.case.database.immediate_session() as session:
        snapshot, _digest = r.f.services.workspace_settings.resolve_in_session(
            session,
            p.source["id"],
        )
        freeze_speech_snapshot(session, plan["active_revision_id"], snapshot)
    return Plan(c, plan["active_revision_id"], ids, snapshot), actor


def _settings_patch(plan: Plan, section: str, values: dict[str, Any]) -> None:
    """Patch one resolved settings section of the varied plan's session."""
    service = plan.c.r.f.services.workspace_settings
    sid = plan.c.p.source["id"]
    current = service.get(sid, section)
    service.patch(sid, section, current["revision"], values)


def _adopt_performance_plan(plan: Plan) -> None:
    """Create and adopt a speaker plan over the varied plan's revision."""
    client, csrf = plan.c.r.f.users.alice, plan.c.r.f.users.ah
    base = f"/api/v1/sessions/{plan.c.p.source['id']}/performance-plans"
    created = body(
        client.post(
            base,
            json={
                "expected_plan_revision_id": plan.revision_id,
                # XML plans carry the character dictionary a boundary pause
                # parses the page's markup with.
                "annotation_format": "xml",
            },
            headers=headers(csrf, "directed-plan"),
        ),
        201,
    )
    adopted = body(
        client.post(
            f"{base}/{created['id']}/adopt",
            json={"expected_version": created["version"], "accept_unanalysed": True},
            headers=headers(csrf, "directed-plan-adopt"),
        )
    )
    assert adopted["status"] == "adopted"


@pytest.fixture(params=["both", "before"])
def directed_plan(varied_plan, request):
    """The varied plan with casting, performance, a context window and a gap.

    The adopted plan fits its revision; ``voice_change_silence_ms`` makes a
    boundary pause read the successor's settings, and the context mode is
    ``both`` once and ``before`` once.
    """
    plan, actor = varied_plan
    _settings_patch(plan, "audio", {"voice_change_silence_ms": 300})
    _settings_patch(
        plan,
        "tts",
        {"performance_enabled": True, "tts_context_mode": request.param},
    )
    _adopt_performance_plan(plan)
    return plan, actor


def _review_block(plan: Plan, index: int) -> str:
    """Give one block a structure its adopted unit does not hold, so it needs review."""
    segment_id = plan.ids[index]
    with plan.c.r.f.case.database.immediate_session() as session:
        revision = plan_blocks.block_by_id(session, segment_id).revision
    edited = plan.c.r.f.services.generation.update_segment(
        segment_id,
        revision,
        {"node_kind": "heading"},
    )
    assert edited["id"] == segment_id
    return segment_id


@pytest.fixture
def directed_edited_plan(directed_plan):
    """A directed plan whose adopted plan no longer fits one block."""
    plan, actor = directed_plan
    _review_block(plan, 3)
    return plan, actor


def _uncached(*args, **kwargs):
    """Resolve capabilities with any cache dropped.

    This strips the cache from every capability lookup in the cast runtime,
    including those that already used it before the change, so the reference
    builds the catalogue more often than the old code did. Identity equality
    with it shows the cache never changes a result.
    """
    original = speech_performance.resolve_capabilities
    settings = args[0]
    endpoint = args[1] if len(args) > 1 else kwargs.get("endpoint")
    return original(settings, endpoint)


def _without_proof_memo(
    session,
    session_id,
    binding,
    settings,
    resolved,
    *args,
    _proofs=None,
    _registry=None,
    **kwargs,
):
    """The retained-pin validator as it behaved before proofs were remembered
    and before a pass shared one provider registry across its checks."""
    return _validate(session, session_id, binding, settings, resolved, *args, **kwargs)


_validate = cast_runtime.validate_retained_cast_resolution


_language_support = tts_language_preflight.resolve_tts_language_support
_build_render_parts = generation_rendering.build_render_parts


def _language_support_without_memo(settings, endpoint=None, _service_config_cache=None):
    """Language support as it was resolved before a pass remembered it."""
    return _language_support(settings, endpoint)


def _build_render_parts_copying_controls(*args, **kwargs):
    """Render parts as they were planned before controls were read in place
    (and so before a freeze's parsed XML was shared with later renders)."""
    kwargs["_read_only_controls"] = False
    kwargs["_validated_controls"] = None
    kwargs["_parsed_markup"] = None
    return _build_render_parts(*args, **kwargs)


class _BuiltinDictCheck(type):
    def __instancecheck__(cls, instance: object) -> bool:
        return isinstance(instance, builtins.dict)


class _CopyingDict(dict, metaclass=_BuiltinDictCheck):
    """``dict`` as the freeze saw it before segments shared one controls copy.

    Patched over the name ``dict`` in the cast runtime: a controls mapping (one
    with ``characters`` and ``cast``) is deep-copied, so every segment gets its
    own copy as it used to; everything else, ``isinstance`` checks included, is
    the builtin.
    """

    def __new__(cls, *args, **kwargs):
        if args and _is_controls(args[0]):
            return cast_runtime.deepcopy(args[0])
        return builtins.dict(*args, **kwargs)


def _copy_record_by_deepcopy(record, memo=None):
    return copy.deepcopy(record, memo)


def _reference_patches(stack: ExitStack) -> None:
    stack.enter_context(patch.object(cast_runtime, "dict", _CopyingDict, create=True))
    stack.enter_context(patch.object(speech_performance, "copy_record", _copy_record_by_deepcopy))
    stack.enter_context(
        patch.object(generation_audio_identity, "copy_record", _copy_record_by_deepcopy)
    )
    stack.enter_context(patch.object(cast_runtime, "resolve_capabilities", _uncached))
    stack.enter_context(
        patch.object(
            tts_language_preflight,
            "resolve_tts_language_support",
            _language_support_without_memo,
        )
    )
    stack.enter_context(
        patch.object(
            generation_rendering,
            "build_render_parts",
            _build_render_parts_copying_controls,
        )
    )
    stack.enter_context(
        patch.object(cast_runtime, "validate_retained_cast_resolution", _without_proof_memo)
    )
    # The reference models a process whose catalogue memo does not serve a
    # second read, so its builds are the pre-memo ones.
    stack.enter_context(
        patch.object(
            tts_service_catalogue,
            "_service_catalogue_memo",
            ForgetfulCatalogueMemo(),
        )
    )


class ForgetfulCatalogueMemo(dict):
    """The catalogue memo as if it never remembered a finished build."""

    def __setitem__(self, key, value) -> None:
        return None

    def move_to_end(self, key) -> None:
        return None


def _count_builds():
    return patch.object(
        tts_service_catalogue,
        "_default_service_config_templates",
        wraps=tts_service_catalogue._default_service_config_templates,
    )


@dataclass
class Work:
    """Per-segment work a pass repeats: lookups and copies of the controls."""

    package_metadata: int = 0
    endpoint_lookups: int = 0
    controls_copies: int = 0
    # ``_character_model`` calls: one per character entry validated.
    character_validations: int = 0


def _is_controls(value: Any) -> bool:
    return isinstance(value, Mapping) and "characters" in value and "cast" in value


@contextmanager
def _count_work():
    """Count package-metadata lookups, endpoint lookups for language support and
    deep copies of a controls mapping made by the rendering and cast runtime."""
    work = Work()
    real_package = audio_cpp_catalogue.package_metadata
    real_endpoint = tts_language_preflight._selected_endpoint
    real_character = generation_controls._character_model

    def package_metadata(*args, **kwargs):
        work.package_metadata += 1
        return real_package(*args, **kwargs)

    def selected_endpoint(*args, **kwargs):
        work.endpoint_lookups += 1
        return real_endpoint(*args, **kwargs)

    def character_model(*args, **kwargs):
        work.character_validations += 1
        return real_character(*args, **kwargs)

    def counting_deepcopy(value, *args, **kwargs):
        if _is_controls(value):
            work.controls_copies += 1
        return copy.deepcopy(value, *args, **kwargs)

    with ExitStack() as stack:
        stack.enter_context(patch.object(audio_cpp_catalogue, "package_metadata", package_metadata))
        stack.enter_context(
            patch.object(tts_language_preflight, "_selected_endpoint", selected_endpoint)
        )
        stack.enter_context(patch.object(generation_controls, "_character_model", character_model))
        stack.enter_context(patch.object(cast_runtime, "deepcopy", counting_deepcopy))
        stack.enter_context(patch.object(generation_rendering, "deepcopy", counting_deepcopy))
        yield work


def reference_pass(plan: Plan, actor, session_factory, *, one_at_a_time=True):
    """No catalogue cache and no proof memo; by default each segment in a fresh context."""
    result: dict[str, dict[str, Any]] = {}
    with ExitStack() as stack:
        _reference_patches(stack)
        stack.enter_context(execution_actor_scope(actor))
        session = stack.enter_context(session_factory())
        if not one_at_a_time:
            return plan.run(session)
        for segment_id in plan.ids:
            segment = plan_blocks.block_by_id(session, segment_id)
            context = AudioIdentityContext(
                session,
                plan.snapshot,
                _live_cast_material=False,
            )
            result[segment_id] = context.for_segment(segment)
    return result


def measured_pass(plan: Plan, actor, session_factory, segment_ids=None):
    statements: list[str] = []

    def record(_connection, _cursor, statement, _parameters, _context, _many):
        statements.append(statement)

    engine = plan.c.r.f.case.database.engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        with execution_actor_scope(actor), _count_builds() as build, session_factory() as session:
            identities = plan.run(session, segment_ids)
    finally:
        event.remove(engine, "before_cursor_execute", record)
    return identities, build.call_count, len(statements)


def work_pass(plan: Plan, actor, session_factory, segment_ids=None) -> Work:
    with execution_actor_scope(actor), _count_work() as work, session_factory() as session:
        plan.run(session, segment_ids)
    return work


@dataclass
class Listing:
    """What one ``list_segments`` call returned and the work it made."""

    payload: dict[str, Any]
    statements: int
    render_parts: int
    # Segments each cast freeze visited (its entries), one number per freeze.
    freezes: list[int]
    for_segment_calls: int


def measured_listing(plan: Plan, **kwargs: Any) -> Listing:
    statements: list[str] = []
    freezes: list[int] = []
    for_segment_calls = [0]

    def record(_connection, _cursor, statement, _parameters, _context, _many):
        statements.append(statement)

    real_freeze = cast_runtime.freeze_cast_snapshot
    real_for_segment = AudioIdentityContext.for_segment

    def counting_freeze(session, revision_id, snapshot, *args, **freeze_kwargs):
        real_freeze(session, revision_id, snapshot, *args, **freeze_kwargs)
        frozen = snapshot.get("generation_control_snapshot") or {}
        freezes.append(len(frozen.get("segments") or {}))

    def counting_for_segment(self, segment):
        for_segment_calls[0] += 1
        return real_for_segment(self, segment)

    engine = plan.c.r.f.case.database.engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        with ExitStack() as stack:
            parts = stack.enter_context(
                patch.object(
                    generation_rendering,
                    "build_render_parts",
                    wraps=_build_render_parts,
                )
            )
            stack.enter_context(patch.object(cast_runtime, "freeze_cast_snapshot", counting_freeze))
            stack.enter_context(
                patch.object(AudioIdentityContext, "for_segment", counting_for_segment)
            )
            payload = plan.c.r.f.services.generation.list_segments(plan.c.p.source["id"], **kwargs)
    finally:
        event.remove(engine, "before_cursor_execute", record)
    return Listing(payload, len(statements), parts.call_count, freezes, for_segment_calls[0])


def _factory(plan: Plan) -> Callable:
    return plan.c.r.f.case.database.immediate_session


def test_cast_identities_match_the_uncached_reference(varied_plan):
    plan, actor = varied_plan
    # Identity passes read the pinned controls in place; none may write into them.
    unchanged = copy.deepcopy(plan.snapshot)
    reference = reference_pass(plan, actor, _factory(plan))
    whole = reference_pass(plan, actor, _factory(plan), one_at_a_time=False)
    identities, _builds, _statements = measured_pass(plan, actor, _factory(plan))
    assert identities == reference == whole
    # Listings and history read with live cast material, one shared context.
    with execution_actor_scope(actor), _factory(plan)() as session:
        context = AudioIdentityContext(session, plan.snapshot)
        live = {
            segment_id: context.for_segment(plan_blocks.block_by_id(session, segment_id))
            for segment_id in plan.ids
        }
    assert live == identities
    assert plan.snapshot == unchanged
    assert all("performance_error" not in value for value in identities.values()), identities
    assert len({value["settings_hash"] for value in identities.values()}) >= 3
    by_kind = dict(zip(plan.ids, KINDS, strict=True))
    fred = next(i for i, kind in by_kind.items() if kind == "fred")
    wilma = next(i for i, kind in by_kind.items() if kind == "wilma")
    assert identities[fred]["voice_reference_hash"] != identities[wilma]["voice_reference_hash"]
    # A single-part cast identity hashes the retained pin of its character
    # (`_with_performance`: one request, references sorted by hash).
    for segment_id, pin in ((fred, plan.c.fred.pin), (wilma, plan.c.wilma.pin)):
        retained = stable_hash({"retained_content_hash": pin["content_hash"]})
        assert identities[segment_id]["voice_reference_hash"] == stable_hash([[retained]])


def test_identity_pass_cost_stays_bounded(varied_plan):
    plan, actor = varied_plan
    _identities, builds, full = measured_pass(plan, actor, _factory(plan))
    _identities, _builds, half = measured_pass(
        plan,
        actor,
        _factory(plan),
        segment_ids=plan.ids[:6],
    )
    # The catalogue is built once per distinct settings input, never per span.
    assert builds <= 2, builds
    # Six more segments that repeat the first six kinds add a small constant
    # number of statements each (2 measured), not the 22 each of the old proof.
    assert full - half <= 6 * 6, (full, half)


def test_deleted_pin_fails_identically_for_every_user_of_it(varied_plan):
    plan, actor = varied_plan
    c = plan.c
    with c.r.f.case.database.immediate_session() as session:
        session.get_one(m.Artifact, c.fred.pin["artifact_id"]).state = "deleted"
    one_at_a_time = reference_pass(plan, actor, _factory(plan))
    whole = reference_pass(plan, actor, _factory(plan), one_at_a_time=False)
    identities, _builds, _statements = measured_pass(plan, actor, _factory(plan))
    # A shared context gives every user of the deleted pin its own failure, as
    # a fresh context per segment does; the segments that do not use it keep
    # their identity.
    assert identities == whole
    users = [
        segment_id
        for segment_id, kind in zip(plan.ids, KINDS, strict=True)
        if kind in {"fred", "both", "german"}
    ]
    assert len(users) == 6
    for segment_id in users:
        assert identities[segment_id].get("performance_error"), identities[segment_id]
        assert identities[segment_id] == one_at_a_time[segment_id]
    assert len({identities[segment_id]["performance_error"] for segment_id in users}) == 1
    for segment_id, kind in zip(plan.ids, KINDS, strict=True):
        if kind in {"narration", "wilma", "uncast"}:
            assert "performance_error" not in one_at_a_time[segment_id]
            assert "performance_error" not in identities[segment_id]


def _live_snapshot(plan: Plan, actor) -> dict[str, Any]:
    """The unfrozen settings a listing resolves, so identity passes freeze the cast."""
    with execution_actor_scope(actor):
        snapshot, _digest = plan.c.r.f.services.workspace_settings.resolve(
            plan.c.p.source["id"],
            sections=["tts", "audio"],
        )
    assert "generation_control_snapshot" not in snapshot
    return snapshot


def _context_identities(plan: Plan, actor, ids, *, scope) -> tuple[dict, AudioIdentityContext]:
    """Identities of ``ids`` from a fresh context with ``scope`` as its cast scope."""
    snapshot = copy.deepcopy(_live_snapshot(plan, actor))
    with execution_actor_scope(actor), _factory(plan)() as session:
        context = AudioIdentityContext(session, snapshot, _cast_segment_ids=scope)
        identities = {
            segment_id: context.for_segment(plan_blocks.block_by_id(session, segment_id))
            for segment_id in ids
        }
    return identities, context


def _whole_plan_identities(plan: Plan, actor) -> dict[str, dict[str, Any]]:
    identities, _context = _context_identities(plan, actor, plan.ids, scope=None)
    return identities


@contextmanager
def _whole_plan_scope():
    """Listings as they were: every identity and boundary freeze covers the plan.

    The identity pass is told to cast the whole plan, and the boundary freeze's
    new ``block_ids`` is dropped, so both freezes are the whole revision again.
    """
    real_init = AudioIdentityContext.__init__
    real_freeze = performance_plans.freeze_performance_snapshot

    def init(self, *args, _cast_segment_ids=None, **kwargs):
        real_init(self, *args, _cast_segment_ids=None, **kwargs)

    def freeze(*args, block_ids=None, **kwargs):
        return real_freeze(*args, **kwargs)

    with (
        patch.object(AudioIdentityContext, "__init__", init),
        patch.object(performance_plans, "freeze_performance_snapshot", freeze),
    ):
        yield


@contextmanager
def _frozen_scopes():
    """Record the scope and snapshot of every performance freeze a listing makes."""
    recorded: list[tuple[list[str] | None, dict[str, Any]]] = []
    real_freeze = performance_plans.freeze_performance_snapshot

    def freeze(session, revision_id, snapshot, *args, block_ids=None, **kwargs):
        real_freeze(session, revision_id, snapshot, *args, block_ids=block_ids, **kwargs)
        recorded.append((None if block_ids is None else sorted(block_ids), snapshot))

    with patch.object(performance_plans, "freeze_performance_snapshot", freeze):
        yield recorded


@dataclass
class PlanReads:
    """The block IDs each whole-table read of a page request received."""

    units: list[Any]
    unit_maps: list[Any]
    annotations: list[Any]
    # The arguments each ``semantic_context_units`` call received.
    contexts: list[dict[str, Any]]


@contextmanager
def _count_plan_reads():
    """Record the ``block_ids`` and ``around`` each plan read of a page request got."""
    reads = PlanReads([], [], [], [])
    real_contexts = generation_performance_snapshot.semantic_context_units

    def recorder(name: str, calls: list[Any]) -> Callable:
        real = getattr(performance_entries, name)

        def call(*args, **kwargs):
            calls.append(kwargs.get("block_ids", args[2] if len(args) > 2 else None))
            return real(*args, **kwargs)

        return call

    def contexts(*args, **kwargs):
        reads.contexts.append(kwargs)
        return real_contexts(*args, **kwargs)

    with ExitStack() as stack:
        for name, calls in (
            ("units", reads.units),
            ("unit_map", reads.unit_maps),
            ("annotations", reads.annotations),
        ):
            stack.enter_context(patch.object(performance_entries, name, recorder(name, calls)))
        stack.enter_context(
            patch.object(generation_performance_snapshot, "semantic_context_units", contexts)
        )
        yield reads


def _read_scopes(plan: Plan, listing: dict[str, Any], freezes: list) -> None:
    """Every freeze a page made covered the page and its boundary successor only."""
    page = [item["id"] for item in listing["items"]]
    assert page
    allowed = set(page)
    following = plan.ids.index(page[-1]) + 1
    if following < len(plan.ids):
        allowed.add(plan.ids[following])
    assert freezes, listing
    for scope, snapshot in freezes:
        assert scope is not None
        assert set(scope) <= allowed, scope
        frozen = snapshot["performance_snapshot"]
        # A scoped snapshot names its scope, so it can never pass for a whole one.
        assert frozen["scope"] == scope
        assert set(frozen["annotations"]) <= set(scope), frozen["annotations"]
        # The cast snapshot names the same blocks, and holds no other entry.
        cast = snapshot.get("generation_control_snapshot")
        if cast is not None:
            assert cast["scope"] == scope
            assert set(cast["segments"]) <= set(scope), cast["segments"]
        context = snapshot.get("semantic_context_snapshot")
        if context is not None:
            assert context["targets"] == scope
    assert any(set(scope) == set(page) for scope, _snapshot in freezes), freezes


def _add_matching_takes(plan: Plan, actor) -> None:
    """Complete every segment with a take whose recorded identity is today's."""
    identities = _whole_plan_identities(plan, actor)
    sid = plan.c.p.source["id"]
    with plan.c.r.f.case.database.immediate_session() as session:
        ownership = resolve_artifact_ownership(session, session_id=sid)
        for segment_id in plan.ids:
            artifact = m.Artifact(
                session_id=sid,
                workspace_id=ownership.workspace_id,
                project_id=ownership.project_id,
                kind="audio",
                role="generation_take",
                relative_path=f"test/{segment_id}.wav",
                content_hash="a" * 64,
                metadata_json={IDENTITY_KEY: identities[segment_id]},
            )
            session.add(artifact)
            session.flush()
            plan_blocks.block_by_id(session, segment_id).status = "completed"
            session.add(
                m.AudioTake(
                    generation_segment_id=segment_id,
                    artifact_id=artifact.id,
                    status="completed",
                    is_active=True,
                    duration_ms=100,
                )
            )


def _counted_stale_only_start(plan: Plan, actor) -> tuple[dict[str, Any], int]:
    """Prepare one stale-only start of the whole book, counting ``for_segment``."""
    calls = [0]
    real_for_segment = AudioIdentityContext.for_segment

    def counting_for_segment(self, segment):
        calls[0] += 1
        return real_for_segment(self, segment)

    service = plan.c.r.f.services.generation
    with (
        patch.object(AudioIdentityContext, "for_segment", counting_for_segment),
        execution_actor_scope(actor),
    ):
        prepared = service.prepare_start(plan.c.p.source["id"], stale_only=True)
    service.cleanup_prepared_start(prepared)
    return prepared, calls[0]


def test_a_stale_only_start_computes_the_identities_it_stores_once(varied_plan):
    plan, actor = varied_plan
    _add_matching_takes(plan, actor)
    rendered = plan.ids[-1]
    with plan.c.r.f.case.database.immediate_session() as session:
        plan_blocks.block_by_id(session, rendered).status = "pending"
    prepared, calls = _counted_stale_only_start(plan, actor)
    assert prepared["requested_segment_ids"] == [rendered]
    # One identity per block in the stale selection, and one more for the
    # single block the start renders; the kept blocks are not judged again.
    assert calls == len(plan.ids) + 1


def _reasons(payload: dict[str, Any]) -> list[Any]:
    return [item["audio_reuse_reason"] for item in payload["items"]]


def test_scoped_identities_equal_the_whole_plan_identities(directed_plan):
    plan, actor = directed_plan
    whole = _whole_plan_identities(plan, actor)
    assert all("performance_error" not in value for value in whole.values()), whole
    assert len({value["settings_hash"] for value in whole.values()}) >= 3
    _whole, whole_context = _context_identities(plan, actor, plan.ids, scope=None)
    [(whole_pinned, _whole_contexts)] = whole_context.performance_states.values()
    # A whole freeze keeps the shape it always had.
    assert "scope" not in whole_pinned["performance_snapshot"]
    assert "scope" not in whole_pinned["generation_control_snapshot"]
    assert "targets" not in whole_pinned["semantic_context_snapshot"]
    pages = [[segment_id] for segment_id in plan.ids]
    pages += [plan.ids[start : start + 6] for start in range(6)]
    for page in pages:
        scoped, context = _context_identities(plan, actor, page, scope=page)
        assert scoped == {segment_id: whole[segment_id] for segment_id in page}
        # The freeze really covered the page and nothing else.
        [(pinned, _contexts)] = context.performance_states.values()
        assert set(pinned["generation_control_snapshot"]["segments"]) == set(page)
        # The page-scoped cast names the page, so it can never pass for a whole one.
        assert pinned["generation_control_snapshot"]["scope"] == sorted(page)
        # So do the performance entries and the context targets: a block held
        # only as a neighbour of the page gets no window of its own.
        assert pinned["performance_snapshot"]["scope"] == sorted(page)
        assert set(pinned["performance_snapshot"]["annotations"]) <= set(page)
        assert pinned["semantic_context_snapshot"]["targets"] == sorted(page)
        units = {unit["id"] for unit in pinned["semantic_context_snapshot"]["units"]}
        assert units <= set(
            plan.ids[max(0, plan.ids.index(page[0]) - 2) : plan.ids.index(page[-1]) + 2]
        )


def _move_behind(plan: Plan, segment_ids: list[str], *, start: int = 100) -> None:
    """Give these blocks ordinals of their own, after every other block."""
    with plan.c.r.f.case.database.immediate_session() as session:
        for offset, segment_id in enumerate(segment_ids):
            session.execute(
                update(m.generation_revision_blocks_table)
                .where(
                    m.generation_revision_blocks_table.c.revision_id == plan.revision_id,
                    m.generation_revision_blocks_table.c.block_id == segment_id,
                )
                .values(ordinal=start + offset)
            )


def test_plan_audio_identities_takes_blocks_in_their_ordinal_order(directed_plan):
    plan, actor = directed_plan
    moved = plan.ids[:3]
    _move_behind(plan, moved)
    identities = measured_pass(plan, actor, _factory(plan))[0]
    assert list(identities) == [*plan.ids[3:], *moved]


def test_a_pass_from_the_failing_block_equals_the_whole_plan_pass(directed_plan):
    """One block's compile failure stays with it, and a pass that starts there
    agrees with the whole one."""
    plan, actor = directed_plan
    moved = plan.ids[:3]
    _move_behind(plan, moved)
    ordered = [*plan.ids[3:], *moved]
    failing, suffix_ids = ordered[2], ordered[2:]
    with _factory(plan)() as session:
        marker = plan_blocks.block_by_id(session, failing).text
    real_compile = speech_performance.compile_performance

    def guarded_compile(text, *args, **kwargs):
        if marker in text:
            raise ValueError("the performance does not compile")
        return real_compile(text, *args, **kwargs)

    with patch.object(speech_performance, "compile_performance", guarded_compile):
        whole = measured_pass(plan, actor, _factory(plan))[0]
        suffix = measured_pass(plan, actor, _factory(plan), segment_ids=suffix_ids)[0]
    assert whole[failing]["performance_error"] == "the performance does not compile"
    # The blocks after the failing one compile for themselves, as a fresh
    # context per block finds.
    assert all(
        whole[segment_id]["performance_request_hash"] != "unavailable"
        for segment_id in suffix_ids
        if segment_id != failing
    )
    assert suffix == {segment_id: whole[segment_id] for segment_id in suffix_ids}


@pytest.mark.parametrize("view", ["full", "compact"])
def test_default_and_compact_listings_equal_the_whole_plan_listing(directed_plan, view):
    plan, actor = directed_plan
    _add_matching_takes(plan, actor)
    service = plan.c.r.f.services.generation
    sid = plan.c.p.source["id"]
    pages = [
        *((index, 1) for index in range(len(KINDS))),
        (0, 50),
        *((index, 6) for index in range(6)),
    ]
    for cursor, limit in pages:
        with _frozen_scopes() as freezes:
            listing = service.list_segments(sid, cursor=cursor, limit=limit, view=view)
        with _whole_plan_scope():
            reference = service.list_segments(sid, cursor=cursor, limit=limit, view=view)
        assert listing == reference
        assert set(_reasons(listing)) == {"reusable"}, listing["items"]
        _read_scopes(plan, listing, freezes)
    # A reuse field alone is answered the same way.
    fields = ["id", "ordinal", "audio_reuse_reason", "has_reusable_take"]
    listing = service.list_segments(sid, cursor=3, limit=4, fields=fields)
    with _whole_plan_scope():
        assert listing == service.list_segments(sid, cursor=3, limit=4, fields=fields)
    assert [item["has_reusable_take"] for item in listing["items"]] == [True] * 4


def test_a_page_whose_plan_no_longer_fits_equals_the_whole_plan(directed_edited_plan):
    plan, actor = directed_edited_plan
    reviewed = plan.ids[3]
    whole = _whole_plan_identities(plan, actor)
    assert whole[reviewed]["performance_error"] == REVIEW_MESSAGE
    assert all(
        "performance_error" not in value
        for segment_id, value in whole.items()
        if segment_id != reviewed
    ), whole
    pages = [[reviewed], plan.ids[2:5], plan.ids, plan.ids[5:]]
    for page in pages:
        scoped, context = _context_identities(plan, actor, page, scope=page)
        assert scoped == {segment_id: whole[segment_id] for segment_id in page}
        [(pinned, _contexts)] = context.performance_states.values()
        performance = pinned["performance_snapshot"]
        # Only the page's own blocks are judged and frozen, so the review list
        # holds the page's review blocks and no other.
        assert performance["scope"] == sorted(page)
        assert set(performance.get("review_segment_ids") or []) == ({reviewed} & set(page))
        assert set(performance["annotations"]) <= set(page)
        assert pinned["semantic_context_snapshot"]["targets"] == sorted(page)


def test_a_scoped_snapshot_refuses_a_block_outside_its_scope(directed_plan):
    plan, actor = directed_plan
    with execution_actor_scope(actor), _factory(plan)() as session:
        snapshot = copy.deepcopy(_live_snapshot(plan, actor))
        scoped = copy.deepcopy(snapshot)
        freeze_generation_performance_snapshot(
            session,
            plan.revision_id,
            scoped,
            _freeze_segment_ids=plan.ids[:2],
        )
        # Performance entries are not at issue here: a block outside a scoped
        # snapshot already has no entry, and the context window is what this
        # test asks about.
        settings = {**performance_runtime_settings(scoped), "performance_enabled": False}
        assert "_semantic_context" in segment_performance_settings(
            settings,
            scoped,
            plan.ids[0],
            "Line 0 here.",
            contexts=frozen_semantic_contexts(scoped),
        )
        with pytest.raises(RuntimeError, match="outside the frozen scope"):
            segment_performance_settings(
                settings,
                scoped,
                plan.ids[2],
                "Line 2 here.",
                contexts=frozen_semantic_contexts(scoped),
            )
        # The same block has its window in a whole-revision snapshot.
        whole = copy.deepcopy(snapshot)
        freeze_generation_performance_snapshot(session, plan.revision_id, whole)
        for segment_id in plan.ids:
            assert "_semantic_context" in segment_performance_settings(
                settings,
                whole,
                segment_id,
                "Line here.",
                contexts=frozen_semantic_contexts(whole),
            ), segment_id


@pytest.mark.parametrize("edited", [False, True])
def test_a_page_reads_only_its_own_blocks(directed_plan, edited):
    plan, _actor = directed_plan
    if edited:
        _review_block(plan, 3)
    with _count_plan_reads() as reads:
        listing = measured_listing(plan, cursor=2, limit=2)
    page = [item["id"] for item in listing.payload["items"]]
    assert page == plan.ids[2:4]
    # The page freezes its rows and, for a boundary pause, their successor.
    allowed = set(plan.ids[2:5])
    assert reads.units and reads.annotations, reads
    for calls in (reads.units, reads.unit_maps, reads.annotations):
        assert all(block_ids is not None for block_ids in calls), calls
        assert all(set(map(str, block_ids)) <= allowed for block_ids in calls), calls
    if edited:
        # A plan that no longer fits is judged block by block, never as a whole.
        assert reads.unit_maps
    assert reads.contexts, reads.contexts
    assert all(call.get("around") is not None for call in reads.contexts), reads.contexts
    assert all(set(map(str, call["around"])) <= allowed for call in reads.contexts), reads.contexts


def test_a_page_without_a_reuse_field_runs_no_identity_pass(varied_plan):
    plan, actor = varied_plan
    _add_matching_takes(plan, actor)
    full = measured_listing(plan, limit=100)
    by_id = {item["id"]: item for item in full.payload["items"]}
    # effective_take is worked out without the identity pass.
    assert all(item["effective_take"] for item in full.payload["items"])
    for kwargs in (
        {"limit": 1, "fields": ["id"]},
        {"limit": 6, "fields": ["id", "ordinal", "status"], "view": "provenance"},
        {"limit": 6, "view": "provenance"},
        {"limit": 6, "fields": ["id", "effective_take"]},
    ):
        listing = measured_listing(plan, **kwargs)
        assert listing.for_segment_calls == 0, kwargs
        assert listing.freezes == [], kwargs
        assert listing.render_parts == 0, kwargs
        assert listing.statements < full.statements, kwargs
        # The same rows as the full listing holds for them.
        fields = listing.payload["fields"]
        assert listing.payload["items"]
        for item in listing.payload["items"]:
            assert item == {key: by_id[item["id"]][key] for key in fields}, kwargs


def test_an_empty_page_builds_no_identity_context(varied_plan):
    plan, _actor = varied_plan
    with patch.object(
        generation_audio_identity,
        "AudioIdentityContext",
        wraps=AudioIdentityContext,
    ) as context:
        listing = measured_listing(plan, cursor=len(KINDS), limit=5)
        assert listing.payload["items"] == []
        assert context.call_count == 0
        measured_listing(plan, limit=1)
        assert context.call_count == 1


@pytest.mark.parametrize("field", ["audio_reuse_reason", "has_reusable_take"])
def test_a_reuse_field_runs_the_pass_for_the_page_only(varied_plan, field):
    plan, _actor = varied_plan
    listing = measured_listing(plan, limit=2, cursor=3, fields=["id", field])
    assert listing.for_segment_calls == 2
    assert listing.freezes == [2]
    assert field in listing.payload["items"][0]


def test_a_single_row_page_freezes_one_segment(varied_plan):
    plan, _actor = varied_plan
    full = measured_listing(plan, limit=100)
    assert full.freezes == [len(KINDS)]
    assert full.for_segment_calls == len(KINDS)
    for view in ("full", "compact"):
        page = measured_listing(plan, limit=1, view=view)
        assert page.freezes == [1]
        assert page.for_segment_calls == 1
        assert page.render_parts < full.render_parts
        assert page.statements < full.statements
        with _whole_plan_scope():
            whole = measured_listing(plan, limit=1, view=view)
        assert whole.freezes == [len(KINDS)]
        assert whole.payload == page.payload
        assert page.render_parts < whole.render_parts
    id_only = measured_listing(plan, limit=1, fields=["id"])
    assert id_only.statements < measured_listing(plan, limit=1).statements


def test_a_segment_outside_the_cast_scope_is_a_programming_error(varied_plan):
    plan, actor = varied_plan
    snapshot = copy.deepcopy(_live_snapshot(plan, actor))
    with execution_actor_scope(actor), _factory(plan)() as session:
        context = AudioIdentityContext(session, snapshot, _cast_segment_ids=plan.ids[:2])
        assert context.for_segment(plan_blocks.block_by_id(session, plan.ids[0]))
        with pytest.raises(RuntimeError, match="cast scope"):
            context.for_segment(plan_blocks.block_by_id(session, plan.ids[2]))


def test_a_cast_voice_failing_elsewhere_does_not_mark_the_page_unknown(varied_plan):
    plan, actor = varied_plan
    _add_matching_takes(plan, actor)
    service = plan.c.r.f.services.generation
    sid = plan.c.p.source["id"]
    with plan.c.r.f.case.database.immediate_session() as session:
        session.get_one(m.Artifact, plan.c.fred.pin["artifact_id"]).state = "deleted"
    users = {index for index, kind in enumerate(KINDS) if kind in {"fred", "both", "german"}}
    for cursor in range(len(KINDS)):
        page = service.list_segments(sid, cursor=cursor, limit=1)
        with _whole_plan_scope():
            reference = service.list_segments(sid, cursor=cursor, limit=1)
        # The whole-plan freeze fails on the one deleted pin, so every row was unknown.
        assert _reasons(reference) == ["audio_identity_unknown"]
        if cursor in users:
            assert page == reference
        else:
            assert _reasons(page) == ["reusable"], (cursor, KINDS[cursor])
            assert page["items"][0]["has_reusable_take"] is True
    # A page that holds a failing segment reports every one of its rows unknown.
    page = service.list_segments(sid, cursor=0, limit=6)
    assert set(_reasons(page)) == {"audio_identity_unknown"}


def test_a_removed_row_never_marks_the_rest_of_its_page_unknown(varied_plan):
    plan, actor = varied_plan
    _add_matching_takes(plan, actor)
    service = plan.c.r.f.services.generation
    sid = plan.c.p.source["id"]
    removed = plan.ids[1]
    with plan.c.r.f.case.database.immediate_session() as session:
        plan_blocks.block_by_id(session, removed).removed = True
    for cursor, limit in ((1, 1), (0, 3), (0, 50)):
        for view in ("full", "compact"):
            page = service.list_segments(sid, cursor=cursor, limit=limit, view=view)
            with _whole_plan_scope():
                reference = service.list_segments(sid, cursor=cursor, limit=limit, view=view)
            assert page == reference, (cursor, limit, view)
            assert removed in {item["id"] for item in page["items"]}
            # The removed row's failure stays its own: every other row is reusable.
            reasons = {item["id"]: item["audio_reuse_reason"] for item in page["items"]}
            assert reasons.pop(removed) == "audio_identity_unknown"
            assert set(reasons.values()) <= {"reusable"}, reasons
    # Removed rows were never frozen, so a page of only that row freezes nothing.
    listing = measured_listing(plan, cursor=1, limit=1)
    assert listing.freezes == [0]
    assert listing.for_segment_calls == 1


def test_a_failure_after_a_past_runs_freeze_stays_with_its_own_rows(varied_plan):
    """A past run's pinned snapshot is not frozen again, so a pin deleted since
    fails per row; it once marked every later row of the page unknown."""
    plan, actor = varied_plan
    sid = plan.c.p.source["id"]
    with execution_actor_scope(actor), _factory(plan)() as session:
        context = AudioIdentityContext(session, copy.deepcopy(plan.snapshot))
        identities = {
            segment_id: context.for_segment(plan_blocks.block_by_id(session, segment_id))
            for segment_id in plan.ids
        }
    assert all("performance_error" not in value for value in identities.values()), identities
    with plan.c.r.f.case.database.immediate_session() as session:
        ownership = resolve_artifact_ownership(session, session_id=sid)
        run = m.GenerationRun(
            session_id=sid,
            plan_revision_id=plan.revision_id,
            sequence_number=1,
            status="completed",
            settings_snapshot_json=copy.deepcopy(plan.snapshot),
        )
        session.add(run)
        session.flush()
        for segment_id in plan.ids:
            artifact = m.Artifact(
                session_id=sid,
                workspace_id=ownership.workspace_id,
                project_id=ownership.project_id,
                kind="audio",
                role="generation_take",
                relative_path=f"test/{segment_id}.wav",
                content_hash="a" * 64,
                metadata_json={IDENTITY_KEY: identities[segment_id]},
            )
            session.add(artifact)
            session.flush()
            plan_blocks.block_by_id(session, segment_id).status = "completed"
            session.add(
                m.AudioTake(
                    generation_segment_id=segment_id,
                    artifact_id=artifact.id,
                    status="completed",
                    is_active=True,
                    duration_ms=100,
                    generation_run_id=run.id,
                )
            )
        session.flush()
        run_id = run.id
    service = plan.c.r.f.services.generation
    before = _reasons(service.list_segments(sid, generation_run_id=run_id, limit=50))
    assert set(before) == {"reusable"}, before
    with plan.c.r.f.case.database.immediate_session() as session:
        session.get_one(m.Artifact, plan.c.fred.pin["artifact_id"]).state = "deleted"
    after = _reasons(service.list_segments(sid, generation_run_id=run_id, limit=50))
    expected = [
        "audio_identity_unknown" if kind in {"fred", "both", "german"} else "reusable"
        for kind in KINDS
    ]
    assert after == expected, list(zip(KINDS, after, strict=True))
    # Each row answers the same on a page of its own.
    for cursor, reason in enumerate(expected):
        assert _reasons(
            service.list_segments(
                sid,
                generation_run_id=run_id,
                cursor=cursor,
                limit=1,
            )
        ) == [reason], (cursor, KINDS[cursor])


FRED_SLOT = 'cast:["characters","fred"]'


def _fred_resolution(plan: Plan, session):
    settings = performance_runtime_settings(plan.snapshot)
    resolved = cast_runtime.resolve_project_cast_binding(
        session,
        plan.c.p.source["id"],
        plan.c.binding,
        settings,
        FRED_SLOT,
    )
    assert resolved is not None
    return settings, resolved


def test_proof_memo_skips_only_repeated_successful_proofs(varied_plan):
    plan, actor = varied_plan
    sid = plan.c.p.source["id"]
    with execution_actor_scope(actor), _factory(plan)() as session:
        settings, resolved = _fred_resolution(plan, session)
        proofs: set = set()
        first = cast_runtime.validate_retained_cast_resolution(
            session,
            sid,
            plan.c.binding,
            settings,
            resolved,
            {},
            _proofs=proofs,
        )
        assert {key[0] for key in proofs} == {"access", "input"}
        with (
            patch(
                "pandrator.web.cast.speech_inputs.check_speech_input",
                side_effect=AssertionError("a proven pin was checked again"),
            ),
            patch(
                "pandrator.web.access.current_session_policy.require_current_session_access",
                side_effect=AssertionError("a proven session was checked again"),
            ),
        ):
            again = cast_runtime.validate_retained_cast_resolution(
                session,
                sid,
                plan.c.binding,
                settings,
                resolved,
                {},
                _proofs=proofs,
            )
        assert again == first


def test_proof_memo_never_hides_a_settings_mismatch(varied_plan):
    plan, actor = varied_plan
    sid = plan.c.p.source["id"]
    with execution_actor_scope(actor), _factory(plan)() as session:
        settings, resolved = _fred_resolution(plan, session)
        proofs: set = set()
        cast_runtime.validate_retained_cast_resolution(
            session,
            sid,
            plan.c.binding,
            settings,
            resolved,
            {},
            _proofs=proofs,
        )
        other = {**settings, "model": "another-model", "xtts_model": "another-model"}
        for memo in (None, proofs):
            with pytest.raises(ValueError, match="incompatible"):
                cast_runtime.validate_retained_cast_resolution(
                    session,
                    sid,
                    plan.c.binding,
                    other,
                    resolved,
                    {},
                    _proofs=memo,
                )


def test_failed_access_and_pin_proofs_are_not_remembered(varied_plan):
    plan, actor = varied_plan
    sid = plan.c.p.source["id"]
    with execution_actor_scope(actor), _factory(plan)() as session:
        settings, resolved = _fred_resolution(plan, session)
        proofs: set = set()
        with patch(
            "pandrator.web.access.current_session_policy.require_current_session_access",
            side_effect=AccessDenied(),
        ) as access:
            for _attempt in range(2):
                with pytest.raises(AccessDenied):
                    cast_runtime.validate_retained_cast_resolution(
                        session,
                        sid,
                        plan.c.binding,
                        settings,
                        resolved,
                        {},
                        _proofs=proofs,
                    )
        assert access.call_count == 2 and proofs == set()
        session.get_one(m.Artifact, plan.c.fred.pin["artifact_id"]).state = "deleted"
        session.flush()
        errors = []
        for _attempt in range(2):
            with pytest.raises(ValueError) as raised:
                cast_runtime.validate_retained_cast_resolution(
                    session,
                    sid,
                    plan.c.binding,
                    settings,
                    resolved,
                    {},
                    _proofs=proofs,
                )
            errors.append(str(raised.value))
        assert errors[0] == errors[1]
        assert {key[0] for key in proofs} == {"access"}


def _freeze_fresh(
    plan: Plan,
    actor,
    *,
    reference: bool,
    carried=None,
    work_out: list[Work] | None = None,
):
    """Freeze the revision once from a fresh snapshot; return it, its builds and pin proofs.

    ``work_out`` receives the lookups and controls copies the freeze made."""
    r = plan.c.r
    with ExitStack() as stack:
        # Each freeze is measured from a cold catalogue memo, so its builds are
        # its own rather than an earlier freeze's.
        tts_service_catalogue.clear_service_catalogue_memo()
        stack.enter_context(execution_actor_scope(actor))
        session = stack.enter_context(r.f.case.database.immediate_session())
        snapshot, _digest = r.f.services.workspace_settings.resolve_in_session(
            session,
            plan.c.p.source["id"],
        )
        build = stack.enter_context(_count_builds())
        proof = stack.enter_context(
            patch(
                "pandrator.web.cast.speech_inputs.check_speech_input",
                wraps=speech_inputs.check_speech_input,
            )
        )
        if reference:
            _reference_patches(stack)
        work = stack.enter_context(_count_work())
        if work_out is not None:
            work_out.append(work)
        freeze_speech_snapshot(
            session,
            plan.revision_id,
            snapshot,
            _carried_cast_snapshot=carried,
        )
    return snapshot, build.call_count, proof.call_count


@pytest.mark.parametrize("carry", [False, True])
def test_cast_freeze_matches_the_uncached_reference(varied_plan, carry):
    plan, actor = varied_plan
    carried = plan.snapshot["generation_control_snapshot"] if carry else None
    reference, reference_builds, reference_proofs = _freeze_fresh(
        plan,
        actor,
        reference=True,
        carried=carried,
    )
    frozen, builds, proofs = _freeze_fresh(plan, actor, reference=False, carried=carried)
    # The freeze writes no timestamp or generated id into the snapshot, so every
    # frozen key (cast snapshot, performance snapshot, language bindings) is compared.
    assert frozen.keys() == reference.keys()
    assert frozen["generation_control_snapshot"]["resolved_bindings"]
    for key in frozen:
        assert frozen[key] == reference[key], key
    # The freeze builds the catalogue only for the distinct inputs it reads,
    # and the process memo serves the build the settings resolve already made;
    # the reference, with no memo, rebuilds per read.
    assert builds <= 4 and builds < reference_builds, (builds, reference_builds)
    if carry:
        # Each carried pin (Fred's and Wilma's) is proven once, not once per segment.
        assert proofs == 2 and reference_proofs > proofs, (proofs, reference_proofs)


def _with_segment_voices(plan: Plan) -> dict[str, Any]:
    """Give every segment its own frozen voice choice, retained from Fred's pin."""
    from copy import deepcopy

    snapshot = deepcopy(plan.snapshot)
    frozen = snapshot["generation_control_snapshot"]
    fred_key = cast_runtime.cast_resolution_key(plan.c.binding, FRED_SLOT, schema_version=2)
    for segment_id in plan.ids:
        entry = frozen["segments"].setdefault(segment_id, {})
        resolutions = entry.get("resolved_bindings", frozen["resolved_bindings"])
        fred = resolutions.get(fred_key) or frozen["resolved_bindings"][fred_key]
        slot = cast_runtime.cast_resolution_key(
            plan.c.binding,
            f"segment:{segment_id}",
            schema_version=2,
        )
        resolutions[slot] = deepcopy(fred)
        entry["voice_binding"] = dict(plan.c.binding)
    return snapshot


def test_segment_voices_build_the_catalogue_once_per_pass(varied_plan):
    plan, actor = varied_plan
    voiced = Plan(plan.c, plan.revision_id, plan.ids, _with_segment_voices(plan))
    reference = reference_pass(voiced, actor, _factory(plan), one_at_a_time=False)
    identities, builds, _statements = measured_pass(voiced, actor, _factory(plan))
    assert identities == reference
    assert all("performance_error" not in value for value in identities.values()), identities
    assert builds <= 2, builds


def test_voice_change_pauses_build_the_catalogue_once(varied_plan):
    from copy import deepcopy

    from pandrator.web.plans.speech_boundaries import freeze_boundaries

    plan, actor = varied_plan
    snapshot = deepcopy(plan.snapshot)
    snapshot["audio"] = {**(snapshot.get("audio") or {}), "voice_change_silence_ms": 250}
    with execution_actor_scope(actor), _factory(plan)() as session:
        reference = deepcopy(snapshot)
        with ExitStack() as stack:
            _reference_patches(stack)
            freeze_boundaries(session, plan.revision_id, reference)
        with _count_builds() as build:
            freeze_boundaries(session, plan.revision_id, snapshot)
    assert snapshot["speech_boundaries"] == reference["speech_boundaries"]
    assert any(entry["silence_after_ms"] >= 250 for entry in snapshot["speech_boundaries"].values())
    assert build.call_count <= 1, build.call_count


def test_proof_memo_consults_a_pending_proof_once_per_revision(varied_plan):
    plan, actor = varied_plan
    sid = plan.c.p.source["id"]
    calls: list[str | None] = []

    def pending(_session, _owner, revision_id, _pin, _binding):
        calls.append(revision_id)
        return revision_id == "proven-revision"

    with execution_actor_scope(actor), _factory(plan)() as session:
        settings, resolved = _fred_resolution(plan, session)
        proofs: set = set()
        with patch(
            "pandrator.web.cast.speech_inputs.check_speech_input",
            wraps=speech_inputs.check_speech_input,
        ) as graph:
            for revision_id in (
                "proven-revision",
                "proven-revision",
                "other-revision",
                "other-revision",
            ):
                cast_runtime.validate_retained_cast_resolution(
                    session,
                    sid,
                    plan.c.binding,
                    settings,
                    resolved,
                    {},
                    _pending_proof=pending,
                    _pending_revision_id=revision_id,
                    _proofs=proofs,
                )
    # A hit skips the pending proof, another revision is proven on its own, and
    # a pending proof that declines falls through to the graph check once.
    assert calls == ["proven-revision", "other-revision"]
    assert graph.call_count == 1


def test_identity_pass_repeats_no_lookup_or_copy_per_segment(varied_plan):
    plan, actor = varied_plan
    full = work_pass(plan, actor, _factory(plan))
    half = work_pass(plan, actor, _factory(plan), segment_ids=plan.ids[:6])
    # Six more segments that repeat the first six kinds add nothing, and the
    # whole pass looks each thing up at most a small constant number of times.
    assert full == half, (full, half)
    assert full.package_metadata <= 2 and full.endpoint_lookups <= 2, full
    assert full.controls_copies <= 2, full
    assert full.character_validations <= 12, full
    with _count_work() as reference:
        reference_pass(plan, actor, _factory(plan))
    assert reference.package_metadata >= len(KINDS) and reference.controls_copies >= len(KINDS)
    assert reference.character_validations > full.character_validations


def test_cast_freeze_repeats_no_lookup_or_copy_per_segment(varied_plan):
    plan, actor = varied_plan
    out: list[Work] = []
    _freeze_fresh(plan, actor, reference=False, work_out=out)
    work = out[0]
    assert work.package_metadata <= 2 and work.endpoint_lookups <= 2, work
    # The controls are copied once for the shared segments and once for the snapshot.
    assert work.controls_copies <= 4 < len(KINDS), work
    assert work.character_validations <= 12, work
    reference_out: list[Work] = []
    _freeze_fresh(plan, actor, reference=True, work_out=reference_out)
    assert reference_out[0].controls_copies >= len(KINDS), reference_out[0]


@dataclass
class SharedWork:
    """XML parses in the cast freeze's remap and the render planner, and
    provider registries built by the cast runtime."""

    parses: int = 0
    registries: int = 0


@contextmanager
def _count_shared_work():
    work = SharedWork()
    real_parse = generation_rendering.parse_speech_markup
    real_cast_parse = cast_runtime.parse_speech_markup
    real_registry = cast_runtime.TtsProviderRegistry

    def parse(*args, **kwargs):
        work.parses += 1
        return real_parse(*args, **kwargs)

    def cast_parse(*args, **kwargs):
        work.parses += 1
        return real_cast_parse(*args, **kwargs)

    def registry(*args, **kwargs):
        work.registries += 1
        return real_registry(*args, **kwargs)

    with ExitStack() as stack:
        stack.enter_context(patch.object(generation_rendering, "parse_speech_markup", parse))
        stack.enter_context(patch.object(cast_runtime, "parse_speech_markup", cast_parse))
        stack.enter_context(patch.object(cast_runtime, "TtsProviderRegistry", registry))
        yield work


def _unshared(stack: ExitStack) -> None:
    """The identity pass as it was before it shared the freeze's parse and one registry."""

    def build_render_parts(*args, **kwargs):
        kwargs["_parsed_markup"] = None
        return _build_render_parts(*args, **kwargs)

    stack.enter_context(
        patch.object(generation_rendering, "build_render_parts", build_render_parts)
    )
    stack.enter_context(
        patch.object(cast_runtime, "validate_retained_cast_resolution", _without_proof_memo)
    )


@pytest.mark.parametrize("scoped", [False, True])
def test_a_context_freeze_shares_its_parse_and_registry_without_changing_identities(
    varied_plan,
    scoped,
):
    plan, actor = varied_plan
    ids = plan.ids[2:8] if scoped else plan.ids
    scope = ids if scoped else None
    with _count_shared_work() as reference_work, ExitStack() as stack:
        _unshared(stack)
        reference, _context = _context_identities(plan, actor, ids, scope=scope)
    with _count_shared_work() as work:
        identities, _context = _context_identities(plan, actor, ids, scope=scope)
    assert identities == reference
    assert all("performance_error" not in value for value in identities.values()), identities
    assert len({value["settings_hash"] for value in identities.values()}) >= 3
    with_xml = sum(1 for segment_id in ids if KINDS[plan.ids.index(segment_id)] != "narration")
    # Measured before the sharing, whole plan: 20 planner parses (one by the
    # cast freeze's render planning and one by the identity render for each of
    # the 10 XML segments) and 14 provider registries (2 for each of the 2 cast
    # keys the freeze resolved, 1 for each of the 10 retained pin checks of the
    # identity render). Now one remap parse per XML block is all: 10 and 1. The
    # unshared pass loses the memo for both renders, 30. For the 6-segment
    # page: 5 and 15, and 1 registry either way.
    assert work.parses == with_xml and reference_work.parses == 3 * with_xml, (work, reference_work)
    assert work.registries == 1, work
    assert reference_work.registries > len(ids), reference_work


def test_revision_detail_reuses_takes_stamped_by_the_unshared_pass(varied_plan):
    """Reuse counts are unchanged: takes stamped with the identities of the pass
    before the sharing are all reusable in a revision detail read now."""
    plan, actor = varied_plan
    with ExitStack() as stack:
        _unshared(stack)
        stamped = _whole_plan_identities(plan, actor)
    sid = plan.c.p.source["id"]
    with plan.c.r.f.case.database.immediate_session() as session:
        ownership = resolve_artifact_ownership(session, session_id=sid)
        for segment_id in plan.ids:
            artifact = m.Artifact(
                session_id=sid,
                workspace_id=ownership.workspace_id,
                project_id=ownership.project_id,
                kind="audio",
                role="generation_take",
                relative_path=f"test/{segment_id}.wav",
                content_hash="a" * 64,
                metadata_json={IDENTITY_KEY: stamped[segment_id]},
            )
            session.add(artifact)
            session.flush()
            plan_blocks.block_by_id(session, segment_id).status = "completed"
            session.add(
                m.AudioTake(
                    generation_segment_id=segment_id,
                    artifact_id=artifact.id,
                    status="completed",
                    is_active=True,
                    duration_ms=100,
                )
            )
    from pandrator.web.generation.generation_review import revision_detail

    with execution_actor_scope(actor), _count_shared_work() as work:
        detail = revision_detail(plan.c.r.f.case.database, sid, plan.revision_id)["revision"]
    assert detail["reusable_segment_count"] == len(plan.ids)
    assert detail["stale_segment_count"] == detail["audio_identity_unknown_segment_count"] == 0
    assert work.parses == sum(1 for kind in KINDS if kind != "narration"), work


def test_freezing_neither_mutates_the_controls_nor_changes_the_snapshot(varied_plan):
    from copy import deepcopy

    from pandrator.web.cast.generation_controls import get_generation_controls

    plan, actor = varied_plan
    sid = plan.c.p.source["id"]
    received: list[tuple[Any, Any]] = []

    def recording(*args, **kwargs):
        controls = get_generation_controls(*args, **kwargs)
        received.append((controls, deepcopy(controls)))
        return controls

    with execution_actor_scope(actor), _factory(plan)() as session:
        before = deepcopy(get_generation_controls(session, sid))
        scoped = {plan.ids[1]: deepcopy(before)}
        scoped[plan.ids[1]]["cast"] = {}
        passed = deepcopy(scoped)
        settings = performance_runtime_settings(plan.snapshot)
        frozen = []
        for _attempt in range(2):
            snapshot = deepcopy(plan.snapshot)
            with patch.object(cast_runtime, "get_generation_controls", recording):
                cast_runtime.freeze_cast_snapshot(
                    session,
                    plan.revision_id,
                    snapshot,
                    settings,
                    controls_by_segment=scoped,
                )
            frozen.append(snapshot["generation_control_snapshot"])
        # The object each freeze actually received is untouched by it.
        assert len(received) == 2
        for controls, original in received:
            assert controls == original == before
        assert scoped == passed
    assert frozen[0] == frozen[1]
    entries = frozen[0]["segments"]
    assert entries[plan.ids[1]]["controls"]["cast"] == {}
    assert all("controls" not in entries[i] for i in plan.ids if i != plan.ids[1])
    assert frozen[0]["controls"] == before


def test_a_package_without_a_tts_route_raises_each_time_and_is_not_remembered():
    settings = {"service": "audio.cpp", "model": "edit_only_package", "language": "en"}
    package = {"language_support_by_operation": {"edit": {"languages": ["en"]}}}
    cache: dict = {}
    with patch.object(audio_cpp_catalogue, "package_metadata", return_value=package) as lookup:
        for _attempt in range(2):
            with pytest.raises(ValueError, match="has no text-to-speech request route"):
                tts_language_preflight.validate_tts_language(settings, _service_config_cache=cache)
    assert lookup.call_count == 2
    assert not any(key[0] == "tts_language_support" for key in cache)


def test_unknown_models_and_missing_models_are_remembered_with_their_record():
    cache: dict = {}
    for settings in (
        {"service": "Silero", "silero_model": "v9_not_a_model"},
        {"service": "future-service"},
    ):
        first = tts_language_preflight.resolve_tts_language_support(
            settings,
            _service_config_cache=cache,
        )
        again = tts_language_preflight.resolve_tts_language_support(
            settings,
            _service_config_cache=cache,
        )
        assert first == again == tts_language_preflight.resolve_tts_language_support(settings)
    with patch.object(
        tts_language_preflight,
        "_selected_endpoint",
        side_effect=AssertionError("a remembered lookup was repeated"),
    ):
        tts_language_preflight.resolve_tts_language_support(
            {"service": "future-service"},
            _service_config_cache=cache,
        )


_ENDPOINTS = [
    {
        "id": name,
        "api_base": f"http://{name}.example/v1",
        "adapter": "openai_compatible",
        "default_model": f"model-{name}",
    }
    for name in ("alpha", "beta")
]
# Alpha's model moved: the same selectors, different catalogue inputs.
_MOVED_ENDPOINTS = [{**_ENDPOINTS[0], "default_model": "model-gamma"}, _ENDPOINTS[1]]
# Each setting the lookup reads, and the catalogue inputs, separate at least
# one pair of variants that differ in nothing else.
_LANGUAGE_VARIANTS = [
    {"service": "audio.cpp", "model": "qwen3_tts_1_7b_base_q8_0"},
    {"service": "audio.cpp", "model": "magpie_tts_q8_0"},
    {"service": "Silero", "silero_model": "v3_en"},
    {"service": "Silero", "silero_model": "v5_cis_base"},
    {"service": "Silero", "model": "v3_en"},
    {"service": "ElevenLabs", "model": "v3_en"},
    {"silero_model": "v3_en"},
    {"tts_service": "Silero", "silero_model": "v3_en"},
    {"tts_service": "Silero", "silero_model": "v5_cis_base"},
    {"service": "Silero", "xtts_model": "v3_en"},
    {"service": "Silero", "xtts_model": "v5_cis_base"},
    {"service": "ElevenLabs", "elevenlabs_model": "eleven_multilingual_v2"},
    {"service": "ElevenLabs", "elevenlabs_model": "eleven_flash_v2_5"},
    {"service": "audio.cpp", "model": "magpie_tts_q8_0", "audio_cpp_base_url": "http://a:1"},
    {"service": "zzz", "openai_audio_endpoint": "alpha", "provider_configs": _ENDPOINTS},
    {"service": "zzz", "openai_audio_endpoint": "beta", "provider_configs": _ENDPOINTS},
    {"service": "zzz", "openai_audio_endpoint": "alpha", "provider_configs": _MOVED_ENDPOINTS},
]


def _remember_variants() -> tuple[int, dict]:
    """Look every variant up in one cache; return the distinct keys and the cache."""
    cache: dict = {}
    for settings in _LANGUAGE_VARIANTS:
        remembered = tts_language_preflight.resolve_tts_language_support(
            settings,
            _service_config_cache=cache,
        )
        assert remembered == tts_language_preflight.resolve_tts_language_support(settings)
    return len({key for key in cache if key[0] == "tts_language_support"}), cache


class _NoCatalogueKey:
    """The catalogue module with its cache key dropped from the language memo."""

    def __getattr__(self, name: str) -> Any:
        return getattr(tts_service_catalogue, name)

    @staticmethod
    def _service_config_cache_key(_settings, _cache=None) -> str:
        return ""


def test_language_support_is_keyed_by_every_setting_it_reads():
    count, cache = _remember_variants()
    assert count == len(_LANGUAGE_VARIANTS)
    by_endpoint = [
        tts_language_preflight.resolve_tts_language_support(
            {"service": "zzz", "openai_audio_endpoint": name, "provider_configs": configs},
            _service_config_cache=cache,
        )["model_id"]
        for name, configs in (
            ("alpha", _ENDPOINTS),
            ("beta", _ENDPOINTS),
            ("alpha", _MOVED_ENDPOINTS),
        )
    ]
    assert by_endpoint == ["model-alpha", "model-beta", "model-gamma"]


@pytest.mark.parametrize(
    "dropped",
    [*tts_language_preflight._LANGUAGE_SUPPORT_SETTING_KEYS, "catalogue"],
)
def test_language_variants_notice_any_key_component_dropped(dropped):
    """Without any one key component, two variants share a memo entry."""
    if dropped == "catalogue":
        narrowed = patch.object(tts_language_preflight, "catalogue", _NoCatalogueKey())
    else:
        narrowed = patch.object(
            tts_language_preflight,
            "_LANGUAGE_SUPPORT_SETTING_KEYS",
            tuple(
                name
                for name in tts_language_preflight._LANGUAGE_SUPPORT_SETTING_KEYS
                if name != dropped
            ),
        )
    with narrowed, pytest.raises(AssertionError):
        count, _cache = _remember_variants()
        assert count == len(_LANGUAGE_VARIANTS)


def test_a_remembered_language_support_is_a_private_copy():
    cache: dict = {}
    settings = {"service": "audio.cpp", "model": "qwen3_tts_1_7b_base_q8_0"}
    first = tts_language_preflight.resolve_tts_language_support(
        settings,
        _service_config_cache=cache,
    )
    assert first
    expected = copy.deepcopy(first)
    first.clear()
    again = tts_language_preflight.resolve_tts_language_support(
        settings,
        _service_config_cache=cache,
    )
    assert again == expected
    again.clear()
    assert (
        tts_language_preflight.resolve_tts_language_support(
            settings,
            _service_config_cache=cache,
        )
        == expected
    )


def test_cast_voice_resolution_remembers_validated_controls_by_identity():
    from pandrator.web.cast.generation_controls import resolve_cast_voice

    controls = {
        "characters": [{"id": "fred", "display_name": "Fred"}],
        "cast": {"characters": {"fred": {"voice": "fred-voice"}}, "narrator": {"voice": "nar"}},
    }
    memo: dict = {}
    with _count_work() as work:
        first = resolve_cast_voice(controls, speaker_id="fred", dialogue=True, _validated=memo)
        again = resolve_cast_voice(controls, speaker_id="fred", dialogue=True, _validated=memo)
        narrator = resolve_cast_voice(controls, _validated=memo)
    assert work.character_validations == 1
    assert first == again == resolve_cast_voice(controls, speaker_id="fred", dialogue=True)
    assert narrator == resolve_cast_voice(controls)
    first["binding"]["voice"] = "changed"
    assert resolve_cast_voice(controls, speaker_id="fred", _validated=memo) == again
    # Another characters list is validated on its own, whatever the memo holds.
    other = {
        **controls,
        "characters": [{"id": "wilma", "display_name": "Wilma"}],
        "cast": controls["cast"],
    }
    with pytest.raises(ValueError, match="Unknown character ID: fred"):
        resolve_cast_voice(other, speaker_id="fred", _validated=memo)
    assert resolve_cast_voice(other, speaker_id="wilma", _validated=memo)["source"] == "narrator"


def test_cast_voice_resolution_does_not_remember_a_failed_validation():
    from pandrator.web.cast.generation_controls import resolve_cast_voice

    controls = {"characters": [{"id": "fred", "display_name": "Fred"}] * 2, "cast": {}}
    memo: dict = {}
    for _attempt in range(2):
        with pytest.raises(ValueError, match="Duplicate character ID: fred"):
            resolve_cast_voice(controls, _validated=memo)
    assert memo == {}
    controls = {
        "characters": [{"id": "fred", "display_name": "Fred"}],
        "cast": {"narrator": "not a binding"},
    }
    for _attempt in range(2):
        with pytest.raises(ValueError):
            resolve_cast_voice(controls, _validated=memo)
    assert "cast" not in memo


def test_cache_keys_read_catalogue_inputs_from_any_mapping():
    # The language and capability memos key on the catalogue inputs, and their
    # callers may pass any read-only Mapping, not only a dict.
    from types import MappingProxyType

    key = tts_service_catalogue._service_config_cache_key
    settings = {"service": "audio_cpp", "provider_configs": {"local": {"enabled": True}}}
    changed = {**settings, "provider_configs": {"local": {"enabled": False}}}
    assert key(MappingProxyType(settings)) == key(settings)
    assert key(MappingProxyType(settings)) != key(MappingProxyType(changed))


def test_language_support_reads_a_provider_override_from_any_mapping():
    # The catalogue builder and the cache key must read a read-only Mapping the
    # same way, or a proxy and a dict would share one entry for different models.
    from types import MappingProxyType

    resolve = tts_language_preflight.resolve_tts_language_support
    settings = {
        "service": "silero",
        "tts_service": "silero",
        "provider_configs": [{"id": "silero", "default_model": "v3_en"}],
    }
    shared: dict = {}
    through_proxy = resolve(MappingProxyType(settings), _service_config_cache=shared)
    through_dict = resolve(settings, _service_config_cache=shared)
    uncached = resolve(settings, _service_config_cache={})
    assert uncached is not None and uncached["model_id"] == "v3_en"
    assert through_proxy == uncached
    assert through_dict == uncached
