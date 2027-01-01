"""Which tools a client loads: all of them, or the sets for its work.

A client that reads every definition before the first word pays some 60,000 tokens
for all of them. Which set a tool belongs to is written here, once for each tool.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Toolset:
    about: str
    tools: frozenset[str]


def _set(about: str, names: str) -> Toolset:
    return Toolset(about, frozenset(f"pandrator_{name}" for name in names.split()))


TOOLSETS: dict[str, Toolset] = {
    "core": _set(
        "Projects, sources, settings, workflow, work and files.",
        """
        attach_existing_source browse_local_sources cancel_translation_project_operation
        cancel_work configure_audiobook configure_speech_optimization configure_tts
        create_session create_text_source describe_parameters download_artifact
        execute_workflow_plan explain_system get_audiobook_setup get_capabilities
        get_installation_mode get_provider_status get_session get_session_settings
        get_system_status get_target_status get_work get_work_log get_workflow
        get_workflow_inputs import_local_source import_source_url import_subtitles
        list_artifacts list_sessions list_shared_projects list_sources list_work
        patch_session_settings plan_export_variant plan_orchestrated_workflow
        plan_workflow recommend_next_steps select_workflow_input source_left_out
        transcription_cancel update_session update_session_settings
        """,
    ),
    "passive": _set(
        "Correcting, translating, cleaning and preparing texts yourself, batch by batch.",
        """
        claim_dispatch_batch claim_media_edit_dispatch_batch claim_performance_batch
        claim_source_cleaning_dispatch_batch claim_speech_optimization_dispatch_batch
        create_dispatch_run create_media_edit_dispatch_run
        create_source_cleaning_dispatch_run create_speech_optimization_dispatch_run
        get_dispatch_preview get_dispatch_run get_media_edit_dispatch_run
        get_source_cleaning_dispatch_run get_speech_optimization_dispatch_run
        inspect_dispatch_split_boundaries inspect_source_cleaning_dispatch_extraction
        list_dispatch_runs list_media_edit_dispatch_runs
        list_source_cleaning_dispatch_runs list_speech_optimization_dispatch_runs
        release_dispatch_batch release_media_edit_dispatch_batch
        release_performance_batch release_source_cleaning_dispatch_batch
        release_speech_optimization_dispatch_batch renew_dispatch_batch
        renew_media_edit_dispatch_batch renew_performance_batch
        renew_source_cleaning_dispatch_batch renew_speech_optimization_dispatch_batch
        submit_dispatch_batch submit_media_edit_dispatch_batch submit_performance_batch
        submit_source_cleaning_dispatch_batch submit_speech_optimization_dispatch_batch
        terminate_dispatch_run terminate_media_edit_dispatch_run
        terminate_source_cleaning_dispatch_run
        terminate_speech_optimization_dispatch_run
        """,
    ),
    "subtitles": _set(
        "Reading, correcting and transcribing subtitles.",
        """
        adopt_subtitle_source get_subtitle_evidence get_subtitle_evidence_routes
        patch_subtitle_cues patch_subtitle_passages preview_subtitle_passages
        preview_subtitles replace_subtitle_text request_subtitle_evidence
        resolve_subtitle_evidence transcribe transcription_delete transcription_get
        transcription_result
        """,
    ),
    "speech": _set(
        "Speech plans, passages, recordings, pronunciation and the list of voices.",
        """
        apply_speech_selection apply_speech_selection_batch assemble_generation_run
        create_pronunciation delete_pronunciation generate_speech_plan
        get_generation_controls get_generation_operation get_generation_run_coverage
        get_speech_plan_status get_speech_selection_context get_tts_catalog
        get_voice_catalog list_generation_runs list_generation_segments
        list_pronunciations list_speech_plan_revisions prepare_speech_plan
        preview_recast preview_speech_segment preview_speech_selection
        preview_speech_selection_batch preview_undo_recast recast_voices
        regenerate_segments repair_generation_timing review_speech_plan
        revise_speech_block_plan revise_speech_block_plan_batch select_take undo_recast
        update_generation_controls update_generation_segment update_generation_segments
        update_pronunciation configure_voice_setup get_voice_setup
        """,
    ),
    "voices": _set(
        "Making, auditioning and describing voices.",
        """
        audition_voice create_voice create_voice_collection
        design_google_voice get_audio_cpp_catalogue get_voice_capabilities
        get_voice_samples import_voice_reference list_voice_collections
        promote_voice_design publish_voice refresh_tts_catalog review_voice_transcript
        setup_designed_voice transcribe_voice_sample unpublish_voice
        update_catalog_voice_metadata update_voice_collection update_voice_metadata
        """,
    ),
    "sounds": _set(
        "Performance directions, sounds and music.",
        """
        adopt_performance_plan analyse_performance_plan create_performance_plan
        edit_performance_plan generate_sound get_performance_plan import_audio_reference
        list_performance_plans preview_performance_plan project_sounds sound_catalogue
        sound_library
        """,
    ),
    "recordings": _set(
        "Cutting recordings by their words.",
        """
        get_media_edit inspect_media_edit_boundary list_media_edit_cuts
        plan_media_edit_workflow prepare_media_edit propose_media_edit
        refine_media_edit_boundary render_media_edit update_media_edit
        """,
    ),
    "languages": _set(
        "One source in several languages.",
        """
        create_translation_branch_hold create_translation_branches
        create_translation_project execute_translation_project_operation
        get_translation_project get_translation_project_export_manifest
        get_translation_project_operation list_translation_branch_holds
        list_translation_branch_outputs patch_translation_project_settings
        preview_translation_project_operation release_translation_branch_hold
        request_translation_project_export_bundle
        retry_translation_project_operation_preview
        """,
    ),
    "administration": _set(
        "Sharing, workspaces, accounts, copies, deletion and the Manager.",
        """
        accept_workspace_invitation archive_workspace configure_public_sharing
        control_runtime copy_current_project create_comparison_export
        create_project_link create_user create_workspace decline_workspace_invitation
        delete_output delete_session_permanently enable_collaboration
        execute_component_plan fork_session get_link_submission get_project_copy
        get_project_viewers get_public_sharing_settings get_session_purge_inspection
        get_session_trash_policy get_workspace grant_project_view invite_workspace_user
        issue_user_password_reset leave_workspace list_link_submissions
        list_my_workspace_invitations list_project_links list_users
        list_workspace_invitations list_workspace_members list_workspaces
        list_workspaces_without_manager manager_doctor manager_status
        plan_component_change preview_project_copy preview_session_deletion
        recover_workspace_manager remove_workspace_member rename_workspace
        restore_session restore_workspace review_link_submission revoke_project_link
        revoke_project_view revoke_workspace_invitation search_project_viewers
        search_workspace_users set_workspace_member_role trash_session
        update_session_trash_policy update_user
        """,
    ),
}
#: What a person does with a book, a film or subtitles, without the workshops around it.
WORK = ("core", "passive", "subtitles", "speech")


def parse_toolsets(value: str | None) -> tuple[str, ...]:
    """The sets that a comma-separated choice names; none of them means all tools."""

    chosen: set[str] = set()
    for name in (item.strip().lower() for item in str(value or "").split(",")):
        if name in {"", "all"}:
            if name:
                return ()
        elif name == "work":
            chosen.update(WORK)
        elif name in TOOLSETS:
            chosen.add(name)
        else:
            raise ValueError(
                f"There is no tool set {name!r}. Choose from all, work, {', '.join(TOOLSETS)}."
            )
    # Without the core nothing can be opened, followed or downloaded.
    return tuple(name for name in TOOLSETS if name == "core" or name in chosen) if chosen else ()


def offered(tool: str, toolsets: tuple[str, ...]) -> bool:
    return not toolsets or any(tool in TOOLSETS[name].tools for name in toolsets)


def set_of(tool: str) -> str | None:
    return next((name for name, item in TOOLSETS.items() if tool in item.tools), None)


def sets_not_loaded(toolsets: tuple[str, ...]) -> dict[str, str]:
    """The other sets and what they are for, so that an assistant can name the right one."""

    return {
        name: item.about for name, item in TOOLSETS.items() if toolsets and name not in toolsets
    }
