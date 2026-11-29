"""Benchmark the plan operations a user performs on a cast audiobook.

The script builds a realistic audiobook in a disposable data root: a session,
a plan stored as the app stores it, an XML speaker plan adopted for every block,
a generation run for the takes and a few edits for revision history. It then
times the plan reads and edits a user performs on that book and reports wall
time, process CPU time, SQL statements and database growth for each run.

It replaces a throwaway profiling test and borrows its build steps and its
stubbed speech engine. Nothing is imported from ``tests``.

The ``start_missing`` and ``start_stale`` scenarios time a stale-only or
missing-only start on a book where nearly every block already has its audio,
so they need a book built with ``--takes 1.0``; with fewer takes every block
counts as missing and there is nothing to keep. Building such a book at 5,000
blocks takes about 33 minutes.
"""

from __future__ import annotations

import argparse
import copy
import cProfile
import io
import json
import platform
import pstats
import random
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import uuid
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator
from unittest.mock import patch
from xml.sax.saxutils import escape

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# Keep this import block after the repository-root sys.path bootstrap above.
from pydub import AudioSegment  # noqa: E402
from sqlalchemy import event, func, select, update  # noqa: E402

from pandrator.web import models as m  # noqa: E402
from pandrator.web.api import create_app  # noqa: E402
from pandrator.web.auth import BootstrapTokenStore  # noqa: E402
from pandrator.web.database import WriteTiming, write_observers  # noqa: E402
from pandrator.web.generation_controls import (  # noqa: E402
    get_generation_controls,
    save_generation_controls,
)
from pandrator.web.jobs import Worker  # noqa: E402
from pandrator.web.speech_plan_context import plan_signature  # noqa: E402
from pandrator.web.speech_selection_sounds import (  # noqa: E402
    apply_speech_selection,
    get_speech_selection_context,
    preview_speech_selection,
)
from pandrator.web.tts_providers import TtsBatchResult, TtsCapabilities  # noqa: E402

TAKE_MS = 300
ENTRY_BATCH = 100
TTS_OVERRIDE = {
    "tts": {
        "service": "gemini",
        "model": "gemini-2.5-flash-tts",
        "voice": "Kore",
        "language": "en",
        "generation_prompt": "Restrained narration",
        "tts_context_mode": "both",
        "tts_batch_size": 1,
        "tts_concurrent_requests": 1,
    }
}
WORDS = (
    "the a of and to in was that he she had for it his her with as at by "
    "river house morning light small long quiet sudden answer walked said "
    "again before after never always almost paper window winter garden city "
    "letter table music weather road stone water fire evening question"
).split()
# A speaker edit in the inspector needs a character in the plan's frozen
# character dictionary *and* in the session's live one, so a built book
# carries a single cast member.
NARRATOR = "narrator"
BENCH_CHARACTERS = [
    {
        "id": "c-bench-alice",
        "display_name": "Alice",
        "voice_category": "female",
    }
]

SCENARIO_FACTORIES: dict[str, Callable[["Bench"], Callable[[], dict[str, Any] | None]]] = {}


class ScenarioSkipped(Exception):
    """A scenario cannot be prepared on this build."""


def scenario(name: str) -> Callable[[Callable[["Bench"], Any]], Callable[["Bench"], Any]]:
    def register(factory: Callable[["Bench"], Any]) -> Callable[["Bench"], Any]:
        SCENARIO_FACTORIES[name] = factory
        return factory

    return register


class WriteLog:
    """Collect the write transactions the app reports while a scenario runs."""

    def __init__(self) -> None:
        self.timings: list[WriteTiming] = []
        write_observers.append(self.timings.append)

    def reset(self) -> None:
        self.timings.clear()

    def summary(self) -> dict[str, Any]:
        return {
            "writes": len(self.timings),
            "lock_ms": round(sum(timing.held_ms for timing in self.timings), 3),
            "lock_max_ms": round(max((timing.held_ms for timing in self.timings), default=0.0), 3),
            "lock_wait_ms": round(sum(timing.waited_ms or 0.0 for timing in self.timings), 3),
        }


class StatementCounter:
    """Count every SQL statement the engine executes."""

    def __init__(self, engine: Any) -> None:
        self.statements = 0
        event.listen(engine, "before_cursor_execute", self._record)

    def _record(self, *_args: Any) -> None:
        self.statements += 1


@dataclass(frozen=True)
class Block:
    id: str
    ordinal: int
    revision: int
    text: str
    spoken: str
    speaker: str
    section: str
    voice_id: str | None
    voice: str | None
    language: str | None
    markup: str


@dataclass
class Bench:
    """One built book and the handles the scenarios use."""

    args: argparse.Namespace
    app: Any
    client: Any
    headers: dict[str, str]
    services: Any
    session_id: str = ""
    revision: str = ""
    plan_id: str | None = None
    plan_version: int = 0
    draft_plan_id: str | None = None
    steps: list[dict[str, Any]] = field(default_factory=list)
    counter: StatementCounter | None = None
    writes: WriteLog | None = None
    _draft_edits: int = 0
    _apply_blocks: int = 0

    def __post_init__(self) -> None:
        self.database = self.services["database"]
        self.generation = self.services["generation"]
        self.handlers = self.services["workflow_handlers"]
        self.counter = StatementCounter(self.database.engine)
        self.writes = WriteLog()

    @property
    def plans_base(self) -> str:
        return f"/api/v1/sessions/{self.session_id}/performance-plans"

    def checkpoint(self) -> None:
        with self.database.engine.begin() as connection:
            connection.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)")

    def database_bytes(self) -> int:
        total = 0
        for suffix in ("", "-wal"):
            path = Path(str(self.database.path) + suffix)
            if path.exists():
                total += path.stat().st_size
        return total

    def post(self, path: str, payload: dict[str, Any] | None = None, **kwargs: Any) -> Any:
        key = str(uuid.uuid4())
        return self.client.post(
            path,
            json=payload or {},
            headers={**self.headers, "Idempotency-Key": key},
            **kwargs,
        )

    def patch(self, path: str, payload: dict[str, Any], **headers: Any) -> Any:
        return self.client.patch(
            path,
            json=payload,
            headers={**self.headers, "Idempotency-Key": str(uuid.uuid4()), **headers},
        )

    def step(self, name: str, action: Callable[[], Any]) -> Any:
        started = time.perf_counter()
        result = action()
        self.add_step(name, (time.perf_counter() - started) * 1000)
        return result

    def add_step(self, name: str, milliseconds: float) -> None:
        size = self.database_bytes()
        self.steps.append(
            {"name": name, "ms": round(milliseconds, 3), "database_bytes": size}
        )
        print(f"{name:26s} {milliseconds:9.1f} ms  database {size / 1024:9.1f} kB")

    def blocks(self) -> list[Block]:
        with self.database.session() as session:
            rows = list(
                session.scalars(
                    select(m.GenerationSegment)
                    .where(m.GenerationSegment.plan_revision_id == self.revision)
                    .order_by(m.GenerationSegment.ordinal)
                ).all()
            )
        return [
            Block(
                id=row.id,
                ordinal=row.ordinal,
                revision=row.revision,
                text=row.text,
                spoken=str(row.optimized_text or row.text or ""),
                speaker=str(row.speaker or ""),
                section=str(
                    (row.speech_block_provenance_json or {}).get("section_id") or ""
                ),
                voice_id=row.voice_id,
                voice=row.voice,
                language=row.language,
                markup=str((row.speech_plan_json or {}).get("speech_xml") or ""),
            )
            for row in rows
            if not row.removed
        ]

    def choose_block(
        self, hint: float = 0.5, *, plain_markup: bool = False, minimum_length: int = 0
    ) -> Block:
        blocks = self.blocks()
        if not blocks:
            raise ScenarioSkipped("the plan has no blocks")
        start = min(len(blocks) - 1, max(0, int(len(blocks) * hint)))
        order = sorted(range(len(blocks)), key=lambda index: (abs(index - start), index))
        for index in order:
            block = blocks[index]
            if len(block.text.strip()) < max(1, minimum_length):
                continue
            if plain_markup and _has_markup(block.markup):
                continue
            return block
        raise ScenarioSkipped("the plan has no block with the required text")

    def choose_pair(self, hint: float = 0.5) -> tuple[Block, Block]:
        blocks = self.blocks()
        if len(blocks) < 2:
            raise ScenarioSkipped("the plan has fewer than two blocks")
        start = min(len(blocks) - 2, max(0, int(len(blocks) * hint)))
        order = sorted(range(len(blocks) - 1), key=lambda index: (abs(index - start), index))
        for index in order:
            left, right = blocks[index], blocks[index + 1]
            if (
                left.speaker == right.speaker
                and left.section == right.section
                and left.voice_id == right.voice_id
                and left.voice == right.voice
                and left.language == right.language
            ):
                return left, right
        raise ScenarioSkipped("no adjacent blocks can be merged")

    def spoken_blocks(self) -> list[Block]:
        """The blocks that are dialogue, in ordinal order."""
        return [
            block
            for block in self.blocks()
            if block.speaker and block.speaker != NARRATOR and _word_window(block.spoken)
        ]

    def choose_spoken_block(self, hint: float = 0.5) -> Block:
        blocks = self.spoken_blocks()
        if not blocks:
            raise ScenarioSkipped("the plan has no spoken block with a few words")
        start = min(len(blocks) - 1, max(0, int(len(blocks) * hint)))
        order = sorted(range(len(blocks)), key=lambda index: (abs(index - start), index))
        return blocks[order[0]]

    def next_spoken_block(self) -> Block:
        """The spoken block after the middle one, then the next one.

        Called once per repeat, so each apply in a run changes another block.
        """
        blocks = self.spoken_blocks()
        if not blocks:
            raise ScenarioSkipped("the plan has no spoken block with a few words")
        middle = min(len(blocks) - 1, max(0, int(len(blocks) * 0.5)))
        index = middle + 1 + self._apply_blocks
        if index >= len(blocks):
            raise ScenarioSkipped("the book has run out of spoken blocks to apply to")
        self._apply_blocks += 1
        return blocks[index]

    def choose_character(self) -> str:
        """A character the inspector accepts: in the plan and live dictionaries."""
        plan = self.adopted_plan()
        with self.database.session() as session:
            row = session.get(m.PerformancePlan, plan["id"])
            frozen = ((row.settings_json or {}) if row is not None else {}).get(
                "character_dictionary"
            ) or []
            live = {
                str(item.get("id"))
                for item in get_generation_controls(session, self.session_id)["characters"]
                if isinstance(item, dict)
            }
        usable = [
            item
            for item in frozen
            if isinstance(item, dict) and str(item.get("id")) in live
        ]
        if not usable:
            raise ScenarioSkipped(
                "the plan's character dictionary has no character the session's "
                "controls still hold"
            )
        return str(usable[0]["id"])

    def adopted_plan(self) -> dict[str, Any]:
        response = self.client.get(
            self.plans_base,
            query_string={
                "plan_revision_id": self.revision,
                "view": "summary",
                "limit": 100,
            },
        )
        payload = _check(response)
        for item in payload.get("items") or []:
            if item.get("status") == "adopted":
                return item
        raise ScenarioSkipped("the revision has no adopted speaker plan")

    def plan_page(
        self, plan_id: str, offset: int, limit: int, view: str = "full"
    ) -> dict[str, Any]:
        response = self.client.get(
            f"{self.plans_base}/{plan_id}",
            query_string={"offset": offset, "limit": limit, "view": view},
        )
        return _check(response)


def _check(response: Any, *expected: int) -> dict[str, Any]:
    allowed = expected or (200,)
    if response.status_code not in allowed:
        raise RuntimeError(
            f"{response.request.method} {response.request.path} returned "
            f"{response.status_code}: {response.get_json()}"
        )
    return response.get_json() or {}


def _has_markup(markup: str) -> bool:
    if not markup:
        return False
    try:
        return bool(list(ET.fromstring(markup)))
    except ET.ParseError:
        return True


def _split_cursor(text: str) -> int:
    middle = len(text) // 2
    space = text.rfind(" ", 0, middle)
    if space <= 0:
        space = text.find(" ", middle)
    cursor = space + 1 if space > 0 else middle
    return max(1, min(len(text) - 1, cursor))


def _word_window(text: str, count: int = 2) -> tuple[int, int] | None:
    """The offsets of a few whole words near the middle of a block."""
    spans = [match.span() for match in re.finditer(r"\S+", text)]
    if len(spans) < count:
        return None
    middle = len(spans) // 2
    first = min(max(0, middle - count // 2), len(spans) - count)
    return spans[first][0], spans[first + count - 1][1]


def _selection_body(
    bench: Bench, block: Block, character_id: str | None = None
) -> dict[str, Any]:
    """The inspector's request for a few words in the middle of one block."""
    window = _word_window(block.spoken)
    if window is None:
        raise ScenarioSkipped("the block is too short to select a few words")
    body: dict[str, Any] = {
        "revision_id": bench.revision,
        "segment_id": block.id,
        "expected_segment_revision": block.revision,
        "start": window[0],
        "end": window[1],
    }
    if character_id is not None:
        body.update(speaker="character", character_id=character_id)
    return body


def _generated_texts(count: int) -> list[str]:
    rng = random.Random(0)
    texts = []
    for _index in range(count):
        words = [rng.choice(WORDS) for _ in range(rng.randint(5, 60))]
        words[0] = words[0].capitalize()
        texts.append(" ".join(words) + ".")
    return texts


def _file_texts(path: Path) -> list[str]:
    raw = path.read_text(encoding="utf-8")
    sentences: list[str] = []
    for paragraph in re.split(r"\n\s*\n", raw):
        collapsed = " ".join(paragraph.split())
        if not collapsed:
            continue
        sentences.extend(
            part.strip()
            for part in re.split(r"(?<=[.!?])\s+", collapsed)
            if part.strip()
        )
    if not sentences:
        raise SystemExit(f"--text-from file has no sentences: {path}")
    return sentences


def _speakers(count: int, speakers: int) -> list[str]:
    rng = random.Random(0)
    labels = ["narrator"] + [f"character-{index}" for index in range(1, speakers)]
    result: list[str] = []
    while len(result) < count:
        if speakers == 1 or rng.random() < 0.7:
            result.extend(["narrator"] * min(count - len(result), rng.randint(1, 6)))
        else:
            speaker = labels[rng.randrange(1, speakers)]
            result.extend([speaker] * min(count - len(result), rng.randint(1, 3)))
    return result


def _silent_audio() -> AudioSegment:
    return AudioSegment.silent(duration=TAKE_MS)


@contextmanager
def _stubbed_speech(handlers: Any) -> Iterator[None]:
    """Replace the speech engine exactly as the generation tests do.

    Based on ``tests/test_performance_plans.py`` (``synthesize`` and
    ``synthesize_batch`` returning pydub silence) and
    ``tests/test_audio_identity_parity.py`` (single-request capabilities).
    """

    def synthesize(_text: str, _settings: dict[str, Any], **_options: Any) -> AudioSegment:
        return _silent_audio()

    def synthesize_batch(
        items: Any, **_options: Any
    ) -> Iterator[TtsBatchResult]:
        for item in items:
            yield TtsBatchResult(id=item.id, audio=_silent_audio())

    capabilities = TtsCapabilities(
        batch_synthesis=False,
        streaming_batch=False,
        default_batch_size=1,
        max_batch_size=1,
    )
    with (
        patch.object(handlers.tts_providers, "synthesize", side_effect=synthesize),
        patch.object(
            handlers.tts_providers, "synthesize_batch", side_effect=synthesize_batch
        ),
        patch.object(
            handlers.tts_providers, "synthesis_capabilities", return_value=capabilities
        ),
    ):
        yield


def _adopt(bench: Bench, plan_id: str, version: int) -> None:
    payload = {
        "expected_version": version,
        "accept_unanalysed": True,
    }
    _check(bench.post(f"{bench.plans_base}/{plan_id}/adopt", payload), 200)


def _run_generation(
    bench: Bench, segment_ids: list[str] | None
) -> dict[str, Any]:
    started = bench.generation.start(
        bench.session_id,
        segment_ids=segment_ids,
        run_override=copy.deepcopy(TTS_OVERRIDE),
    )
    with _stubbed_speech(bench.handlers):
        worker = Worker(
            bench.services["jobs"],
            "bench-plan",
            handlers=bench.handlers.handler_registry,
            kinds={"generation.run"},
        )
        if not worker.run_once():
            raise RuntimeError("the generation job could not be claimed")
    return started


@scenario("blocks_page")
def blocks_page(bench: Bench) -> Callable[[], dict[str, Any] | None]:
    blocks = bench.blocks()
    cursor = int(len(blocks) * 0.5)

    def run() -> None:
        _check(
            bench.client.get(
                f"/api/v1/sessions/{bench.session_id}/generation-segments",
                query_string={"cursor": cursor, "limit": 100},
            )
        )

    return run


@scenario("signature")
def signature(bench: Bench) -> Callable[[], dict[str, Any] | None]:
    revision = bench.revision

    def run() -> None:
        with bench.database.session() as session:
            plan_signature(session, revision)

    return run


# The inspector scenarios run before the ones that edit blocks: an edit
# leaves the adopted speaker plan stale, and the inspector refuses a stale
# plan. They are declared here so the default order keeps them first.
@scenario("speaker_context")
def speaker_context(bench: Bench) -> Callable[[], dict[str, Any] | None]:
    body = _selection_body(bench, bench.choose_spoken_block(0.5))

    def run() -> None:
        with bench.database.session() as session:
            get_speech_selection_context(
                bench.services, session, bench.session_id, body
            )

    return run


@scenario("speaker_preview")
def speaker_preview(bench: Bench) -> Callable[[], dict[str, Any] | None]:
    character = bench.choose_character()
    body = _selection_body(bench, bench.choose_spoken_block(0.5), character)

    def run() -> None:
        with bench.database.session() as session:
            preview = preview_speech_selection(
                bench.services, session, bench.session_id, body
            )
        if character not in str(preview.get("speech_xml") or ""):
            raise RuntimeError("the preview did not assign the words to the character")

    return run


@scenario("speaker_apply")
def speaker_apply(bench: Bench) -> Callable[[], dict[str, Any] | None]:
    character = bench.choose_character()
    body = _selection_body(bench, bench.next_spoken_block(), character)

    def run() -> None:
        with bench.database.session() as session:
            preview = preview_speech_selection(
                bench.services, session, bench.session_id, body
            )
        with bench.database.immediate_session() as session:
            applied = apply_speech_selection(
                bench.services,
                session,
                bench.session_id,
                {**body, "expected_preview_revision": preview["preview_revision"]},
            )
        written = applied.get("performance_plan") or {}
        if not written.get("id") or written["id"] == preview.get(
            "source_performance_plan_id"
        ):
            raise RuntimeError("the apply wrote no new speaker plan")
        if character not in str(applied.get("speech_xml") or ""):
            raise RuntimeError("the applied markup does not name the character")

    return run


@scenario("split")
def split(bench: Bench) -> Callable[[], dict[str, Any] | None]:
    target = bench.choose_block(0.5, minimum_length=3)
    revision = bench.revision
    cursor = _split_cursor(target.text)

    def run() -> None:
        result = bench.generation.revise_topology(
            bench.session_id,
            revision,
            {
                "action": "split",
                "segment_id": target.id,
                "cursor": cursor,
                "text_layer": "display",
            },
        )
        bench.revision = result["plan_revision_id"]

    return run


@scenario("merge")
def merge(bench: Bench) -> Callable[[], dict[str, Any] | None]:
    left, right = bench.choose_pair(0.5)
    revision = bench.revision

    def run() -> None:
        result = bench.generation.revise_topology(
            bench.session_id,
            revision,
            {
                "action": "merge",
                "left_segment_id": left.id,
                "right_segment_id": right.id,
            },
        )
        bench.revision = result["plan_revision_id"]

    return run


@scenario("text_edit")
def text_edit(bench: Bench) -> Callable[[], dict[str, Any] | None]:
    # The editor's save is the segment PATCH, which writes through
    # write_project_segment_settings. Plain text edits are only allowed on a
    # block without speaker, delivery or event markup.
    target = bench.choose_block(0.5, plain_markup=True)
    body = {"text": f"{target.text} Revised."}

    def run() -> None:
        response = bench.patch(
            f"/api/v1/generation-segments/{target.id}",
            body,
            **{"If-Match": f'"{target.revision}"'},
        )
        result = _check(response, 200, 201)
        bench.revision = result.get("plan_revision_id") or bench.revision

    return run


@scenario("plan_page")
def plan_page(bench: Bench) -> Callable[[], dict[str, Any] | None]:
    plan = bench.adopted_plan()
    count = bench.plan_page(plan["id"], 0, 1, view="summary").get("total") or 0
    offset = max(0, int(count) // 2 - 25)

    def run() -> None:
        bench.plan_page(plan["id"], offset, 50)

    return run


@scenario("plan_entry_edit")
def plan_entry_edit(bench: Bench) -> Callable[[], dict[str, Any] | None]:
    if bench.draft_plan_id is None:
        adopted = bench.adopted_plan()
        created = _check(
            bench.post(
                bench.plans_base,
                {
                    "expected_plan_revision_id": bench.revision,
                    "copy_from_id": adopted["id"],
                    "annotation_format": "xml",
                },
            ),
            201,
        )
        bench.draft_plan_id = created["id"]
    # The draft copy and its current version are prepared outside the timed run.
    page = bench.plan_page(bench.draft_plan_id, 0, 100)
    items = [item for item in page.get("items") or [] if item.get("speech_xml")]
    if not items:
        raise ScenarioSkipped("the draft plan has no XML entry to edit")
    item = items[len(items) // 2]
    bench._draft_edits += 1
    emphasis = "warm" if bench._draft_edits % 2 else "calm"
    if re.search(r"<em>[^<]*</em>", item["speech_xml"]):
        markup = re.sub(
            r"<em>[^<]*</em>",
            f"<em>{emphasis}</em>",
            item["speech_xml"],
            count=1,
        )
    else:
        markup = item["speech_xml"].replace(">", f"><em>{emphasis}</em>", 1)

    def run() -> None:
        _check(
            bench.patch(
                f"{bench.plans_base}/{bench.draft_plan_id}",
                {
                    "expected_version": page["version"],
                    "items": [{"segment_id": item["id"], "speech_xml": markup}],
                },
            )
        )

    return run


@scenario("start_few")
def start_few(bench: Bench) -> Callable[[], dict[str, Any] | None]:
    plan = bench.adopted_plan()
    chosen: list[str] = []
    total = int(bench.plan_page(plan["id"], 0, 1, view="summary").get("total") or 0)
    offset = 0
    while len(chosen) < 5 and offset < total:
        page = bench.plan_page(plan["id"], offset, 50)
        chosen.extend(
            item["id"] for item in page.get("items") or [] if item.get("speech_xml")
        )
        offset += 50
    if len(chosen) < 5:
        raise ScenarioSkipped("the adopted plan has fewer than five reviewable entries")
    segment_ids = chosen[:5]

    def run() -> dict[str, Any]:
        started = time.perf_counter()
        bench.generation.start(
            bench.session_id,
            segment_ids=segment_ids,
            run_override=copy.deepcopy(TTS_OVERRIDE),
        )
        started_at = time.perf_counter()
        with _stubbed_speech(bench.handlers):
            worker = Worker(
                bench.services["jobs"],
                "bench-plan",
                handlers=bench.handlers.handler_registry,
                kinds={"generation.run"},
            )
            if not worker.run_once():
                raise RuntimeError("the generation job could not be claimed")
        finished_at = time.perf_counter()
        return {
            "start_ms": round((started_at - started) * 1000, 3),
            "job_ms": round((finished_at - started_at) * 1000, 3),
        }

    return run


def _start_preserving(
    bench: Bench, mode: str, count: int = 5
) -> Callable[[], dict[str, Any] | None]:
    """A start that keeps the book's audio except for ``count`` spaced blocks.

    Untimed, before each run: ``count`` spoken blocks spread over the active
    revision go back to ``ready``, so they count as missing; every other block
    keeps its take, which the start preserves. The job cost per rendered block
    is ``(job_ms(start_missing_n50) - job_ms(start_missing)) / 45``.
    """
    listing = m.generation_revision_blocks_table
    blocks = m.generation_blocks_table
    with bench.database.immediate_session() as session:
        ids = list(
            session.scalars(
                select(listing.c.block_id)
                .join(blocks, blocks.c.id == listing.c.block_id)
                .where(
                    listing.c.revision_id == bench.revision,
                    listing.c.removed.is_(False),
                    blocks.c.status == "completed",
                )
                .order_by(listing.c.ordinal)
            )
        )
        if len(ids) < 10 * count:
            raise ScenarioSkipped(f"fewer than {10 * count} rendered blocks")
        step = len(ids) // count
        chosen = [ids[index * step + 7] for index in range(count)]
        session.execute(
            update(blocks).where(blocks.c.id.in_(chosen)).values(status="ready")
        )

    def run() -> dict[str, Any]:
        started = time.perf_counter()
        bench.generation.start(
            bench.session_id,
            missing_only=mode == "missing",
            stale_only=mode == "stale",
            run_override=copy.deepcopy(TTS_OVERRIDE),
        )
        started_at = time.perf_counter()
        with _stubbed_speech(bench.handlers):
            worker = Worker(
                bench.services["jobs"],
                "bench-plan",
                handlers=bench.handlers.handler_registry,
                kinds={"generation.run"},
            )
            if not worker.run_once():
                raise RuntimeError("the generation job could not be claimed")
        finished_at = time.perf_counter()
        with bench.database.session() as session:
            takes = session.scalar(select(func.count()).select_from(m.AudioTake))
        return {
            "start_ms": round((started_at - started) * 1000, 3),
            "job_ms": round((finished_at - started_at) * 1000, 3),
            "takes_total": takes,
        }

    return run


@scenario("start_missing")
def start_missing(bench: Bench) -> Callable[[], dict[str, Any] | None]:
    return _start_preserving(bench, "missing")


@scenario("start_missing_n50")
def start_missing_n50(bench: Bench) -> Callable[[], dict[str, Any] | None]:
    return _start_preserving(bench, "missing", count=50)


@scenario("start_stale")
def start_stale(bench: Bench) -> Callable[[], dict[str, Any] | None]:
    return _start_preserving(bench, "stale")


@scenario("start_full")
def start_full(bench: Bench) -> Callable[[], dict[str, Any] | None]:
    """A start of every block; the queued run is cancelled afterwards.

    ``start_ms`` is the start request; the table's wall time also holds the
    cancel and the job that consumes it, both untimed, so the next repeat
    finds an idle session.
    """

    def run() -> dict[str, Any]:
        started = time.perf_counter()
        result = bench.generation.start(
            bench.session_id,
            run_override=copy.deepcopy(TTS_OVERRIDE),
        )
        start_ms = round((time.perf_counter() - started) * 1000, 3)
        bench.generation.cancel(result["id"])
        with _stubbed_speech(bench.handlers):
            worker = Worker(
                bench.services["jobs"],
                "bench-plan",
                handlers=bench.handlers.handler_registry,
                kinds={"generation.run"},
            )
            worker.run_once()
        return {"start_ms": start_ms}

    return run


@scenario("prepare_same")
def prepare_same(bench: Bench) -> Callable[[], dict[str, Any] | None]:
    records: list[dict[str, Any]] = []
    cursor = 0
    while True:
        page = bench.generation.list_segments(
            bench.session_id,
            cursor=cursor,
            limit=250,
            fields=["text", "speaker", "removed"],
            view="compact",
        )
        for item in page.get("items") or []:
            if not item.get("removed"):
                records.append(
                    {"speaker": item.get("speaker") or "", "text": item.get("text") or ""}
                )
        next_cursor = page.get("next_cursor")
        if next_cursor is None:
            break
        cursor = next_cursor

    def run() -> None:
        revision, _ids = bench.handlers._store_generation_plan(
            bench.session_id,
            records,
            settings={},
            force_new=True,
        )
        bench.revision = revision

    return run


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--blocks", type=int, default=5000, help="Blocks in the plan.")
    parser.add_argument(
        "--speakers", type=int, default=6, help="A narrator plus this many minus one characters."
    )
    parser.add_argument(
        "--takes",
        type=float,
        default=1.0,
        help="Fraction of the first blocks that get audio (0 skips audio).",
    )
    parser.add_argument(
        "--edits", type=int, default=3, help="Split-then-merge pairs before measuring."
    )
    parser.add_argument(
        "--text-from", type=Path, help="Plain text file whose sentences are the block texts."
    )
    parser.add_argument("--repeat", type=int, default=3, help="Runs per scenario.")
    parser.add_argument(
        "--keep", type=Path, help="Build the data root here and leave it (must be empty)."
    )
    parser.add_argument("--json", type=Path, help="Also write the result as JSON here.")
    parser.add_argument(
        "--reuse",
        type=Path,
        help="A data root left by --keep: measure on a copy of it instead of building.",
    )
    parser.add_argument("--only", help="Comma-separated scenario names.")
    parser.add_argument(
        "--profile",
        help="Comma-separated scenario names whose first run is profiled and printed.",
    )
    args = parser.parse_args(argv)
    if args.reuse is not None and args.keep is not None:
        parser.error("--reuse and --keep cannot be combined")
    if args.blocks < 1:
        parser.error("--blocks must be at least 1")
    if args.speakers < 1:
        parser.error("--speakers must be at least 1")
    if not 0.0 <= args.takes <= 1.0:
        parser.error("--takes must be between 0 and 1")
    if args.edits < 0:
        parser.error("--edits must not be negative")
    if args.repeat < 1:
        parser.error("--repeat must be at least 1")
    if args.only:
        names = list(
            dict.fromkeys(part.strip() for part in args.only.split(",") if part.strip())
        )
        unknown = [name for name in names if name not in SCENARIO_FACTORIES]
        if unknown:
            parser.error(
                f"unknown scenario(s): {', '.join(unknown)}; "
                f"choose from {', '.join(SCENARIO_FACTORIES)}"
            )
        args.only = names
    else:
        args.only = None
    return args


@contextmanager
def _data_root(args: argparse.Namespace) -> Iterator[Path]:
    if args.keep is not None:
        destination = args.keep.expanduser().resolve()
        if destination.exists() and (
            not destination.is_dir() or any(destination.iterdir())
        ):
            raise SystemExit(
                f"--keep directory must not exist or be empty: {destination}"
            )
        destination.mkdir(parents=True, exist_ok=True)
        yield destination
        return
    with tempfile.TemporaryDirectory(prefix="pandrator-bench-plan-") as directory:
        if args.reuse is not None:
            source = args.reuse.expanduser().resolve()
            if not source.is_dir():
                raise SystemExit(f"--reuse directory does not exist: {source}")
            # Measure on a copy, so the kept book stays as it was built.
            root = Path(directory) / "root"
            shutil.copytree(source, root)
            yield root
            return
        yield Path(directory)


def _adopt_existing(bench: Bench) -> None:
    """Take the book a --keep run left behind instead of building one."""
    with bench.database.session() as session:
        row = session.execute(
            select(m.GenerationPlan.session_id, m.GenerationPlan.active_revision_id)
            .where(m.GenerationPlan.active_revision_id.is_not(None))
            .order_by(m.GenerationPlan.updated_at.desc())
        ).first()
    if row is None:
        raise SystemExit("--reuse: that data root holds no plan")
    bench.session_id, bench.revision = str(row[0]), str(row[1])
    bench.add_step("reused book", 0.0)
    try:
        bench.adopted_plan()
    except ScenarioSkipped:
        # The kept run ended on a revision without a speaker plan (preparing
        # the same cut again makes one). Go back to the newest revision that
        # has an adopted plan, as a user would with "restore".
        with bench.database.session() as session:
            target = session.scalar(
                select(m.PerformancePlan.plan_revision_id)
                .join(
                    m.GenerationPlanRevision,
                    m.GenerationPlanRevision.id == m.PerformancePlan.plan_revision_id,
                )
                .where(
                    m.PerformancePlan.session_id == bench.session_id,
                    m.PerformancePlan.status == "adopted",
                )
                .order_by(m.GenerationPlanRevision.revision_number.desc())
                .limit(1)
            )
        if target is None:
            return

        def restore() -> None:
            result = bench.generation.revise_topology(
                bench.session_id,
                bench.revision,
                {"action": "restore", "target_revision_id": target},
            )
            bench.revision = result["plan_revision_id"]

        bench.step("restored the revision with a speaker plan", restore)


def _build(bench: Bench) -> None:
    args = bench.args
    texts = (
        _file_texts(args.text_from)
        if args.text_from is not None
        else _generated_texts(args.blocks)
    )
    texts = [texts[index % len(texts)] for index in range(args.blocks)]
    speakers = _speakers(args.blocks, args.speakers)

    def create_session() -> None:
        created = _check(
            bench.client.post(
                "/api/v1/sessions",
                json={"name": "Plan benchmark", "workflow_kind": "audiobook"},
                headers=bench.headers,
            ),
            201,
        )
        bench.session_id = created["id"]

    def store_plan() -> None:
        bench.revision, _ids = bench.handlers._store_generation_plan(
            bench.session_id,
            [
                {"speaker": speaker, "text": text}
                for speaker, text in zip(speakers, texts, strict=True)
            ],
            settings={},
            force_new=True,
        )

    def create_cast() -> None:
        # A speaker edit needs a character that both the plan's frozen
        # dictionary and the session's live one hold, so the book has one.
        with bench.database.session() as session:
            save_generation_controls(
                session,
                bench.session_id,
                expected_revision=0,
                characters=copy.deepcopy(BENCH_CHARACTERS),
            )

    def create_speaker_plan() -> None:
        created = _check(
            bench.post(
                bench.plans_base,
                {
                    "expected_plan_revision_id": bench.revision,
                    "annotation_format": "xml",
                },
            ),
            201,
        )
        bench.plan_id = created["id"]
        bench.plan_version = created["version"]

    def cast_entries() -> None:
        blocks = bench.blocks()
        version = bench.plan_version
        for first in range(0, len(blocks), ENTRY_BATCH):
            items = []
            for index in range(first, min(len(blocks), first + ENTRY_BATCH)):
                block = blocks[index]
                # One entry per block; every tenth carries a delivery so the
                # book is not uniformly plain.
                emphasis = "<em>calm</em>" if index % 10 == 0 else ""
                items.append(
                    {
                        "segment_id": block.id,
                        "speech_xml": (
                            f'<segment id="{block.id}">{emphasis}'
                            f"{escape(block.text)}</segment>"
                        ),
                    }
                )
            edited = _check(
                bench.patch(
                    f"{bench.plans_base}/{bench.plan_id}",
                    {"expected_version": version, "items": items},
                )
            )
            version = edited["version"]
        bench.plan_version = version

    def adopt_plan() -> None:
        _adopt(bench, bench.plan_id, bench.plan_version)

    def run_takes() -> None:
        if args.takes == 0:
            return
        blocks = bench.blocks()
        count = max(1, int(len(blocks) * args.takes))
        if args.takes >= 1.0 or count >= len(blocks):
            selected = None
        else:
            selected = [block.id for block in blocks[:count]]
        _run_generation(bench, selected)

    def perform_edits() -> None:
        for index in range(args.edits):
            hint = (index + 1) / (args.edits + 1)
            target = bench.choose_block(hint, minimum_length=3)
            split_result = bench.generation.revise_topology(
                bench.session_id,
                bench.revision,
                {
                    "action": "split",
                    "segment_id": target.id,
                    "cursor": _split_cursor(target.text),
                    "text_layer": "display",
                },
            )
            bench.revision = split_result["plan_revision_id"]
            halves = split_result["lineage"][target.id]
            if len(halves) != 2:
                continue
            merged = bench.generation.revise_topology(
                bench.session_id,
                bench.revision,
                {
                    "action": "merge",
                    "left_segment_id": halves[0],
                    "right_segment_id": halves[1],
                },
            )
            bench.revision = merged["plan_revision_id"]

    bench.step("session", create_session)
    bench.step("plan", store_plan)
    bench.step("cast", create_cast)
    bench.step("speaker plan", create_speaker_plan)
    bench.step("cast entries", cast_entries)
    bench.step("adopt", adopt_plan)
    bench.step("takes", run_takes)
    bench.step("edits", perform_edits)
    bench.checkpoint()
    print(f"database after build: {bench.database_bytes() / 1024:.1f} kB")


def _profiled(name: str, run: Callable[[], dict[str, Any] | None]) -> Callable[[], dict[str, Any] | None]:
    """Run under cProfile and print where the time went; the timings are then inflated."""

    def profiled() -> dict[str, Any] | None:
        profiler = cProfile.Profile()
        try:
            return profiler.runcall(run)
        finally:
            output = io.StringIO()
            pstats.Stats(profiler, stream=output).strip_dirs().sort_stats("cumulative").print_stats(30)
            print(f"\n== profile of {name}\n{output.getvalue()}")

    return profiled


def _measure(bench: Bench, run: Callable[[], dict[str, Any] | None]) -> dict[str, Any]:
    bench.checkpoint()
    before = bench.database_bytes()
    assert bench.counter is not None and bench.writes is not None
    bench.counter.statements = 0
    bench.writes.reset()
    cpu_started = time.process_time()
    started = time.perf_counter()
    extra = run() or {}
    wall = time.perf_counter() - started
    cpu = time.process_time() - cpu_started
    statements = bench.counter.statements
    writes = bench.writes.summary()
    bench.checkpoint()
    growth = bench.database_bytes() - before
    record: dict[str, Any] = {
        "wall_ms": round(wall * 1000, 3),
        "cpu_ms": round(cpu * 1000, 3),
        "statements": statements,
        "growth_bytes": growth,
        **writes,
    }
    if extra:
        record["extra"] = extra
    return record


def _medians(records: list[dict[str, Any]]) -> dict[str, Any]:
    measured = [record for record in records if "wall_ms" in record]
    if not measured:
        return {}
    result = {
        "wall_ms": round(statistics.median(r["wall_ms"] for r in measured), 3),
        "cpu_ms": round(statistics.median(r["cpu_ms"] for r in measured), 3),
        "statements": statistics.median(r["statements"] for r in measured),
        "growth_bytes": statistics.median(r["growth_bytes"] for r in measured),
        "lock_ms": round(statistics.median(r["lock_ms"] for r in measured), 3),
        "lock_max_ms": round(statistics.median(r["lock_max_ms"] for r in measured), 3),
        "writes": statistics.median(r["writes"] for r in measured),
    }
    extras: dict[str, list[float]] = {}
    for record in measured:
        for key, value in (record.get("extra") or {}).items():
            if isinstance(value, (int, float)):
                extras.setdefault(key, []).append(float(value))
    if extras:
        result["extra"] = {
            key: round(statistics.median(values), 3) for key, values in extras.items()
        }
    return result


def _attempt(bench: Bench, name: str, *, profile: bool = False) -> dict[str, Any]:
    """One measured run of a scenario, with its failure recorded, not raised."""
    try:
        run = SCENARIO_FACTORIES[name](bench)
    except ScenarioSkipped as skipped:
        return {"skipped": str(skipped)}
    except Exception as error:  # noqa: BLE001 - recorded, not swallowed
        return {"error": f"{type(error).__name__}: {error}"}
    if profile:
        run = _profiled(name, run)
    try:
        return _measure(bench, run)
    except Exception as error:  # noqa: BLE001 - recorded, not swallowed
        return {"error": f"{type(error).__name__}: {error}"}


def _run_scenarios(
    bench: Bench, names: list[str]
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, dict[str, Any]]]:
    runs: dict[str, list[dict[str, Any]]] = {}
    medians: dict[str, dict[str, Any]] = {}
    profiled = {item.strip() for item in (bench.args.profile or "").split(",") if item.strip()}
    for name in names:
        records = [
            _attempt(bench, name, profile=name in profiled and index == 0)
            for index in range(bench.args.repeat)
        ]
        runs[name] = records
        medians[name] = _medians(records)
        if name == "speaker_apply" and "split" in names and medians[name]:
            # A split straight after an apply, timed on its own. A book whose
            # inspector refused gets no extra split: it would only add a
            # revision before the scenarios that follow.
            runs["split_after_apply"] = [_attempt(bench, "split")]
            medians["split_after_apply"] = _medians(runs["split_after_apply"])
    return runs, medians


def _print_table(
    medians: dict[str, dict[str, Any]], runs: dict[str, list[dict[str, Any]]]
) -> None:
    print()
    header = (
        f"{'scenario':18s} {'wall ms':>10s} {'cpu ms':>10s} {'lock ms':>10s} {'longest':>10s} "
        f"{'writes':>7s} {'statements':>11s} {'growth kB':>10s}"
    )
    print(header)
    print("-" * len(header))
    for name, values in medians.items():
        if not values:
            # A scenario that never measured anything says why.
            reasons = sorted({
                record.get("error") or f"skipped: {record.get('skipped')}"
                for record in runs.get(name) or []
                if "error" in record or "skipped" in record
            })
            print(f"{name:18s} {'failed':>10s}  {'; '.join(reasons)}")
            continue
        print(
            f"{name:18s} {values['wall_ms']:10.1f} {values['cpu_ms']:10.1f} "
            f"{values['lock_ms']:10.1f} {values['lock_max_ms']:10.1f} {values['writes']:7.0f} "
            f"{values['statements']:11.0f} {values['growth_bytes'] / 1024:10.1f}"
        )
    for name, records in runs.items():
        if not medians.get(name):
            continue
        for reason in sorted({
            record.get("error") or f"skipped: {record.get('skipped')}"
            for record in records
            if "error" in record or "skipped" in record
        }):
            print(f"{name}: {reason}")
    for name, values in medians.items():
        extra = values.get("extra") or {}
        if extra:
            details = ", ".join(f"{key} {value:.1f} ms" for key, value in extra.items())
            print(f"{name}: {details}")


def _git_revision() -> str:
    try:
        completed = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return completed.stdout.strip()


def _serialisable_arguments(args: argparse.Namespace) -> dict[str, Any]:
    result = {}
    for key, value in vars(args).items():
        if isinstance(value, Path):
            result[key] = str(value)
        else:
            result[key] = value
    return result


def run(args: argparse.Namespace) -> dict[str, Any]:
    bootstrap = BootstrapTokenStore()
    token = bootstrap.issue()
    with _data_root(args) as root:
        started = time.perf_counter()
        app = create_app(data_root=root, testing=True, bootstrap_tokens=bootstrap)
        services = app.extensions["pandrator"]
        client = app.test_client()
        authenticated = client.post("/api/v1/auth/bootstrap", json={"token": token})
        headers = {
            "X-CSRF-Token": _check(authenticated, 200)["csrf_token"]
        }
        app_ms = (time.perf_counter() - started) * 1000
        bench = Bench(
            args=args,
            app=app,
            client=client,
            headers=headers,
            services=services,
        )
        bench.add_step("app", app_ms)
        try:
            if args.reuse is not None:
                _adopt_existing(bench)
            else:
                _build(bench)
            names = args.only or list(SCENARIO_FACTORIES)
            runs, medians = _run_scenarios(bench, names)
        finally:
            services["database"].dispose()
        payload = {
            "arguments": _serialisable_arguments(args),
            "git_revision": _git_revision(),
            "platform": platform.platform(),
            "python": sys.version,
            "build_steps": bench.steps,
            "runs": runs,
            "medians": medians,
        }
        return payload


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    payload = run(args)
    _print_table(payload["medians"], payload["runs"])
    if args.json is not None:
        destination = args.json.expanduser().resolve()
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
