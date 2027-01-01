"""Deterministic MCP prompt registrations.

A prompt names the guide with the way to the result; the steps stand only there.
"""

from __future__ import annotations

from typing import Any, Literal

_PASSIVE_KINDS = {
    "subtitle_correction": (
        'pandrator_create_dispatch_run(kind="correction")',
        "subtitles",
    ),
    "subtitle_translation": (
        'pandrator_create_dispatch_run(kind="translation")',
        "subtitles",
    ),
    "source_cleanup": ("pandrator_create_source_cleaning_dispatch_run", "audiobooks"),
    "speech_optimization": ("pandrator_create_speech_optimization_dispatch_run", "audiobooks"),
}


def _read(topic: str) -> str:
    return f'pandrator_explain_system(topic="{topic}", detail="full")'


def _follow(topic: str) -> str:
    return (
        f"Read {_read(topic)} and follow its numbered steps. For a project that exists, "
        "pandrator_recommend_next_steps says which step is open. Before you execute a plan, ask "
        "the person about each confirmation it lists. Voices, models and services named in the "
        "goal are wishes: find them in the catalogues."
    )


def register_prompts(server: Any) -> None:
    """Register prompts at their existing inventory position."""

    @server.prompt(name="start_audiobook")
    def start_audiobook_prompt(goal: str) -> str:
        """Make an audiobook with the person, from the text to the file."""

        return f"Help the person make this audiobook: {goal}\n{_follow('audiobooks')}"

    @server.prompt(name="dub_media")
    def dub_media_prompt(goal: str) -> str:
        """Dub a film with the person, from the recording to the file."""

        return f"Help the person dub this recording: {goal}\n{_follow('voiceover-and-dubbing')}"

    @server.prompt(name="produce_subtitles")
    def produce_subtitles_prompt(goal: str) -> str:
        """Make subtitles with the person, from the recording to the file."""

        return f"Help the person make these subtitles: {goal}\n{_follow('subtitles')}"

    @server.prompt(name="produce_voiceover_end_to_end")
    def produce_voiceover_end_to_end_prompt(goal: str) -> str:
        """Carry a voiceover through to its files, doing the language work yourself."""

        return (
            f"Carry this through to the finished files: {goal}\n"
            f"{_follow('voiceover-and-dubbing')} Correct and translate the text yourself, batch "
            f"by batch; {_read('durable-work')} says how. Plan and export each file the person "
            "wants on its own, download it, and say which files there are and where."
        )

    @server.prompt(name="run_passive_processing")
    def run_passive_processing_prompt(
        kind: Literal[
            "subtitle_correction",
            "subtitle_translation",
            "source_cleanup",
            "speech_optimization",
        ],
        goal: str,
    ) -> str:
        """Correct, translate, clean or prepare a text yourself, batch by batch."""

        create, topic = _PASSIVE_KINDS[kind]
        return (
            f"Do this language work yourself ({kind.replace('_', ' ')}): {goal}\n"
            f'Read "Batches you work on yourself" in {_read("durable-work")}, and '
            f"{_read(topic)} for what the text needs. Create the run with {create} and the "
            "person's wishes as instructions, then claim and submit as the next actions say "
            "until it is complete. No language model has to be set up: you are the one who works."
        )

    @server.prompt(name="diagnose_failed_work")
    def diagnose_failed_work_prompt(work_id: str) -> str:
        """Find out why a job failed, without changing anything."""

        return (
            f"Find out why the work {work_id} failed: "
            f'pandrator_get_work(work_id="{work_id}", include_events=true). '
            f'"When something fails" in {_read("durable-work")} helps to read it. Explain the '
            "cause and what you propose. Do not repeat, cancel or repair anything unless the "
            "person asks for it."
        )

    @server.prompt(name="repair_pandrator_instance")
    def repair_instance_prompt(goal: str = "restore healthy operation") -> str:
        """Repair the installation with a plan that the person confirms."""

        return (
            f"Help the person with their Pandrator installation: {goal}\n"
            "Look first: pandrator_get_target_status, pandrator_manager_status and "
            f"pandrator_manager_doctor change nothing. Then follow {_read('manager-and-recovery')}. "
            "Repair or restart only what the person has confirmed."
        )
