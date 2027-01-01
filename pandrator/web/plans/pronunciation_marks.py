"""Which reviewed pronunciations a recording was made with, and whether others would apply now.

They are kept beside a take's audio identity and not in it: that identity must not change
while a run goes on, and people correct names while they listen to one.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping
from functools import cached_property
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db.models import GenerationPlan, GenerationPlanRevision, GenerationSegment
from ..settings.settings_policy import adapt_runtime_settings
from ..voices.pronunciations import (
    CONTEXT_KEY,
    ReviewedPronunciationCache,
    normalize_backend,
    pronunciation_backend,
    reviewed_replacements,
)
from .generation_performance_snapshot import performance_enabled
from .speech_plan_state import plan_is_reviewed
from .speech_planning import reviewed_spans

MARK_KEY = "reviewed_pronunciations"
CHANGED = "pronunciation_changed"


def _pairs(spans: Iterable[Mapping[str, Any]]) -> list[list[str]]:
    """Each written form with what is spoken for it, as JSON gives it back.

    The respelling counts and not the entry's revision, so that a note added to an entry
    makes no recording look outdated.
    """
    return sorted(
        [written, spoken]
        for written, spoken in {
            (str(span.get("text") or ""), str(span.get("spoken") or "")) for span in spans
        }
    )


def respell(pieces: Iterable[str], pairs: Iterable[Iterable[str]]) -> list[str]:
    """The pieces of a passage with the replacements its mark names.

    What is replaced is found in the whole passage, so that the edge of a piece does not
    count as the edge of a word. What lies in two pieces stays as it is written.
    """
    spoken_pieces = list(pieces)
    found = reviewed_replacements(
        "".join(spoken_pieces),
        [{"source_form": written, "phonetic": spoken} for written, spoken in pairs],
    )
    end = sum(map(len, spoken_pieces))
    for index in reversed(range(len(spoken_pieces))):
        piece = spoken_pieces[index]
        begin = end - len(piece)
        for start, stop, spoken in reversed(found):
            if begin <= start and stop <= end:
                piece = piece[: start - begin] + spoken + piece[stop - begin :]
        spoken_pieces[index], end = piece, begin
    return spoken_pieces


def _as_spoken(pairs: list) -> list[list[str]]:
    return sorted([written, str(spoken).replace("-", "")] for written, spoken in pairs)


def _written_by_hand(block: GenerationSegment) -> bool:
    return bool(
        block.optimized_text and (block.speech_plan_json or {}).get("status") == "manual_override"
    )


class PronunciationMarks:
    """What the reviewed dictionary does to the passages of one speech plan.

    It follows the rules by which a run finds the words it speaks
    (``run_wording.optimize_generation_texts``). ``alternate`` and
    ``language`` are a run's own service and language, where somebody chose one for it.
    """

    def __init__(
        self,
        session: Session,
        plan_revision_id: str | None,
        snapshot: Mapping[str, Any],
        *,
        alternate: Mapping[str, Any] | None = None,
        language: str | None = None,
    ) -> None:
        self._session = session
        self._revision_id = plan_revision_id
        text = adapt_runtime_settings("text", dict(snapshot.get("text") or {}))
        self._settings = {**text, **adapt_runtime_settings("tts", dict(snapshot.get("tts") or {}))}
        self._applied = self._settings.get("apply_reviewed_pronunciations", True) is not False
        self._saved_words = bool(self._settings.get("use_existing_speech_plans"))
        self._frozen_by_run = bool(snapshot.get("speech_plan_frozen"))
        self._performed = performance_enabled(snapshot)
        self._alternate = alternate
        self._chosen_language = str(language or "").strip()
        self._language = str(
            self._settings.get("language")
            or self._settings.get("target_language")
            or self._settings.get("source_language")
            or "en"
        )

    # Read when the first recording with a mark is met: a list of recordings that have
    # none, as those of earlier versions, costs no query.
    @cached_property
    def _revision(self) -> GenerationPlanRevision | None:
        if not self._revision_id:
            return None
        return self._session.get(GenerationPlanRevision, self._revision_id)

    @cached_property
    def _frozen(self) -> bool:
        return self._frozen_by_run or (
            self._revision is not None and plan_is_reviewed(self._session, self._revision)
        )

    @cached_property
    def _model_writes(self) -> bool:
        return bool(self._settings.get("llm_tts_optimization")) and not self._frozen

    @cached_property
    def _backend(self) -> str:
        if self._alternate is not None or not self._model_writes:
            return pronunciation_backend(
                self._settings if self._alternate is None else self._alternate
            )
        return normalize_backend(
            self._settings.get("service")
            or self._settings.get("tts_service")
            or self._settings.get("backend")
            or "*"
        )

    @cached_property
    def _dictionary(self) -> ReviewedPronunciationCache:
        plan_id = self._revision.plan_id if self._revision is not None else None
        return ReviewedPronunciationCache(
            self._session,
            session_id=self._session.scalar(
                select(GenerationPlan.session_id).where(GenerationPlan.id == plan_id)
            )
            if plan_id
            else None,
        )

    def _respelled_text(self, block: GenerationSegment) -> str | None:
        """The text whose words the dictionary replaces; None where the words are settled."""
        if self._performed:
            return None
        saved = block.optimized_text
        if not saved:
            return block.text
        if self._frozen:
            return None
        if (
            not self._model_writes
            and self._saved_words
            and block.optimization_status in {"optimized", "reviewed"}
            and block.optimization_source_hash
            == hashlib.sha256(block.text.encode("utf-8")).hexdigest()
        ):
            return saved
        return block.text

    def _replacements(
        self, block: GenerationSegment, chosen: Mapping[str, Any] | None = None
    ) -> list[list[str]] | None:
        text = self._respelled_text(block)
        if text is None:
            return None
        if not self._applied:
            return []
        known = self._dictionary.resolve(
            block.text,
            language=str((chosen or {}).get("language") or "")
            or self._chosen_language
            or str(block.language or "").strip()
            or self._language,
            backend=str((chosen or {}).get("backend") or "") or self._backend,
        )
        return _pairs(reviewed_spans(text, known))

    def words(self, block: GenerationSegment) -> list[list[str]] | None:
        """What the dictionary changes in this passage now; None where it has no say."""
        return None if _written_by_hand(block) else self._replacements(block)

    def changed(self, block: GenerationSegment, take_metadata: Any) -> bool:
        """Whether this recording was made with other pronunciations than it would get now.

        A recording without a mark was made before marks were kept, or from words that a
        person wrote. It counts as current: an update must not make a finished book look
        outdated.
        """
        made_with = take_metadata.get(MARK_KEY) if isinstance(take_metadata, Mapping) else None
        if not isinstance(made_with, list):
            return False
        chosen = take_metadata.get(CONTEXT_KEY)
        now = self._replacements(block, chosen if isinstance(chosen, Mapping) else None)
        if now is not None and not self._model_writes:
            # Without a model the words are replaced, hyphens left out: two
            # respellings that are spoken alike are no change.
            made_with, now = _as_spoken(made_with), _as_spoken(now)
        # The speech plan is a large column that a list leaves out, so it is asked last.
        return now is not None and made_with != now and not _written_by_hand(block)
