"""The recordings of one run, made passage by passage."""

from __future__ import annotations

import os
import stat
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import insert, select, update
from sqlalchemy.orm import Session, defer

from pandrator.logic.google_tts_audio import TtsNoAudioError
from pandrator.logic.local_audio_decode import load_local_audio_segment
from pandrator.logic.retry_utils import status_code_from_error
from pandrator.logic.tts_handler import TtsGenerationError
from pandrator.logic.tts_retry import (
    DEFAULT_TTS_MAX_ATTEMPTS,
    SKIPPABLE_TTS_FAILURES,
    TTS_FAILURE_LABELS,
    TtsConfigurationError,
    TtsRetryPaused,
    retry_reason_suffix,
    tts_failure_reason,
)

from ..access.contracts import AccessDenied
from ..cast import plan_blocks
from ..cast.assembly_silences import remap_render_parts_after_rvc
from ..db.models import (
    Artifact,
    AudioTake,
    GenerationRun,
    GenerationSegment,
    Job,
    generation_run_takes_table,
    new_id,
    utcnow,
)
from ..jobs.generation_progress import JobProgressState
from ..jobs.job_lease_fence import (
    OWNED_JOB_STATUSES,
    JobLeaseLost,
    job_lease_held,
    require_job_lease,
)
from ..jobs.job_reconciliation import GENERATION_ACTIVE_STATUSES
from ..jobs.workflow_generation_protocols import Progress
from ..plans.pronunciation_marks import MARK_KEY as PRONUNCIATION_MARK_KEY
from ..plans.pronunciation_marks import respell
from ..providers.tts_provider_contracts import (
    TtsBatchResult,
    TtsProviderError,
    TtsSynthesisResult,
    synthesize_with_optional_timing,
)
from ..voices.pronunciations import CONTEXT_KEY as PRONUNCIATION_CONTEXT_KEY
from .generation_run_inputs import (
    ChangeSettings,
    GenerationExecutionContext,
    Prove,
    RunInputs,
    SpeechSettings,
    SpokenForms,
    VoiceConversion,
)
from .workflow_generation_publication import (
    GenerationTakePublication,
    publish_generation_take,
)

if TYPE_CHECKING:
    from pydub import AudioSegment

    from ..db.database import Database

# A run stops after this many consecutive segments come back without audio
# for no stated reason: by then the provider, not the text, is the likely cause.
MAX_CONSECUTIVE_NO_AUDIO_SEGMENTS = 3

# Why a passage keeps the recording it has.
_KEPT = {
    "completed": "Kept completed segment {} of {}",
    "in this voice": "Kept segment {} of {}, already in this voice",
}

VOICE_CHANGED = (
    "A voice reference or segment delivery setting changed during generation. "
    "Start a new run to keep its audio consistent."
)


def spoken_text_for_request(text: str, node_kind: str | None, tts_settings: dict[str, Any]) -> str:
    """Give a heading a sentence end for the speech service only.

    Chapter titles are stored and shown exactly as the book wrote them. Some
    engines speak an unpunctuated title with an open ending, so the mark is
    added where a request is built, never in the plan.

    A request whose speech markup covers its exact characters is left as it is.
    """
    if node_kind != "chapter_marker" or "_performance_markup_scope" in tts_settings:
        return text
    from pandrator.logic.text_preprocessor import (
        _ends_with_terminal_punctuation,
        _terminal_punctuation_for,
    )

    stripped = text.rstrip()
    marks = _terminal_punctuation_for(str(tts_settings.get("language") or "auto"), stripped)
    if not stripped or _ends_with_terminal_punctuation(stripped, marks):
        return text
    return stripped + "."


def _keep_converted_take(
    session: Session,
    session_id: str,
    segment: GenerationSegment,
    run_id: str,
    take_id: str,
    expected_selection: dict[str, Any] | None,
) -> None:
    """Have a conversion run play a recording that is in its voice already."""

    from ..artifacts.output_assembly_lifecycle import mark_output_assemblies_stale
    from ..plans.generation_edit_audio import selection_is_unchanged
    from ..plans.speech_plan_audio_reuse import take_words_match

    session.execute(
        insert(generation_run_takes_table)
        .prefix_with("OR IGNORE")
        .values(run_id=run_id, block_id=segment.id, take_id=take_id)
    )
    takes = session.scalars(
        select(AudioTake).where(AudioTake.generation_segment_id == segment.id)
    ).all()
    selected = next((item for item in takes if item.is_active), None)
    if selected is None or selected.id != take_id:
        if not selection_is_unchanged(selected, expected_selection):
            return  # Somebody chose another recording while this run was waiting.
        # It was converted into another voice since: this recording plays again.
        for item in takes:
            item.is_active = item.id == take_id
            item.revision += 1
        segment.revision += 1
        mark_output_assemblies_stale(session, session_id)
    take = session.get_one(AudioTake, take_id)
    metadata = session.get_one(Artifact, take.artifact_id).metadata_json
    segment.status = "stale" if take_words_match(metadata, segment) is False else "completed"
    segment.updated_at = utcnow()


def _status_after_attempt(session: Session, block_id: str, *, canceled: bool = False) -> str:
    """What a block is after a failed or cancelled attempt.

    A previous completed take stays usable: regeneration does not hide good
    audio behind a failed status. Without one, a cancellation leaves the
    block ready and a failure leaves it failed.
    """

    has_active_take = session.scalar(
        select(AudioTake.id)
        .where(
            AudioTake.generation_segment_id == block_id,
            AudioTake.is_active.is_(True),
            AudioTake.status == "completed",
        )
        .limit(1)
    )
    return "completed" if has_active_take else ("ready" if canceled else "failed")


def _own_write(session: Session) -> None:
    """Take the writer with the pending change, then check whose job it is."""
    session.flush()
    require_job_lease(session)


def stop_asked_before_request(event: Any) -> bool:
    """Whether to start no further speech request.

    A stop that remembers its last answer is asked afresh here.
    """

    return bool(getattr(event, "is_set_at_boundary", event.is_set)())


class _PauseSignal:
    """Observe the run's pause flag while waiting between attempts."""

    def __init__(self, database: Database, run_id: str) -> None:
        self._database = database
        self._run_id = run_id
        self._local = threading.Event()
        self._last_check = -1.0

    def is_set(self) -> bool:
        if self._local.is_set():
            return True
        now = time.monotonic()
        if now - self._last_check < 1.0:
            return False
        self._last_check = now
        with self._database.snapshot_session() as session:
            paused = session.scalar(
                select(GenerationRun.pause_requested).where(GenerationRun.id == self._run_id)
            )
        if paused:
            self._local.set()
        return bool(paused)

    def wait(self, timeout: float | None = None) -> bool:
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            if self.is_set():
                return True
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                return False
            self._local.wait(0.2 if remaining is None else min(0.2, remaining))


@dataclass(frozen=True, slots=True)
class _Passage:
    """A passage as it was when its turn came."""

    id: str
    index: int
    number: int
    text: str
    node_kind: str | None
    speaker: str | None
    language: str
    voice: str | None
    # Where its parts are joined, silences are kept as the book's structure asks.
    keeps_boundaries: bool


@dataclass(slots=True)
class _Spoken:
    """What the speech service answered."""

    audio: AudioSegment | None
    parts: list[dict[str, Any]] = field(default_factory=list)
    timing: dict[str, Any] | None = None
    # What several voices said together, where that is not what was asked of one.
    words: str | None = None


@dataclass(slots=True)
class _Recording:
    """A new recording with what is kept beside it."""

    audio: AudioSegment
    kind: str
    settings: dict[str, Any]
    text: str
    words: str
    model: str
    parts: list[dict[str, Any]]
    timing: dict[str, Any] | None
    marks: list[list[str]] | None
    pronunciation_context: dict[str, str]
    parent_take_id: str | None
    parent_ids: list[str] = field(default_factory=list)


class _TakeFile:
    """The file of one recording; it goes again unless the recording was stored."""

    def __init__(self) -> None:
        self.path: Path | None = None
        self.kept = False
        self._identity: tuple[int, int] | None = None

    def write(self, path: Path, audio: AudioSegment) -> None:
        self.path = path
        with path.open("xb") as output:
            info = os.fstat(output.fileno())
            self._identity = (info.st_dev, info.st_ino)
            audio.export(output, format="wav")

    def discard(self, context: GenerationExecutionContext) -> None:
        if self.path is None or self._identity is None or self.kept:
            return
        try:
            info = self.path.lstat()
            if stat.S_ISREG(info.st_mode) and (info.st_dev, info.st_ino) == self._identity:
                self.path.unlink(missing_ok=True)
        except FileNotFoundError:
            pass
        except OSError:
            context._logger.warning(
                "Could not remove uncommitted generation take %s", self.path, exc_info=True
            )


class SegmentRenderer:
    """Makes the recordings of a run and stores each as soon as it is there.

    ``run`` answers with the state of a run that was paused or cancelled, and with
    None once every passage had its turn. What it counted is read afterwards.
    """

    def __init__(
        self,
        context: GenerationExecutionContext,
        inputs: RunInputs,
        speech: SpeechSettings,
        forms: SpokenForms,
        conversion: VoiceConversion,
        *,
        progress: Progress,
        progress_state: JobProgressState | None,
        cancel_event: threading.Event,
        prove: Prove,
        validate: ChangeSettings,
        prepare_reference: ChangeSettings,
    ) -> None:
        self.context = context
        self.inputs = inputs
        self.speech = speech
        self.forms = forms
        self.conversion = conversion
        self.progress = progress
        self.progress_state = progress_state
        self.cancel_event = cancel_event
        self.prove = prove
        self.validate = validate
        self.prepare_reference = prepare_reference
        # An alternate voice for the marked passages owns the address of this run. A
        # first-class service's explicit base URL must reach the synthesis boundary
        # instead of the source provider's.
        self.tts_urls = context._tts_urls(speech.used)
        with context.database.session() as session:
            self.plan_total = plan_blocks.revision_block_counts(
                session, [inputs.plan_revision_id]
            ).get(inputs.plan_revision_id, (0, 0))[0]

        self.generated = 0
        # A resume keeps every block that already has a completed take. Count them
        # all before the loop: the pace estimate must divide by the blocks that
        # still need synthesis, and counting a kept block only when the loop
        # reaches it made the earlier blocks look as if they had taken its time.
        # The report below counts every kept block as done from the start, so
        # done - kept is always the number of blocks synthesised in this attempt.
        self.skipped = sum(
            (inputs.resuming and segment_id in inputs.completed)
            + (segment_id in conversion.already_in_voice)
            for segment_id in inputs.segment_ids
        )
        # Kept blocks the loop has already passed. They are added to the reported
        # done count, so keeping them does not make the loop's own index lag.
        self._kept_seen = 0
        # Segments the provider declined or returned without audio. The run goes
        # on and finishes partial; these are reported with their reasons.
        self.failed: list[dict[str, Any]] = []
        self.last_refusal: BaseException | None = None
        self._no_audio_in_a_row = 0
        # After a passage fails at its last attempt, the next passages get one
        # attempt each: an outage then stops quickly, while one bad sentence does
        # not end the book.
        self._failures_in_a_row = 0
        self._single_attempt_next = False

        self._pause_signal = _PauseSignal(context.database, inputs.run_id)
        self._input_parents: dict[str, set[str]] = {}
        self._input_parents_lock = threading.Lock()
        # Pure catalogue data, shared within this attempt; the identities stay fresh.
        self._catalogue_cache: dict[Any, Any] = {}
        self._verified_qwen_voices: set[str] = set()
        # Grouped requests: what was sent for each passage, and the answers in order.
        self._sent: dict[str, dict[str, Any]] = {}
        self._answers: Iterator[TtsBatchResult] | None = None
        # Groups made at the same time end together: a pause waits for the start of
        # the next one, and so does the error of one of their passages.
        self._wave_starts: set[str] = set()
        self._wave_error: Exception | None = None

    # The run as a whole

    def run(self) -> dict[str, Any] | None:
        if not self.inputs.converts_recordings:
            interruption = self._send_groups()
            if interruption is not None:
                return self.stopped(interruption)
        for index, segment_id in enumerate(self.inputs.segment_ids):
            if self._wave_error is not None and segment_id in self._wave_starts:
                break
            stopped = self._render(index, segment_id)
            if stopped is not None:
                return stopped
        if self._wave_error is not None:
            self.keep_failures()
            raise self._wave_error
        return None

    def stopped(self, status: str) -> dict[str, Any]:
        return {
            "generation_run_id": self.inputs.run_id,
            "status": status,
            "generated": self.generated,
            **({"failed_segments": self.failed} if self.failed else {}),
        }

    def keep_failures(self) -> None:
        """Leave what failed with the job before the run ends in an error."""

        if not self.failed or not self.inputs.working_job_id:
            return
        with self.context.database.immediate_session() as session:
            require_job_lease(session)
            job = session.get(Job, self.inputs.working_job_id)
            if job is not None:
                job.result_json = {
                    "generation_run_id": self.inputs.run_id,
                    "generated": self.generated,
                    "failed_segments": self.failed,
                }

    def _share(self, done: int) -> float:
        """The progress of the run with this many passages behind it."""
        forms = self.forms.share
        return forms + (done / len(self.inputs.segment_ids)) * (1.0 - forms)

    def _interruption(self) -> str | None:
        """Whether somebody asked to stop; the run is then marked so."""

        with self.context.database.immediate_session() as session:
            flags = session.execute(
                select(GenerationRun.cancel_requested, GenerationRun.pause_requested).where(
                    GenerationRun.id == self.inputs.run_id
                )
            ).one_or_none()
            if flags is None:
                raise KeyError(self.inputs.run_id)
            if self.cancel_event.is_set() or flags.cancel_requested:
                status = "canceled"
            elif flags.pause_requested:
                status = "paused"
            else:
                return None
            require_job_lease(session)
            session.execute(
                update(GenerationRun)
                .where(GenerationRun.id == self.inputs.run_id)
                .values(status=status, updated_at=utcnow())
            )
        return status

    # Grouped requests

    def _send_groups(self) -> str | None:
        """Send the passages in groups where the service takes them so."""

        inputs, speech, context = self.inputs, self.speech, self.context
        # The settings chosen for marked passages may switch provider: do not reuse
        # the source provider's streaming/batching capabilities for them. A composite
        # segment owns its internal requests and publishes one take only after every
        # voice part succeeds.
        if speech.override or speech.is_cast:
            return None
        capabilities = context.tts_providers.synthesis_capabilities(speech.base, **self.tts_urls)
        size = context._negotiated_tts_batch_size(
            speech.base, self.tts_urls, capabilities=capabilities
        )
        if size <= 1:
            return None
        wanted = [
            segment_id
            for segment_id in inputs.segment_ids
            if not inputs.resuming or segment_id not in inputs.completed
        ]

        def report(prepared: int) -> str | None:
            self.progress(
                self.forms.share, f"Preparing speech requests: {prepared} of {len(wanted)}"
            )
            return self._interruption()

        interruption = report(0)
        if interruption is not None:
            return interruption
        items: list[tuple[str, str, dict[str, Any]]] = []
        for count, segment_id in enumerate(wanted, start=1):
            seed = inputs.seeds[segment_id]
            words = self.forms.words.get(segment_id, str(seed["text"]))
            settings = self._passage_settings(
                segment_id, words, language=seed["language"], voice=seed["voice"]
            )
            self._sent[segment_id] = {
                "text": str(seed["text"]),
                "words": words,
                "settings": settings,
            }
            items.append(
                (segment_id, spoken_text_for_request(words, seed["node_kind"], settings), settings)
            )
            if count % 25 == 0 or count == len(wanted):
                interruption = report(count)
                if interruption is not None:
                    return interruption
        if not items:
            return None
        self._require_unchanged_voices(wanted)
        interruption = self._interruption()
        if interruption is not None:
            return interruption
        self._answers = context._start_streaming_tts_batch(
            items,
            batch_size=size,
            tts_urls=self.tts_urls,
            cancel_event=self.cancel_event,
            retry_tracker=self.progress_state.retry if self.progress_state is not None else None,
        )
        if capabilities is not None and capabilities.parallel_synthesis:
            self._wave_starts = set(wanted[::size])
        context._logger.info(
            "Using grouped %s-item TTS batches for %d generation segments.", size, len(items)
        )
        return None

    def _require_unchanged_voices(self, segment_ids: list[str]) -> None:
        from ..plans.generation_audio_identity import plan_audio_identities

        with self.context.database.session() as session:
            current = plan_audio_identities(
                session,
                self.inputs.plan_revision_id,
                self.inputs.snapshot,
                segment_ids=segment_ids,
                _semantic_contexts=self.inputs.performance_contexts,
            )
        if current != {item: self.inputs.audio_identities.get(item) for item in segment_ids}:
            raise ValueError(VOICE_CHANGED)

    # One passage

    def _render(self, index: int, segment_id: str) -> dict[str, Any] | None:
        """Make and store one recording; an answer means that the run stops here."""

        passage = self._open(index, segment_id)
        if isinstance(passage, str):
            kept = _KEPT.get(passage)
            if kept is None:
                return self.stopped(passage)
            self._kept_seen += 1
            self.progress(
                self._share(index + 1), kept.format(index + 1, len(self.inputs.segment_ids))
            )
            return None
        self.progress(
            self._share(index),
            f"Generating speech: passage {passage.number} of {self.plan_total}",
        )
        if self.progress_state is not None:
            # Structured counts for the running estimate; never parsed from text.
            # Kept blocks count as done from the start, so done - kept is the
            # number of blocks this attempt has actually synthesised.
            self.progress_state.set_blocks(
                index + (self.skipped - self._kept_seen),
                len(self.inputs.segment_ids),
                kept=self.skipped,
            )
        take = _TakeFile()
        try:
            recording = (
                self._convert(passage) if self.inputs.converts_recordings else self._speak(passage)
            )
            if recording is None:
                return None
            self._store(passage, recording, take)
            self.generated += 1
            self._no_audio_in_a_row = 0
            self._failures_in_a_row = 0
            self._single_attempt_next = False
            self.progress(
                self._share(index + 1),
                f"Generated passage {passage.number} of {self.plan_total}",
            )
        except Exception as error:
            take.discard(self.context)
            status = self._after_failure(passage, error, stored=take.kept)
            return None if status is None else self.stopped(status)
        return None

    def _open(self, index: int, segment_id: str) -> _Passage | str:
        """The passage to speak now, or why it is not spoken: kept, or the run stops."""

        inputs = self.inputs
        with self.context.database.session() as session:
            # The job holds the snapshot from its first load, so a per-block
            # read of the run defers the 12 MB document rather than decoding it.
            run = session.get(
                GenerationRun,
                inputs.run_id,
                options=[defer(GenerationRun.settings_snapshot_json, raiseload=True)],
            )
            segment = plan_blocks.block_in_revision(session, inputs.plan_revision_id, segment_id)
            if run is None:
                raise KeyError(inputs.run_id)
            status = None
            if run.cancel_requested or stop_asked_before_request(self.cancel_event):
                status = "canceled"
            elif run.pause_requested and (not self._wave_starts or segment_id in self._wave_starts):
                status = "paused"
            if status is not None:
                run.status = status
                run.updated_at = utcnow()
                _own_write(session)
                return status
            if inputs.resuming and segment_id in inputs.completed:
                return "completed"
            if segment is None:
                raise KeyError(segment_id)
            if segment_id in self.conversion.already_in_voice:
                self.prove(session)
                _keep_converted_take(
                    session,
                    inputs.session_id,
                    segment,
                    inputs.output_run_id,
                    self.conversion.already_in_voice[segment_id],
                    inputs.guards.get(segment_id),
                )
                _own_write(session)
                return "in this voice"
            segment.status = "running"
            segment.updated_at = utcnow()
            _own_write(session)
            return _Passage(
                id=segment_id,
                index=index,
                number=int(segment.ordinal) + 1,
                text=segment.text,
                node_kind=segment.node_kind,
                speaker=segment.speaker,
                language=self.context._usable_language(segment.language),
                voice=str(segment.voice or "").strip() or None,
                keeps_boundaries=(
                    inputs.workflow_kind == "audiobook" and segment.node_kind != "subtitle_cue"
                ),
            )

    def _store(self, passage: _Passage, recording: _Recording, take: _TakeFile) -> None:
        """Write the file and make it the passage's recording, both or neither."""

        from pandrator.logic.media.media_process import MediaProcessCancelled

        from ..artifacts.output_assembly_lifecycle import mark_output_assemblies_stale
        from ..plans.generation_audio_identity import identity_for_storage

        inputs, context = self.inputs, self.context
        speaks = not inputs.converts_recordings
        is_cast = speaks and self.speech.is_cast
        audio, words = recording.audio, recording.words
        self.prove(None)
        verification = context._verification_metadata(
            audio, words, {**self.speech.base, **recording.settings}
        )
        if is_cast and self.cancel_event.is_set():
            raise MediaProcessCancelled("Audio generation was canceled.")
        folder = (
            context._session_dir(inputs.session_id)
            / "generation"
            / inputs.plan_revision_id
            / passage.id
        )
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{recording.kind}-{new_id()}.wav"
        take.write(path, audio)
        settings = context._secret_free_tts_settings(recording.settings)
        prepared = context.artifacts.prepare_registration(path, settings=settings)
        duration_ms = len(audio)
        metadata: dict[str, Any] = {
            "generation_segment_id": passage.id,
            "generation_run_id": inputs.output_run_id,
            "kind": recording.kind,
            "speaker": passage.speaker,
            "source_text": recording.text,
            "synthesized_text": words,
            "llm_optimized": speaks and words != recording.text,
            "llm_model": recording.model or None,
        }
        if speaks:
            metadata["generation_audio_identity"] = identity_for_storage(
                inputs.audio_identities[passage.id]
            )
        if inputs.output_run_id != inputs.run_id:
            metadata["generation_task_run_id"] = inputs.run_id
        if recording.pronunciation_context:
            metadata[PRONUNCIATION_CONTEXT_KEY] = recording.pronunciation_context
        if recording.marks is not None:
            metadata[PRONUNCIATION_MARK_KEY] = recording.marks
        if recording.parts:
            metadata["render_parts"] = recording.parts
        if recording.timing is not None:
            metadata["speech_timing"] = recording.timing
        if verification is not None:
            metadata["audio_verification"] = verification
        with context.database.immediate_session() as session:
            self.prove(session)
            if is_cast and self._cancel_requested(session):
                raise MediaProcessCancelled("Audio generation was canceled.")
            segment = plan_blocks.block_in_revision(session, inputs.plan_revision_id, passage.id)
            if segment is None:
                raise KeyError(passage.id)
            publish_generation_take(
                session,
                context.artifacts,
                GenerationTakePublication(
                    segment=segment,
                    session_id=inputs.session_id,
                    run_id=inputs.run_id,
                    output_run_id=inputs.output_run_id,
                    recast_controls_revision=inputs.snapshot.get(
                        "generation_recast_controls_revision"
                    ),
                    path=path,
                    kind=recording.kind,
                    duration_ms=duration_ms,
                    parent_ids=list(
                        dict.fromkeys(
                            [
                                *recording.parent_ids,
                                *sorted(self._input_parents.get(passage.id, set())),
                            ]
                        )
                    ),
                    parent_take_id=recording.parent_take_id,
                    settings=settings,
                    metadata=metadata,
                    prepared=prepared,
                    expected_selection=inputs.guards.get(passage.id),
                    verification=verification,
                ),
                usage_event_factory=(
                    lambda artifact_id: context._tts_usage_event(
                        inputs.session_id,
                        recording.settings,
                        words,
                        duration_ms,
                        job_id=inputs.job_id,
                        artifact_id=artifact_id,
                        generation_run_id=inputs.output_run_id,
                    )
                )
                if speaks
                else None,
                mark_stale=mark_output_assemblies_stale,
            )
        take.kept = True

    def _cancel_requested(self, session: Session) -> bool:
        """The flag alone: the row's snapshot is not needed, and a missing row counts."""

        if self.cancel_event.is_set():
            return True
        flags = session.execute(
            select(GenerationRun.cancel_requested).where(GenerationRun.id == self.inputs.run_id)
        ).one_or_none()
        return flags is None or bool(flags.cancel_requested)

    # Another voice for a recording that exists

    def _convert(self, passage: _Passage) -> _Recording:
        with self.context.database.session() as session:
            source = session.get(AudioTake, self.conversion.sources[passage.id])
            if source is None or source.artifact_id is None:
                raise ValueError(
                    f"The recording of passage {passage.number} is not there any more."
                )
            artifact = session.get(Artifact, source.artifact_id)
            if artifact is None:
                raise KeyError(source.artifact_id)
            metadata = artifact.metadata_json or {}
            path = self.context.paths.managed_path(artifact.relative_path)
        audio, parts = self._in_voice(
            load_local_audio_segment(path),
            metadata.get("render_parts") or [],
            keeps_boundaries=passage.keeps_boundaries,
        )
        # The words are those of the recording that is converted, with what says how
        # they were made.
        return _Recording(
            audio=audio,
            kind="rvc",
            settings=self.conversion.settings,
            text=passage.text,
            words=str(metadata.get("synthesized_text") or passage.text),
            model=str(metadata.get("llm_model") or ""),
            parts=parts,
            timing=None,
            marks=metadata.get(PRONUNCIATION_MARK_KEY),
            pronunciation_context=metadata.get(PRONUNCIATION_CONTEXT_KEY) or {},
            parent_take_id=source.id,
            parent_ids=[artifact.id],
        )

    def _in_voice(
        self, source: AudioSegment, parts: list[dict[str, Any]], *, keeps_boundaries: bool
    ) -> tuple[AudioSegment, list[dict[str, Any]]]:
        """Converted speech, and where its parts are in it."""

        from pandrator.logic import rvc_handler

        audio = rvc_handler.process_with_rvc(source, self.conversion.settings)
        return audio, remap_render_parts_after_rvc(
            parts,
            source_frames=int(source.frame_count()),
            source_rate=source.frame_rate,
            target_frames=int(audio.frame_count()),
            target_rate=audio.frame_rate,
            preserve_assembly_boundaries=keeps_boundaries,
        )

    # New speech

    def _speak(self, passage: _Passage) -> _Recording | None:
        """Speak the passage; None where the run goes on without it."""

        parent_take_id = (
            self._recording_before(passage.id) if self.inputs.operation == "regenerate" else None
        )
        sent = self._sent.get(passage.id)
        if sent is not None:
            text, words, settings = sent["text"], sent["words"], dict(sent["settings"])
        else:
            text = passage.text
            words = self.forms.words.get(passage.id, text)
            settings = self._passage_settings(
                passage.id, words, language=passage.language, voice=passage.voice
            )
            self._require_unchanged_voice(passage.id)
        spoken = (
            self._next_answer(passage, words, settings)
            if sent is not None and self._answers is not None
            else self._synthesize(passage, words, settings)
        )
        if spoken is None:
            return None
        if spoken.audio is None:
            no_audio = TtsNoAudioError("The speech service returned no audio.")
            if self._pass_over(passage, no_audio, after_attempts=True):
                self._single_attempt_next = True
                return None
            raise no_audio
        recording = _Recording(
            audio=spoken.audio,
            kind="tts",
            settings=settings,
            text=text,
            words=words if spoken.words is None else spoken.words,
            model=self.forms.model,
            parts=spoken.parts,
            timing=spoken.timing,
            marks=self.forms.marks.get(passage.id),
            pronunciation_context=self.forms.pronunciation_context,
            parent_take_id=parent_take_id,
        )
        if self.conversion.converts_new:
            recording.audio, recording.parts = self._in_voice(
                spoken.audio, spoken.parts, keeps_boundaries=passage.keeps_boundaries
            )
            recording.timing = None
            recording.kind = "tts_rvc"
            recording.settings = {**settings, "rvc": self.conversion.settings}
        return recording

    def _recording_before(self, segment_id: str) -> str | None:
        """The recording that a regeneration replaces."""

        with self.context.database.session() as session:
            newest = (
                select(AudioTake.id)
                .where(AudioTake.generation_segment_id == segment_id)
                .order_by(AudioTake.created_at.desc())
            )
            return session.scalar(
                newest.where(
                    AudioTake.generation_run_id == self.inputs.output_run_id,
                    AudioTake.status.in_(("completed", "stale")),
                    AudioTake.artifact_id.is_not(None),
                )
            ) or session.scalar(newest.where(AudioTake.is_active.is_(True)))

    def _passage_settings(
        self, segment_id: str, words: str, *, language: str, voice: str | None
    ) -> dict[str, Any]:
        """The settings of one request, with its voice prepared at the service."""

        from ..plans.generation_performance_snapshot import segment_performance_settings

        settings = self.validate(
            segment_performance_settings(
                self.speech.for_passage(language=language, voice=voice),
                self.inputs.snapshot,
                segment_id,
                words,
                contexts=self.inputs.performance_contexts,
            )
        )
        if settings.get("casting_enabled"):
            return settings  # Each part prepares its own voice.
        return self._with_voice(settings, segment_id)

    def _with_voice(self, settings: dict[str, Any], segment_id: str) -> dict[str, Any]:
        from ..cast.generation_speech_inputs import retained_generation_input

        prepared = self.prepare_reference(settings)
        retained = retained_generation_input(prepared)
        if retained is not None and retained.pin is not None:
            with self._input_parents_lock:
                self._input_parents.setdefault(segment_id, set()).add(retained.pin["artifact_id"])
        self.context._ensure_qwen_cloned_voice(
            prepared,
            base_url=self.tts_urls["kobold_qwen_base_url"],
            verified=self._verified_qwen_voices,
            workspace_id=self.inputs.workspace_id,
        )
        return prepared

    def _require_unchanged_voice(self, segment_id: str) -> None:
        from ..plans.generation_audio_identity import AudioIdentityContext

        inputs = self.inputs
        with self.context.database.session() as session:
            self.prove(session)
            segment = plan_blocks.block_in_revision(session, inputs.plan_revision_id, segment_id)
            if (
                segment is None
                or AudioIdentityContext(
                    session,
                    inputs.snapshot,
                    _service_config_cache=self._catalogue_cache,
                    _semantic_contexts=inputs.performance_contexts,
                ).for_segment(segment)
                != inputs.audio_identities[segment_id]
            ):
                raise ValueError(VOICE_CHANGED)

    def _next_answer(
        self, passage: _Passage, words: str, settings: dict[str, Any]
    ) -> _Spoken | None:
        """The answer to a grouped request; None where the run goes on without it."""

        assert self._answers is not None
        try:
            answer = next(self._answers)
        except StopIteration as error:
            raise RuntimeError(
                "The grouped TTS batch ended before every segment completed."
            ) from error
        if answer.id != passage.id:
            raise RuntimeError("The grouped TTS batch returned segments out of order.")
        if answer.error is None:
            timing = getattr(answer, "speech_timing", None)
            return _Spoken(answer.audio, timing=timing if isinstance(timing, dict) else None)
        if self._pass_over(passage, answer.error):
            return None
        if self._wave_starts:
            self._fail_in_wave(passage, answer.error)
            return None
        if not answer.error.retryable:
            raise answer.error
        self.context._logger.warning(
            "Grouped TTS batch failed for segment %s; retrying it through the ordinary synthesis path.",
            passage.id,
        )
        return self._synthesize(passage, words, settings)

    def _fail_in_wave(self, passage: _Passage, error: Exception) -> None:
        """Take the other answers of this wave first; the run ends at the next one."""

        self._wave_error = self._wave_error or error
        with self.context.database.immediate_session() as session:
            require_job_lease(session)
            segment = plan_blocks.block_in_revision(
                session, self.inputs.plan_revision_id, passage.id
            )
            if segment is not None:
                segment.status = _status_after_attempt(session, passage.id)
                segment.updated_at = utcnow()
            run = session.get(GenerationRun, self.inputs.run_id)
            if run is not None:
                run.status = "failed"
                run.updated_at = utcnow()

    def _synthesize(self, passage: _Passage, words: str, settings: dict[str, Any]) -> _Spoken:
        """Ask for the passage by itself, in parts where several voices speak in it."""

        attempts = (
            1
            if self._single_attempt_next
            else int(settings.get("max_attempts") or DEFAULT_TTS_MAX_ATTEMPTS)
        )
        if not settings.get("casting_enabled"):
            result = self._request(passage, words, settings, attempts)
            return _Spoken(result.audio, timing=result.speech_timing)
        from ..cast.generation_cast_runtime import segment_render_parts
        from ..cast.generation_rendering import execute_render_parts, words_for_voices

        # The voices were given out over the words of the plan, before any respelling.
        seed = self.inputs.seeds[passage.id]
        planned = str(seed["optimized_text"] or seed["text"])
        requests, words = words_for_voices(
            segment_render_parts(settings, self.inputs.snapshot, passage.id, planned),
            words,
            partial(respell, pairs=self.forms.marks.get(passage.id) or []),
        )

        def render_part(text: str, part_settings: dict[str, Any]) -> TtsSynthesisResult:
            prepared = self._with_voice(self.validate(part_settings), passage.id)
            self._require_unchanged_voice(passage.id)
            return self._request(passage, text, prepared, attempts)

        def cancelled() -> bool:
            if self.cancel_event.is_set():
                return True
            with self.context.database.session() as session:
                return self._cancel_requested(session)

        audio, parts = execute_render_parts(
            requests,
            synthesize=render_part,
            cancelled=cancelled,
        )
        self._require_unchanged_voice(passage.id)
        return _Spoken(audio, parts, words=words)

    def _request(
        self, passage: _Passage, text: str, settings: dict[str, Any], attempts: int
    ) -> TtsSynthesisResult:
        share = self._share(passage.index)
        first_reason = ""

        def report_retry(attempt: int, total: int, delay: float, reason: str = "") -> None:
            nonlocal first_reason
            first_reason = first_reason or str(reason or "provider_error")
            self.progress(
                share,
                f"Retrying passage {passage.number} ({attempt}/{total}) in {delay:.1f}s"
                + retry_reason_suffix(first_reason),
            )

        def report_recovery(cycle: int, total: int, timeout: float) -> None:
            self.progress(
                share,
                f"Waiting for Qwen3 TTS before passage {passage.number} "
                f"({cycle}/{total}, up to {timeout:.0f}s)",
            )

        return synthesize_with_optional_timing(
            self.context.tts_providers,
            spoken_text_for_request(text, passage.node_kind, settings),
            settings,
            max_attempts=attempts,
            cancel_event=self.cancel_event,
            pause_event=self._pause_signal,
            retry_callback=report_retry,
            recovery_callback=report_recovery,
            **self.tts_urls,
        )

    # A passage without a recording

    def _pass_over(
        self, passage: _Passage, error: BaseException, *, after_attempts: bool = False
    ) -> bool:
        """Mark one failed passage with the provider's sentence and go on.

        ``after_attempts`` means every attempt has been spent. Three failures
        in a row still stop the run; wrong settings and a missing service stop
        immediately whatever the attempt count.
        """

        reason = tts_failure_reason(error)
        code = status_code_from_error(error)
        if (
            isinstance(error, TtsConfigurationError)
            or reason == "unreachable"
            or code in {401, 403}
            or (code == 400 and "rejected" in str(error).lower())
        ):
            return False
        declined = reason in SKIPPABLE_TTS_FAILURES and not getattr(error, "retryable", False)
        if not declined and not after_attempts:
            return False
        with self.context.database.immediate_session() as session:
            self.prove(session)
            segment = plan_blocks.block_in_revision(
                session, self.inputs.plan_revision_id, passage.id
            )
            if segment is None:
                return False
            # A regenerated segment keeps its earlier take, so it stays usable
            # and a run of empty responses cannot lose audio that is already there.
            segment.status = _status_after_attempt(
                session, passage.id, canceled=self.cancel_event.is_set()
            )
            segment.updated_at = utcnow()
            kept_previous_take = segment.status == "completed"
            ordinal = segment.ordinal
            content_hash = segment.content_hash
        # The failure that ends the run is reported with the others.
        stops_run = False
        if not declined:
            self._failures_in_a_row += 1
            stops_run = self._failures_in_a_row >= MAX_CONSECUTIVE_NO_AUDIO_SEGMENTS
        elif reason == "no_audio" and not kept_previous_take:
            self._no_audio_in_a_row += 1
            stops_run = self._no_audio_in_a_row >= MAX_CONSECUTIVE_NO_AUDIO_SEGMENTS
        else:
            self._no_audio_in_a_row = 0
        redactor = self.context.secret_redactor
        sentence = (redactor.redact(str(error)) if redactor else str(error)).splitlines()
        # The failure that ends the run is asked about twice on its way out.
        self.failed[:] = [item for item in self.failed if item["segment_id"] != passage.id]
        self.failed.append(
            {
                "segment_id": passage.id,
                "ordinal": ordinal,
                "reason": reason,
                "kept_previous_take": kept_previous_take,
                "message": (sentence[0] if sentence else "")[:500],
                "run_id": self.inputs.run_id,
                "content_hash": content_hash,
                "attempt_at": utcnow().isoformat(),
            }
        )
        if stops_run:
            return False
        if reason not in SKIPPABLE_TTS_FAILURES:
            # Not about this passage alone, as a missing model or a wrong voice.
            self.last_refusal = error
        self.context._logger.warning(
            "Skipped generation segment %s: %s", passage.id, TTS_FAILURE_LABELS[reason]
        )
        self.progress(
            self._share(passage.index + 1),
            f"Skipped passage {ordinal + 1} of {self.plan_total}: {TTS_FAILURE_LABELS[reason]}",
        )
        return True

    def _after_failure(self, passage: _Passage, error: Exception, *, stored: bool) -> str | None:
        """How the run goes on: a state in which it stops, None for the next passage.

        Raises the error where the run ends with it.
        """

        if isinstance(error, (AccessDenied, JobLeaseLost)):
            # This worker no longer owns the run; another one may, so
            # leave the segment and run exactly as they are.
            raise error
        if isinstance(error, TtsRetryPaused):
            return self._interruption() or "paused"
        speech_failure = isinstance(
            error, (TtsGenerationError, TtsProviderError, TtsNoAudioError, TtsConfigurationError)
        )
        if (
            speech_failure
            and not stored
            and not self.cancel_event.is_set()
            and self._pass_over(passage, error, after_attempts=True)
        ):
            self._single_attempt_next = True
            return None
        with self.context.database.immediate_session() as session:
            if not job_lease_held(session, statuses=OWNED_JOB_STATUSES):
                raise error
            segment = plan_blocks.block_in_revision(
                session, self.inputs.plan_revision_id, passage.id
            )
            run = session.get(GenerationRun, self.inputs.run_id)
            # A lost lease also sets cancel_event, so ownership was proved
            # before looking at cancellation.
            canceled = self.cancel_event.is_set() or run is None or bool(run.cancel_requested)
            if segment is not None and not stored:
                segment.status = _status_after_attempt(session, passage.id, canceled=canceled)
                segment.updated_at = utcnow()
            if run is not None and run.status in GENERATION_ACTIVE_STATUSES:
                run.status = "canceled" if canceled else "failed"
                run.updated_at = utcnow()
        if canceled:
            return "canceled"
        self.keep_failures()
        raise error
