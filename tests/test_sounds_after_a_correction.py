"""An audiobook with sounds, from narration through a correction to the export."""

from __future__ import annotations

import hashlib
import math
import shutil
import threading
import wave
from unittest.mock import patch
from uuid import uuid4

import numpy as np
import pytest
from pydub import AudioSegment
from sqlalchemy import select

from pandrator.web.db.models import Artifact, AudioTake, Job
from tests.web_test_support import place_test_sounds, placed_test_sounds

RATE = 24000
WORD_FRAME = 6000

needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None, reason="encoding an audiobook requires FFmpeg"
)


class Book:
    """Three passages, narrated by a stand-in voice through the real run."""

    def __init__(self, project) -> None:
        self.project = project
        self.database = project.database
        self.session_id = project.session_id
        self.services = project.app.extensions["pandrator"]
        self.handlers = self.services["workflow_handlers"]
        self.speak(project._start())

    def speak(self, run) -> None:
        def synthesize(*_args, **_kwargs):
            return AudioSegment.silent(duration=500, frame_rate=RATE)

        with patch.object(self.handlers.tts_providers, "synthesize", side_effect=synthesize):
            self.project._run_job(self.handlers, {"generation_run_id": run["id"]})
        with self.database.session() as session:
            session.get(Job, run["job_id"]).status = "succeeded"

    def page(self):
        response = self.project.client.get(
            f"/api/v1/sessions/{self.session_id}/generation-segments"
        )
        assert response.status_code == 200
        return response.get_json()

    def correct(self, ordinal: int, text: str) -> None:
        item = self.page()["items"][ordinal]
        response = self.project.client.patch(
            f"/api/v1/generation-segments/{item['id']}",
            json={"text": text},
            headers={**self.project.headers, "If-Match": f'"{item["revision"]}"'},
        )
        assert response.status_code == 200, response.get_json()

    def select(self, revision_id: str) -> None:
        response = self.project.client.post(
            f"/api/v1/sessions/{self.session_id}/generation-plan/select",
            json={
                "revision_id": revision_id,
                "expected_plan_revision_id": self.page()["plan_revision_id"],
            },
            headers={**self.project.headers, "Idempotency-Key": uuid4().hex},
        )
        assert response.status_code == 200, response.get_json()

    def narrate_again(self, ordinal: int) -> None:
        page = self.page()
        self.speak(
            self.project._start(
                operation="regenerate",
                segment_ids=[page["items"][ordinal]["id"]],
                speech_plan_revision_id=page["plan_revision_id"],
            )
        )

    def place_sounds(self) -> list[str]:
        """A bell after the first passage and one at the word of the second."""
        page = self.page()
        first, second = (item["id"] for item in page["items"][:2])
        path = self.services["paths"].artifacts / "bell.wav"
        with wave.open(str(path), "wb") as writer:
            writer.setnchannels(1)
            writer.setsampwidth(2)
            writer.setframerate(RATE)
            # A tone, so that a compressed copy still holds it.
            writer.writeframes(
                b"".join(
                    int(8000 * math.sin(2 * math.pi * 1000 * index / RATE)).to_bytes(
                        2, "little", signed=True
                    )
                    for index in range(RATE)
                )
            )
        bell = self.services["artifacts"].register(path, kind="audio", role="sound.original")
        with self.database.session() as session:
            take, recording = session.execute(
                select(AudioTake, Artifact)
                .join(Artifact, Artifact.id == AudioTake.artifact_id)
                .where(AudioTake.generation_segment_id == second, AudioTake.is_active.is_(True))
            ).one()
            resolution = {
                "status": "ready",
                "take_id": take.id,
                "artifact_id": recording.id,
                "take_content_hash": recording.content_hash,
                "transcript_hash": hashlib.sha256(
                    recording.metadata_json["synthesized_text"].encode("utf-8")
                ).hexdigest(),
                "take_frame": WORD_FRAME,
                "take_sample_rate": RATE,
            }
        return place_test_sounds(
            self.database,
            self.session_id,
            page["plan_revision_id"],
            [
                {"kind": "after_segment", "segment_id": first},
                {
                    "kind": "after_word",
                    "segment_id": second,
                    "quote": "Two",
                    "occurrence": 1,
                    "resolution": resolution,
                },
            ],
            artifact_id=bell.id,
        )

    def assemble(self, output_format: str = "wav"):
        self.output = {"output": {"format": output_format}}
        queued = self.services["assemblies"].create(self.session_id, run_override=self.output)
        result = self.handlers.assemble_generation_output(
            {"output_assembly_id": queued["id"]}, lambda *_args: None, threading.Event()
        )
        # The speech before any sound, whose take frames say where each
        # passage sits in the timeline the mix is measured against.
        self.speech = self.artifact(result["artifact_id"])
        return result

    def export(self) -> Artifact:
        resolved, _origins = self.services["workspace_settings"].resolve(
            self.session_id, run_override=self.output
        )
        result = self.handlers.export(
            {
                "session_id": self.session_id,
                "settings": dict(resolved["output"]),
                "resolved_settings_snapshot": resolved,
            },
            lambda *_args: None,
            threading.Event(),
        )
        return self.artifact(result["artifact_ids"][0])

    def artifact(self, artifact_id: str) -> Artifact:
        with self.database.session() as session:
            artifact = session.get(Artifact, artifact_id)
            session.expunge(artifact)
        return artifact

    def sounds_in(self, artifact: Artifact) -> dict[str, int]:
        """Where each sound starts, in frames of the audio."""
        mix = artifact.metadata_json["sound_mix"]
        return {clip["cue_id"]: clip["start_frame"] for clip in mix["frame_plan"]["clips"]}


@pytest.fixture
def book():
    from tests.test_web_generation_regeneration import GenerationRegenerationTests

    project = GenerationRegenerationTests()
    project.setUp()
    try:
        yield Book(project)
    finally:
        project.tearDown()


def _expected_places(book: Book, artifact: Artifact) -> list[int]:
    """Where the sounds belong, from the speech timeline the mix is cut into."""
    metadata = book.speech.metadata_json
    takes = metadata["takes"]
    rate = metadata["audio_timeline"]["sample_rate_hz"]
    return [
        takes[0]["end_frame"],
        takes[1]["start_frame"] + round(WORD_FRAME * rate / RATE),
    ]


def _peak(samples, start: int, count: int) -> int:
    window = samples[max(0, start) : max(0, start) + count]
    return max((abs(value) for value in window), default=0)


def test_sounds_stay_in_place_when_another_passage_is_corrected(book):
    cues = book.place_sounds()
    first, second = (item["id"] for item in book.page()["items"][:2])
    before = book.page()["plan_revision_id"]

    book.correct(2, "Three, corrected")

    assert book.page()["plan_revision_id"] != before
    assert placed_test_sounds(book.database, book.session_id, cues) == [
        ("ready", first),
        ("ready", second),
    ]
    book.narrate_again(2)
    result = book.assemble()
    assert result["sound_mix_status"] == "ready", result
    exported = book.export()
    places = book.sounds_in(exported)
    assert [places[cue] for cue in cues] == _expected_places(book, exported)
    path = book.services["paths"].managed_path(exported.relative_path)
    with wave.open(str(path), "rb") as reader:
        rate = reader.getframerate()
        reader.setpos(max(0, places[cues[0]] - rate // 2))
        # The voice of this book is silent, so what sounds after that frame is
        # the bell, and the half second before it is quiet.
        assert not np.frombuffer(reader.readframes(rate // 2), dtype="<i2").any()
        reader.setpos(places[cues[0]] + rate // 2)
        assert abs(np.frombuffer(reader.readframes(rate // 10), dtype="<i2")).max() > 2000


def test_only_the_word_in_the_corrected_passage_asks_for_a_new_place(book):
    cues = book.place_sounds()

    book.correct(1, "Two, corrected")

    first, second = (item["id"] for item in book.page()["items"][:2])
    assert placed_test_sounds(book.database, book.session_id, cues) == [
        ("ready", first),
        ("needs_placement", second),
    ]
    book.narrate_again(1)
    result = book.assemble()
    assert result["sound_mix_status"] == "not_rendered"
    with pytest.raises(ValueError) as refusal:
        book.export()
    assert (
        str(refusal.value)
        == result["sound_mix_error"]
        == (
            'The sound "Station bell" after "Two" in passage 2 ("Two, corrected") needs a '
            "place. Press Find the words in the recordings in Project sounds & music, or place it again."
        )
    )


def test_corrections_of_several_passages_at_once_keep_the_other_sounds(book):
    cues = book.place_sounds()
    # The first correction copies the plan, the second changes the copy.
    book.correct(2, "Three, corrected")
    items = book.page()["items"]
    response = book.project.client.patch(
        f"/api/v1/sessions/{book.session_id}/generation-segments",
        json={
            "updates": [
                {
                    "id": item["id"],
                    "revision": item["revision"],
                    "changes": {"text": f"{item['text']}!"},
                }
                for item in items[1:]
            ]
        },
        headers=book.project.headers,
    )
    assert response.status_code == 200, response.get_json()
    first, second = (item["id"] for item in book.page()["items"][:2])
    assert placed_test_sounds(book.database, book.session_id, cues) == [
        ("ready", first),
        ("needs_placement", second),
    ]


def test_a_removed_sound_comes_back_and_the_others_keep_their_places(book):
    cues = book.place_sounds()
    before = placed_test_sounds(book.database, book.session_id, cues)
    client, path = book.project.client, f"/api/v1/sessions/{book.session_id}/sound-plan"
    plan = client.get(path).get_json()

    def headers(**more: str) -> dict[str, str]:
        return {**book.project.headers, "Idempotency-Key": uuid4().hex, **more}

    removed = client.delete(
        f"{path}/cues/{cues[0]}", headers=headers(**{"If-Match": str(plan["revision"])})
    ).get_json()
    restored = client.post(
        f"{path}/restore",
        json={"expected_revision": removed["revision"], "source_plan_id": plan["plan_id"]},
        headers=headers(),
    )
    assert restored.status_code == 200, restored.get_json()
    assert placed_test_sounds(book.database, book.session_id, cues) == before


def test_a_word_has_its_place_again_when_the_earlier_plan_is_selected(book):
    cues = book.place_sounds()
    original = book.page()["plan_revision_id"]
    first, second = (item["id"] for item in book.page()["items"][:2])
    book.correct(1, "Two, corrected")
    corrected = book.page()["plan_revision_id"]

    book.select(original)

    placed = [("ready", first), ("ready", second)]
    assert placed_test_sounds(book.database, book.session_id, cues) == placed
    # With another recording of the passage the word has to be found again.
    book.select(corrected)
    with book.database.session() as session:
        take = session.scalars(
            select(AudioTake).where(
                AudioTake.generation_segment_id == second, AudioTake.is_active.is_(True)
            )
        ).one()
        session.get(Artifact, take.artifact_id).content_hash = "another recording"
    book.select(original)
    assert placed_test_sounds(book.database, book.session_id, cues) == [
        ("ready", first),
        ("needs_placement", second),
    ]


def test_a_word_measured_in_another_take_asks_for_a_place_after_a_split(book):
    cues = book.place_sounds()
    first, second, third = (item["id"] for item in book.page()["items"])
    book.narrate_again(1)
    book.services["generation"].revise_topology(
        book.session_id,
        book.page()["plan_revision_id"],
        {"action": "split", "segment_id": third, "cursor": 2},
    )
    assert placed_test_sounds(book.database, book.session_id, cues) == [
        ("ready", first),
        ("needs_placement", second),
    ]


def test_another_pause_after_a_passage_keeps_the_sound_at_its_word(book):
    cues = book.place_sounds()
    # After this correction two plans list the second passage.
    book.correct(2, "Three, corrected")
    item = book.page()["items"][1]
    response = book.project.client.patch(
        f"/api/v1/generation-segments/{item['id']}",
        json={"silence_after_ms": 900},
        headers={**book.project.headers, "If-Match": f'"{item["revision"]}"'},
    )
    assert response.status_code == 200, response.get_json()
    first, second = (row["id"] for row in book.page()["items"][:2])
    # A pause-only edit is written in place, so the passage keeps its ID.
    assert second == item["id"]
    assert placed_test_sounds(book.database, book.session_id, cues) == [
        ("ready", first),
        ("ready", second),
    ]
    book.narrate_again(2)
    assert book.assemble()["sound_mix_status"] == "ready"


def test_restoring_an_older_plan_still_asks_for_every_place(book):
    cues = book.place_sounds()
    original = book.page()["plan_revision_id"]
    book.correct(2, "Three, corrected")
    current = book.page()["plan_revision_id"]
    book.services["generation"].revise_topology(
        book.session_id, current, {"action": "restore", "target_revision_id": original}
    )
    statuses = [
        status for status, _segment in placed_test_sounds(book.database, book.session_id, cues)
    ]
    assert statuses == ["needs_placement", "needs_placement"]


@needs_ffmpeg
@pytest.mark.parametrize("output_format", ["wav", "m4b", "mp3", "opus"])
def test_a_compressed_audiobook_has_its_sounds_where_a_wav_has_them(book, output_format):
    cues = book.place_sounds()

    result = book.assemble(output_format)

    assert result["sound_mix_status"] == "ready", result
    exported = book.export()
    assert exported.relative_path.endswith(f".{output_format}")
    places = book.sounds_in(exported)
    expected = _expected_places(book, exported)
    assert [places[cue] for cue in cues] == expected
    path = book.services["paths"].managed_path(exported.relative_path)
    samples = AudioSegment.from_file(path).set_frame_rate(RATE).get_array_of_samples()
    # The bell sounds where the speech timeline says, in the encoded file too.
    assert _peak(samples, expected[0] + 2400, 2400) > 2000
    assert _peak(samples, expected[0] - 4800, 2400) < 500
