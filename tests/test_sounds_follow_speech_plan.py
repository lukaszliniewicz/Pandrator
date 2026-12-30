"""The project's sounds go along whenever another speech plan revision is selected."""

from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select

import pandrator.web
from pandrator.web.cast import plan_blocks
from pandrator.web.db import models as m
from pandrator.web.sounds.sound_project_models import ProjectSoundPlan
from tests.test_performance_plans import case as case  # noqa: PLC0414
from tests.web_test_support import place_test_sounds, placed_test_sounds

FIRST = "The request was rejected."
MIDDLE = "Yet this defeat would be temporary."
LAST = "Membership doubled soon afterwards."


def _sounds(case, *anchors):
    return place_test_sounds(
        case["services"]["database"], case["session_id"], case["revision_id"], anchors
    )


def _placed(case, cues):
    return placed_test_sounds(case["services"]["database"], case["session_id"], cues)


def _block(case, revision_id, segment_id):
    with case["services"]["database"].snapshot_session() as session:
        row = plan_blocks.block_in_revision(session, revision_id, segment_id)
        assert row is not None
        return row.revision, len(row.text)


def _context(case, revision_id, segment_id):
    """What the speech inspector reads when a passage is opened."""
    revision, length = _block(case, revision_id, segment_id)
    response = case["client"].post(
        f"/api/v1/sessions/{case['session_id']}/speech-plan/selection-context",
        json={
            "revision_id": revision_id,
            "segment_id": segment_id,
            "expected_segment_revision": revision,
            "start": 0,
            "end": length,
        },
        headers=case["headers"],
    )
    assert response.status_code == 200, response.get_json()
    return {cue["cue"]: cue["placement_status"] for cue in response.get_json()["sound_cues"]}


def _prepare(case, *texts):
    """Prepare the speech plan again, as the prepare route does."""
    revision_id, ids = case["services"]["workflow_handlers"]._store_generation_plan(
        case["session_id"], [{"text": text} for text in texts], settings={}, force_new=True
    )
    return revision_id, ids


def _select(case, revision_id, active):
    response = case["client"].post(
        f"/api/v1/sessions/{case['session_id']}/generation-plan/select",
        json={"revision_id": revision_id, "expected_plan_revision_id": active},
        headers={**case["headers"], "Idempotency-Key": uuid4().hex},
    )
    assert response.status_code == 200, response.get_json()


def _split(case, revision_id, segment_id, cursor):
    result = case["services"]["generation"].revise_topology(
        case["session_id"],
        revision_id,
        {"action": "split", "segment_id": segment_id, "cursor": cursor},
    )
    return result["plan_revision_id"], result["lineage"][segment_id]


def test_sounds_follow_a_new_preparation_and_an_earlier_revision(case):
    first, middle, last = case["segment_ids"]
    cues = _sounds(
        case,
        {"kind": "after_segment", "segment_id": first},
        {"kind": "after_segment", "segment_id": middle},
        {"kind": "before_segment", "segment_id": last},
    )

    # The middle passage has gone from the text.
    prepared, ids = _prepare(case, FIRST, LAST)

    assert _placed(case, cues) == [
        ("ready", ids[0]),
        ("needs_placement", middle),
        ("ready", ids[1]),
    ]
    assert _context(case, prepared, ids[0]) == {cues[0]: "ready"}
    assert _context(case, prepared, ids[1]) == {cues[2]: "ready"}

    _select(case, case["revision_id"], prepared)

    assert _placed(case, cues) == [("ready", first), ("ready", middle), ("ready", last)]
    for cue, segment_id in zip(cues, case["segment_ids"], strict=True):
        assert _context(case, case["revision_id"], segment_id) == {cue: "ready"}


def test_sounds_follow_a_passage_whose_text_the_source_changed(case):
    first, middle, last = case["segment_ids"]
    cues = _sounds(case, {"kind": "after_segment", "segment_id": middle})

    prepared, ids = _prepare(case, FIRST, "Yet this setback would be temporary.", LAST)

    assert ids[1] != middle
    assert _placed(case, cues) == [("ready", ids[1])]
    assert _context(case, prepared, ids[1]) == {cues[0]: "ready"}


def test_sounds_keep_to_the_outer_edges_between_whole_and_split_passages(case):
    middle = case["segment_ids"][1]
    cues = _sounds(
        case,
        {"kind": "before_segment", "segment_id": middle},
        {"kind": "after_segment", "segment_id": middle},
    )
    divided, (left, right) = _split(case, case["revision_id"], middle, 17)
    assert _placed(case, cues) == [("ready", left), ("ready", right)]

    _select(case, case["revision_id"], divided)
    assert _placed(case, cues) == [("ready", middle), ("ready", middle)]

    _select(case, divided, case["revision_id"])
    assert _placed(case, cues) == [("ready", left), ("ready", right)]


def test_a_sound_inside_a_joined_passage_waits_for_a_new_place(case):
    middle = case["segment_ids"][1]
    divided, (left, right) = _split(case, case["revision_id"], middle, 17)
    cues = place_test_sounds(
        case["services"]["database"],
        case["session_id"],
        divided,
        [
            {"kind": "before_segment", "segment_id": left},
            {"kind": "after_segment", "segment_id": left},
            {"kind": "after_segment", "segment_id": right},
        ],
    )
    _select(case, case["revision_id"], divided)
    assert _placed(case, cues) == [
        ("ready", middle),
        ("needs_placement", left),
        ("ready", middle),
    ]


def _listed(case, revision_id):
    with case["services"]["database"].snapshot_session() as session:
        return [row.id for row in plan_blocks.listed_rows(session, revision_id)]


def _edit(case, revision_id, segment_id, **changes):
    revision, _length = _block(case, revision_id, segment_id)
    response = case["client"].patch(
        f"/api/v1/generation-segments/{segment_id}",
        json=changes,
        headers={**case["headers"], "If-Match": str(revision)},
    )
    assert response.status_code == 200, response.get_json()
    return response.get_json()


def test_a_joined_passage_ends_where_its_edited_half_ends(case):
    first, middle, last = case["segment_ids"]
    # Two revisions list the middle passage, so editing it writes another one.
    divided, _parts = _split(case, case["revision_id"], last, 10)
    joined = case["services"]["generation"].revise_topology(
        case["session_id"],
        divided,
        {"action": "merge", "left_segment_id": first, "right_segment_id": middle},
    )
    whole = joined["lineage"][first][0]
    cues = place_test_sounds(
        case["services"]["database"],
        case["session_id"],
        joined["plan_revision_id"],
        [
            {"kind": "before_segment", "segment_id": whole},
            {"kind": "after_segment", "segment_id": whole},
        ],
    )
    _select(case, case["revision_id"], joined["plan_revision_id"])
    edited = _edit(case, case["revision_id"], middle, text="Yet this setback would be temporary.")
    assert edited["id"] != middle
    here = edited["plan_revision_id"]
    assert _listed(case, here)[:2] == [first, edited["id"]]
    _select(case, joined["plan_revision_id"], here)
    _select(case, here, joined["plan_revision_id"])
    assert _placed(case, cues) == [("ready", first), ("ready", edited["id"])]


@pytest.mark.parametrize("gone", ["left", "right"])
def test_the_edge_of_a_removed_half_is_not_the_edge_of_the_other(case, gone):
    middle = case["segment_ids"][1]
    divided, (left, right) = _split(case, case["revision_id"], middle, 17)
    removed, kept = (left, right) if gone == "left" else (right, left)
    _edit(case, divided, removed, removed=True)
    cues = place_test_sounds(
        case["services"]["database"],
        case["session_id"],
        divided,
        [
            {"kind": "before_segment", "segment_id": kept},
            {"kind": "after_segment", "segment_id": kept},
        ],
    )
    _select(case, case["revision_id"], divided)
    lost, stays = ("needs_placement", kept), ("ready", middle)
    assert _placed(case, cues) == ([lost, stays] if gone == "left" else [stays, lost])


@pytest.mark.parametrize("gone", ["left", "right"])
def test_a_passage_does_not_begin_or_end_where_its_removed_half_did(case, gone):
    middle = case["segment_ids"][1]
    divided, (left, right) = _split(case, case["revision_id"], middle, 17)
    _edit(case, divided, left if gone == "left" else right, removed=True)
    _select(case, case["revision_id"], divided)
    cues = _sounds(
        case,
        {"kind": "before_segment", "segment_id": middle},
        {"kind": "after_segment", "segment_id": middle},
    )

    _select(case, divided, case["revision_id"])

    lost = ("needs_placement", middle)
    placed = [lost, ("ready", right)] if gone == "left" else [("ready", left), lost]
    assert _placed(case, cues) == placed
    # Neither is lost: both are where they were in the whole passage.
    _select(case, case["revision_id"], divided)
    assert _placed(case, cues) == [("ready", middle), ("ready", middle)]


def test_a_sound_at_a_passage_that_the_other_plan_has_without_waits(case):
    first, middle, last = case["segment_ids"]
    divided, _parts = _split(case, case["revision_id"], last, 10)
    _edit(case, divided, middle, removed=True)
    _select(case, case["revision_id"], divided)
    cues = _sounds(
        case,
        {"kind": "after_segment", "segment_id": first},
        {"kind": "after_segment", "segment_id": middle},
    )
    _select(case, divided, case["revision_id"])
    assert _placed(case, cues) == [("ready", first), ("needs_placement", middle)]
    _select(case, case["revision_id"], divided)
    assert _placed(case, cues) == [("ready", first), ("ready", middle)]


def test_an_edit_in_place_takes_along_the_sounds_a_plan_left_behind(case):
    first, middle, _last = case["segment_ids"]
    cues = _sounds(
        case,
        {"kind": "after_segment", "segment_id": first},
        {"kind": "after_segment", "segment_id": middle},
    )
    prepared, ids = _prepare(case, FIRST, "Yet this setback would be temporary.", LAST)
    _strand(case)
    edited = _edit(case, prepared, ids[1], text="Yet this setback would pass.")
    assert edited["plan_revision_id"] == prepared
    assert _placed(case, cues) == [("ready", ids[0]), ("ready", edited["id"])]


def test_a_selection_says_which_sounds_a_plan_left_behind_moves(case):
    first, middle, _last = case["segment_ids"]
    cues = _sounds(
        case,
        {"kind": "after_segment", "segment_id": first},
        {"kind": "after_segment", "segment_id": middle},
    )
    prepared, ids = _prepare(case, FIRST, LAST)
    _strand(case)
    revision, length = _block(case, prepared, ids[0])
    request = {
        "revision_id": prepared,
        "segment_id": ids[0],
        "expected_segment_revision": revision,
        "start": 0,
        "end": length,
        "speaker": "dialogue",
        "enable_casting": True,
    }
    base = f"/api/v1/sessions/{case['session_id']}/speech-plan"
    preview = (
        case["client"]
        .post(f"{base}/selection-preview", json=request, headers=case["headers"])
        .get_json()
    )
    stored = {"added": [], "removed": [], "updated": sorted(cues) if ids[0] != first else [cues[1]]}
    assert preview["sound_changes"] == stored
    applied = (
        case["client"]
        .post(
            f"{base}/selection",
            json={**request, "expected_preview_revision": preview["preview_revision"]},
            headers={**case["headers"], "Idempotency-Key": "apply-left-behind"},
        )
        .get_json()
    )
    assert applied["sound_changes"] == stored
    assert _placed(case, cues) == [("ready", ids[0]), ("needs_placement", middle)]


def _strand(case):
    """Leave the sound plan on the revision before, as 0.21.0 did."""
    with case["services"]["database"].immediate_session() as session:
        newest = session.scalar(
            select(ProjectSoundPlan)
            .where(ProjectSoundPlan.session_id == case["session_id"])
            .order_by(ProjectSoundPlan.revision.desc())
        )
        session.delete(newest)


@pytest.mark.parametrize("write", ["sound", "removal", "correction"])
def test_a_project_left_behind_by_an_earlier_version_heals(case, write):
    first, middle, last = case["segment_ids"]
    cues = _sounds(
        case,
        {"kind": "after_segment", "segment_id": first},
        {"kind": "after_segment", "segment_id": middle},
    )
    prepared, ids = _prepare(case, FIRST, "Yet this setback would be temporary.", LAST)
    _strand(case)
    with pytest.raises(AssertionError):
        _placed(case, cues)

    # Reading works at once, and shows the sounds where they belong.
    assert _context(case, prepared, ids[1]) == {cues[1]: "ready"}

    client, headers = case["client"], case["headers"]
    base = f"/api/v1/sessions/{case['session_id']}/sound-plan/cues"
    if write == "sound":
        response = client.patch(
            f"{base}/{cues[0]}",
            json={"expected_revision": 1, "included": False},
            headers={**headers, "Idempotency-Key": "heal-by-sound"},
        )
    elif write == "removal":
        response = client.delete(
            f"{base}/{cues[0]}",
            headers={**headers, "Idempotency-Key": "heal-by-removal", "If-Match": "1"},
        )
        cues = cues[1:]
    else:
        revision, _length = _block(case, prepared, ids[0])
        response = client.patch(
            f"/api/v1/generation-segments/{ids[0]}",
            json={"text": "The request was turned down."},
            headers={**headers, "Idempotency-Key": "heal-by-text", "If-Match": str(revision)},
        )
        assert response.status_code == 200, response.get_json()
        # A text edit writes the passage; the sounds go along with its new copy.
        assert _context(case, response.get_json()["plan_revision_id"], ids[1]) == {cues[1]: "ready"}
        return
    assert response.status_code == 200, response.get_json()
    assert ("ready", ids[1]) in _placed(case, cues)


def test_only_the_helper_selects_a_speech_plan_revision():
    """A revision selected by hand would leave the sounds on the one before.

    The places below set the attribute of a record that is not a speech plan,
    or of a copy of its own rows, so no sound plan follows them: a document's
    revision, a recording edit plan, a forked project, and the helper itself.
    Each is pinned here, with how often it appears, so a new one fails.
    """

    allowed = {
        # Recording edits keep their own plan and its revisions.
        ("media_edit.py", "plan"): 1,
        # A fork copies the rows of a project, sound plan included.
        ("session_forks.py", "copied_plan"): 1,
        # The helper is the one place that may select a speech plan revision.
        ("sound_project_revisions.py", "plan"): 1,
    }
    found: Counter[tuple[str, str]] = Counter()
    root = Path(pandrator.web.__file__).parent
    for path in sorted(root.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            targets = (
                node.targets
                if isinstance(node, ast.Assign)
                else [node.target]
                if isinstance(node, (ast.AnnAssign, ast.AugAssign))
                else []
            )
            for target in targets:
                if not (isinstance(target, ast.Attribute) and target.attr == "active_revision_id"):
                    continue
                if ast.unparse(target.value).endswith("document"):
                    continue
                found[(path.name, ast.unparse(target.value))] += 1
    assert dict(found) == allowed
    assert m.GenerationPlan.active_revision_id is not None
