"""What the fields that many tools share mean, and which tools take something away.

A field described at its tool keeps that description. The sentences here are added where
there is none, and only for fields whose name does not say enough to get a call right.
"""

from __future__ import annotations

from typing import Any

_FIELDS = {
    "idempotency_key": "Your own ID for this request, 8 or more characters; the same again is a retry of it.",
    "response_mode": "structured only if your client reads structuredContent.",
    "lease_token": "From the claim of this batch.",
    "cursor": "next_cursor of the page before.",
    "audio_version_side": (
        "For a run that changed voices: its recordings after the change, or those before it."
    ),
    "segment_ids": "Block IDs from pandrator_list_generation_segments.",
    "service_id": "A service ID from pandrator_get_tts_catalog.",
    "admission": (
        "true takes the request in and prepares it as a job; false prepares it first and may "
        "run into your time limit."
    ),
}
_WORKSPACE = "Left out: the project's workspace, or your personal one."
_PROJECT = "project_id of pandrator_get_session, not the session's own ID."
_TRANSLATION_PROJECT = "The translation project's ID."

#: Whose revision each tool compares. It has to be the one that was read last.
_REVISION_OF = {
    "the workspace": """
        rename_workspace set_workspace_member_role remove_workspace_member leave_workspace
        archive_workspace restore_workspace invite_workspace_user revoke_workspace_invitation
        recover_workspace_manager
    """,
    "the project (pandrator_get_session)": """
        grant_project_view revoke_project_view fork_session create_translation_project
        update_session trash_session restore_session delete_session_permanently
        adopt_subtitle_source prepare_speech_plan
    """,
    "the installation mode (pandrator_get_installation_mode)": "enable_collaboration",
    "the sharing settings": "configure_public_sharing",
    "the link": "revoke_project_link",
    "the submission": "review_link_submission",
    "the entry": "update_pronunciation delete_pronunciation",
    "the generation controls": "update_generation_controls",
    "the translation project": "create_translation_branches",
    "the hold": "release_translation_branch_hold",
    "the deletion policy": "update_session_trash_policy",
    "the voice": "update_voice_metadata publish_voice unpublish_voice",
    "the group": "update_voice_collection",
    "the voice's entry in the catalogue, 0 without one": "update_catalog_voice_metadata",
    "the item": "edit_sound_library",
    "the project's sounds, 0 before the first": "edit_project_sounds",
    "the edit": "update_media_edit refine_media_edit_boundary",
    "the captions (pandrator_preview_subtitles)": """
        patch_subtitle_passages replace_subtitle_text patch_subtitle_cues
    """,
    "the captions the file replaces, 0 for none": "import_subtitles",
    "this section of the settings (pandrator_get_session_settings)": "patch_session_settings",
    "section tts of the settings (pandrator_get_session_settings)": "configure_tts",
    "the block": "select_take",
    "the installation (pandrator_manager_status)": "plan_component_change",
    "the setup, 64 characters (pandrator_get_voice_setup)": "configure_voice_setup",
    "the evidence record": "resolve_subtitle_evidence",
}
_REVISIONS = {tool: of for of, tools in _REVISION_OF.items() for tool in tools.split()}

#: What takes something away, stops running work or can cost money. Clients ask a person
#: before they run one of these, so what only makes a new file is not among them.
DESTRUCTIVE = frozenset(
    f"pandrator_{name}"
    for name in """
    cancel_work control_runtime delete_output delete_pronunciation
    delete_session_permanently execute_component_plan execute_workflow_plan
    issue_user_password_reset leave_workspace regenerate_segments remove_workspace_member
    repair_generation_timing revoke_project_link revoke_project_view transcription_delete
    unpublish_voice update_user
    """.split()
)


def _note(tool: str, field: str, schema: dict[str, Any]) -> str | None:
    if field == "expected_revision":
        of = _REVISIONS.get(tool)
        return f"Revision of {of}, as you last read it." if of else None
    if tool == "revise_speech_block_plan" and field == "cursor":
        return "split: the character position in that text at which the second block begins."
    if field == "workspace_id":
        return _WORKSPACE if "default" in schema else None
    if field == "project_id":
        return _TRANSLATION_PROJECT if "translation" in tool else _PROJECT
    return _FIELDS.get(field)


def describe_fields(name: str, parameters: dict[str, Any]) -> None:
    """Add the shared sentences, and write "X or null, null by default" as an optional X.

    A null that is sent is accepted as before. Saying so for each of 380 fields cost every
    client that reads the whole list 4,000 tokens. Inside objects it stays, since a null
    may clear a value there.
    """

    tool = name.removeprefix("pandrator_")
    for field, schema in parameters["properties"].items():
        if not schema.get("description") and (note := _note(tool, field, schema)):
            schema["description"] = note
        choices = schema.get("anyOf")
        if schema.get("default", ...) is None and isinstance(choices, list):
            real = [choice for choice in choices if choice != {"type": "null"}]
            if len(real) < len(choices):
                del schema["default"], schema["anyOf"]
                schema.update(real[0] if len(real) == 1 else {"anyOf": real})
