"""The stored hash of a block's own content, and the revision signature built from it."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import threading
import uuid
from pathlib import Path
from unittest.mock import patch

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import select, update
from sqlalchemy.engine import URL
from sqlalchemy.orm import load_only

from pandrator.logic.llm_handler import ChatCompletionResult
from pandrator.web import models as m
from pandrator.web import plan_blocks
from pandrator.web import speech_plan_context as context
from pandrator.web.database import Database, upgrade_database
from pandrator.web.project_speech_references import (
    clear_project_speech_reference,
    put_project_speech_reference,
)
from pandrator.web.projects.identity import session_project
from pandrator.web.sessions import SessionService
from pandrator.web.speech_plan_context import (
    CONTENT_FIELDS,
    SIGNATURE_FIELDS,
    SIGNATURE_PREFIX,
    STALE_SIGNATURE_PREFIX,
    legacy_plan_signature,
    plan_signature,
    signature_matches,
)
from pandrator.web.speech_selection import get_speech_selection_context
from pandrator.web.workflow_handlers import WorkflowHandlers
from tests.test_performance_plans import _adopted, adopt, create, get  # noqa: PLC0414
from tests.test_performance_plans import case as case
from tests.web_test_support import prepare_web_test_data_root

ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS = ROOT / "pandrator/web/migrations"
PREVIOUS = "0091_block_parents"
TARGET = "0092_block_content_hash"
TEXTS = (
    "The request was rejected.",
    "Yet this defeat would be temporary.",
    "Membership doubled soon afterwards.",
)


def _book(database: Database, texts=TEXTS[:2]) -> tuple[str, str, list[str]]:
    """A session with one revision and one block per text."""

    record = SessionService(database).create("Block hashes", source_language="en")
    with database.session() as session:
        plan = m.GenerationPlan(session_id=record.id)
        session.add(plan)
        session.flush()
        revision = m.GenerationPlanRevision(
            plan_id=plan.id, revision_number=1, content_hash="hash-1"
        )
        session.add(revision)
        session.flush()
        rows = plan_blocks.add_blocks(
            session,
            revision.id,
            [({"ordinal": index, "text": text}, None) for index, text in enumerate(texts)],
        )
        session.flush()
        return record.id, revision.id, [row.id for row in rows]


@pytest.fixture
def book(tmp_path):
    paths = prepare_web_test_data_root(tmp_path)
    database = Database(paths.database)
    session_id, revision_id, block_ids = _book(database)
    try:
        yield database, session_id, revision_id, block_ids
    finally:
        database.dispose()


def _readable(session, block_id: str) -> dict:
    """The ten content fields of a block, as the ORM reads them."""

    block = plan_blocks.block_by_id(session, block_id)
    assert block is not None
    return {name: getattr(block, name) for name in CONTENT_FIELDS}


def _signatures(session, revision_id: str) -> tuple[str, str]:
    return plan_signature(session, revision_id), legacy_plan_signature(session, revision_id)


def _revision_with(database: Database, session_id: str, number: int, block_ids: list[str]) -> str:
    """A revision that lists the given blocks again, in the same order."""

    with database.session() as session:
        plan = session.scalar(
            select(m.GenerationPlan).where(m.GenerationPlan.session_id == session_id)
        )
        assert plan is not None
        revision = m.GenerationPlanRevision(
            plan_id=plan.id, revision_number=number, content_hash=f"hash-{number}"
        )
        session.add(revision)
        session.flush()
        plan_blocks.list_blocks(
            session,
            revision.id,
            [(block_id, index, None, False) for index, block_id in enumerate(block_ids)],
        )
        session.flush()
        return revision.id


# 1. Every writer of a block row stores the hash of the block it writes.


def test_add_blocks_stores_the_hash_of_each_block_it_writes(book):
    database, _session_id, revision_id, block_ids = book
    with database.session() as session:
        for block_id in block_ids:
            block = plan_blocks.block_in_revision(session, revision_id, block_id)
            assert block is not None
            assert block.content_hash == plan_blocks.block_content_hash(_readable(session, block_id))


def test_a_block_built_by_hand_stores_the_hash_its_defaults_give(book):
    database, _session_id, revision_id, _block_ids = book
    with database.session() as session:
        plan = session.scalar(select(m.GenerationPlan))
        assert plan is not None
        block = m.GenerationSegment(
            plan_id=plan.id,
            plan_revision_id=revision_id,
            ordinal=9,
            text="By hand.",
        )
        session.add(block)
        session.flush()
        # The fields the caller never set are the values the column defaults
        # give the row, so the hash describes what a later read sees.
        assert (block.node_kind, block.speech_plan_json, block.silence_after_ms) == (
            "paragraph",
            {},
            0,
        )
        assert block.content_hash == plan_blocks.block_content_hash(
            _readable(session, block.id)
        )


def test_a_block_built_with_another_blocks_hash_stores_its_own(book):
    database, _session_id, revision_id, block_ids = book
    with database.session() as session:
        source = plan_blocks.block_by_id(session, block_ids[0])
        assert source is not None
        block = m.GenerationSegment(
            plan_id=source.plan_id,
            plan_revision_id=revision_id,
            ordinal=9,
            text="Copied, then changed.",
            content_hash=source.content_hash,
        )
        session.add(block)
        session.flush()
        assert block.content_hash != source.content_hash
        assert block.content_hash == plan_blocks.block_content_hash(
            _readable(session, block.id)
        )


def test_an_update_of_a_block_loaded_in_part_stores_the_hash_of_the_whole_row(book):
    database, _session_id, revision_id, block_ids = book
    with database.session() as session:
        block = session.scalars(
            select(m.GenerationSegment)
            .where(
                m.GenerationSegment.plan_revision_id == revision_id,
                m.GenerationSegment.id == block_ids[0],
            )
            .options(load_only(m.GenerationSegment.status))
        ).one()
        # The other nine content fields were never loaded.
        block.text = "Only this field was touched."
        session.flush()
    with database.session() as session:
        stored = session.scalar(
            select(m.generation_blocks_table.c.content_hash).where(
                m.generation_blocks_table.c.id == block_ids[0]
            )
        )
        assert stored == plan_blocks.block_content_hash(_readable(session, block_ids[0]))
        assert plan_signature(session, revision_id)


def test_the_old_importer_loads_the_module_that_keeps_block_hashes():
    """It builds blocks by hand, in a process that may have loaded nothing else."""

    code = (
        "import sys, pandrator.web.legacy_migration; "
        "assert 'pandrator.web.block_content' in sys.modules"
    )
    subprocess.run(
        [sys.executable, "-c", code],
        check=True,
        env={**os.environ, "PYTHONPATH": str(ROOT), "PYTHONNOUSERSITE": "1"},
    )


def test_insert_block_rows_stores_the_hash_of_each_row_it_inserts(book):
    database, session_id, revision_id, block_ids = book
    _revision_with(database, session_id, 2, block_ids)
    with database.session() as session:
        plan_id = session.scalar(
            select(m.GenerationPlan.id).where(m.GenerationPlan.session_id == session_id)
        )
        third = m.GenerationPlanRevision(
            plan_id=plan_id, revision_number=3, content_hash="hash-3"
        )
        session.add(third)
        session.flush()
        rows = plan_blocks.revision_block_rows(session, [revision_id])
        copies = [{**row, "id": str(uuid.uuid4()), "plan_revision_id": third.id} for row in rows]
        plan_blocks.insert_block_rows(session, copies)
        session.flush()
        assert [row["id"] for row in plan_blocks.revision_block_rows(session, [third.id])] == [
            row["id"] for row in copies
        ]
        for row in copies:
            block = session.get_one(m.GenerationSegment, (third.id, row["id"]))
            assert block.content_hash == plan_blocks.block_content_hash(
                _readable(session, row["id"])
            )


# 2. A change of content moves the hash; a change of run state or place does not.


CONTENT_EDITS = {
    "text": "The request was rejected outright.",
    "optimized_text": "The request was rejected.",
    "node_kind": "heading",
    "speaker": "B",
    "language": "de",
    "silence_after_ms": 250,
    "source_segment_ids_json": [1, 2],
    "speech_block_provenance_json": {"section_id": "one"},
    "speech_plan_json": {"status": "manual_topology"},
    "paragraph_break_after": True,
}
# Everything the signature reads around a block's content, and its place.
OTHER_EDITS = {
    "voice": "A library voice",
    "status": "stale",
    "marked": True,
    "ordinal": 5,
    "removed": True,
}


@pytest.mark.parametrize("field", sorted(CONTENT_EDITS))
def test_an_orm_update_of_a_content_field_moves_the_hash(book, field):
    database, _session_id, _revision_id, block_ids = book
    assert field in CONTENT_FIELDS and field in SIGNATURE_FIELDS
    with database.session() as session:
        block = plan_blocks.block_by_id(session, block_ids[0])
        assert block is not None
        before = block.content_hash
        setattr(block, field, CONTENT_EDITS[field])
        session.flush()
        assert block.content_hash != before
        assert block.content_hash == plan_blocks.block_content_hash(
            _readable(session, block_ids[0])
        )


@pytest.mark.parametrize("field", sorted([*OTHER_EDITS, "voice_id"]))
def test_a_change_outside_the_content_leaves_the_hash(book, field):
    database, session_id, _revision_id, block_ids = book
    with database.session() as session:
        block = plan_blocks.block_by_id(session, block_ids[0])
        assert block is not None
        if field == "voice_id":
            workspace_id = session_project(session, session_id).workspace_id
            voice = m.Voice(workspace_id=workspace_id, name="A library voice")
            session.add(voice)
            session.flush()
            value = voice.id
        else:
            value = OTHER_EDITS[field]
        before = block.content_hash
        setattr(block, field, value)
        session.flush()
        assert block.content_hash == before
        assert block.content_hash == plan_blocks.block_content_hash(
            _readable(session, block_ids[0])
        )


# 3. The run-time optimisation pass writes the block every revision shares.


class _OptimisationPass:
    """The inline speech optimisation pass, with only its model stubbed."""

    def __init__(self, tmp_path: Path) -> None:
        self.temporary = tmp_path
        self.paths = prepare_web_test_data_root(tmp_path)
        self.database = Database(self.paths.database)
        self.session = SessionService(self.database).create(
            "Optimised blocks", workflow_kind="voiceover"
        )
        self.handlers = WorkflowHandlers(self.database, self.paths)
        self.hydration = patch.object(
            self.handlers,
            "_with_database_llm_settings",
            side_effect=self._hydrate,
        )
        self.hydration.start()

    @staticmethod
    def _hydrate(settings, _stage, *, session_id=None):
        return {
            **settings,
            "llm_provider_configs": [],
            "llm_default_model": "fixture/model",
            "tts_optimization_model": "fixture/model",
            "request_timeout_seconds": 30,
            "llm_concurrent_calls": 1,
            "llm_tts_batch_size": 1,
            "apply_reviewed_pronunciations": False,
        }

    @staticmethod
    def _response() -> ChatCompletionResult:
        return ChatCompletionResult(
            content=json.dumps({"items": [{"index": 0, "text": "Doctor Jones"}]}),
            usage={"prompt_tokens": 8, "completion_tokens": 5},
            cost=0.02,
            cost_source="fixture",
        )

    def close(self) -> None:
        self.hydration.stop()
        self.database.dispose()


def test_the_optimisation_pass_moves_the_signature_of_every_revision_that_lists_the_block(
    tmp_path,
):
    pass_ = _OptimisationPass(tmp_path)
    try:
        revision, block_ids = pass_.handlers._store_generation_plan(
            pass_.session.id, [{"text": "Dr. Jones", "language": "en"}], settings={}
        )
        assert len(block_ids) == 1
        shared_revision = _revision_with(
            pass_.database, pass_.session.id, 2, list(block_ids)
        )
        with pass_.database.session() as session:
            before = {
                revision: _signatures(session, revision),
                shared_revision: _signatures(session, shared_revision),
            }
        from types import SimpleNamespace

        from pandrator.web.speech_planning import SPEECH_PROMPT_REVISION

        planned = SimpleNamespace(
            text="Doctor Jones",
            plan={"prompt_revision": SPEECH_PROMPT_REVISION},
            responses=[],
        )
        with (
            patch(
                "pandrator.web.speech_planning.plan_speech_text",
                return_value=planned,
            ),
            patch.object(pass_.handlers, "_save_speech_plan_proposals", return_value=[]),
        ):
            output, _model = pass_.handlers._optimize_generation_texts(
                pass_.session.id,
                list(block_ids),
                ["Dr. Jones"],
                {
                    "llm_tts_optimization": True,
                    "apply_reviewed_pronunciations": False,
                    "speech_optimization_mode": "guarded",
                },
                threading.Event(),
                lambda *_args: None,
            )
        assert output == ["Doctor Jones"]
        with pass_.database.session() as session:
            after = {
                revision: _signatures(session, revision),
                shared_revision: _signatures(session, shared_revision),
            }
            stored = plan_blocks.block_by_id(session, block_ids[0]).content_hash
            assert stored == plan_blocks.block_content_hash(_readable(session, block_ids[0]))
        for revision_id in before:
            assert after[revision_id][0] != before[revision_id][0]
            assert after[revision_id][1] != before[revision_id][1]
        assert after[revision][0] == after[shared_revision][0]
    finally:
        pass_.close()


# 4. The signature is as sensitive as the one it replaces.


def _patch_segment(case, index, **changes) -> None:
    """Edit one block through the route's own writer."""

    with case["services"]["database"].session() as session:
        block = plan_blocks.block_by_id(session, case["segment_ids"][index])
        expected = block.revision
    case["services"]["generation"].update_segment(
        case["segment_ids"][index], expected, dict(changes)
    )


def _voice(case, name="A library voice") -> str:
    with case["services"]["database"].session() as session:
        voice = m.Voice(
            workspace_id=session_project(session, case["session_id"]).workspace_id,
            name=name,
        )
        session.add(voice)
        session.flush()
        return voice.id


def _save_reference(case, index, alias="Saved native voice") -> dict:
    """Put, then change, a project speech reference on one block."""

    identifier = case["segment_ids"][index]
    binding = {
        "adapter": "audio_cpp",
        "model": "qwen3_tts_1_7b_base_q8_0",
        "voice": alias,
        "display_name": alias,
    }
    with case["services"]["database"].session() as session:
        revision = put_project_speech_reference(
            session,
            case["session_id"],
            f"segment:{identifier}",
            selector={"voice": alias},
            binding=binding,
            pin=None,
            expected_revision=0,
            authorization_guard=lambda _session: None,
        )
        return {"selector": {"voice": alias}, "binding": binding, "revision": revision.revision}


def _change_reference(case, index, saved) -> None:
    with case["services"]["database"].session() as session:
        put_project_speech_reference(
            session,
            case["session_id"],
            f"segment:{case['segment_ids'][index]}",
            selector={"voice": "Another alias"},
            binding=saved["binding"],
            pin=None,
            expected_revision=saved["revision"],
            authorization_guard=lambda _session: None,
        )


def _clear_reference(case, index, saved) -> None:
    with case["services"]["database"].session() as session:
        clear_project_speech_reference(
            session,
            case["session_id"],
            f"segment:{case['segment_ids'][index]}",
            expected_revision=saved["revision"],
            authorization_guard=lambda _session: None,
        )


def _assign_voice(case, index, name="Doomed voice") -> str:
    voice_id = _voice(case, name)
    _patch_segment(case, index, voice_id=voice_id)
    return voice_id


def _set_block(case, index, **values) -> None:
    """The write the app itself makes when it creates or splits a block."""

    with case["services"]["database"].session() as session:
        block = plan_blocks.block_by_id(session, case["segment_ids"][index])
        for key, value in values.items():
            setattr(block, key, value)


def _split(case, index=2) -> None:
    case["services"]["generation"].revise_topology(
        case["session_id"],
        case["revision_id"],
        {"action": "split", "segment_id": case["segment_ids"][index], "cursor": 8},
    )


def _reference_steps(case, index, action: str):
    """Put, change or clear a saved project speech reference on one block."""

    saved: dict = {}

    def setup() -> None:
        if action != "put":
            saved.update(_save_reference(case, index))

    def change() -> None:
        if action == "put":
            _save_reference(case, index)
        elif action == "change":
            _change_reference(case, index, saved)
        else:
            _clear_reference(case, index, saved)

    return setup, change


def _voice_delete_steps(case, index, *, referenced: bool):
    """Give a block a library voice, then delete that voice from the library."""

    doomed: dict = {}

    def setup() -> None:
        doomed["voice_id"] = _voice(case, "Doomed voice")
        _patch_segment(case, index, voice_id=doomed["voice_id"])
        if referenced:
            _save_reference(case, index)

    def change() -> None:
        # The foreign key nulls ``voice_id`` in the database without going
        # through the block class, which is why the signature reads it live.
        with case["services"]["database"].session() as session:
            session.delete(session.get_one(m.Voice, doomed["voice_id"]))

    return setup, change


def _steps(make_change):
    """A step that has nothing to prepare before the revision is read."""

    return lambda case: ((lambda: None), (lambda: make_change(case)))


# Each entry builds, for one case, the setup step and the change itself; the
# revision is read between them.
EDITS = {
    **{
        f"patch:{field}": _steps(
            lambda case, field=field, value=value: _patch_segment(
                case, 0, **{field: value}
            )
        )
        for field, value in {
            "text": "The request was rejected outright.",
            "optimized_text": "The request was rejected.",
            "node_kind": "heading",
            "paragraph_break_after": True,
            "language": "de",
            "silence_after_ms": 250,
            "removed": True,
        }.items()
    },
    **{
        f"orm:{field}": _steps(
            lambda case, field=field, value=value: _set_block(
                case, 0, **{field: value}
            )
        )
        for field, value in {
            "speaker": "B",
            "source_segment_ids_json": [7],
            "speech_block_provenance_json": {"section_id": "one"},
            "speech_plan_json": {"status": "manual_topology"},
        }.items()
    },
    "patch:voice": _steps(
        lambda case: _patch_segment(case, 1, voice="A library voice")
    ),
    "patch:voice_id": _steps(lambda case: _patch_segment(case, 1, voice_id=_voice(case))),
    "reference:put": lambda case: _reference_steps(case, 1, "put"),
    "reference:change": lambda case: _reference_steps(case, 1, "change"),
    "reference:clear": lambda case: _reference_steps(case, 1, "clear"),
    "voice:deleted_with_a_reference": lambda case: _voice_delete_steps(
        case, 1, referenced=True
    ),
    "voice:deleted_without_a_reference": lambda case: _voice_delete_steps(
        case, 1, referenced=False
    ),
}
# A saved reference carries the choice, so deleting the library voice it names
# changes nothing the signature reads.
UNMOVED = {"voice:deleted_with_a_reference"}


@pytest.mark.parametrize("edit", sorted(EDITS))
def test_the_signature_changes_exactly_when_the_legacy_one_does(case, edit):
    setup, change = EDITS[edit](case)
    setup()
    with case["services"]["database"].session() as session:
        before_signature, before_legacy = _signatures(session, case["revision_id"])
        before_blocks = context.plan_signature_parts(session, case["revision_id"])[1]
        before_legacy_blocks = context.legacy_plan_signature_parts(
            session, case["revision_id"]
        )[1]
    change()
    with case["services"]["database"].session() as session:
        signature, legacy = _signatures(session, case["revision_id"])
        blocks = context.plan_signature_parts(session, case["revision_id"])[1]
        legacy_blocks = context.legacy_plan_signature_parts(session, case["revision_id"])[1]
    assert (signature != before_signature) is (edit not in UNMOVED)
    assert (legacy != before_legacy) is (signature != before_signature)
    changed = {key for key, value in blocks.items() if before_blocks.get(key) != value}
    changed_legacy = {
        key for key, value in legacy_blocks.items() if before_legacy_blocks.get(key) != value
    }
    assert changed == changed_legacy


def test_a_split_moves_both_signatures_of_the_revision_it_writes(case):
    with case["services"]["database"].session() as session:
        before = _signatures(session, case["revision_id"])
        before_blocks = context.plan_signature_parts(session, case["revision_id"])[1]
        before_legacy_blocks = context.legacy_plan_signature_parts(
            session, case["revision_id"]
        )[1]
    _split(case)
    with case["services"]["database"].session() as session:
        active = session.scalar(
            select(m.GenerationPlan.active_revision_id).where(
                m.GenerationPlan.session_id == case["session_id"]
            )
        )
        after = _signatures(session, active)
        blocks = context.plan_signature_parts(session, active)[1]
        legacy_blocks = context.legacy_plan_signature_parts(session, active)[1]
    assert after[0] != before[0] and after[1] != before[1]
    changed = {key for key, value in blocks.items() if before_blocks.get(key) != value}
    changed_legacy = {
        key for key, value in legacy_blocks.items() if before_legacy_blocks.get(key) != value
    }
    assert changed == changed_legacy


def test_writing_a_block_without_changing_it_moves_neither_signature(case):
    with case["services"]["database"].session() as session:
        before = _signatures(session, case["revision_id"])
    _patch_segment(case, 0, text=TEXTS[0])
    with case["services"]["database"].session() as session:
        assert _signatures(session, case["revision_id"]) == before


# 5. A durable signature is compared in the format it was written in.


def test_signature_matches_reads_both_formats_and_refuses_an_empty_value(book):
    database, _session_id, revision_id, _block_ids = book
    with database.session() as session:
        live = plan_signature(session, revision_id)
        legacy = legacy_plan_signature(session, revision_id)
        assert live.startswith(SIGNATURE_PREFIX) and not legacy.startswith(SIGNATURE_PREFIX)
        assert signature_matches(session, revision_id, live) is True
        assert signature_matches(session, revision_id, live, live=live) is True
        assert signature_matches(session, revision_id, legacy) is True
        assert signature_matches(session, revision_id, "not-a-signature") is False
        assert signature_matches(session, revision_id, "") is False
        assert signature_matches(session, revision_id, None) is False
        assert signature_matches(session, revision_id, live, live=legacy) is False


# 6. A plan adopted before the upgrade still fits, and is restamped in place.


def _adopt_xml_plan(case) -> dict:
    plan = create(case, annotation_format="xml")
    items = [
        {
            "segment_id": identifier,
            "speech_xml": f'<segment id="{identifier}"><em>calm</em>{text}</segment>',
            "locked": True,
        }
        for identifier, text in zip(case["segment_ids"], TEXTS, strict=True)
    ]
    response = case["post"](
        "/" + plan["id"],
        {"expected_version": plan["version"], "items": items},
        method="patch",
    )
    assert response.status_code == 200, response.get_json()
    return adopt(case, get(case, {"id": plan["id"]}))


def test_a_plan_adopted_before_the_upgrade_still_fits_and_is_restamped_on_a_split(case):
    adopted = _adopt_xml_plan(case)
    with case["services"]["database"].session() as session:
        legacy = legacy_plan_signature(session, case["revision_id"])
        plan = session.get_one(m.PerformancePlan, adopted["id"])
        plan.base_signature = legacy
        session.flush()
        assert legacy != plan_signature(session, case["revision_id"])
    # It still fits the revision it was made for.
    assert get(case, adopted)["stale"] is False
    # The inspector accepts it.
    with case["services"]["database"].session() as session:
        block = plan_blocks.block_by_id(session, case["segment_ids"][0])
        expected = block.revision
        result = get_speech_selection_context(
            case["services"],
            session,
            case["session_id"],
            {
                "revision_id": case["revision_id"],
                "segment_id": case["segment_ids"][0],
                "expected_segment_revision": expected,
                "start": 0,
                "end": 1,
            },
        )
    assert result["selection"] == {"start": 0, "end": 1, "text": "T"}
    split = case["services"]["generation"].revise_topology(
        case["session_id"],
        case["revision_id"],
        {"action": "split", "segment_id": case["segment_ids"][2], "cursor": 8},
    )
    carried = get(case, {"id": split["carried_performance_plan_id"]})
    with case["services"]["database"].session() as session:
        stored = session.get_one(
            m.PerformancePlan, split["carried_performance_plan_id"]
        ).base_signature
        assert stored == plan_signature(session, split["plan_revision_id"])
        assert stored.startswith(SIGNATURE_PREFIX)
    assert carried["stale"] is False


def test_a_stale_stamp_from_before_the_upgrade_is_settled_by_the_first_carry(
    case, monkeypatch
):
    adopted = _adopt_xml_plan(case)
    old_stamp = "0" * 64
    with case["services"]["database"].session() as session:
        session.get_one(m.PerformancePlan, adopted["id"]).base_signature = old_stamp
    split = case["services"]["generation"].revise_topology(
        case["session_id"],
        case["revision_id"],
        {"action": "split", "segment_id": case["segment_ids"][2], "cursor": 8},
    )
    with case["services"]["database"].session() as session:
        source = session.get_one(m.PerformancePlan, adopted["id"])
        carried = session.get_one(m.PerformancePlan, split["carried_performance_plan_id"])
        assert source.base_signature == STALE_SIGNATURE_PREFIX + old_stamp
        assert carried.base_signature == source.base_signature

        def hashed_the_old_way(*_args, **_kwargs):
            raise AssertionError("the whole revision was hashed the old way")

        monkeypatch.setattr(context, "legacy_plan_signature", hashed_the_old_way)
        assert signature_matches(session, case["revision_id"], source.base_signature) is False
        assert (
            signature_matches(session, split["plan_revision_id"], carried.base_signature)
            is False
        )


def test_a_plan_stamped_before_the_upgrade_is_carried_when_a_block_gets_no_entry(case):
    """A fitting plan without markup: the halves of a split get no entry."""

    adopted = _adopted(case)
    with case["services"]["database"].session() as session:
        plan = session.get_one(m.PerformancePlan, adopted["id"])
        plan.base_signature = legacy_plan_signature(session, case["revision_id"])
    split = case["services"]["generation"].revise_topology(
        case["session_id"],
        case["revision_id"],
        {"action": "split", "segment_id": case["segment_ids"][2], "cursor": 8},
    )
    assert split["carried_performance_plan_id"] is not None
    with case["services"]["database"].session() as session:
        source = session.get_one(m.PerformancePlan, adopted["id"])
        carried = session.get_one(m.PerformancePlan, split["carried_performance_plan_id"])
        # The source fitted, so its stamp is now the current signature of its
        # own revision; the incomplete carried plan keeps that value and is
        # judged per block on the new one.
        assert source.base_signature == plan_signature(session, case["revision_id"])
        assert carried.base_signature == source.base_signature
        assert not signature_matches(
            session, split["plan_revision_id"], carried.base_signature
        )


# 7. A stale stored hash is loud when the check is on.


def test_a_stored_hash_overwritten_by_hand_makes_the_signature_raise(book, monkeypatch):
    database, _session_id, revision_id, block_ids = book
    monkeypatch.setenv("PANDRATOR_VERIFY_BLOCK_HASHES", "1")
    with database.session() as session:
        assert plan_signature(session, revision_id)
        session.execute(
            update(m.generation_blocks_table)
            .where(m.generation_blocks_table.c.id == block_ids[1])
            .values(content_hash="stale")
        )
        with pytest.raises(AssertionError, match=block_ids[1]):
            plan_signature(session, revision_id)
        with pytest.raises(AssertionError, match=block_ids[1]):
            context.plan_signature_parts(session, revision_id)
        with pytest.raises(AssertionError, match=block_ids[1]):
            context.block_hashes(session, revision_id, [block_ids[1]])
        # A block without a stored hash is hashed from its fields, not checked.
        session.execute(
            update(m.generation_blocks_table)
            .where(m.generation_blocks_table.c.id == block_ids[1])
            .values(content_hash=None)
        )
        assert plan_signature(session, revision_id)


# 8. The migration fills every row of a database written before the column.


def _config(path: Path) -> Config:
    result = Config()
    result.set_main_option("script_location", str(MIGRATIONS).replace("%", "%%"))
    result.set_main_option(
        "sqlalchemy.url",
        str(URL.create("sqlite", database=str(path))).replace("%", "%%"),
    )
    return result


VARIED_BLOCKS = (
    {
        "ordinal": 0,
        "text": "Plain.",
        "optimized_text": None,
    },
    {
        "ordinal": 1,
        "text": "Wide \u2014 \u00e9l\u00e8ve \u4f60\u597d \U0001f44b.",
        "optimized_text": "",
        "paragraph_break_after": True,
    },
    {
        "ordinal": 2,
        "text": "Nested.",
        "optimized_text": "Nested, optimised.",
        "speech_block_provenance_json": {
            "section_id": "nested",
            "manual_topology": {"parents": [1, "two"], "offset": 3},
            "source_cues": [{"reference": 1, "start_ms": 0, "flags": [True, None]}],
        },
        "speech_plan_json": {"version": 1, "status": "manual_topology", "list": [1, 2]},
        "source_segment_ids_json": [1, "two"],
    },
    {
        "ordinal": 3,
        "text": "Removed.\nSecond line.",
        "optimized_text": "Removed. Second line.",
        "removed": True,
    },
)


def test_the_migration_fills_every_block_written_before_the_column(tmp_path):
    paths = prepare_web_test_data_root(tmp_path)
    path = paths.database
    upgrade_database(path)
    database = Database(path)
    try:
        session_id, revision_id, block_ids = _book(database, ("placeholder",) * len(VARIED_BLOCKS))
        with database.session() as session:
            for block_id, values in zip(block_ids, VARIED_BLOCKS, strict=True):
                block = plan_blocks.block_in_revision(session, revision_id, block_id)
                assert block is not None
                for key, value in values.items():
                    setattr(block, key, value)
            session.flush()
    finally:
        database.dispose()

    command.downgrade(_config(path), PREVIOUS)
    with sqlite3.connect(path) as db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(generation_segments)")}
        assert "content_hash" not in columns
        assert db.execute("SELECT version_num FROM alembic_version").fetchone() == (PREVIOUS,)
        rows = [row[0] for row in db.execute("SELECT id FROM generation_segments")]

    command.upgrade(_config(path), TARGET)

    database = Database(path)
    try:
        with database.session() as session:
            assert sorted(rows) == sorted(session.scalars(select(m.GenerationSegment.id)))
            for block_id in rows:
                block = session.get_one(m.GenerationSegment, (revision_id, block_id))
                assert block.content_hash is not None
                assert block.content_hash == plan_blocks.block_content_hash(
                    _readable(session, block_id)
                )
            assert session.scalar(
                select(m.GenerationSegment.optimized_text).where(
                    m.GenerationSegment.text
                    == "Wide \u2014 \u00e9l\u00e8ve \u4f60\u597d \U0001f44b."
                )
            ) == ""
    finally:
        database.dispose()
