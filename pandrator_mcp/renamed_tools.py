"""Tools that went into another one, for assistants whose instructions name the old one.

A call to an old name is answered with the sentence here, which a model follows in its
next call. Take an entry out one minor release after it was added.
"""

from __future__ import annotations

_KINDS = {
    "": "subtitles",
    "source_cleaning_": "source_cleaning",
    "speech_optimization_": "speech_optimization",
    "media_edit_": "media_edit",
}


def _dispatch() -> dict[str, str]:
    renamed: dict[str, str] = {}
    for prefix, kind in _KINDS.items():
        for old, new in (
            (f"list_{prefix}dispatch_runs", f"list_dispatch_runs with kind={kind}"),
            (f"get_{prefix}dispatch_run", f"get_dispatch_run with kind={kind}"),
            (f"claim_{prefix}dispatch_batch", f"claim_dispatch_batch with kind={kind}"),
            (f"terminate_{prefix}dispatch_run", f"terminate_dispatch_run with kind={kind}"),
        ):
            # The names of the subtitle tools are the ones that stayed.
            if prefix:
                renamed[old] = new
        for action in ("renew", "release"):
            renamed[f"{action}_{prefix}dispatch_batch"] = (
                f"update_dispatch_lease with action={action} and kind={kind}"
            )
    plan = "kind=performance and the plan_id as run_id"
    return renamed | {
        "claim_performance_batch": f"claim_dispatch_batch with {plan}",
        "renew_performance_batch": f"update_dispatch_lease with action=renew, {plan}",
        "release_performance_batch": f"update_dispatch_lease with action=release, {plan}",
    }


RENAMED: dict[str, str] = {
    f"pandrator_{old}": f"pandrator_{new}."
    for old, new in {
        **_dispatch(),
        "get_capabilities": "get_system_status; its answer has them under capabilities",
        "get_work_log": (
            "get_work with include_events=true, or events_after=0 for the log from its start"
        ),
        "plan_export_variant": (
            "plan_workflow with target_stage=export and continuation=false; "
            "the other arguments are the same"
        ),
        "plan_orchestrated_workflow": (
            "plan_workflow with passive_stages and target_stage in place of final_stage; "
            "it has no goal, materialize, filename, wait_seconds or packet_format"
        ),
        "update_session_settings": "patch_session_settings with replace=true",
        "update_generation_segment": (
            "update_generation_segments with updates=[{id, revision, changes}]; "
            "voice=null takes a voice of its own away"
        ),
        "preview_speech_selection": "preview_speech_selection_batch with changes=[the change]",
        "apply_speech_selection": "apply_speech_selection_batch with changes=[the change]",
        "get_audiobook_setup": "get_voice_setup",
        "configure_audiobook": "configure_voice_setup; take expected_revision from get_voice_setup",
    }.items()
}
