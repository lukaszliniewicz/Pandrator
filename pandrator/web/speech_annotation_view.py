"""Read authored speech markup for the drawer without compiling or changing it."""

from sqlalchemy import select

from . import models as m
from . import performance_entries
from .frozen_scope import frozen_block_scope
from .speech_annotation_records import record_annotation, record_markup


def _annotation_view(record, *, frozen_xml=None):
    xml = frozen_xml or record_markup(record)
    if xml:
        return {"speech_annotation_xml": xml}
    annotation = record_annotation(record)
    return {"speech_annotation": annotation} if annotation is not None else {}


def annotation_view_by_segment(session, revision_id, rows, run=None):
    """Project adopted or frozen annotation data for full segment display.

    A run speaks for the blocks it froze. A block its scope leaves out shows
    what the adopted plan says now, exactly as it does when no run is selected.
    """
    if run is not None:
        snapshot = run.settings_snapshot_json or {}
        scope = frozen_block_scope(snapshot)
        frozen_rows = [row for row in rows if scope is None or row.id in scope]
        outside = [row for row in rows if scope is not None and row.id not in scope]
        controls = (snapshot.get("generation_control_snapshot") or {}).get(
            "segments"
        ) or {}
        annotations = (snapshot.get("performance_snapshot") or {}).get(
            "annotations"
        ) or {}
        frozen_view = {
            row.id: _annotation_view(
                (annotations.get(row.id) or {}).get("annotation"),
                frozen_xml=(controls.get(row.id) or {}).get("speech_xml"),
            )
            for row in frozen_rows
        }
        if outside:
            # Without a run: the adopted plan's entry, or nothing when the
            # revision has no adopted plan. Every row still gets a key.
            adopted = annotation_view_by_segment(session, revision_id, outside)
            frozen_view.update({row.id: adopted.get(row.id, {}) for row in outside})
        return frozen_view
    adopted = session.scalar(
        select(m.PerformancePlan).where(
            m.PerformancePlan.plan_revision_id == revision_id,
            m.PerformancePlan.status == "adopted",
        )
    )
    if adopted is None:
        return {}
    # Only the rows shown: a full segment page asks for its own blocks.
    annotations = performance_entries.annotations(
        session, adopted, [row.id for row in rows]
    )
    return {row.id: _annotation_view(annotations.get(row.id)) for row in rows}


def annotation_xml_by_segment(session, revision_id, rows, run=None) -> dict[str, str | None]:
    """Compatibility projection for callers that only consume canonical XML."""
    views = annotation_view_by_segment(session, revision_id, rows, run)
    if not views:
        return {}
    result = {}
    for row in rows:
        xml = views[row.id].get("speech_annotation_xml")
        result[row.id] = xml if isinstance(xml, str) else None
    return result
