"""The words a run speaks: reviewed pronunciations, and a language model's rewriting.

What this pass writes is run output, like a take: it belongs to the block, and every
revision that lists the block sees it. Edits by people and tools go through
``block_successors.own_block`` instead. The IDs of the blocks are the run's, so they are
read in its revision: a bare ID could resolve to another revision's listing.
"""

from __future__ import annotations

from collections.abc import Collection, Iterator
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select, update

from ..cast import plan_blocks
from ..db.block_content import BLOCK_END_PLAN_KEYS
from ..db.models import (
    Artifact,
    ArtifactEdge,
    GenerationPlan,
    GenerationPlanRevision,
    GenerationRun,
    GenerationSegment,
    PerformancePlan,
    generation_revision_blocks_table,
)
from ..jobs.job_lease_fence import require_job_lease
from .speech_plan_context import signatures_around_writes

if TYPE_CHECKING:
    from .workflow_speech_optimization import SpeechOptimizationContext


def _block_end_keys(plan: Any) -> dict[str, Any]:
    """The keys of a speech plan that belong to the block's end: its pauses."""

    return {
        key: value
        for key, value in (plan if isinstance(plan, dict) else {}).items()
        if key in BLOCK_END_PLAN_KEYS
    }


@contextmanager
def _own_wording(session, block_ids: Collection[str], guarded: dict[str, bool]) -> Iterator[None]:
    """Move the guard of runs along with the words this pass writes itself.

    A run that names its plan revision stops when the revision changes. What the pass
    writes is no such change, so each guard that matched before the write matches
    after it, in the same transaction. One that had already stopped matching, because
    somebody edited the plan, is left as it is.

    ``guarded`` remembers for the pass which runs have a guard at all: the settings
    of a run are large, and whether they name a plan does not change.
    """

    listing = generation_revision_blocks_table
    guard = GenerationRun.settings_snapshot_json["speech_plan_signature"].as_string()
    runs = session.execute(
        select(GenerationRun.id, GenerationRun.plan_revision_id).where(
            GenerationRun.plan_revision_id.in_(
                select(listing.c.revision_id).where(listing.c.block_id.in_(block_ids))
            ),
            GenerationRun.status != "completed",
        )
    ).all()
    unread = [run_id for run_id, _revision_id in runs if run_id not in guarded]
    if unread:
        for run_id, signature in session.execute(
            select(GenerationRun.id, guard).where(GenerationRun.id.in_(unread))
        ):
            guarded[run_id] = signature is not None
    held: dict[str, list[str]] = {}
    for run_id, revision_id in runs:
        if guarded[run_id]:
            held.setdefault(revision_id, []).append(run_id)
    with signatures_around_writes(session, held, block_ids) as signatures:
        yield
    for revision_id, (before, after) in signatures.items():
        if after == before:
            continue
        # The one key is written in place; the snapshot is not loaded and stored.
        session.execute(
            update(GenerationRun)
            .where(GenerationRun.id.in_(held[revision_id]), guard == before)
            .values(
                settings_snapshot_json=func.json_set(
                    GenerationRun.settings_snapshot_json,
                    "$.speech_plan_signature",
                    after,
                )
            )
            .execution_options(synchronize_session=False)
        )


def _spans_signature(spans: Any) -> list[tuple[str, int]]:
    """Which reviewed pronunciations, in which revision, a wording was made with."""
    return sorted(
        (str(span.get("entry_id") or ""), int(span.get("entry_revision") or 0))
        for span in spans or []
    )


def _plan_with_current_block_end(plan: Any, current: Any) -> dict[str, Any]:
    """``plan`` with the block's end keys taken from ``current``, the plan the block holds now.

    A pass rewrites a block's plan without touching its pauses, and those can change while
    the pass runs, so the keys are read again from the stored block each time.
    """

    kept = {
        key: value
        for key, value in (plan if isinstance(plan, dict) else {}).items()
        if key not in BLOCK_END_PLAN_KEYS
    }
    return {**kept, **_block_end_keys(current)}


@dataclass(frozen=True, slots=True)
class RunPassages:
    """The passages of a run whose words are asked for."""

    session_id: str
    run_id: str
    revision_id: str
    segment_ids: list[str]
    texts: list[str]

    def block(self, session, position: int) -> GenerationSegment | None:
        return plan_blocks.block_in_revision(session, self.revision_id, self.segment_ids[position])


@dataclass(frozen=True, slots=True)
class SpokenLanguages:
    """Which languages and which speech service decide the reviewed pronunciations.

    Passages may be recorded again with another service and language while the run keeps
    its stored settings, so these are named apart from the settings, without any secret.
    """

    text: str
    voice: str
    backend: str
    other_service: bool


def optimize_generation_texts(
    context: SpeechOptimizationContext,
    session_id: str,
    segment_ids: list[str],
    texts: list[str],
    settings: dict[str, Any],
    cancel_event,
    progress,
    *,
    generation_run_id: str,
    job_id: str | None = None,
    source_artifact_id: str | None = None,
    pronunciation_settings: dict[str, Any] | None = None,
    pronunciation_language: str | None = None,
    pronunciation_voice_language: str | None = None,
) -> tuple[list[str], str]:
    """The words each passage speaks, in order, and the model that wrote them."""
    from ..voices.pronunciations import pronunciation_backend

    with context.database.session() as session:
        revision_id = session.scalar(
            select(GenerationRun.plan_revision_id).where(GenerationRun.id == generation_run_id)
        )
    if revision_id is None:
        raise ValueError("This recording is no longer in the project.")
    passages = RunPassages(
        session_id, generation_run_id, revision_id, list(segment_ids), list(texts)
    )
    rewrites = bool(settings.get("llm_tts_optimization"))
    if rewrites:
        _refuse_prepared_wording(context, passages, settings, source_artifact_id)
    if settings.get("llm_tts_annotation_mode", "off") != "off":
        raise ValueError(
            "Dialogue and character analysis creates a reviewable document revision. Run speech optimization before generation."
        )
    languages = SpokenLanguages(
        text=str(pronunciation_language or "").strip(),
        voice=str(pronunciation_voice_language or "").strip(),
        backend=pronunciation_backend(
            pronunciation_settings if pronunciation_settings is not None else settings
        ),
        other_service=pronunciation_settings is not None,
    )
    if not rewrites:
        return _saved_and_pronounced(context, passages, settings, languages, cancel_event, progress)
    return _Rewriting(
        context, passages, settings, languages, cancel_event, progress, job_id=job_id
    ).run()


def _refuse_prepared_wording(
    context: SpeechOptimizationContext,
    passages: RunPassages,
    settings: dict[str, Any],
    source_artifact_id: str | None,
) -> None:
    """Refuse to rewrite words that were prepared for speech before."""
    if bool(settings.get("llm_tts_document_optimization")):
        raise ValueError(
            "Document-level speech optimization is already selected. Prepare and review a speech plan before generation instead of rewriting it again."
        )
    with context.database.session() as session:
        active_revision_id = session.scalar(
            select(GenerationPlan.active_revision_id).where(
                GenerationPlan.session_id == passages.session_id
            )
        )
        artifact_ids = {source_artifact_id} if source_artifact_id else set()
        for revision_id in {passages.revision_id, active_revision_id} - {None}:
            revision = session.get(GenerationPlanRevision, revision_id)
            if revision is None:
                continue
            revision_settings = dict(revision.settings_json or {})
            if revision_settings.get("llm_tts_document_optimization"):
                raise ValueError(
                    "This speech plan used document-level optimization. Prepare and review a new speech plan before generation."
                )
            if revision_settings.get("_source_artifact_id"):
                artifact_ids.add(str(revision_settings["_source_artifact_id"]))
            if session.scalar(
                select(PerformancePlan.id)
                .where(
                    PerformancePlan.plan_revision_id == revision_id,
                    PerformancePlan.status == "adopted",
                )
                .limit(1)
            ):
                raise ValueError(
                    "An adopted speech direction belongs to this plan. Prepare and review a speech plan before generation instead of rewriting its wording."
                )
            if any(
                isinstance(value, dict) and bool(value.get("speech_xml"))
                for value in session.scalars(
                    select(GenerationSegment.speech_plan_json).where(
                        GenerationSegment.plan_revision_id == revision_id
                    )
                )
            ):
                raise ValueError(
                    "Speech XML belongs to this plan. Prepare and review a speech plan before generation instead of rewriting its wording."
                )
        if artifact_ids:
            artifact_ids.update(
                session.scalars(
                    select(ArtifactEdge.parent_artifact_id).where(
                        ArtifactEdge.child_artifact_id.in_(artifact_ids)
                    )
                )
            )
        for artifact_id in artifact_ids:
            source = session.get(Artifact, artifact_id)
            if source is not None and (
                source.role == "tts_optimized"
                or bool((source.metadata_json or {}).get("speech_markup"))
            ):
                raise ValueError(
                    "The source already has document-level optimization or speech XML. Prepare and review a speech plan before generation instead of rewriting it again."
                )


# How many passages the walk over saved wording reads between two reports.
_WALK_REPORT_EVERY = 100


def reading_saved_words_message(done: int, total: int) -> str:
    return f"Reading saved wording and reviewed pronunciations: {done} of {total} passages."


def _saved_and_pronounced(
    context: SpeechOptimizationContext,
    passages: RunPassages,
    settings: dict[str, Any],
    languages: SpokenLanguages,
    cancel_event,
    progress,
) -> tuple[list[str], str]:
    """No model: the forms people wrote or approved, and reviewed pronunciations.

    A large dictionary makes the walk long, so it reports its progress and stops at Cancel.
    A walk that stops returns the passages it has read; it writes nothing.
    """
    from ..voices.pronunciations import ReviewedPronunciationCache, apply_reviewed_pronunciations

    apply_reviewed = settings.get("apply_reviewed_pronunciations", True) is not False
    reuse_saved = bool(settings.get("use_existing_speech_plans"))
    default_language = str(
        settings.get("language")
        or settings.get("target_language")
        or settings.get("source_language")
        or "en"
    )
    output = list(passages.texts)
    model_name = ""
    total = len(passages.texts)
    with context.database.session() as session:
        cache = ReviewedPronunciationCache(session, session_id=passages.session_id)
        for position, text in enumerate(passages.texts):
            if cancel_event.is_set():
                break
            if position % _WALK_REPORT_EVERY == 0:
                progress(position / total, reading_saved_words_message(position, total))
                # Telling may be what brings the request to stop.
                if cancel_event.is_set():
                    break
            segment = passages.block(session, position)
            entries: list[dict[str, Any]] = []
            if apply_reviewed:
                language = (
                    languages.text
                    or str((segment.language if segment is not None else None) or "").strip()
                    or default_language
                )
                entries = cache.resolve(text, language=language, backend=languages.backend)
            if (
                segment is not None
                and segment.optimized_text
                and segment.optimization_source_hash == context._optimization_text_hash(text)
                and segment.optimization_status in {"optimized", "reviewed"}
            ):
                if dict(segment.speech_plan_json or {}).get("status") == "manual_override":
                    output[position] = segment.optimized_text
                    continue
                if reuse_saved:
                    output[position] = segment.optimized_text
                    model_name = model_name or str(segment.optimization_model or "")
            if apply_reviewed:
                output[position] = apply_reviewed_pronunciations(output[position], entries)
    return output, model_name


@dataclass(frozen=True, slots=True)
class _Pending:
    """A passage whose words the model writes in this pass."""

    position: int
    text: str
    language: str
    voice_language: str


@dataclass(frozen=True, slots=True)
class _Stored:
    """What a block said about its spoken form before this pass."""

    words: str | None
    source_hash: str | None
    status: str
    model: str | None
    reviewed: bool
    plan: dict[str, Any]
    language: str


class _Rewriting:
    """One pass of the model over the passages that have no current spoken form."""

    def __init__(
        self,
        context: SpeechOptimizationContext,
        passages: RunPassages,
        settings: dict[str, Any],
        languages: SpokenLanguages,
        cancel_event,
        progress,
        *,
        job_id: str | None,
    ) -> None:
        from ..providers.tts_optimization import speech_optimization_mode
        from ..voices.pronunciations import PronunciationLibrary, normalize_backend

        self.context = context
        self.passages = passages
        self.languages = languages
        self.cancel_event = cancel_event
        self.progress = progress
        self.job_id = job_id
        self.apply_reviewed = settings.get("apply_reviewed_pronunciations", True) is not False
        resolved = context._with_database_llm_settings(
            dict(settings), "tts_optimization", session_id=passages.session_id
        )
        self.resolved = resolved
        self.model_name = str(
            resolved.get("tts_optimization_model") or resolved["llm_default_model"]
        )
        stored_mode = str(resolved.get("speech_optimization_mode") or "").strip().lower()
        self.legacy_rewrites = stored_mode in {"", "legacy"}
        self.speech_mode = speech_optimization_mode(resolved)
        self.default_language = str(
            resolved.get("language")
            or resolved.get("target_language")
            or resolved.get("source_language")
            or "en"
        )
        self.voice_language = (
            languages.voice
            or languages.text
            or str(resolved.get("voice_language") or resolved.get("language") or "")
            or self.default_language
        )
        self.backend = (
            languages.backend
            if languages.other_service
            else normalize_backend(
                resolved.get("service")
                or resolved.get("tts_service")
                or resolved.get("backend")
                or "*"
            )
        )
        self.library = PronunciationLibrary(context.database)
        self.output = list(passages.texts)
        self.stored: dict[str, _Stored] = {}
        self.pending: list[_Pending] = []
        self.known: dict[tuple[str, str], list[dict[str, Any]]] = {}
        # Which runs name a plan revision, and what the model did, over all batches.
        self.guarded_runs: dict[str, bool] = {}
        self.replanned_fallbacks = 0
        self.planned_fallbacks = 0
        self.usage_recorded = False

    def run(self) -> tuple[list[str], str]:
        from ..providers.tts_optimization import own_words_message, replan_passages_message

        self._read_passages()
        if self.cancel_event.is_set():
            return self.output, self.model_name
        self._mark_running()
        if not self.pending:
            return self.output, self.model_name
        if self.replanned_fallbacks:
            self.progress(0.0, replan_passages_message(self.replanned_fallbacks))
        written = self._ask_the_model()
        if written is None:
            return self.output, self.model_name
        for item, words in zip(self.pending, written, strict=False):
            self.output[item.position] = words
        if self.planned_fallbacks:
            self.progress(1.0, own_words_message(self.planned_fallbacks))
        return self.output, self.model_name

    def _read_passages(self) -> None:
        """Take the spoken forms that still hold; the others are pending."""
        from ..voices.pronunciations import (
            ReviewedPronunciationCache,
            apply_reviewed_pronunciations,
        )

        with self.context.database.session() as session:
            cache = ReviewedPronunciationCache(session, session_id=self.passages.session_id)
            for position, (segment_id, text) in enumerate(
                zip(self.passages.segment_ids, self.passages.texts, strict=True)
            ):
                stored = self._stored_form(self.passages.block(session, position))
                if stored is not None:
                    self.stored[segment_id] = stored
                language = self.languages.text or (
                    stored.language if stored is not None else self.default_language
                )
                known = (
                    cache.resolve(text, language=language, backend=self.backend)
                    if self.apply_reviewed
                    else []
                )
                if (
                    stored is not None
                    and stored.words
                    and self._still_holds(stored, text, language, known)
                ):
                    # A form of the current kind was written with its pronunciations.
                    # A reviewed or an old plain one gets them here.
                    plain = stored.status == "reviewed" or self._plain_rewrite(stored)
                    self.output[position] = (
                        apply_reviewed_pronunciations(stored.words, known)
                        if self.apply_reviewed and self.legacy_rewrites and plain
                        else stored.words
                    )
                    continue
                if (
                    stored is not None
                    and stored.plan.get("status") == "safe_fallback"
                    and stored.status in {"optimized", "reviewed"}
                ):
                    self.replanned_fallbacks += 1
                self.pending.append(_Pending(position, text, language, self.voice_language))
                self.known[(text, language)] = known

    def _stored_form(self, segment: GenerationSegment | None) -> _Stored | None:
        if segment is None:
            return None
        return _Stored(
            words=segment.optimized_text,
            source_hash=segment.optimization_source_hash,
            status=segment.optimization_status,
            model=segment.optimization_model,
            reviewed=segment.optimization_reviewed,
            plan=deepcopy(segment.speech_plan_json or {}),
            language=str(segment.language or self.default_language),
        )

    def _plain_rewrite(self, stored: _Stored) -> bool:
        """Whether these words came from this model's plain rewriting, without a plan."""
        return bool(
            self.legacy_rewrites
            and not _plan_with_current_block_end(stored.plan, {})
            and stored.model == self.model_name
        )

    def _still_holds(
        self, stored: _Stored, text: str, language: str, known: list[dict[str, Any]]
    ) -> bool:
        """Whether a stored spoken form was made from this text, in this way."""
        from pandrator.logic.dubbing.text_units import clean_text

        from .speech_planning import SPEECH_PROMPT_REVISION, reviewed_spans

        text_hash = self.context._optimization_text_hash
        if stored.source_hash != text_hash(text) or stored.status not in {"optimized", "reviewed"}:
            return False
        if stored.status == "reviewed" or self._plain_rewrite(stored):
            return True
        plan = stored.plan
        return bool(
            plan
            and plan.get("status") != "safe_fallback"
            and plan.get("source_hash") == text_hash(clean_text(text))
            and plan.get("mode_requested") == self.speech_mode
            and plan.get("model") == self.model_name
            and plan.get("prompt_revision") == SPEECH_PROMPT_REVISION
            and _spans_signature(plan.get("known_pronunciations"))
            == _spans_signature(reviewed_spans(text, known))
            and self._same_languages(plan, language)
        )

    def _same_languages(self, plan: dict[str, Any], language: str) -> bool:
        """Whether a plan was made for these languages.

        Plans of older versions do not name any. They hold, unless another language was
        chosen explicitly: that must not cross over without a word.
        """
        text_language = str(plan.get("language") or "").strip()
        voice_language = str(plan.get("voice_language") or "").strip()
        if not (self.languages.text or self.languages.voice or text_language or voice_language):
            return True
        return bool(
            text_language
            and voice_language
            and text_language.casefold() == language.casefold()
            and voice_language.casefold() == self.voice_language.casefold()
        )

    def _mark_running(self) -> None:
        # Read and written in one write transaction, so a pause set meanwhile is kept.
        with self.context.database.immediate_session() as session:
            require_job_lease(session)
            blocks = self._pending_blocks(session)
            with _own_wording(session, [block.id for block in blocks], self.guarded_runs):
                for block in blocks:
                    block.optimization_status = "running"
                    block.optimization_reviewed = False
                    block.optimization_model = self.model_name
                    block.speech_plan_json = _block_end_keys(block.speech_plan_json)
                    block.updated_at = self.context.utcnow()

    def _pending_blocks(self, session) -> list[GenerationSegment]:
        blocks = [self.passages.block(session, item.position) for item in self.pending]
        return [block for block in blocks if block is not None]

    def _ask_the_model(self) -> list[str] | None:
        """The pending passages in the model's words; nothing when the pass was stopped."""
        from ..providers.tts_optimization import optimize_texts

        try:
            written, usage = optimize_texts(
                [item.text for item in self.pending],
                self.resolved,
                SimpleNamespace(
                    provider_configs=self.resolved["llm_provider_configs"],
                    default_model=self.resolved["llm_default_model"],
                    request_timeout_seconds=self.resolved["request_timeout_seconds"],
                ),
                self.model_name,
                self.cancel_event,
                self.progress,
                on_plan_batch=self._store_batch,
                # Called from worker threads: resolved before, so that none of them
                # shares a session of the database.
                known_pronunciation_resolver=lambda text, language: deepcopy(
                    self.known.get((text, language), [])
                ),
                languages=[item.language for item in self.pending],
                voice_languages=[item.voice_language for item in self.pending],
                on_unit_completed=self._record_unit,
            )
        except Exception as error:
            partial = getattr(error, "result", None)
            if partial is not None:
                self._record_usage(partial)
            self._settle_unfinished()
            raise
        if self.cancel_event.is_set():
            self._settle_unfinished()
            return None
        if not self.usage_recorded:
            self._record_usage(usage)
        return written

    def _store_batch(self, items: list[tuple[int, str, dict[str, Any]]]) -> None:
        if self.cancel_event.is_set():
            return
        for index, _words, plan in items:
            item = self.pending[index]
            if plan.get("status") == "safe_fallback":
                self.planned_fallbacks += 1
            plan["language"] = item.language
            plan["voice_language"] = item.voice_language
            plan["proposals"] = (
                self.context._save_speech_plan_proposals(
                    library=self.library,
                    session_id=self.passages.session_id,
                    plan=plan,
                    backend=self.backend,
                    model_name=self.model_name,
                    default_language=item.language,
                )
                if bool(self.resolved.get("speech_plan_save_proposals", True))
                else []
            )
        # One write for the batch: a guard is moved once for all of it.
        with self.context.database.immediate_session() as session:
            require_job_lease(session)
            blocks = [
                (self.passages.block(session, self.pending[index].position), index, words, plan)
                for index, words, plan in items
            ]
            with _own_wording(
                session, [item[0].id for item in blocks if item[0] is not None], self.guarded_runs
            ):
                for block, index, words, plan in blocks:
                    if block is None:
                        continue
                    block.optimized_text = words
                    block.speech_plan_json = _plan_with_current_block_end(
                        plan, block.speech_plan_json
                    )
                    block.optimization_status = "optimized"
                    block.optimization_source_hash = self.context._optimization_text_hash(
                        self.pending[index].text
                    )
                    block.optimization_reviewed = False
                    block.optimization_model = self.model_name
                    block.updated_at = self.context.utcnow()

    def _record_unit(self, _key: str, unit: dict[str, Any]) -> None:
        self._record_usage(
            SimpleNamespace(
                cost=float(unit.get("cost") or 0.0),
                response_count=int(unit.get("response_count") or 0),
                usage=dict(unit.get("usage") or {}),
                cost_sources=tuple(unit.get("cost_sources") or ()),
            )
        )
        self.usage_recorded = True

    def _record_usage(self, usage: Any) -> None:
        self.context._record_usage(
            self.passages.session_id,
            "tts_optimization",
            self.resolved,
            usage,
            job_id=self.job_id,
            generation_run_id=self.passages.run_id,
        )

    def _settle_unfinished(self) -> None:
        """Give back what a block said before, or say that the pass failed."""
        with self.context.database.immediate_session() as session:
            require_job_lease(session)
            unfinished = [
                block
                for block in self._pending_blocks(session)
                if block.optimization_status == "running"
            ]
            with _own_wording(session, [block.id for block in unfinished], self.guarded_runs):
                for block in unfinished:
                    before = self.stored[block.id]
                    block.speech_plan_json = _plan_with_current_block_end(
                        deepcopy(before.plan), block.speech_plan_json
                    )
                    if self.cancel_event.is_set():
                        block.optimization_status = before.status
                        block.optimization_model = before.model
                        block.optimization_reviewed = before.reviewed
                    else:
                        block.optimization_status = "failed"
                    block.updated_at = self.context.utcnow()
