"""Shared declarative metadata for the portable performance MCP actions.

Claiming a batch and its lease are in registrations/dispatch_shared.py, with the other kinds.
"""

_BASE = "/api/v1/sessions/{sessionId}/performance-plans"
# action, tool name, title, description, input model, risk/scope, operation, method, suffix
PERFORMANCE_ACTIONS = (
    (
        "list",
        "pandrator_list_performance_plans",
        "List speech direction plans",
        "List the plans of speech directions of a project, newest first, with their state "
        "and which one is adopted.",
        "ListPerformancePlansInput",
        "read",
        "app.read",
        "listPerformancePlans",
        "GET",
        "",
    ),
    (
        "get",
        "pandrator_get_performance_plan",
        "Inspect speech directions",
        "Read a plan's directions block by block. filter=unreviewed, unresolved or "
        "dialogue shows what needs a look; the version is what an edit or adoption needs.",
        "GetPerformancePlanInput",
        "read",
        "app.read",
        "getPerformancePlan",
        "GET",
        "/{planId}",
    ),
    (
        "create",
        "pandrator_create_performance_plan",
        "Create a speech direction draft",
        "Start a plan of directions (emotion, pace, who speaks) for a speech plan. "
        "mode=passive: you write them, batch by batch; llm: the configured model does; "
        "manual: an empty plan to edit. Words and blocks stay as they are.",
        "CreatePerformancePlanInput",
        "run",
        "app.run",
        "createPerformancePlan",
        "POST",
        "",
    ),
    (
        "edit",
        "pandrator_edit_performance_plan",
        "Edit or lock speech directions",
        "Change or lock directions of single blocks in a plan. Each item has annotation "
        "or speech_xml; a locked block changes only with unlock_locked.",
        "EditPerformancePlanInput",
        "write",
        "app.write",
        "editPerformancePlan",
        "PATCH",
        "/{planId}",
    ),
    (
        "adopt",
        "pandrator_adopt_performance_plan",
        "Adopt reviewed speech directions",
        "Let the narration use a reviewed plan. Recordings that are there stay; make new "
        "ones where the directions changed.",
        "AdoptPerformancePlanInput",
        "write",
        "app.write",
        "adoptPerformancePlan",
        "POST",
        "/{planId}/adopt",
    ),
    (
        "preview",
        "pandrator_preview_performance_plan",
        "Preview a compiled request without audio",
        "See what a service would be sent for one block with these directions, without "
        "making audio. Takes unsaved directions too.",
        "PreviewPerformancePlanInput",
        "read",
        "app.read",
        "previewPerformancePlan",
        "POST",
        "/{planId}/preview",
    ),
    (
        "analyse",
        "pandrator_analyse_performance_plan",
        "Resume delivery analysis with the configured LLM",
        "Go on with a plan whose directions the configured language model writes, after "
        "an interruption or an error. Answers with a job.",
        "AnalysePerformancePlanInput",
        "run",
        "app.run",
        "analysePerformancePlan",
        "POST",
        "/{planId}/analyse",
    ),
    (
        "submit",
        "pandrator_submit_performance_batch",
        "Submit validated speech directions",
        "Hand in the directions of a claimed batch: one item for each of its units, in "
        "order. The words are not yours to change here.",
        "SubmitPerformanceBatchInput",
        "run",
        "app.run",
        "submitPerformanceBatch",
        "POST",
        "/{planId}/batches/{batchId}/submit",
    ),
)


def performance_api_path(suffix: str) -> str:
    return _BASE + suffix
