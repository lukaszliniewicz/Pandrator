"""A block's manual pause, set and cleared through the MCP segment tools.

A pause-only edit (``silence_after_ms`` alone, or with ``marked``) on the
active plan revision writes that block in place: no edit copy and no successor,
the same block ID, its takes and take reuse untouched, the adopted speaker plan
kept fitting, and assemblies marked out of date. Only re-assembly follows.
Every other edit keeps its edit copy.
"""

from __future__ import annotations

import tempfile
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError as JsonSchemaValidationError
from pydantic import ValidationError
from sqlalchemy import func, select

from pandrator.web.cast import plan_blocks
from pandrator.web.db import models as m
from pandrator.web.db.block_content import PAUSE_BEFORE_OVERRIDE_KEY
from pandrator.web.plans import performance_entries
from pandrator.web.plans.performance_plans import adopted_plan_fits
from pandrator.web.plans.speech_plan_context import plan_signature
from pandrator.web.plans.speech_plan_workspace import review_speech_plan
from pandrator_mcp.schemas.generation import (
    UpdateGenerationSegmentBatchItem,
    UpdateGenerationSegmentInput,
    UpdateGenerationSegmentsInput,
)
from pandrator_mcp.tools.generation import (
    update_generation_segment,
    update_generation_segments,
)
from tests.test_performance_plans import adopt, create, edit
from tests.test_performance_plans import case as case  # noqa: F401
from tests.test_playlist_pause_projection import (
    _assemble,
    _book,
    _complete_with_takes,
    _current_assembly,
    _pauses,
)

PAUSE_MS = 2222
# Block 0 is plain narration whose pause is the paragraph rule's 700 ms; the
# chapter marker follows block 1.
EDITED = 0
RULE_MS = 700
FIRST_MANIFEST = [700, 3000, 1750, 0]
FIRST_PLAYLIST = [700, 3000, 1750, 700]


class ApplicationError(Exception):
    def __init__(self, status: int, body: dict[str, Any]) -> None:
        super().__init__(f"{status}: {body}")
        self.status = status
        self.body = body


class FlaskApplication:
    """The two calls the MCP segment tools make, sent to the test app's routes."""

    def __init__(self, book: dict) -> None:
        self.book = book

    def _send(self, path: str, body: Any, headers: dict[str, str]) -> dict[str, Any]:
        response = self.book["client"].patch(
            path, json=body, headers={**self.book["headers"], **headers}
        )
        if response.status_code != 200:
            raise ApplicationError(response.status_code, response.get_json())
        return response.get_json()

    def update_generation_segment(
        self,
        segment_id: str,
        *,
        changes: dict[str, Any],
        expected_revision: int,
        idempotency_key: str,
    ) -> dict[str, Any]:
        return self._send(
            f"/api/v1/generation-segments/{segment_id}",
            changes,
            {"If-Match": f'"{expected_revision}"', "Idempotency-Key": idempotency_key},
        )

    def update_generation_segments(
        self, session_id: str, *, updates: list[dict[str, Any]], idempotency_key: str
    ) -> dict[str, Any]:
        return self._send(
            f"/api/v1/sessions/{session_id}/generation-segments",
            {"updates": updates},
            {"Idempotency-Key": idempotency_key},
        )


def _runtime(book: dict) -> SimpleNamespace:
    application = FlaskApplication(book)
    return SimpleNamespace(require_application=lambda: application)


def _block(book: dict, block_id: str, revision_id: str | None = None) -> m.GenerationSegment:
    with book["services"]["database"].session() as session:
        row = (
            plan_blocks.block_by_id(session, block_id)
            if revision_id is None
            else plan_blocks.block_in_revision(session, revision_id, block_id)
        )
        assert row is not None
        session.expunge(row)
        return row


def _single(book: dict, block_id: str, **arguments: Any):
    """``pandrator_update_generation_segment`` on the block's current revision counter."""

    return update_generation_segment(
        _runtime(book),
        UpdateGenerationSegmentInput(
            session_id=book["session_id"],
            segment_id=block_id,
            expected_revision=_block(book, block_id).revision,
            idempotency_key=str(uuid.uuid4()),
            **arguments,
        ),
    )


def _batch(book: dict, changes_by_block: dict[str, dict[str, Any]]):
    """``pandrator_update_generation_segments``, with the changes as an assistant sends them."""

    return update_generation_segments(
        _runtime(book),
        UpdateGenerationSegmentsInput.model_validate(
            {
                "session_id": book["session_id"],
                "idempotency_key": f"pause-batch:{uuid.uuid4()}",
                "updates": [
                    {
                        "id": block_id,
                        "revision": _block(book, block_id).revision,
                        "changes": changes,
                    }
                    for block_id, changes in changes_by_block.items()
                ],
            }
        ),
    )


def _state(book: dict) -> dict[str, Any]:
    """Everything a pause-only edit must leave as it is, read through the active revision."""

    services = book["services"]
    with services["database"].session() as session:
        plan = session.scalar(
            select(m.GenerationPlan).where(m.GenerationPlan.session_id == book["session_id"])
        )
        active = plan.active_revision_id
        blocks = {
            row.id: (
                row.ordinal,
                row.text,
                row.status,
                row.silence_after_ms,
                dict(row.speech_plan_json or {}),
            )
            for row in session.scalars(
                select(m.GenerationSegment)
                .where(m.GenerationSegment.plan_revision_id == active)
                .order_by(m.GenerationSegment.ordinal)
            )
        }
        takes = sorted(
            (
                take.id,
                take.generation_segment_id,
                take.status,
                take.is_active,
                take.generation_run_id,
                take.artifact_id,
            )
            for take in session.scalars(select(m.AudioTake))
        )
        run_takes = sorted(session.execute(select(m.generation_run_takes_table)).all())
        adopted = {}
        for performance in session.scalars(
            select(m.PerformancePlan).where(m.PerformancePlan.status == "adopted")
        ):
            adopted[performance.plan_revision_id] = {
                "id": performance.id,
                "units": performance_entries.unit_map(session, performance),
                "annotations": performance_entries.annotations(session, performance),
            }
        revisions = session.scalar(
            select(func.count())
            .select_from(m.GenerationPlanRevision)
            .where(m.GenerationPlanRevision.plan_id == plan.id)
        )
        fits = {revision_id: adopted_plan_fits(session, revision_id) for revision_id in adopted}
    reuse = {
        item["id"]: (item["audio_reuse_reason"], item["has_reusable_take"])
        for item in services["generation"].list_segments(
            book["session_id"], fields=["audio_reuse_reason", "has_reusable_take"]
        )["items"]
    }
    return {
        "active": active,
        "revisions": revisions,
        "blocks": blocks,
        "takes": takes,
        "run_takes": run_takes,
        "adopted": adopted,
        "fits": fits,
        "reuse": reuse,
    }


@pytest.fixture
def book(case) -> dict:
    """Four blocks with an adopted speaker plan, a completed run with takes, and its assembly."""

    book = _book(case)
    services = book["services"]
    services["workspace_settings"].update(book["session_id"], "output", 0, {"format": "wav"})
    adopt(book, edit(book, create(book)))
    run_id = services["generation"].start(book["session_id"])["id"]
    _complete_with_takes(book, run_id)
    assembly_id, manifest = _assemble(book, run_id)
    assert manifest == FIRST_MANIFEST
    assert _current_assembly(book, run_id) == assembly_id
    return {**book, "run_id": run_id, "assembly_id": assembly_id}


def _assert_only_the_pause_changed(before: dict, after: dict, block_id: str) -> None:
    """The same revision, blocks, takes and reuse; the plan follows the block and still fits."""

    assert after["active"] == before["active"]
    assert after["revisions"] == before["revisions"]
    assert list(after["blocks"]) == list(before["blocks"])
    for other, values in before["blocks"].items():
        if other != block_id:
            assert after["blocks"][other] == values
    ordinal, text, status, _stored, _plan = after["blocks"][block_id]
    assert (ordinal, text, status) == before["blocks"][block_id][:3]
    assert after["takes"] == before["takes"]
    assert after["run_takes"] == before["run_takes"]
    assert after["reuse"] == before["reuse"]
    assert set(after["adopted"]) == set(before["adopted"])
    for revision_id, plan in before["adopted"].items():
        followed = after["adopted"][revision_id]
        assert followed["id"] == plan["id"]
        assert followed["annotations"] == plan["annotations"]
        assert set(followed["units"]) == set(plan["units"])
        for other, unit in plan["units"].items():
            if other != block_id:
                assert followed["units"][other] == unit
    assert all(after["fits"].values()), after["fits"]


def _pause_of(book: dict, block_id: str) -> tuple[int, dict[str, Any]]:
    row = _block(book, block_id)
    return row.silence_after_ms, dict(row.speech_plan_json or {})


def test_single_tool_sets_and_clears_a_pause_in_place(book):
    block_id = book["segment_ids"][EDITED]
    stored_before, plan_before = _pause_of(book, block_id)
    before = _state(book)
    assert all(before["fits"].values())

    outcome = _single(book, block_id, silence_after_ms=PAUSE_MS)
    assert outcome.result["id"] == block_id
    assert not outcome.warnings
    after_set = _state(book)
    _assert_only_the_pause_changed(before, after_set, block_id)
    stored, plan = _pause_of(book, block_id)
    assert stored == PAUSE_MS
    assert plan["silence_override_ms"] == PAUSE_MS
    assert plan[PAUSE_BEFORE_OVERRIDE_KEY] == stored_before

    # The run's assembly is out of date; the playlist and re-assembling the
    # run that made the takes give the new pause, and nothing is synthesized.
    assert _current_assembly(book, book["run_id"]) is None
    assert _pauses(book, generation_run_id=book["run_id"]) == [PAUSE_MS, *FIRST_PLAYLIST[1:]]
    assert _pauses(book) == [PAUSE_MS, *FIRST_PLAYLIST[1:]]
    second_id, manifest = _assemble(book, book["run_id"])
    assert manifest == [PAUSE_MS, *FIRST_MANIFEST[1:]]
    assert _current_assembly(book, book["run_id"]) == second_id
    _assert_only_the_pause_changed(before, _state(book), block_id)

    cleared = _single(book, block_id, clear_silence_after=True)
    assert cleared.result["id"] == block_id
    after_clear = _state(book)
    _assert_only_the_pause_changed(before, after_clear, block_id)
    assert _pause_of(book, block_id) == (stored_before, plan_before)
    assert after_clear["blocks"][block_id] == before["blocks"][block_id]
    # The assembly with the new pause is out of date; the first one, made
    # with the rule's pause, fits again.
    assert _current_assembly(book, book["run_id"]) == book["assembly_id"]
    assert _pauses(book, generation_run_id=book["run_id"]) == FIRST_PLAYLIST
    _third, manifest = _assemble(book, book["run_id"])
    assert manifest == FIRST_MANIFEST


def test_the_adopted_plan_entry_takes_the_new_hash_with_the_same_speaker_and_markup(book):
    block_id = book["segment_ids"][EDITED]
    before = _state(book)
    _single(book, block_id, silence_after_ms=PAUSE_MS)
    after = _state(book)
    revision_id = before["active"]
    old_unit = before["adopted"][revision_id]["units"][block_id]
    new_unit = after["adopted"][revision_id]["units"][block_id]
    # The decision's known cost: the entry is re-stamped with the block's new
    # content hash, while what it says about the block is unchanged.
    assert new_unit != old_unit
    changed = {
        key for key in old_unit.keys() | new_unit.keys() if old_unit.get(key) != new_unit.get(key)
    }
    assert changed == {"source_hash"}, changed
    for key in ("speaker", "speech_xml", "spoken_text", "text"):
        assert new_unit.get(key) == old_unit.get(key)
    assert (
        after["adopted"][revision_id]["annotations"]
        == before["adopted"][revision_id]["annotations"]
    )


def test_batch_tool_sets_and_clears_a_pause_in_place(book):
    block_id = book["segment_ids"][EDITED]
    stored_before, plan_before = _pause_of(book, block_id)
    before = _state(book)

    outcome = _batch(book, {block_id: {"silence_after_ms": PAUSE_MS}})
    assert [item["id"] for item in outcome.result["items"]] == [block_id]
    assert not outcome.warnings
    _assert_only_the_pause_changed(before, _state(book), block_id)
    assert _pauses(book, generation_run_id=book["run_id"]) == [PAUSE_MS, *FIRST_PLAYLIST[1:]]
    _second, manifest = _assemble(book, book["run_id"])
    assert manifest == [PAUSE_MS, *FIRST_MANIFEST[1:]]

    # An explicit null clears it.
    _batch(book, {block_id: {"silence_after_ms": None}})
    after_clear = _state(book)
    _assert_only_the_pause_changed(before, after_clear, block_id)
    assert _pause_of(book, block_id) == (stored_before, plan_before)
    assert _pauses(book, generation_run_id=book["run_id"]) == FIRST_PLAYLIST

    # Through the API, marked may come with the pause and it stays in place.
    FlaskApplication(book).update_generation_segments(
        book["session_id"],
        updates=[
            {
                "id": block_id,
                "revision": _block(book, block_id).revision,
                "changes": {"silence_after_ms": PAUSE_MS, "marked": True},
            },
        ],
        idempotency_key=str(uuid.uuid4()),
    )
    _assert_only_the_pause_changed(before, _state(book), block_id)
    assert _block(book, block_id).marked is True
    assert _pauses(book, generation_run_id=book["run_id"]) == [PAUSE_MS, *FIRST_PLAYLIST[1:]]


def test_api_null_clears_the_pause(book):
    block_id = book["segment_ids"][EDITED]
    stored_before, plan_before = _pause_of(book, block_id)
    application = FlaskApplication(book)
    application.update_generation_segment(
        block_id,
        changes={"silence_after_ms": PAUSE_MS},
        expected_revision=_block(book, block_id).revision,
        idempotency_key=str(uuid.uuid4()),
    )
    # A second override keeps the pause recorded before the first.
    application.update_generation_segment(
        block_id,
        changes={"silence_after_ms": 1500},
        expected_revision=_block(book, block_id).revision,
        idempotency_key=str(uuid.uuid4()),
    )
    assert _pause_of(book, block_id)[1][PAUSE_BEFORE_OVERRIDE_KEY] == stored_before
    cleared = application.update_generation_segment(
        block_id,
        changes={"silence_after_ms": None},
        expected_revision=_block(book, block_id).revision,
        idempotency_key=str(uuid.uuid4()),
    )
    assert cleared["id"] == block_id
    assert _pause_of(book, block_id) == (stored_before, plan_before)
    assert _pauses(book) == FIRST_PLAYLIST

    # The batch route clears too.
    application.update_generation_segments(
        book["session_id"],
        updates=[
            {
                "id": block_id,
                "revision": _block(book, block_id).revision,
                "changes": {"silence_after_ms": PAUSE_MS},
            },
        ],
        idempotency_key=str(uuid.uuid4()),
    )
    application.update_generation_segments(
        book["session_id"],
        updates=[
            {
                "id": block_id,
                "revision": _block(book, block_id).revision,
                "changes": {"silence_after_ms": None},
            },
        ],
        idempotency_key=str(uuid.uuid4()),
    )
    assert _pause_of(book, block_id) == (stored_before, plan_before)


def _rule_pause(book: dict, kind: str) -> int:
    audio = book["services"]["workspace_settings"].get(book["session_id"], "audio")["effective"]
    return int(audio[f"{kind}_silence_ms"])


@pytest.mark.parametrize("kind", ["clause", "sentence", "paragraph"])
def test_a_pause_set_before_this_change_clears_to_its_kinds_setting(book, kind):
    """The old write set both the stored pause and the override and kept no earlier pause; the
    clear gives the stored pause its kind's setting, so reads stop showing the manual pause."""

    block_id = book["segment_ids"][EDITED]
    with book["services"]["database"].session() as session:
        row = plan_blocks.block_by_id(session, block_id)
        row.speech_plan_json = {
            **(row.speech_plan_json or {}),
            "pause_kind": kind,
            "silence_override_ms": 900,
        }
        row.silence_after_ms = 900
    assert _rule_pause(book, kind) != 900
    # Also when it was changed once more since.
    _single(book, block_id, silence_after_ms=PAUSE_MS)
    _single(book, block_id, clear_silence_after=True)
    stored_after, plan = _pause_of(book, block_id)
    assert stored_after == _rule_pause(book, kind)
    assert plan.get("pause_kind") == kind
    assert "silence_override_ms" not in plan and PAUSE_BEFORE_OVERRIDE_KEY not in plan


@pytest.mark.parametrize(("paragraph_break", "kind"), [(True, "paragraph"), (False, "sentence")])
def test_a_segmentation_pause_cleared_gets_the_rules_pause_kind(book, paragraph_break, kind):
    """A pause supplied at segmentation leaves no pause kind; its clear gives the rules' one,
    and the stored pause that kind's setting."""

    block_id = book["segment_ids"][EDITED]
    with book["services"]["database"].session() as session:
        row = plan_blocks.block_by_id(session, block_id)
        plan = {
            key: value for key, value in (row.speech_plan_json or {}).items() if key != "pause_kind"
        }
        row.speech_plan_json = {**plan, "silence_override_ms": 900}
        row.silence_after_ms = 900
        row.paragraph_break_after = paragraph_break
    _single(book, block_id, clear_silence_after=True)
    stored_after, plan = _pause_of(book, block_id)
    assert stored_after == _rule_pause(book, kind)
    assert plan.get("pause_kind") == kind
    assert "silence_override_ms" not in plan and PAUSE_BEFORE_OVERRIDE_KEY not in plan


def test_a_subtitle_cue_cleared_keeps_its_segmentation_gap(book):
    """A cue's pause from its timing is stored as the override and the stored pause, with no
    pause kind; the clear gives it no kind and leaves its stored gap as it is."""

    block_id = book["segment_ids"][EDITED]
    with book["services"]["database"].session() as session:
        row = plan_blocks.block_by_id(session, block_id)
        plan = {
            key: value for key, value in (row.speech_plan_json or {}).items() if key != "pause_kind"
        }
        row.speech_plan_json = {**plan, "silence_override_ms": 900}
        row.silence_after_ms = 900
        row.node_kind = "subtitle_cue"
    _single(book, block_id, clear_silence_after=True)
    stored_after, plan = _pause_of(book, block_id)
    assert stored_after == 900
    assert "pause_kind" not in plan
    assert "silence_override_ms" not in plan and PAUSE_BEFORE_OVERRIDE_KEY not in plan


def test_a_merged_block_keeps_the_pause_its_clear_gives_back(book):
    left_id, right_id = book["segment_ids"][0], book["segment_ids"][1]
    stored_before, _plan = _pause_of(book, right_id)
    _single(book, right_id, silence_after_ms=PAUSE_MS)
    with book["services"]["database"].session() as session:
        active = session.scalar(
            select(m.GenerationPlan.active_revision_id).where(
                m.GenerationPlan.session_id == book["session_id"]
            )
        )
    result = book["services"]["generation"].revise_topology(
        book["session_id"],
        active,
        {"action": "merge", "left_segment_id": left_id, "right_segment_id": right_id},
    )
    (merged,) = result["lineage"][left_id]
    assert merged not in {left_id, right_id}
    stored, plan = _pause_of(book, merged)
    assert (stored, plan["silence_override_ms"]) == (PAUSE_MS, PAUSE_MS)
    assert plan[PAUSE_BEFORE_OVERRIDE_KEY] == stored_before
    _single(book, merged, clear_silence_after=True)
    stored, plan = _pause_of(book, merged)
    assert stored == stored_before
    assert "silence_override_ms" not in plan and PAUSE_BEFORE_OVERRIDE_KEY not in plan


def test_a_split_block_keeps_the_pause_its_clear_gives_back(book):
    block_id = book["segment_ids"][EDITED]
    stored_before, _plan = _pause_of(book, block_id)
    _single(book, block_id, silence_after_ms=PAUSE_MS)
    with book["services"]["database"].session() as session:
        active = session.scalar(
            select(m.GenerationPlan.active_revision_id).where(
                m.GenerationPlan.session_id == book["session_id"]
            )
        )
    result = book["services"]["generation"].revise_topology(
        book["session_id"],
        active,
        {"action": "split", "segment_id": block_id, "cursor": 4, "text_layer": "display"},
    )
    _left, right = result["lineage"][block_id]
    stored, plan = _pause_of(book, right)
    assert (stored, plan["silence_override_ms"]) == (PAUSE_MS, PAUSE_MS)
    assert plan[PAUSE_BEFORE_OVERRIDE_KEY] == stored_before
    _single(book, right, clear_silence_after=True)
    stored, plan = _pause_of(book, right)
    assert stored == stored_before
    assert "silence_override_ms" not in plan and PAUSE_BEFORE_OVERRIDE_KEY not in plan


def _active_revision(book: dict) -> str:
    with book["services"]["database"].session() as session:
        return session.scalar(
            select(m.GenerationPlan.active_revision_id).where(
                m.GenerationPlan.session_id == book["session_id"]
            )
        )


def test_set_and_clear_together_and_a_negative_pause_are_refused(book):
    block_id = book["segment_ids"][EDITED]
    common = {
        "session_id": book["session_id"],
        "segment_id": block_id,
        "expected_revision": 1,
        "idempotency_key": "pause-key",
    }
    with pytest.raises(ValidationError, match="clear_silence_after"):
        UpdateGenerationSegmentInput(**common, silence_after_ms=10, clear_silence_after=True)
    for value in (-1, 60_001):
        with pytest.raises(ValidationError):
            UpdateGenerationSegmentInput(**common, silence_after_ms=value)
        with pytest.raises(ValidationError):
            UpdateGenerationSegmentBatchItem.model_validate(
                {"id": block_id, "revision": 1, "changes": {"silence_after_ms": value}}
            )
    before = _state(book)
    with pytest.raises(ApplicationError) as refused:
        FlaskApplication(book).update_generation_segment(
            block_id,
            changes={"silence_after_ms": -1},
            expected_revision=_block(book, block_id).revision,
            idempotency_key=str(uuid.uuid4()),
        )
    assert refused.value.status == 422
    assert _state(book) == before


def _edit_copy(book: dict) -> dict:
    """A text edit of the last block on the revision the run used makes an edit copy."""

    last = book["segment_ids"][3]
    outcome = _single(book, last, text="The second chapter begins at once.")
    assert outcome.result["previous_segment_id"] == last
    with book["services"]["database"].session() as session:
        active = session.scalar(
            select(m.GenerationPlan.active_revision_id).where(
                m.GenerationPlan.session_id == book["session_id"]
            )
        )
    assert active != book["revision_id"]
    return {**book, "copy_revision_id": active}


def test_mixed_batch_keeps_the_edit_copy(book):
    pause_id, text_id = book["segment_ids"][EDITED], book["segment_ids"][3]
    before = _state(book)
    outcome = _batch(
        book,
        {
            pause_id: {"silence_after_ms": PAUSE_MS},
            text_id: {"text": "The second chapter begins at once."},
        },
    )
    after = _state(book)
    assert after["revisions"] == before["revisions"] + 1
    assert after["active"] != before["active"]
    items = {item["previous_segment_id"]: item for item in outcome.result["items"]}
    assert set(items) == {pause_id, text_id}
    assert all(item["id"] not in {pause_id, text_id} for item in items.values())
    assert outcome.warnings
    # The revision the run used keeps the pause it had.
    old = _block(book, pause_id, book["revision_id"])
    assert "silence_override_ms" not in (old.speech_plan_json or {})
    assert _pauses(book, generation_run_id=book["run_id"]) == FIRST_PLAYLIST


def test_mixed_batch_without_an_edit_copy_follows_both_blocks_in_one_plan_judgement(
    case, monkeypatch
):
    """With no run and no review, a text edit is written on the active revision too; the adopted
    plan follows the text block and the pause-only block together and still fits."""

    book = _book(case)
    adopt(book, edit(book, create(book)))
    pause_id, text_id = book["segment_ids"][EDITED], book["segment_ids"][3]
    before = _state(book)
    assert all(before["fits"].values())
    moved: list[str] = []
    monkeypatch.setattr(
        "pandrator.web.generation.generation_segment_edits.unplace_edited_words",
        lambda _session, _session_id, _revision_id, ids: moved.extend(ids),
    )
    outcome = _batch(
        book,
        {
            pause_id: {"silence_after_ms": PAUSE_MS},
            text_id: {"text": "The second chapter begins at once."},
        },
    )
    after = _state(book)
    assert (after["active"], after["revisions"]) == (before["active"], before["revisions"])
    assert [item["id"] for item in outcome.result["items"]] == [pause_id, text_id]
    assert not outcome.warnings
    # The sounds of the block with only a new pause stay where they are.
    assert moved == [text_id]
    assert _pause_of(book, pause_id)[1]["silence_override_ms"] == PAUSE_MS
    assert after["blocks"][text_id][1] == "The second chapter begins at once."
    revision_id = before["active"]
    units_before = before["adopted"][revision_id]["units"]
    units_after = after["adopted"][revision_id]["units"]
    for followed in (pause_id, text_id):
        assert units_after[followed]["source_hash"] != units_before[followed]["source_hash"]
    for other in book["segment_ids"][1:3]:
        assert units_after[other] == units_before[other]
    assert after["fits"] == {revision_id: True}


def test_a_pause_edit_through_a_historical_revision_is_refused(book):
    copied = _edit_copy(book)
    block_id = book["segment_ids"][EDITED]
    before = _state(copied)
    response = copied["client"].patch(
        f"/api/v1/generation-segments/{block_id}?plan_revision_id={book['revision_id']}",
        json={"silence_after_ms": PAUSE_MS},
        headers={
            **copied["headers"],
            "If-Match": f'"{_block(book, block_id, book["revision_id"]).revision}"',
            "Idempotency-Key": str(uuid.uuid4()),
        },
    )
    assert response.status_code == 409, response.get_json()
    assert response.get_json()["error"]["code"] == "revision_conflict"
    batch = copied["client"].patch(
        f"/api/v1/sessions/{book['session_id']}/generation-segments"
        f"?plan_revision_id={book['revision_id']}",
        json={
            "updates": [
                {
                    "id": block_id,
                    "revision": _block(book, block_id, book["revision_id"]).revision,
                    "changes": {"silence_after_ms": PAUSE_MS},
                }
            ]
        },
        headers={**copied["headers"], "Idempotency-Key": str(uuid.uuid4())},
    )
    assert batch.status_code == 409, batch.get_json()
    assert batch.get_json()["error"]["code"] == "revision_conflict"
    assert _state(copied) == before


def test_a_shared_block_keeps_its_id_and_every_listing_plan_still_fits(book):
    copied = _edit_copy(book)
    block_id = book["segment_ids"][EDITED]
    with copied["services"]["database"].session() as session:
        assert block_id in plan_blocks.shared_blocks(session, [block_id])
        listing = plan_blocks.revisions_listing(session, [block_id])
        assert set(listing) == {book["revision_id"], copied["copy_revision_id"]}
        assert adopted_plan_fits(session, book["revision_id"]) is True
        assert adopted_plan_fits(session, copied["copy_revision_id"]) is True
    before = _state(copied)

    outcome = _single(copied, block_id, silence_after_ms=PAUSE_MS)
    assert outcome.result["id"] == block_id
    _assert_only_the_pause_changed(before, _state(copied), block_id)
    with copied["services"]["database"].session() as session:
        assert block_id in plan_blocks.shared_blocks(session, [block_id])
        assert adopted_plan_fits(session, book["revision_id"]) is True
        assert adopted_plan_fits(session, copied["copy_revision_id"]) is True
    # The decision's known cost: the older revision that shares the block
    # reads the new pause, and so does the run made on it.
    older = _block(book, block_id, book["revision_id"])
    assert (older.speech_plan_json or {})["silence_override_ms"] == PAUSE_MS
    assert _pauses(book, generation_run_id=book["run_id"])[EDITED] == PAUSE_MS
    _second, manifest = _assemble(book, book["run_id"])
    assert manifest[EDITED] == PAUSE_MS


def _older_plan_entries(book: dict) -> dict[str, Any]:
    """What the older revision's adopted plan holds, with the plans' own ids."""

    with book["services"]["database"].session() as session:
        return {
            plan.id: (
                plan.status,
                plan.base_signature,
                performance_entries.unit_map(session, plan),
                performance_entries.annotations(session, plan),
            )
            for plan in session.scalars(
                select(m.PerformancePlan).where(
                    m.PerformancePlan.plan_revision_id == book["revision_id"]
                )
            )
        }


def test_a_shared_block_edit_leaves_an_older_revision_whose_plan_does_not_fit_alone(book):
    copied = _edit_copy(book)
    block_id = book["segment_ids"][EDITED]
    # Only the older revision lists the last block's original; a text change there
    # leaves its adopted plan stale, as an edit outside the plan would.
    with copied["services"]["database"].session() as session:
        plan_blocks.block_in_revision(
            session, book["revision_id"], book["segment_ids"][3]
        ).text = "Changed behind the plan."
    with copied["services"]["database"].session() as session:
        assert adopted_plan_fits(session, book["revision_id"]) is False
        assert adopted_plan_fits(session, copied["copy_revision_id"]) is True
    older_before = _older_plan_entries(copied)
    assert older_before

    outcome = _single(copied, block_id, silence_after_ms=PAUSE_MS)

    assert outcome.result["id"] == block_id
    assert _pause_of(copied, block_id)[1]["silence_override_ms"] == PAUSE_MS
    with copied["services"]["database"].session() as session:
        assert adopted_plan_fits(session, book["revision_id"]) is False
        assert adopted_plan_fits(session, copied["copy_revision_id"]) is True
    assert _older_plan_entries(copied) == older_before
    # The active revision's plan followed the block.
    assert _state(copied)["fits"][copied["copy_revision_id"]] is True


def test_a_shared_block_edit_leaves_an_older_revision_without_a_plan_alone(book):
    copied = _edit_copy(book)
    block_id = book["segment_ids"][EDITED]
    with copied["services"]["database"].session() as session:
        for plan in session.scalars(
            select(m.PerformancePlan).where(
                m.PerformancePlan.plan_revision_id == book["revision_id"]
            )
        ):
            plan.status = "superseded"
    with copied["services"]["database"].session() as session:
        assert adopted_plan_fits(session, book["revision_id"]) is None
    older_before = _older_plan_entries(copied)

    outcome = _single(copied, block_id, silence_after_ms=PAUSE_MS)

    assert outcome.result["id"] == block_id
    assert _pause_of(copied, block_id)[1]["silence_override_ms"] == PAUSE_MS
    with copied["services"]["database"].session() as session:
        assert adopted_plan_fits(session, book["revision_id"]) is None
        assert adopted_plan_fits(session, copied["copy_revision_id"]) is True
    assert _older_plan_entries(copied) == older_before


def test_the_api_refuses_a_pause_above_the_mcp_ceiling_and_leaves_a_stored_one_alone(book):
    from pandrator.web.http.schemas import SEGMENT_PAUSE_MAX_MS
    from pandrator_mcp.schemas.generation import MAX_SEGMENT_PAUSE_MS

    assert SEGMENT_PAUSE_MAX_MS == MAX_SEGMENT_PAUSE_MS == 60_000
    block_id = book["segment_ids"][EDITED]
    before = _state(book)
    application = FlaskApplication(book)
    for changes in ({"silence_after_ms": 60_001}, {"silence_after_ms": 2**31}):
        with pytest.raises(ApplicationError) as single:
            application.update_generation_segment(
                block_id,
                changes=changes,
                expected_revision=_block(book, block_id).revision,
                idempotency_key=str(uuid.uuid4()),
            )
        assert single.value.status == 422
        assert "60000" in str(single.value.body)
        with pytest.raises(ApplicationError) as batch:
            application.update_generation_segments(
                book["session_id"],
                updates=[
                    {
                        "id": block_id,
                        "revision": _block(book, block_id).revision,
                        "changes": changes,
                    }
                ],
                idempotency_key=str(uuid.uuid4()),
            )
        assert batch.value.status == 422
        assert "60000" in str(batch.value.body)
    assert _state(book) == before
    # The ceiling itself is allowed.
    _single(book, block_id, silence_after_ms=60_000)
    assert _pause_of(book, block_id)[0] == 60_000
    # A stored pause above it, from before the ceiling, is read and assembled as it was.
    with book["services"]["database"].session() as session:
        row = plan_blocks.block_by_id(session, block_id)
        row.silence_after_ms = 90_000
        row.speech_plan_json = {**row.speech_plan_json, "silence_override_ms": 90_000}
    assert _pauses(book)[EDITED] == 90_000
    assert _block(book, block_id).silence_after_ms == 90_000
    # Re-assembling the run gives the stored pause too.
    _assembly_id, manifest = _assemble(book, book["run_id"])
    assert manifest[EDITED] == 90_000
    # An edit that does not touch it is not refused for it.
    application.update_generation_segment(
        block_id,
        changes={"marked": True},
        expected_revision=_block(book, block_id).revision,
        idempotency_key=str(uuid.uuid4()),
    )
    assert _block(book, block_id).silence_after_ms == 90_000


def test_the_batch_clear_flag_is_refused_with_a_pause_and_a_bare_null_still_clears(book):
    block_id = book["segment_ids"][EDITED]
    with pytest.raises(ValidationError, match="clear_silence_after"):
        UpdateGenerationSegmentBatchItem.model_validate(
            {
                "id": block_id,
                "revision": 1,
                "changes": {"silence_after_ms": 10, "clear_silence_after": True},
            }
        )
    # The flag alone is a change; false by itself is not.
    UpdateGenerationSegmentBatchItem.model_validate(
        {"id": block_id, "revision": 1, "changes": {"clear_silence_after": True}}
    )
    with pytest.raises(ValidationError, match="at least one supported field"):
        UpdateGenerationSegmentBatchItem.model_validate(
            {"id": block_id, "revision": 1, "changes": {"clear_silence_after": False}}
        )
    stored_before, plan_before = _pause_of(book, block_id)
    _batch(book, {block_id: {"silence_after_ms": PAUSE_MS}})
    assert _pause_of(book, block_id)[0] == PAUSE_MS
    _batch(book, {block_id: {"clear_silence_after": True}})
    assert _pause_of(book, block_id) == (stored_before, plan_before)
    _batch(book, {block_id: {"silence_after_ms": PAUSE_MS}})
    _batch(book, {block_id: {"silence_after_ms": None}})
    assert _pause_of(book, block_id) == (stored_before, plan_before)


def test_a_reviewed_revision_keeps_its_review_whose_hash_no_longer_matches(book):
    block_id = book["segment_ids"][EDITED]
    with book["services"]["database"].session() as session:
        review_speech_plan(
            session,
            book["session_id"],
            revision_id=book["revision_id"],
            content_signature=plan_signature(session, book["revision_id"]),
        )
    before = _state(book)
    _single(book, block_id, silence_after_ms=PAUSE_MS)
    _assert_only_the_pause_changed(before, _state(book), block_id)
    with book["services"]["database"].session() as session:
        review = session.get(m.SpeechPlanReview, book["revision_id"])
        assert review is not None
        assert review.content_hash != plan_signature(session, book["revision_id"])


def test_mcp_tools_list_the_pause_inputs():
    mcp = pytest.importorskip("mcp")
    from pandrator_mcp.context import build_runtime
    from pandrator_mcp.server import build_server
    from pandrator_mcp.settings import McpSettings

    async def listed():
        with tempfile.TemporaryDirectory() as directory:
            runtime = build_runtime(
                McpSettings(
                    target_name="unconfigured",
                    configuration_path=Path(directory) / "missing-targets.json",
                )
            )
            async with mcp.Client(
                build_server(runtime), mode="auto", raise_exceptions=True
            ) as client:
                return await client.list_tools()

    import asyncio

    tools = {tool.name: tool for tool in asyncio.run(listed()).tools}
    single = tools["pandrator_update_generation_segment"].input_schema
    batch = tools["pandrator_update_generation_segments"].input_schema
    Draft202012Validator.check_schema(single)
    Draft202012Validator.check_schema(batch)
    assert "clear_silence_after" in single["properties"]
    assert "re-assembly" in tools["pandrator_update_generation_segment"].description
    assert "re-assembly" in tools["pandrator_update_generation_segments"].description
    base = {
        "session_id": "session-1",
        "segment_id": "segment-1",
        "expected_revision": 1,
        "idempotency_key": "pause:first",
    }
    Draft202012Validator(single).validate({**base, "silence_after_ms": PAUSE_MS})
    Draft202012Validator(single).validate({**base, "clear_silence_after": True})
    for value in (-1, 60_001):
        with pytest.raises(JsonSchemaValidationError):
            Draft202012Validator(single).validate({**base, "silence_after_ms": value})

    def batch_call(changes):
        return {
            "session_id": "session-1",
            "idempotency_key": "pause-batch:1",
            "updates": [{"id": "segment-1", "revision": 1, "changes": changes}],
        }

    Draft202012Validator(batch).validate(batch_call({"silence_after_ms": PAUSE_MS}))
    Draft202012Validator(batch).validate(batch_call({"silence_after_ms": None}))
    for value in (-1, 60_001):
        with pytest.raises(JsonSchemaValidationError):
            Draft202012Validator(batch).validate(batch_call({"silence_after_ms": value}))


def test_tools_send_the_pause_and_its_clear():
    sent: list[tuple[str, Any]] = []

    class Recording:
        def update_generation_segment(self, segment_id, **kwargs):
            sent.append(("single", kwargs["changes"]))
            return {"id": segment_id, "revision": 2}

        def update_generation_segments(self, session_id, **kwargs):
            sent.append(("batch", kwargs["updates"]))
            return {"items": []}

    runtime = SimpleNamespace(require_application=Recording)
    base = {
        "session_id": "session-1",
        "segment_id": "segment-1",
        "expected_revision": 1,
        "idempotency_key": "pause:first",
    }
    update_generation_segment(runtime, UpdateGenerationSegmentInput(**base, silence_after_ms=0))
    update_generation_segment(
        runtime, UpdateGenerationSegmentInput(**base, clear_silence_after=True)
    )
    update_generation_segment(runtime, UpdateGenerationSegmentInput(**base, text="Only text."))
    update_generation_segments(
        runtime,
        UpdateGenerationSegmentsInput.model_validate(
            {
                "session_id": "session-1",
                "idempotency_key": "pause-batch:1",
                "updates": [
                    {"id": "a", "revision": 1, "changes": {"silence_after_ms": 5}},
                    {"id": "b", "revision": 1, "changes": {"silence_after_ms": None}},
                ],
            }
        ),
    )
    assert sent == [
        ("single", {"silence_after_ms": 0}),
        ("single", {"silence_after_ms": None}),
        ("single", {"text": "Only text."}),
        (
            "batch",
            [
                {"id": "a", "revision": 1, "changes": {"silence_after_ms": 5}},
                {"id": "b", "revision": 1, "changes": {"silence_after_ms": None}},
            ],
        ),
    ]
