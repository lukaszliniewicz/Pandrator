"""Which kinds of data a request changes, by its route.

The names are those the pages know (``INVALIDATION_RESOURCES`` in
``web/src/lib/invalidation.ts``). A route that changes nothing an open page reads
again, or only starts a job, which announces itself, is not here but in the list in
``tests/test_change_feed.py``. That test fails for a new route until one of the two
is done.
"""

from __future__ import annotations

_SESSION = "/sessions/<session_id>"
_PLAN = _SESSION + "/generation-plan"
_PERFORMANCE = _SESSION + "/performance-plans"

_ROUTES: dict[tuple[str, ...], tuple[str, ...]] = {
    ("sessions",): (
        "POST /sessions",
        f"DELETE {_SESSION}",
        f"POST {_SESSION}/restore",
        f"POST {_SESSION}/purge",
        f"POST {_SESSION}/forks",
        f"PUT {_SESSION}/project-folders",
        f"POST {_SESSION}/sources/start-new-session",
        "POST /project-folders",
        "PATCH /project-folders/<folder_id>",
        "DELETE /project-folders/<folder_id>",
        "PUT /project-folders/<folder_id>/projects",
        "PUT /projects/<project_id>/viewers/<user_id>",
    ),
    ("sessions", "workflow"): (
        f"PATCH {_SESSION}",
        f"PUT {_SESSION}/outcome-plan",
        f"POST {_SESSION}/translation-project",
        "PATCH /translation-projects/<project_id>",
        "POST /translation-projects/<project_id>/branches",
        "POST /translation-projects/<project_id>/source",
        "PATCH /translation-projects/<project_id>/settings/<section>",
    ),
    # Every view that shows settings of a project reads them again for "workflow".
    ("workflow",): (
        f"PUT {_SESSION}/settings/<section>",
        f"PATCH {_SESSION}/settings/<section>",
        "PUT /settings/<setting_key>",
        f"PUT {_SESSION}/workflow-inputs",
        f"POST {_SESSION}/workflow-inputs/speech-optimization",
        f"PUT {_SESSION}/stages/<stage_key>/selection",
        f"DELETE {_SESSION}/stages/<stage_key>/artifacts/<artifact_id>",
        f"POST {_SESSION}/subtitles/<stage>/review",
        f"POST {_SESSION}/subtitles/<stage>/passage-review",
        f"POST {_SESSION}/subtitles/<stage>/rows",
        f"POST {_SESSION}/subtitles/<stage>/layout",
        f"POST {_SESSION}/subtitle-evidence/<evidence_id>/resolve",
        f"PUT {_SESSION}/media-edit",
        f"PATCH {_SESSION}/media-edit/boundary",
        f"POST {_SESSION}/media-edit/prepare",
        "POST /agent-runs/<run_id>/accept",
        "POST /link-submissions/<submission_id>/accept",
        "POST /translation-branches/<branch_id>/passages",
        "POST /translation-branches/<branch_id>/holds",
        "POST /translation-branches/<branch_id>/holds/<hold_id>/release",
        "POST /translation-project-operations/<operation_id>/execute",
        "POST /translation-project-operations/<operation_id>/cancel",
        # The project page lists what assistants are working on.
        f"POST {_SESSION}/dispatch-runs",
        f"POST {_SESSION}/media-edit-dispatch-runs",
        f"POST {_SESSION}/source-cleaning-dispatch-runs",
        f"POST {_SESSION}/speech-optimization-dispatch-runs",
        "POST /dispatch-batches/<batch_id>/submit",
        "POST /dispatch-runs/<run_id>/terminate",
        "POST /media-edit-dispatch-batches/<batch_id>/submit",
        "POST /media-edit-dispatch-runs/<run_id>/terminate",
    ),
    ("workflow", "generation"): (
        f"PATCH {_SESSION}/voice-setup",
        f"PATCH {_SESSION}/audiobook-setup",
        f"POST {_SESSION}/audiobook-generation-preparation",
        f"PUT {_SESSION}/generation-controls",
        f"POST {_SESSION}/generation-recast",
        f"POST {_PLAN}",
        f"POST {_PLAN}/prepare",
        f"POST {_PLAN}/review",
        f"POST {_PLAN}/select",
        f"POST {_PERFORMANCE}/<plan_id>/adopt",
        "POST /artifacts/<artifact_id>/optimization-review",
        "POST /speech-optimization-dispatch-batches/<batch_id>/submit",
        "POST /speech-optimization-dispatch-runs/<run_id>/terminate",
    ),
    ("generation",): (
        "PATCH /generation-segments/<segment_id>",
        f"PATCH {_SESSION}/generation-segments",
        f"POST {_PLAN}/topology",
        f"POST {_PLAN}/topology/batch",
        f"POST {_PLAN}/repair-batches/<batch_id>/undo",
        f"POST {_SESSION}/speech-plan/selection",
        f"POST {_SESSION}/speech-plan/selection-batch",
        f"POST {_PERFORMANCE}",
        f"PATCH {_PERFORMANCE}/<plan_id>",
        f"POST {_PERFORMANCE}/<plan_id>/batches/<batch_id>/submit",
        "POST /generation-runs/<run_id>/pause",
        "POST /generation-runs/<run_id>/resume",
        "POST /generation-runs/<run_id>/cancel",
    ),
    ("generation", "output"): (
        "POST /generation-segments/<segment_id>/takes/<take_id>/select",
        "POST /generation-runs/<run_id>/audio-version/undo",
        f"POST {_SESSION}/sound-plan/cues",
        f"PATCH {_SESSION}/sound-plan/cues/<cue_id>",
        f"DELETE {_SESSION}/sound-plan/cues/<cue_id>",
        f"POST {_SESSION}/sound-plan/restore",
    ),
    ("workflow", "generation", "output"): (
        "DELETE /generation-runs/<run_id>",
        f"POST {_SESSION}/space/clear",
    ),
    ("output",): (
        f"DELETE {_SESSION}/outputs/<artifact_id>",
        "DELETE /translation-projects/<project_id>/exports/<artifact_id>",
        "POST /jobs/<job_id>/video-tail-decision",
    ),
    ("sources",): (
        "PATCH /sources/<source_asset_id>",
        "DELETE /sources/<source_asset_id>",
        "POST /sources/<source_asset_id>/restore",
        "POST /sources/<source_asset_id>/purge",
    ),
    ("sources", "sessions", "workflow"): (
        "POST /uploads",
        "POST /uploads/<upload_id>/complete",
        f"POST {_SESSION}/sources",
        f"DELETE {_SESSION}/sources/<attachment_id>",
        f"POST {_SESSION}/sources/reuse",
        f"POST {_SESSION}/sources/adopt-subtitles",
        f"POST {_SESSION}/sources/confirm-timing",
        f"POST {_SESSION}/sources/<artifact_id>/left-out/restore",
        "POST /source-cleaning-dispatch-batches/<batch_id>/submit",
        "POST /source-cleaning-dispatch-runs/<run_id>/terminate",
    ),
    ("sources", "sessions", "workflow", "generation", "output"): (
        f"POST {_SESSION}/sources/change",
        f"POST {_SESSION}/sources/<artifact_id>/passages/rebuild",
    ),
    ("voices",): (
        "POST /voices",
        "PATCH /voices/<voice_id>",
        "DELETE /voices/<voice_id>",
        "POST /voices/<voice_id>/samples",
        "POST /voices/<voice_id>/samples/from-artifact",
        "POST /voices/<voice_id>/samples/from-preview",
        "POST /voices/<voice_id>/samples/<sample_id>/replace",
        "PATCH /voices/<voice_id>/samples/<sample_id>/transcript",
        "DELETE /voices/<voice_id>/samples/<sample_id>",
        "POST /voice-collections",
        "PATCH /voice-collections/<collection_id>",
        "PATCH /voice-catalog/metadata",
        "POST /services/tts/xtts/models",
        "DELETE /services/tts/xtts/models/<path:model_id>",
    ),
}

CHANGED_DATA: dict[str, tuple[str, ...]] = {
    route: entities for entities, routes in _ROUTES.items() for route in routes
}
