"""Persistent, reviewable pronunciation library and deterministic lookup."""

from __future__ import annotations

import base64
import json
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, TypeVar

import regex as unicode_regex
from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.orm import Session, aliased
from sqlalchemy.sql.elements import ColumnElement

from pandrator.logic.dubbing.text_units import pronunciation_pattern
from pandrator.logic.language_capabilities import canonical_language_tag

from ..accounts.models import Workspace
from ..db.database import Database
from ..db.models import PronunciationEntry, SessionRecord, TranslationProject, utcnow
from ..db.text_search import name_contains
from ..ownership.pronunciation_identity import (
    pronunciation_creation_ownership,
    pronunciation_ownership,
)
from ..projects.models import Project

_COMBINING_MARK_CATEGORIES = frozenset({"Mc", "Me", "Mn"})
_DISALLOWED_INVISIBLE_CATEGORIES = frozenset({"Cc", "Cf"})
_RESPELLING_ERROR = (
    "Pronunciation must use lowercase Unicode letters "
    "or kana/Hangul readings, internal hyphens and single spaces (for example, ee-mah-oh-kah or いまおか)."
)
VALID_SCOPES = {"global", "session"}
VALID_STATUSES = {"proposed", "reviewed", "disabled"}
VALID_ALPHABETS = {"respelling"}


def normalize_source_form(value: object) -> str:
    text = unicodedata.normalize("NFKC", str(value or ""))
    return " ".join(text.casefold().split())


def _plain_language(value: object) -> str:
    """A language as it was written, in lower case: the form entries had before names resolved."""
    return str(value or "und").strip().replace("_", "-").lower() or "und"


def normalize_language(value: object) -> str:
    """One form for a language: its tag, or the tag a registry name or code resolves to."""
    plain = _plain_language(value)
    if plain == "und":
        return plain
    try:
        return canonical_language_tag(plain) or "und"
    except ValueError:
        return plain


def _language_steps(tag: str) -> list[str]:
    parts = tag.split("-")
    return ["-".join(parts[:count]) for count in range(len(parts), 0, -1)]


def language_fallbacks(language: object) -> tuple[str, ...]:
    """The stored language tags that hold for a passage in ``language``, the best first.

    A region or script falls back one step at a time to the plain language (en-gb, then en;
    zh-hant-tw, zh-hant, zh). An entry for a region never holds for the plain language or for
    another region. ``und`` holds for every language and comes last. A language stored as it
    was written, before names resolved, is the same language.
    """
    bases = [
        base
        for base in dict.fromkeys((normalize_language(language), _plain_language(language)))
        if base != "und"
    ]
    chains = [_language_steps(base) for base in bases]
    ordered: list[str] = []
    for depth in range(max((len(chain) for chain in chains), default=0)):
        for chain in chains:
            if depth < len(chain) and chain[depth] not in ordered:
                ordered.append(chain[depth])
    ordered.append("und")
    return tuple(ordered)


def normalize_backend(value: object) -> str:
    return str(value or "*").strip().lower().replace(" ", "_") or "*"


# What a take records when a run chose its own service or language for it, so that its
# words are looked up in the same dictionary later.
CONTEXT_KEY = "pronunciation_context"


def pronunciation_backend(settings: Mapping[str, Any]) -> str:
    """The service whose respellings apply; a custom endpoint is one of its own."""
    service = str(
        settings.get("service") or settings.get("tts_service") or settings.get("backend") or ""
    ).strip()
    endpoint = str(settings.get("openai_audio_endpoint") or "").strip()
    if endpoint and service.casefold().replace("-", "_") in {
        "custom",
        "openai_compatible",
        "openai_compatible_service",
    }:
        return normalize_backend(endpoint)
    return normalize_backend(service or endpoint)


def validate_respelling(value: object) -> str:
    """Validate and NFKC-normalize a controlled Unicode respelling.

    A respelling consists of non-empty components separated by single ASCII
    spaces.  Each component contains lowercase Unicode letters (category
    ``Ll``) or kana/Hangul readings, optional internal ASCII hyphens, and combining marks (``Mn``,
    ``Mc``, or ``Me``) only after a lowercase letter.  NFKC canonicalizes
    compatible/decomposed forms where Unicode defines such a form; all other
    categories, including uppercase/titlecase letters, unpronounced Han forms, digits,
    punctuation, symbols, controls, format characters, and non-ASCII
    whitespace—are rejected.
    """
    raw = str(value or "")
    if any(
        (character.isspace() and character != " ")
        or unicodedata.category(character) in _DISALLOWED_INVISIBLE_CATEGORIES
        for character in raw
    ):
        raise ValueError(_RESPELLING_ERROR)
    phonetic = unicodedata.normalize("NFKC", raw)
    components = phonetic.split(" ")
    if not phonetic or any(not component for component in components):
        raise ValueError(_RESPELLING_ERROR)
    for component in components:
        syllables = component.split("-")
        if any(not syllable for syllable in syllables):
            raise ValueError(_RESPELLING_ERROR)
        for syllable in syllables:
            previous_was_letter = False
            for character in syllable:
                category = unicodedata.category(character)
                if category == "Ll" or unicode_regex.fullmatch(
                    r"[\p{Hiragana}\p{Katakana}\p{Hangul}ー]", character
                ):
                    previous_was_letter = True
                elif category in _COMBINING_MARK_CATEGORIES and previous_was_letter:
                    continue
                else:
                    raise ValueError(_RESPELLING_ERROR)
    return phonetic


def render_respelling(value: object) -> str:
    """Render the controlled respelling format for the current plain-text backends."""
    return validate_respelling(value).replace("-", "")


def _bounded_pattern(term: str) -> str:
    """Build a case-insensitive, word-bounded pattern for a written form.

    Written forms are stored with collapsed whitespace, but speech text may
    contain line breaks or repeated spaces.  Treating whitespace runs as one
    separator keeps lookup bounded without making the library mutate source
    text before it reaches the TTS provider.
    """
    normalized = " ".join(str(term or "").split())
    words = normalized.split(" ") if normalized else []
    if not words:
        return r"(?!)"
    return pronunciation_pattern(normalized, flexible_whitespace=True)


def _bounded_contains(text: str, term: str) -> bool:
    return (
        unicode_regex.search(_bounded_pattern(term), text, flags=unicode_regex.IGNORECASE)
        is not None
    )


def apply_reviewed_pronunciations(
    text: str,
    entries: list[dict[str, Any]],
) -> str:
    """Replace selected library entries with their controlled respellings.

    ``resolve`` has already applied scope/language/backend precedence.  This
    second, pure pass deliberately works on payloads so callers can use it
    without holding ORM objects or mutating library records.  Matches are
    selected longest-first and never overlap; punctuation and all unmatched
    source text are preserved exactly.
    """
    for start, end, replacement in reversed(reviewed_replacements(text, entries)):
        text = text[:start] + replacement + text[end:]
    return text


def reviewed_replacements(
    text: str, entries: Iterable[Mapping[str, Any]]
) -> list[tuple[int, int, str]]:
    """Where the entries replace something, and by what: from the first place to the last."""
    if not text:
        return []

    candidates: list[tuple[int, int, int, str]] = []
    for rank, entry in enumerate(entries):
        source_form = str(entry.get("source_form") or "").strip()
        if not source_form:
            continue
        phonetic = entry.get("phonetic")
        try:
            replacement = render_respelling(phonetic)
        except ValueError:
            # Database-created entries are validated, but an imported or old
            # payload must never make synthesis fail unexpectedly.
            continue
        for match in unicode_regex.finditer(
            _bounded_pattern(source_form), text, flags=unicode_regex.IGNORECASE
        ):
            candidates.append((match.start(), match.end(), rank, replacement))

    selected: list[tuple[int, int, str]] = []
    occupied: list[tuple[int, int]] = []
    for start, end, _rank, replacement in sorted(
        candidates,
        key=lambda item: (-(item[1] - item[0]), item[2], item[0]),
    ):
        if any(start < other_end and end > other_start for other_start, other_end in occupied):
            continue
        occupied.append((start, end))
        selected.append((start, end, replacement))

    return sorted(selected)


@dataclass(frozen=True, slots=True)
class PronunciationCandidate:
    source_form: str
    normalized_form: str
    language: str
    backend: str
    session_id: str | None
    updated_at: datetime
    payload: dict[str, Any]


_Candidate = TypeVar("_Candidate", PronunciationEntry, PronunciationCandidate)


def _matching_pronunciations(
    entries: Sequence[_Candidate],
    text: str,
    *,
    session_id: str | None,
    language: str,
    normalized_backend: str,
) -> list[_Candidate]:
    # The stored languages that hold for this passage, best first: a project entry before a
    # global one, then the language, then the service, then what counts today.
    rank = {tag: position for position, tag in enumerate(language_fallbacks(language))}
    ranked = sorted(
        (entry for entry in entries if entry.language in rank),
        key=lambda item: (
            item.session_id == session_id and bool(session_id),
            -rank[item.language],
            item.backend == normalized_backend,
            len(item.source_form),
            item.updated_at,
        ),
        reverse=True,
    )
    # Pick the highest-precedence entry for each normalized written form
    # first.  A session entry therefore overrides its global counterpart,
    # while genuinely different forms still participate in longest-match
    # selection below.
    chosen: dict[str, _Candidate] = {}
    for entry in ranked:
        if entry.normalized_form in chosen:
            continue
        if _bounded_contains(text, entry.source_form):
            chosen[entry.normalized_form] = entry
    return sorted(
        chosen.values(),
        key=lambda item: (-len(item.normalized_form), item.normalized_form),
    )


class PronunciationCursorInvalid(ValueError):
    def __init__(self) -> None:
        super().__init__("Invalid pronunciation cursor.")


_CURSOR_FIELDS = frozenset({"state", "updated_at", "source_form", "id"})


def _naive_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value
    return value.astimezone(UTC).replace(tzinfo=None)


def _state_rank() -> ColumnElement[int]:
    """Proposals come first, as the list has always shown them; the rest follow in one group."""
    return case((PronunciationEntry.status == "proposed", 0), else_=1)


def _encode_list_cursor(entry: PronunciationEntry) -> str:
    payload = json.dumps(
        {
            "state": 0 if entry.status == "proposed" else 1,
            "updated_at": _naive_utc(entry.updated_at).isoformat(),
            "source_form": entry.source_form,
            "id": entry.id,
        },
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def _decode_list_cursor(value: str) -> tuple[int, datetime, str, str]:
    try:
        padded = value + "=" * (-len(value) % 4)
        parsed = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        if not isinstance(parsed, dict) or set(parsed) != _CURSOR_FIELDS:
            raise ValueError("not a cursor")
        state, updated_text = parsed["state"], parsed["updated_at"]
        source_form, entry_id = parsed["source_form"], parsed["id"]
        if (
            type(state) is not int
            or state not in (0, 1)
            or not isinstance(updated_text, str)
            or not isinstance(source_form, str)
            or not isinstance(entry_id, str)
            or not entry_id
        ):
            raise ValueError("not a cursor")
        return state, _naive_utc(datetime.fromisoformat(updated_text)), source_form, entry_id
    except (ValueError, TypeError, UnicodeError, OverflowError) as error:
        raise PronunciationCursorInvalid() from error


def _after_cursor(position: tuple[int, datetime, str, str]) -> ColumnElement[bool]:
    """The entries that come after a cursor in the order of the list."""
    state, updated_at, source_form, entry_id = position
    rank = _state_rank()
    return or_(
        rank > state,
        and_(rank == state, PronunciationEntry.updated_at < updated_at),
        and_(
            rank == state,
            PronunciationEntry.updated_at == updated_at,
            PronunciationEntry.source_form > source_form,
        ),
        and_(
            rank == state,
            PronunciationEntry.updated_at == updated_at,
            PronunciationEntry.source_form == source_form,
            PronunciationEntry.id > entry_id,
        ),
    )


def _empty_page() -> dict[str, Any]:
    counts = {**dict.fromkeys(sorted(VALID_STATUSES), 0), "global": 0}
    return {"items": [], "total": 0, "counts": counts, "next_cursor": None}


def _check_stored_owner(row: Any, workspace_id: str) -> None:
    """What ``pronunciation_ownership`` asks of one entry, from the row of the page's query."""
    entry = row[0]
    if entry.scope == "global":
        consistent = entry.session_id is None and entry.project_id is None
    else:
        consistent = (
            entry.scope == "session"
            and row.project_workspace == workspace_id
            and row.project_workspace_state == "active"
            and entry.project_id == row.project_row == row.source_project
            and not row.root_conflict
        )
    if not consistent:
        raise ValueError("The pronunciation's stored ownership disagrees with its session.")


class PronunciationLibrary:
    def __init__(self, database: Database):
        self.database = database

    @staticmethod
    def payload(
        entry: PronunciationEntry,
        *,
        session_name: str | None = None,
    ) -> dict[str, Any]:
        return {
            "id": entry.id,
            "scope": entry.scope,
            "session_id": entry.session_id,
            "session_name": session_name,
            "source_form": entry.source_form,
            "language": entry.language,
            "phonetic": entry.phonetic,
            "alphabet": entry.alphabet,
            "backend": entry.backend,
            "status": entry.status,
            "source": entry.source,
            "notes": entry.notes,
            "metadata": dict(entry.metadata_json or {}),
            "revision": entry.revision,
            "created_at": entry.created_at.isoformat(),
            "updated_at": entry.updated_at.isoformat(),
        }

    @staticmethod
    def _normalized_values(values: dict[str, Any]) -> dict[str, Any]:
        source_form = " ".join(str(values.get("source_form") or "").split())
        if not source_form:
            raise ValueError("Written form is required.")
        if len(source_form) > 512:
            raise ValueError("Written form may not exceed 512 characters.")
        scope = str(values.get("scope") or "global").strip().lower()
        if scope not in VALID_SCOPES:
            raise ValueError("Pronunciation scope must be global or session.")
        session_id = str(values.get("session_id") or "").strip() or None
        if scope == "session" and not session_id:
            raise ValueError("A session-scoped pronunciation requires a session.")
        if scope == "global":
            session_id = None
        status = str(values.get("status") or "reviewed").strip().lower()
        if status not in VALID_STATUSES:
            raise ValueError("Pronunciation status must be proposed, reviewed, or disabled.")
        alphabet = str(values.get("alphabet") or "respelling").strip().lower()
        if alphabet not in VALID_ALPHABETS:
            raise ValueError("Only the structured respelling alphabet is currently supported.")
        notes = str(values.get("notes") or "").strip() or None
        return {
            "scope": scope,
            "session_id": session_id,
            "source_form": source_form,
            "normalized_form": normalize_source_form(source_form),
            "language": normalize_language(values.get("language")),
            "phonetic": validate_respelling(values.get("phonetic")),
            "alphabet": alphabet,
            "backend": normalize_backend(values.get("backend")),
            "status": status,
            "source": str(values.get("source") or "manual").strip().lower() or "manual",
            "notes": notes,
            "metadata_json": dict(values.get("metadata") or values.get("metadata_json") or {}),
        }

    @staticmethod
    def _duplicate(
        session,
        values: dict[str, Any],
        *,
        excluding_id: str | None = None,
    ) -> PronunciationEntry | None:
        statement = select(PronunciationEntry).where(
            PronunciationEntry.workspace_id == values["workspace_id"],
            PronunciationEntry.scope == values["scope"],
            PronunciationEntry.normalized_form == values["normalized_form"],
            PronunciationEntry.language == values["language"],
            PronunciationEntry.backend == values["backend"],
        )
        if values["session_id"] is None:
            statement = statement.where(PronunciationEntry.session_id.is_(None))
        else:
            statement = statement.where(PronunciationEntry.session_id == values["session_id"])
        if excluding_id:
            statement = statement.where(PronunciationEntry.id != excluding_id)
        return session.scalar(statement)

    def list(
        self,
        *,
        query: str = "",
        language: str = "",
        status: str = "",
        scope: str = "",
        session_id: str = "",
        limit: int = 500,
        workspace_id: str | None = None,
    ) -> list[dict[str, Any]]:
        return self.page(
            query=query,
            language=language,
            status=status,
            scope=scope,
            session_id=session_id,
            limit=limit,
            workspace_id=workspace_id,
        )["items"]

    def page(
        self,
        *,
        query: str = "",
        language: str = "",
        status: str = "",
        scope: str = "",
        session_id: str = "",
        limit: int = 500,
        cursor: str | None = None,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """A page of the entries one may see, with the totals the page shows.

        ``counts`` counts each state under the other filters (not the state filter), so that
        filtering on one state does not zero the rest; ``global`` counts the global entries.
        ``next_cursor`` names the place after the page's last entry. An entry approved or added
        between two pages is not skipped; one approved after it was shown can come again.
        """
        page_size = max(1, min(limit, 1000))
        after = _decode_list_cursor(cursor) if cursor else None
        project_workspace = aliased(Workspace)
        source_session = aliased(SessionRecord)
        with self.database.session() as session:
            selected = pronunciation_creation_ownership(
                session,
                scope="global",
                session_id=None,
                workspace_id=workspace_id,
                require_writable=False,
            )
            selected_session_id = session_id.strip()
            if selected_session_id:
                session_root = session.execute(
                    select(SessionRecord.project_id, Project.workspace_id)
                    .outerjoin(Project, SessionRecord.project_id == Project.id)
                    .where(SessionRecord.id == selected_session_id)
                ).one_or_none()
                if session_root is None:
                    return _empty_page()
                if (
                    session_root.workspace_id is not None
                    and session_root.workspace_id != selected.workspace_id
                ):
                    return _empty_page()
                try:
                    session_owner = pronunciation_creation_ownership(
                        session,
                        scope="session",
                        session_id=selected_session_id,
                        workspace_id=selected.workspace_id,
                        trusted_session=True,
                        require_writable=False,
                    )
                except KeyError:
                    return _empty_page()
                if session_owner.workspace_id != selected.workspace_id:
                    return _empty_page()
            filters: list[ColumnElement[bool]] = [
                PronunciationEntry.workspace_id == selected.workspace_id
            ]
            if query.strip():
                filters.append(
                    name_contains(
                        query.strip(),
                        PronunciationEntry.source_form,
                        PronunciationEntry.phonetic,
                        PronunciationEntry.notes,
                    )
                )
            if language.strip():
                filters.append(
                    PronunciationEntry.language.in_(
                        tuple(
                            dict.fromkeys((normalize_language(language), _plain_language(language)))
                        )
                    )
                )
            if scope.strip():
                filters.append(PronunciationEntry.scope == scope.strip().lower())
            if selected_session_id:
                filters.append(PronunciationEntry.session_id == selected_session_id)
            state = status.strip().lower()
            grouped = session.execute(
                select(
                    PronunciationEntry.status,
                    func.count(),
                    func.sum(case((PronunciationEntry.scope == "global", 1), else_=0)),
                )
                .where(*filters)
                .group_by(PronunciationEntry.status)
            ).all()
            by_status = {row_state: int(entries) for row_state, entries, _ in grouped}
            global_count = sum(int(global_entries or 0) for _, _, global_entries in grouped)
            counts = {
                **dict.fromkeys(sorted(VALID_STATUSES), 0),
                **by_status,
                "global": global_count,
            }
            total = by_status.get(state, 0) if state else sum(by_status.values())
            # One statement for the whole page: each entry's session, project, workspace, the
            # source session, and whether a translation root disagrees with the project.
            roots_conflict = (
                select(func.count())
                .select_from(TranslationProject)
                .where(
                    TranslationProject.source_session_id == source_session.id,
                    TranslationProject.project_root_id.is_not(None),
                    TranslationProject.project_root_id != Project.id,
                )
                .scalar_subquery()
            )
            statement = (
                select(
                    PronunciationEntry,
                    SessionRecord.name.label("session_name"),
                    Project.id.label("project_row"),
                    Project.workspace_id.label("project_workspace"),
                    project_workspace.state.label("project_workspace_state"),
                    source_session.project_id.label("source_project"),
                    roots_conflict.label("root_conflict"),
                )
                .select_from(PronunciationEntry)
                .outerjoin(SessionRecord, SessionRecord.id == PronunciationEntry.session_id)
                .outerjoin(Project, Project.id == SessionRecord.project_id)
                .outerjoin(project_workspace, project_workspace.id == Project.workspace_id)
                .outerjoin(source_session, source_session.id == Project.source_session_id)
                .where(*filters, *([PronunciationEntry.status == state] if state else []))
                .order_by(
                    _state_rank(),
                    PronunciationEntry.updated_at.desc(),
                    PronunciationEntry.source_form,
                    PronunciationEntry.id,
                )
            )
            if after is not None:
                statement = statement.where(_after_cursor(after))
            rows = list(session.execute(statement.limit(page_size + 1)).all())
            visible = rows[:page_size]
            for row in visible:
                _check_stored_owner(row, selected.workspace_id)
            items = [
                self.payload(
                    row[0],
                    session_name=row.session_name if row[0].session_id is not None else None,
                )
                for row in visible
            ]
            next_cursor = _encode_list_cursor(visible[-1][0]) if len(rows) > page_size else None
        return {"items": items, "total": total, "counts": counts, "next_cursor": next_cursor}

    def create(
        self,
        values: dict[str, Any],
        *,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        normalized = self._normalized_values(values)
        with self.database.immediate_session() as session:
            owner = pronunciation_creation_ownership(
                session,
                scope=normalized["scope"],
                session_id=normalized["session_id"],
                workspace_id=workspace_id,
            )
            normalized["workspace_id"] = owner.workspace_id
            normalized["project_id"] = owner.project_id
            if self._duplicate(session, normalized):
                raise ValueError(
                    "A pronunciation for this written form, language, backend, and scope already exists."
                )
            entry = PronunciationEntry(**normalized)
            session.add(entry)
            session.flush()
            return self.payload(entry)

    def update(
        self,
        entry_id: str,
        expected_revision: int,
        changes: dict[str, Any],
        *,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        with self.database.immediate_session() as session:
            selected = pronunciation_creation_ownership(
                session,
                scope="global",
                session_id=None,
                workspace_id=workspace_id,
            )
            entry = session.scalar(
                select(PronunciationEntry).where(
                    PronunciationEntry.id == entry_id,
                    PronunciationEntry.workspace_id == selected.workspace_id,
                )
            )
            if entry is None:
                raise KeyError(entry_id)
            pronunciation_ownership(session, entry, require_writable=True)
            if entry.revision != expected_revision:
                raise ValueError("The pronunciation changed in another client.")
            current = {
                "scope": entry.scope,
                "session_id": entry.session_id,
                "source_form": entry.source_form,
                "language": entry.language,
                "phonetic": entry.phonetic,
                "alphabet": entry.alphabet,
                "backend": entry.backend,
                "status": entry.status,
                "source": entry.source,
                "notes": entry.notes,
                "metadata": dict(entry.metadata_json or {}),
            }
            normalized = self._normalized_values({**current, **changes})
            owner = pronunciation_creation_ownership(
                session,
                scope=normalized["scope"],
                session_id=normalized["session_id"],
                workspace_id=selected.workspace_id,
            )
            normalized["workspace_id"] = owner.workspace_id
            normalized["project_id"] = owner.project_id
            taken = self._duplicate(session, normalized, excluding_id=entry.id)
            sent = changes.get("language", entry.language)
            if taken and _plain_language(sent) == _plain_language(entry.language):
                # Two older entries may differ only in how they name one language.
                # One whose language is not being changed then keeps its own name.
                normalized["language"] = entry.language
                taken = self._duplicate(session, normalized, excluding_id=entry.id)
            if taken:
                raise ValueError(
                    "A pronunciation for this written form, language, backend, and scope already exists."
                )
            for key, value in normalized.items():
                setattr(entry, key, value)
            entry.revision += 1
            entry.updated_at = utcnow()
            session.flush()
            return self.payload(entry)

    def delete(
        self,
        entry_id: str,
        expected_revision: int,
        *,
        workspace_id: str | None = None,
    ) -> None:
        with self.database.immediate_session() as session:
            selected = pronunciation_creation_ownership(
                session,
                scope="global",
                session_id=None,
                workspace_id=workspace_id,
            )
            entry = session.scalar(
                select(PronunciationEntry).where(
                    PronunciationEntry.id == entry_id,
                    PronunciationEntry.workspace_id == selected.workspace_id,
                )
            )
            if entry is None:
                raise KeyError(entry_id)
            pronunciation_ownership(session, entry, require_writable=True)
            if entry.revision != expected_revision:
                raise ValueError("The pronunciation changed in another client.")
            session.delete(entry)

    def resolve(
        self,
        text: str,
        *,
        session_id: str | None,
        language: str,
        backend: str = "*",
        workspace_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Resolve reviewed entries with session overrides winning over global ones."""
        with self.database.session() as session:
            entries = self._reviewed_entries_in_session(
                session,
                session_id=session_id,
                language=language,
                backend=backend,
                workspace_id=workspace_id,
            )
        return [
            self.payload(item)
            for item in _matching_pronunciations(
                entries,
                text,
                session_id=session_id,
                language=language,
                normalized_backend=normalize_backend(backend),
            )
        ]

    def _reviewed_entries_in_session(
        self,
        session: Session,
        *,
        session_id: str | None,
        language: str,
        backend: str = "*",
        workspace_id: str | None = None,
        predicate: ColumnElement[bool] | None = None,
    ) -> list[PronunciationEntry]:
        return _reviewed_entries_in_session(
            session,
            session_id=session_id,
            language=language,
            backend=backend,
            workspace_id=workspace_id,
            predicate=predicate,
        )

    def reviewed_candidates_in_session(
        self,
        session: Session,
        *,
        session_id: str | None,
        language: str,
        backend: str = "*",
        workspace_id: str | None = None,
        predicate: ColumnElement[bool] | None = None,
    ) -> list[PronunciationCandidate]:
        return _reviewed_candidates_in_session(
            session,
            session_id=session_id,
            language=language,
            backend=backend,
            workspace_id=workspace_id,
            predicate=predicate,
        )

    def match_reviewed_candidates(
        self,
        candidates: Sequence[PronunciationCandidate],
        text: str,
        *,
        session_id: str | None,
        language: str,
        backend: str = "*",
    ) -> list[dict[str, Any]]:
        return _match_reviewed_candidates(
            candidates,
            text,
            session_id=session_id,
            language=language,
            backend=backend,
        )

    def propose(
        self,
        *,
        session_id: str,
        source_form: str,
        phonetic: str,
        language: str,
        backend: str = "*",
        metadata: dict[str, Any] | None = None,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        values = self._proposal_values(
            session_id=session_id,
            source_form=source_form,
            phonetic=phonetic,
            language=language,
            backend=backend,
            metadata=metadata,
        )
        with self.database.immediate_session() as session:
            return self._propose_values_in_session(session, values, workspace_id=workspace_id)

    def propose_in_session(
        self,
        session: Session,
        *,
        session_id: str,
        source_form: str,
        phonetic: str,
        language: str,
        backend: str = "*",
        metadata: dict[str, Any] | None = None,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        values = self._proposal_values(
            session_id=session_id,
            source_form=source_form,
            phonetic=phonetic,
            language=language,
            backend=backend,
            metadata=metadata,
        )
        return self._propose_values_in_session(session, values, workspace_id=workspace_id)

    def _proposal_values(
        self,
        *,
        session_id: str,
        source_form: str,
        phonetic: str,
        language: str,
        backend: str,
        metadata: dict[str, Any] | None,
    ) -> dict[str, Any]:
        return self._normalized_values(
            {
                "scope": "session",
                "session_id": session_id,
                "source_form": source_form,
                "language": language,
                "phonetic": phonetic,
                "backend": backend,
                "status": "proposed",
                "source": "speech_plan",
                "metadata": metadata or {},
            }
        )

    def _propose_values_in_session(
        self,
        session: Session,
        values: dict[str, Any],
        *,
        workspace_id: str | None,
    ) -> dict[str, Any]:
        owner = pronunciation_creation_ownership(
            session,
            scope="session",
            session_id=values["session_id"],
            workspace_id=workspace_id,
            trusted_session=True,
        )
        values["workspace_id"] = owner.workspace_id
        values["project_id"] = owner.project_id
        existing = self._duplicate(session, values)
        if existing is not None:
            pronunciation_ownership(session, existing, require_writable=True)
            return self.payload(existing)
        entry = PronunciationEntry(**values)
        session.add(entry)
        session.flush()
        return self.payload(entry)


def _reviewed_entries_in_session(
    session: Session,
    *,
    session_id: str | None,
    language: str,
    backend: str = "*",
    workspace_id: str | None = None,
    predicate: ColumnElement[bool] | None = None,
    any_language_and_backend: bool = False,
) -> list[PronunciationEntry]:
    normalized_backend = normalize_backend(backend)
    owner = pronunciation_creation_ownership(
        session,
        scope="session" if session_id else "global",
        session_id=session_id or None,
        workspace_id=workspace_id,
        trusted_session=True,
        require_writable=False,
    )
    scope_filter = PronunciationEntry.session_id.is_(None)
    if session_id:
        scope_filter = or_(
            PronunciationEntry.session_id.is_(None),
            PronunciationEntry.session_id == session_id,
        )
    entries = list(
        session.scalars(
            select(PronunciationEntry).where(
                *([predicate] if predicate is not None else []),
                PronunciationEntry.workspace_id == owner.workspace_id,
                PronunciationEntry.status == "reviewed",
                scope_filter,
                *(
                    []
                    if any_language_and_backend
                    else [
                        PronunciationEntry.language.in_(language_fallbacks(language)),
                        PronunciationEntry.backend.in_(
                            tuple(dict.fromkeys((normalized_backend, "*")))
                        ),
                    ]
                ),
            )
        ).all()
    )
    for entry in entries:
        pronunciation_ownership(session, entry, require_writable=False)
    return entries


def _reviewed_candidates_in_session(
    session: Session,
    *,
    session_id: str | None,
    language: str,
    backend: str = "*",
    workspace_id: str | None = None,
    predicate: ColumnElement[bool] | None = None,
    any_language_and_backend: bool = False,
) -> list[PronunciationCandidate]:
    entries = _reviewed_entries_in_session(
        session,
        session_id=session_id,
        language=language,
        backend=backend,
        workspace_id=workspace_id,
        predicate=predicate,
        any_language_and_backend=any_language_and_backend,
    )
    return [
        PronunciationCandidate(
            source_form=entry.source_form,
            normalized_form=entry.normalized_form,
            language=entry.language,
            backend=entry.backend,
            session_id=entry.session_id,
            updated_at=entry.updated_at,
            payload=deepcopy(PronunciationLibrary.payload(entry)),
        )
        for entry in entries
    ]


def _match_reviewed_candidates(
    candidates: Sequence[PronunciationCandidate],
    text: str,
    *,
    session_id: str | None,
    language: str,
    backend: str = "*",
) -> list[dict[str, Any]]:
    return [
        deepcopy(item.payload)
        for item in _matching_pronunciations(
            candidates,
            text,
            session_id=session_id,
            language=language,
            normalized_backend=normalize_backend(backend),
        )
    ]


class ReviewedPronunciationCache:
    """Read the reviewed dictionary once per (language, backend) in one session."""

    def __init__(
        self,
        session: Session,
        *,
        session_id: str | None,
    ) -> None:
        self.session = session
        self.session_id = session_id
        # Keyed by the tags that hold for the language: two spellings of one language then
        # share candidates, and a language with other tags never reuses them.
        self._candidates: dict[tuple[tuple[str, ...], str], list[PronunciationCandidate]] = {}
        self._all_candidates: list[PronunciationCandidate] | None = None

    def matches_any_reviewed_entry(self, text: str) -> bool:
        """Whether any reviewed entry visible here occurs in ``text``.

        Used when the backend and language of a future take are not known yet,
        so a block whose words can change under some dictionary entry is never
        ruled out before the ancestors are searched.
        """
        if self._all_candidates is None:
            self._all_candidates = _reviewed_candidates_in_session(
                self.session,
                session_id=self.session_id,
                language="und",
                backend="*",
                any_language_and_backend=True,
            )
        return any(
            _bounded_contains(text, candidate.source_form) for candidate in self._all_candidates
        )

    def resolve(self, text: str, *, language: str, backend: str = "*") -> list[dict[str, Any]]:
        key = (language_fallbacks(language), normalize_backend(backend))
        if key not in self._candidates:
            self._candidates[key] = _reviewed_candidates_in_session(
                self.session,
                session_id=self.session_id,
                language=language,
                backend=backend,
            )
        return _match_reviewed_candidates(
            self._candidates[key],
            text,
            session_id=self.session_id,
            language=language,
            backend=backend,
        )
