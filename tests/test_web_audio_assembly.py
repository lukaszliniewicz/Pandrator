import hashlib
import io
import subprocess
import tempfile
import threading
import unittest
import wave
from copy import deepcopy
from pathlib import Path
from unittest import mock

import numpy as np
from mutagen.flac import FLAC
from mutagen.id3 import ID3
from mutagen.mp4 import MP4, MP4Cover
from mutagen.oggopus import OggOpus
from PIL import Image
from pydub import AudioSegment
from pydub.generators import Sine
from sqlalchemy import select

from pandrator.logic.audio_processor import _save_metadata_and_cover
from pandrator.logic.ffprobe_answer import read_ffprobe_json
from pandrator.web.artifacts.artifacts import ArtifactService
from pandrator.web.cast import plan_blocks
from pandrator.web.db.database import Database
from pandrator.web.db.models import (
    Artifact,
    ArtifactEdge,
    AudioTake,
    Document,
    DocumentRevision,
    GenerationRun,
    GenerationSegment,
    OutputAssembly,
    Segment,
    SessionRecord,
)
from pandrator.web.exports.output_assembly import (
    OUTPUT_ASSEMBLY_ALGORITHM_VERSION,
    find_matching_output_assembly,
    output_assembly_settings_hash,
)
from pandrator.web.generation.generation_service import GenerationService
from pandrator.web.jobs.jobs import JobQueue
from pandrator.web.sessions.sessions import SessionService
from pandrator.web.settings.settings_policy import RevisionConflict, stable_hash
from pandrator.web.settings.workspace_settings import WorkspaceSettingsService
from pandrator.web.workflow.workflow_handlers import WorkflowHandlers
from tests.web_test_support import assemblies_of, prepare_web_test_data_root


def _encode_audio(audio, destination: Path, output_format: str, bitrate: str = "128k") -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    codecs = {"wav": "pcm_s16le", "mp3": "libmp3lame", "m4b": "aac", "opus": "libopus"}
    ffmpeg_format = "mp4" if output_format == "m4b" else output_format
    options = {"format": ffmpeg_format}
    if output_format in codecs:
        options["codec"] = codecs[output_format]
    if output_format in {"mp3", "m4b", "opus"}:
        options["bitrate"] = bitrate
    audio.export(destination, **options).close()


class AudioCompositionTests(unittest.TestCase):
    def test_mp3_cover_accepts_palette_grey_and_rgb_modes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            covers = {
                "rgb": Image.new("RGB", (32, 32), color=(92, 52, 35)),
                "rgba": Image.new("RGBA", (32, 32), color=(92, 52, 35, 128)),
                "palette": Image.new("P", (32, 32), color=1),
                "grey_alpha": Image.new("LA", (32, 32), color=(120, 0)),
                "grey16": Image.new("I;16", (32, 32), color=30000),
            }
            for name, image in covers.items():
                with self.subTest(mode=image.mode):
                    cover = root / f"{name}.png"
                    image.save(cover)
                    destination = root / f"{name}.mp3"
                    _encode_audio(
                        Sine(440).to_audio_segment(duration=120),
                        destination,
                        "mp3",
                        "128k",
                    )
                    self.assertTrue(
                        _save_metadata_and_cover(
                            str(destination),
                            "mp3",
                            {"title": "Cover test"},
                            str(cover),
                            raise_on_error=True,
                        )
                    )
                    pictures = ID3(destination).getall("APIC")
                    self.assertEqual(1, len(pictures))
                    with Image.open(io.BytesIO(pictures[0].data)) as embedded:
                        embedded.load()
                        self.assertEqual("JPEG", embedded.format)

    def test_the_transparent_grey_of_a_16_bit_cover_becomes_white(self):
        from pandrator.logic.audio_processor import _optimize_image

        with tempfile.TemporaryDirectory() as directory:
            cover = Path(directory) / "grey16.png"
            for transparency, expected in ((32768, 255), (None, 128)):
                options = {} if transparency is None else {"transparency": transparency}
                Image.new("I;16", (8, 8), color=32768).save(cover, **options)
                with Image.open(io.BytesIO(_optimize_image(str(cover)))) as embedded:
                    pixel = embedded.convert("RGB").getpixel((4, 4))
                self.assertLess(max(abs(part - expected) for part in pixel), 4)

    def test_transparent_cover_is_placed_on_white(self):
        from pandrator.logic.audio_processor import _optimize_image

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for mode, colour in (("RGBA", (0, 0, 0, 0)), ("LA", (0, 0))):
                with self.subTest(mode=mode):
                    cover = root / f"{mode}.png"
                    Image.new(mode, (8, 8), color=colour).save(cover)
                    with Image.open(io.BytesIO(_optimize_image(str(cover)))) as embedded:
                        embedded.load()
                        red, green, blue = embedded.getpixel((4, 4))[:3]
                        self.assertGreater(min(red, green, blue), 235)

    def test_a_sixteen_bit_cover_keeps_its_greys(self):
        from pandrator.logic.audio_processor import _optimize_image

        with tempfile.TemporaryDirectory() as directory:
            cover = Path(directory) / "grey16.png"
            Image.new("I;16", (8, 8), color=32768).save(cover)
            with Image.open(io.BytesIO(_optimize_image(str(cover)))) as embedded:
                self.assertAlmostEqual(128, embedded.convert("L").getpixel((4, 4)), delta=2)

    def test_supported_tagged_containers_receive_metadata_and_cover(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cover = root / "cover.png"
            Image.new("RGB", (64, 64), color=(92, 52, 35)).save(cover)
            metadata = {
                "title": "Container title",
                "artist": "Narrator",
                "album": "Container album",
                "genre": "Audiobook",
                "language": "en",
            }
            for output_format, reader in (
                ("m4b", MP4),
                ("opus", OggOpus),
                ("flac", FLAC),
            ):
                with self.subTest(output_format=output_format):
                    destination = root / f"tagged.{output_format}"
                    _encode_audio(
                        Sine(440).to_audio_segment(duration=120),
                        destination,
                        output_format,
                        "128k",
                    )
                    self.assertTrue(
                        _save_metadata_and_cover(
                            str(destination),
                            output_format,
                            metadata,
                            str(cover),
                            raise_on_error=True,
                        )
                    )
                    tags = reader(destination)
                    if output_format == "m4b":
                        self.assertEqual(["Container title"], tags["\xa9nam"])
                        self.assertTrue(tags["covr"])
                    else:
                        self.assertEqual(["Container title"], tags["title"])
                        if output_format == "opus":
                            self.assertTrue(tags["metadata_block_picture"])
                        else:
                            self.assertTrue(tags.pictures)

    def test_m4b_cover_format_tracks_decoded_content_without_changing_sources(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)

            jpeg_buffer = io.BytesIO()
            Image.new("RGB", (3, 2), color=(92, 52, 35)).save(jpeg_buffer, format="JPEG")
            jpeg_bytes = jpeg_buffer.getvalue()

            png_buffer = io.BytesIO()
            Image.new("RGBA", (3, 2), color=(11, 72, 134, 201)).save(png_buffer, format="PNG")
            png_bytes = png_buffer.getvalue()

            webp_image = Image.new("RGBA", (3, 2))
            webp_image.putdata(
                [
                    (255, 0, 0, 0),
                    (0, 255, 0, 64),
                    (0, 0, 255, 128),
                    (255, 255, 0, 192),
                    (0, 255, 255, 255),
                    (20, 30, 40, 17),
                ]
            )
            webp_buffer = io.BytesIO()
            webp_image.save(webp_buffer, format="WEBP", lossless=True)
            webp_bytes = webp_buffer.getvalue()

            covers = (
                ("genuine.jpg", jpeg_bytes, MP4Cover.FORMAT_JPEG, jpeg_bytes),
                ("genuine.png", png_bytes, MP4Cover.FORMAT_PNG, png_bytes),
                ("png-content.jpg", png_bytes, MP4Cover.FORMAT_PNG, png_bytes),
                ("jpeg-content.png", jpeg_bytes, MP4Cover.FORMAT_JPEG, jpeg_bytes),
                ("transparent.webp", webp_bytes, MP4Cover.FORMAT_PNG, None),
            )

            for filename, source_bytes, expected_marker, expected_embedded_bytes in covers:
                with self.subTest(filename=filename):
                    source = root / filename
                    source.write_bytes(source_bytes)
                    original_hash = hashlib.sha256(source_bytes).hexdigest()
                    destination = root / f"{Path(filename).stem}.m4b"
                    _encode_audio(
                        Sine(440).to_audio_segment(duration=120),
                        destination,
                        "m4b",
                        "128k",
                    )

                    self.assertTrue(
                        _save_metadata_and_cover(
                            str(destination), "m4b", {}, str(source), raise_on_error=True
                        )
                    )

                    embedded = MP4(destination)["covr"][0]
                    self.assertEqual(expected_marker, embedded.imageformat)
                    with Image.open(io.BytesIO(embedded)) as embedded_image:
                        embedded_format = embedded_image.format
                        embedded_image.load()
                        self.assertEqual(
                            MP4Cover.FORMAT_JPEG
                            if embedded_format == "JPEG"
                            else MP4Cover.FORMAT_PNG,
                            embedded.imageformat,
                        )
                        if expected_embedded_bytes is not None:
                            self.assertEqual(expected_embedded_bytes, bytes(embedded))

                    if filename == "transparent.webp":
                        with Image.open(io.BytesIO(webp_bytes)) as original_webp:
                            original_webp.load()
                            with Image.open(io.BytesIO(embedded)) as embedded_png:
                                embedded_png.load()
                                self.assertEqual(original_webp.size, embedded_png.size)
                                self.assertEqual("PNG", embedded_png.format)
                                self.assertEqual(
                                    original_webp.convert("RGBA").tobytes(),
                                    embedded_png.convert("RGBA").tobytes(),
                                )
                                self.assertEqual(
                                    original_webp.convert("RGBA").getchannel("A").tobytes(),
                                    embedded_png.convert("RGBA").getchannel("A").tobytes(),
                                )

                    self.assertEqual(
                        original_hash,
                        hashlib.sha256(source.read_bytes()).hexdigest(),
                    )


class DurableOutputAssemblyTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.paths = prepare_web_test_data_root(self.temporary.name)
        self.database = Database(self.paths.database)
        self.jobs = JobQueue(self.database)
        self.settings = WorkspaceSettingsService(self.database)
        self.generation = GenerationService(self.database, self.jobs, self.settings)
        self.record = SessionService(self.database).create("Assembly", workflow_kind="audiobook")
        self.session_dir = self.paths.sessions / self.record.storage_key
        self.session_dir.mkdir(parents=True)

    def tearDown(self):
        self.database.dispose()
        self.temporary.cleanup()

    def test_generation_plan_copies_turn_ids_into_block_provenance(self):
        plan = self.generation.create_plan(
            self.record.id,
            source_revision_id=None,
            segments=[
                {"text": "Top-level turn.", "turn_id": "turn-a"},
                {
                    "text": "Passage metadata turn.",
                    "logical_passage": {"turn_id": "turn-b"},
                },
            ],
        )

        with self.database.session() as session:
            rows = list(
                session.scalars(
                    select(GenerationSegment)
                    .where(GenerationSegment.plan_revision_id == plan["active_revision_id"])
                    .order_by(GenerationSegment.ordinal)
                ).all()
            )

        self.assertEqual(
            [row.speech_block_provenance_json.get("turn_id") for row in rows],
            ["turn-a", "turn-b"],
        )

    def test_continuation_markup_removes_stored_pause_in_real_wav(self):
        ids = self._plan_with_takes()
        with self.database.session() as session:
            row = plan_blocks.block_by_id(session, ids[0])
            row.speech_plan_json = {
                "speech_xml": f'<segment id="{row.id}" boundary_after="continuation">{row.text}</segment>'
            }
            row.silence_after_ms = 700
        # The first block is a chapter marker; this test is about the markup, not the title pause.
        queued = assemblies_of(self.generation).create(
            self.record.id,
            run_override={"output": {"format": "wav"}, "audio": {"chapter_title_silence_ms": 0}},
        )
        result = WorkflowHandlers(self.database, self.paths).assemble_generation_output(
            {"output_assembly_id": queued["id"]},
            lambda *_args: None,
            threading.Event(),
        )
        _artifact, output_path = ArtifactService(self.database, self.paths).resolve(
            result["artifact_id"]
        )
        self.assertEqual(240, len(AudioSegment.from_file(output_path)))

    def test_inline_export_assembly_uses_run_frozen_boundary(self):
        from pandrator.web.plans.speech_boundaries import freeze_boundaries

        ids = self._plan_with_takes()
        with self.database.session() as session:
            row = plan_blocks.block_by_id(session, ids[0])
            row.speech_plan_json = {
                "speech_xml": f'<segment id="{row.id}" boundary_after="continuation">{row.text}</segment>'
            }
            snapshot = {}
            freeze_boundaries(session, row.plan_revision_id, snapshot)
            run = GenerationRun(
                session_id=self.record.id,
                plan_revision_id=row.plan_revision_id,
                sequence_number=1,
                status="completed",
                settings_snapshot_json=snapshot,
            )
            session.add(run)
            session.flush()
            run_id = run.id
            row.silence_after_ms = 700
            # The boundary the run froze is kept; the block's markup is not read again.
            row.speech_plan_json = {
                "speech_xml": f'<segment id="{row.id}" boundary_after="paragraph">{row.text}</segment>'
            }
            for take in session.scalars(select(AudioTake)):
                take.generation_run_id = run_id
        # The first block is a chapter marker; this test is about the boundary, not the title pause.
        prepared = assemblies_of(self.generation).prepare(
            self.record.id,
            run_override={"output": {"format": "wav"}, "audio": {"chapter_title_silence_ms": 0}},
        )
        artifact_id = WorkflowHandlers(
            self.database, self.paths
        )._ensure_export_generation_assembly(
            session_id=self.record.id,
            generation_run_id=run_id,
            resolved_settings_snapshot=prepared["snapshot"],
            progress=lambda *_args: None,
            cancel_event=threading.Event(),
        )
        _artifact, output_path = ArtifactService(self.database, self.paths).resolve(artifact_id)
        self.assertEqual(240, len(AudioSegment.from_file(output_path)))

    def _plan_with_takes(self, frame_counts=None, segments=None, samples=None):
        plan = self.generation.create_plan(
            self.record.id,
            source_revision_id=None,
            segments=segments
            or [
                {
                    "text": "First",
                    "node_kind": "chapter_marker",
                    "silence_after_ms": 180,
                },
                {"text": "Second", "silence_after_ms": 900},
            ],
        )
        artifacts = ArtifactService(self.database, self.paths)
        with self.database.session() as session:
            segments = list(
                session.scalars(
                    select(GenerationSegment)
                    .where(GenerationSegment.plan_revision_id == plan["active_revision_id"])
                    .order_by(GenerationSegment.ordinal)
                ).all()
            )
            segment_ids = [segment.id for segment in segments]
        for index, (segment_id, duration) in enumerate(
            zip(segment_ids, (100, 140, 120, 80), strict=False)
        ):
            path = self.session_dir / f"take-{index}.wav"
            if samples is not None:
                duration = len(samples[index])
                samples[index].export(path, format="wav").close()
            elif frame_counts is None:
                Sine(440 + index * 110).to_audio_segment(duration=duration).export(
                    path, format="wav"
                ).close()
            else:
                with wave.open(str(path), "wb") as writer:
                    writer.setframerate(44100)
                    writer.setnchannels(1)
                    writer.setsampwidth(2)
                    writer.writeframes(b"\x01\x00" * frame_counts[index])
            artifact = artifacts.register(
                path, kind="audio", role="generation_take", session_id=self.record.id
            )
            with self.database.session() as session:
                segment = plan_blocks.block_by_id(session, segment_id)
                segment.status = "completed"
                session.add(
                    AudioTake(
                        generation_segment_id=segment_id,
                        artifact_id=artifact.id,
                        kind="tts",
                        status="completed",
                        duration_ms=duration,
                        is_active=True,
                    )
                )
        return segment_ids

    def _assemble_wav(self, audio=None):
        queued = assemblies_of(self.generation).create(
            self.record.id,
            run_override={"output": {"format": "wav"}, **({"audio": audio} if audio else {})},
        )
        result = WorkflowHandlers(self.database, self.paths).assemble_generation_output(
            {"output_assembly_id": queued["id"]},
            lambda *_args: None,
            threading.Event(),
        )
        artifact, path = ArtifactService(self.database, self.paths).resolve(result["artifact_id"])
        return artifact.metadata_json["takes"], len(AudioSegment.from_file(path))

    def test_the_file_is_named_as_the_project_was_when_it_was_queued(self):
        self._plan_with_takes()
        queued = assemblies_of(self.generation).create(
            self.record.id, run_override={"output": {"format": "wav"}}
        )
        with self.database.session() as session:
            session.get(SessionRecord, self.record.id).name = "Renamed"
        with mock.patch("pandrator.logic.audio_processor._save_metadata_and_cover") as save:
            WorkflowHandlers(self.database, self.paths).assemble_generation_output(
                {"output_assembly_id": queued["id"]},
                lambda *_args: None,
                threading.Event(),
            )
        self.assertEqual("Assembly", save.call_args.args[2]["title"])

    def test_assembly_applies_chapter_pauses_at_a_marker_and_keeps_other_pauses(self):
        self._plan_with_takes(
            segments=[
                {"text": "Opening line."},
                {"text": "End of the chapter.", "paragraph": "yes"},
                {"text": "Chapter One", "node_kind": "chapter_marker", "paragraph": "yes"},
                {"text": "It began."},
            ]
        )
        # Defaults: 3000 ms before the heading, 1750 ms after the spoken title.
        manifest, length = self._assemble_wav()
        self.assertEqual([250, 3000, 1750, 0], [item["silence_after_ms"] for item in manifest])
        self.assertEqual(100 + 250 + 140 + 3000 + 120 + 1750 + 80, length)
        # The settings change the next assembly's pauses; a longer regular pause still wins.
        manifest, _length = self._assemble_wav(
            {"chapter_silence_ms": 4000, "chapter_title_silence_ms": 500}
        )
        self.assertEqual([250, 4000, 700, 0], [item["silence_after_ms"] for item in manifest])

    def test_marker_as_the_last_assembled_block_gets_no_trailing_pause(self):
        self._plan_with_takes(
            segments=[
                {"text": "End of the book.", "paragraph": "yes"},
                {"text": "Epilogue", "node_kind": "chapter_marker", "paragraph": "yes"},
            ]
        )
        manifest, length = self._assemble_wav()
        self.assertEqual([3000, 0], [item["silence_after_ms"] for item in manifest])
        self.assertEqual(100 + 3000 + 140, length)

    def test_reassembly_changes_internal_pauses_without_changing_raw_takes(self):
        ids = self._plan_with_takes()
        hashes = {}
        with self.database.session() as session:
            for take in session.scalars(select(AudioTake)):
                artifact = session.get(Artifact, take.artifact_id)
                path = self.paths.managed_path(artifact.relative_path)
                hashes[path] = hashlib.sha256(path.read_bytes()).hexdigest()
                with wave.open(str(path)) as reader:
                    frames, rate = reader.getnframes(), reader.getframerate()
                artifact.metadata_json = {
                    "render_parts": [
                        {
                            "start_frame": 0,
                            "end_frame": frames // 2,
                            "sample_rate_hz": rate,
                            "silence_before_ms": 0,
                            "silence_policy": "assembly-v1",
                        },
                        {
                            "start_frame": frames // 2,
                            "end_frame": frames,
                            "sample_rate_hz": rate,
                            "silence_before_ms": 100,
                            "silence_policy": "assembly-v1",
                        },
                    ]
                }
        for pause in (100, 300):
            queued = assemblies_of(self.generation).create(
                self.record.id,
                run_override={
                    "audio": {"in_segment_voice_change_silence_ms": pause},
                    "output": {"format": "wav"},
                },
            )
            result = WorkflowHandlers(self.database, self.paths).assemble_generation_output(
                {"output_assembly_id": queued["id"]},
                lambda *_: None,
                threading.Event(),
            )
            artifact, path = ArtifactService(self.database, self.paths).resolve(
                result["artifact_id"]
            )
            self.assertEqual(420 + pause * 2, len(AudioSegment.from_file(path)))
            self.assertEqual(ids, [row["segment_id"] for row in artifact.metadata_json["takes"]])
            self.assertEqual(
                [pause, pause],
                [
                    row["internal_silences"][0]["duration_ms"]
                    for row in artifact.metadata_json["takes"]
                ],
            )
        for path, expected in hashes.items():
            self.assertEqual(expected, hashlib.sha256(path.read_bytes()).hexdigest())

    def test_sequential_manifest_frames_follow_actual_selected_take_order(self):
        segment_ids = self._plan_with_takes(frame_counts=(51, 109))
        queued = assemblies_of(self.generation).create(
            self.record.id, run_override={"output": {"format": "wav"}}
        )
        with self.database.session() as session:
            assembly = session.get(OutputAssembly, queued["id"])
            settings_hash = assembly.settings_hash
            resolved = deepcopy(assembly.settings_json["resolved"])
            take_ids = [
                session.scalar(
                    select(AudioTake.id).where(AudioTake.generation_segment_id == segment_id)
                )
                for segment_id in segment_ids
            ]
        result = WorkflowHandlers(self.database, self.paths).assemble_generation_output(
            {"output_assembly_id": queued["id"]},
            lambda *_args: None,
            threading.Event(),
        )
        artifact, path = ArtifactService(self.database, self.paths).resolve(result["artifact_id"])
        gap_frames = 44100 * 180 // 1000
        timeline = {"version": 1, "sample_rate_hz": 44100, "total_frames": 51 + gap_frames + 109}
        manifest = artifact.metadata_json["takes"]
        self.assertEqual(segment_ids, [item["segment_id"] for item in manifest])
        self.assertEqual(take_ids, [item["take_id"] for item in manifest])
        self.assertEqual([0, 51 + gap_frames], [item["start_frame"] for item in manifest])
        self.assertEqual([51, timeline["total_frames"]], [item["end_frame"] for item in manifest])
        self.assertEqual(timeline, artifact.metadata_json["audio_timeline"])
        with wave.open(str(path), "rb") as reader:
            self.assertEqual(timeline["total_frames"], reader.getnframes())
        with self.database.session() as session:
            assembly = session.get(OutputAssembly, queued["id"])
            self.assertEqual(manifest, assembly.settings_json["takes"])
            self.assertEqual(timeline, assembly.settings_json["audio_timeline"])
            self.assertEqual(settings_hash, assembly.settings_hash)
            self.assertEqual(resolved, assembly.settings_json["resolved"])
        legacy_manifest = [
            {key: value for key, value in item.items() if key not in {"start_frame", "end_frame"}}
            for item in manifest
        ]
        self.assertEqual(
            stable_hash(
                {"audio": resolved["audio"], "output": resolved["output"], "takes": legacy_manifest}
            ),
            artifact.settings_hash,
        )

    def test_export_variant_assembles_completed_run_inline_before_export(self):
        self._plan_with_takes()
        with self.database.session() as session:
            segment = session.scalar(select(GenerationSegment).order_by(GenerationSegment.ordinal))
            run = GenerationRun(
                session_id=self.record.id,
                plan_revision_id=segment.plan_revision_id,
                sequence_number=1,
                status="completed",
            )
            session.add(run)
            session.flush()
            run_id = run.id
            for take in session.scalars(select(AudioTake)).all():
                take.generation_run_id = run_id

        snapshot, _settings_hash = self.settings.resolve(
            self.record.id,
            sections=["audio", "output"],
        )
        output_settings = {
            **dict(snapshot.get("output") or {}),
            "generation_run_id": run_id,
            "format": "wav",
        }
        resolved_snapshot = {
            "audio": dict(snapshot.get("audio") or {}),
            "output": output_settings,
        }
        result = WorkflowHandlers(self.database, self.paths).export_variant(
            {
                "session_id": self.record.id,
                "settings": output_settings,
                "resolved_settings_snapshot": resolved_snapshot,
            },
            lambda *_args: None,
            threading.Event(),
        )

        self.assertEqual(1, len(result["artifact_ids"]))
        with self.database.session() as session:
            assembly = session.scalar(
                select(OutputAssembly).where(
                    OutputAssembly.session_id == self.record.id,
                    OutputAssembly.generation_run_id == run_id,
                )
            )
            self.assertIsNotNone(assembly)
            self.assertEqual("completed", assembly.status)
            self.assertIsNone(assembly.job_id)
            exported = session.get(Artifact, result["artifact_ids"][0])
            self.assertEqual("export", exported.role)

    def _legacy_completed_run_assembly(self, *, stamped: bool = True, samples=None):
        self._plan_with_takes(samples=samples)
        with self.database.session() as session:
            segment = session.scalar(select(GenerationSegment).order_by(GenerationSegment.ordinal))
            run = GenerationRun(
                session_id=self.record.id,
                plan_revision_id=segment.plan_revision_id,
                sequence_number=1,
                status="completed",
            )
            session.add(run)
            session.flush()
            run_id = run.id
            for take in session.scalars(select(AudioTake)).all():
                take.generation_run_id = run_id

        legacy_snapshot, legacy_hash = self.settings.resolve(self.record.id)
        # The stored resolve for a current algorithm carries its version; a
        # pre-0.15 row (stamped=False) has none and must not be reused.
        stored_snapshot = dict(legacy_snapshot)
        if stamped:
            stored_snapshot["assembly_algorithm"] = OUTPUT_ASSEMBLY_ALGORITHM_VERSION
        with self.database.session() as session:
            from pandrator.web.plans.speech_boundaries import resolve_run_boundaries

            run = session.get(GenerationRun, run_id)
            stored_snapshot["speech_boundaries"] = resolve_run_boundaries(
                session,
                run.plan_revision_id,
                run.settings_snapshot_json or {},
                legacy_snapshot.get("audio") or {},
                run_id=run_id,
            )
            assembly = OutputAssembly(
                session_id=self.record.id,
                generation_run_id=run_id,
                status="queued",
                settings_json={
                    "resolved": stored_snapshot,
                    "plan_revision_id": run.plan_revision_id,
                },
                settings_hash=legacy_hash,
            )
            session.add(assembly)
            session.flush()
            assembly_id = assembly.id
        WorkflowHandlers(self.database, self.paths).assemble_generation_output(
            {"output_assembly_id": assembly_id},
            lambda *_args: None,
            threading.Event(),
        )
        return run_id, legacy_snapshot, legacy_hash, assembly_id

    def test_legacy_run_without_snapshot_reuses_only_unambiguous_assembly(self):
        run_id, legacy_snapshot, _legacy_hash, assembly_id = self._legacy_completed_run_assembly()
        result = WorkflowHandlers(self.database, self.paths).export(
            {
                "session_id": self.record.id,
                "settings": {
                    **dict(legacy_snapshot["output"]),
                    "generation_run_id": run_id,
                },
            },
            lambda *_args: None,
            threading.Event(),
        )

        with self.database.session() as session:
            assembly = session.get(OutputAssembly, assembly_id)
            exported = session.get(Artifact, result["artifact_ids"][0])
            edge = session.scalar(
                select(ArtifactEdge).where(
                    ArtifactEdge.child_artifact_id == exported.id,
                    ArtifactEdge.parent_artifact_id == assembly.artifact_id,
                )
            )
        self.assertIsNotNone(edge)

    def test_legacy_run_without_snapshot_rejects_ambiguous_assemblies(self):
        run_id, legacy_snapshot, _legacy_hash, assembly_id = self._legacy_completed_run_assembly()
        with self.database.session() as session:
            assembly = session.get(OutputAssembly, assembly_id)
            session.add(
                OutputAssembly(
                    session_id=self.record.id,
                    generation_run_id=run_id,
                    status="completed",
                    artifact_id=assembly.artifact_id,
                    settings_json=deepcopy(assembly.settings_json or {}),
                    settings_hash=assembly.settings_hash,
                )
            )

        with self.assertRaisesRegex(
            ValueError,
            "Multiple assemblies are available for the selected audio version",
        ):
            WorkflowHandlers(self.database, self.paths).export(
                {
                    "session_id": self.record.id,
                    "settings": {
                        **dict(legacy_snapshot["output"]),
                        "generation_run_id": run_id,
                    },
                },
                lambda *_args: None,
                threading.Event(),
            )

    def test_direct_export_reuses_legacy_full_snapshot_assembly(self):
        run_id, legacy_snapshot, legacy_hash, assembly_id = self._legacy_completed_run_assembly()
        with self.database.session() as session:
            assembly = session.get(OutputAssembly, assembly_id)
            self.assertEqual(legacy_hash, assembly.settings_hash)
            self.assertEqual(stable_hash(legacy_snapshot), assembly.settings_hash)
            self.assertNotEqual(
                output_assembly_settings_hash(legacy_snapshot),
                assembly.settings_hash,
            )
            assembly_artifact_id = assembly.artifact_id

        result = WorkflowHandlers(self.database, self.paths).export(
            {
                "session_id": self.record.id,
                "settings": {
                    **dict(legacy_snapshot["output"]),
                    "generation_run_id": run_id,
                },
                "resolved_settings_snapshot": legacy_snapshot,
            },
            lambda *_args: None,
            threading.Event(),
        )

        with self.database.session() as session:
            assemblies = list(
                session.scalars(
                    select(OutputAssembly).where(
                        OutputAssembly.session_id == self.record.id,
                        OutputAssembly.generation_run_id == run_id,
                    )
                ).all()
            )
            exported = session.get(Artifact, result["artifact_ids"][0])
            edge = session.scalar(
                select(ArtifactEdge).where(
                    ArtifactEdge.child_artifact_id == exported.id,
                    ArtifactEdge.parent_artifact_id == assembly_artifact_id,
                )
            )
        self.assertEqual([assembly_id], [assembly.id for assembly in assemblies])
        self.assertIsNotNone(edge)

    def test_breath_removal_only_reuses_assemblies_with_the_same_effective_setting(self):
        key = "trailing_breath_removal_enabled"
        run_id, snapshot, _, assembly_id = self._legacy_completed_run_assembly()
        self.assertIs(snapshot["audio"].pop(key), False)
        legacy_hash = output_assembly_settings_hash(snapshot, session_name=self.record.name)
        with self.database.session() as session:
            for enabled in (True, False):
                snapshot["audio"][key] = enabled
                matched, _, digest = find_matching_output_assembly(
                    session,
                    session_id=self.record.id,
                    run=session.get(GenerationRun, run_id),
                    resolved_settings_snapshot=snapshot,
                )
                if enabled:
                    self.assertNotEqual(legacy_hash, digest)
                    self.assertIsNone(matched)
                else:
                    self.assertEqual(legacy_hash, digest)
                    self.assertEqual(assembly_id, matched.id)

        # Reassemble the already completed run using the current session toggle.
        for revision, enabled in enumerate((True, False)):
            self.settings.update(self.record.id, "audio", revision, {key: enabled})
            queued = assemblies_of(self.generation).create(
                self.record.id, generation_run_id=run_id, run_override={"output": {"format": "wav"}}
            )
            result = WorkflowHandlers(self.database, self.paths).assemble_generation_output(
                {"output_assembly_id": queued["id"]}, lambda *_: None, threading.Event()
            )
            artifact, _ = ArtifactService(self.database, self.paths).resolve(result["artifact_id"])
            if enabled:
                summary = artifact.metadata_json["trailing_breath_removal"]
                self.assertEqual(2, summary["eligible_count"])
                self.assertEqual(0, summary["removed_count"])  # Short pure tones.
            else:
                self.assertNotIn("trailing_breath_removal", artifact.metadata_json)
            with self.database.session() as session:
                takes = session.scalars(select(AudioTake)).all()
                self.assertEqual(2, len(takes))
                self.assertCountEqual(
                    [take.id for take in takes],
                    [item["take_id"] for item in artifact.metadata_json["takes"]],
                )

    def test_directed_events_follow_converted_and_cloned_audio_but_not_regeneration(self):
        from pandrator.web.exports.workflow_output_assembly import _directed_segments

        self._legacy_completed_run_assembly()
        with self.database.session() as session:
            source, target = session.scalars(select(AudioTake).limit(2)).all()
            run = session.get(GenerationRun, source.generation_run_id)
            run.settings_snapshot_json = {
                "performance_snapshot": {
                    "annotations": {
                        source.generation_segment_id: {
                            "annotation": {"events": [{"kind": "sigh"}]}
                        },
                    }
                }
            }
            conversion = GenerationRun(
                session_id=self.record.id,
                plan_revision_id=run.plan_revision_id,
                sequence_number=2,
                status="completed",
                settings_snapshot_json={},
            )
            session.add(conversion)
            session.flush()
            converted = AudioTake(
                generation_segment_id=source.generation_segment_id,
                generation_run_id=conversion.id,
                parent_take_id=source.id,
                kind="rvc",
                artifact_id=target.artifact_id,
            )
            session.add(converted)
            session.flush()
            target.parent_take_id = converted.id
            target.generation_run_id = None
            session.flush()
            segment = plan_blocks.block_by_id(session, target.generation_segment_id)
            selected = [(segment, target, session.get(Artifact, target.artifact_id))]
            self.assertEqual(
                {segment.id}, _directed_segments(session, self.record.id, conversion, selected)
            )
            # Fresh TTS keeps the previous active take for history only.
            converted.kind = "tts"
            session.flush()
            self.assertEqual(
                set(), _directed_segments(session, self.record.id, conversion, selected)
            )

    def test_directed_events_come_from_the_run_that_spoke_the_take(self):
        from pandrator.web.exports.workflow_output_assembly import _directed_segments

        self._legacy_completed_run_assembly()
        with self.database.session() as session:
            source, target = session.scalars(select(AudioTake).limit(2)).all()
            run = session.get(GenerationRun, source.generation_run_id)
            run.settings_snapshot_json = {}
            # A partial regenerate wrote its take into the run it repaired,
            # and only its own snapshot holds the authored inhale.
            repair = GenerationRun(
                session_id=self.record.id,
                plan_revision_id=run.plan_revision_id,
                sequence_number=2,
                status="completed",
                settings_snapshot_json={
                    "performance_snapshot": {
                        "annotations": {
                            source.generation_segment_id: {
                                "annotation": {"events": [{"kind": "inhale"}]}
                            },
                        }
                    }
                },
            )
            session.add(repair)
            session.flush()
            source_artifact = session.get(Artifact, source.artifact_id)
            source_artifact.metadata_json = {
                **(source_artifact.metadata_json or {}),
                "generation_task_run_id": repair.id,
            }
            target.parent_take_id = source.id
            target.kind = "rvc"
            target.generation_run_id = None
            session.flush()
            source_segment = plan_blocks.block_by_id(session, source.generation_segment_id)
            target_segment = plan_blocks.block_by_id(session, target.generation_segment_id)
            spoken = [(source_segment, source, source_artifact)]
            converted = [(target_segment, target, session.get(Artifact, target.artifact_id))]
            self.assertEqual(
                {source_segment.id}, _directed_segments(session, self.record.id, None, spoken)
            )
            self.assertEqual(
                {target_segment.id}, _directed_segments(session, self.record.id, None, converted)
            )
            # The repaired run's annotations do not speak for the new take.
            run.settings_snapshot_json, repair.settings_snapshot_json = (
                repair.settings_snapshot_json,
                {},
            )
            session.flush()
            self.assertEqual(set(), _directed_segments(session, self.record.id, None, spoken))
            self.assertEqual(set(), _directed_segments(session, self.record.id, None, converted))

    def test_directed_events_survive_a_copied_take(self):
        """A copied take keeps its authored events without the run that spoke it."""

        from pandrator.web.cast.recorded_speech_contracts import (
            PROVENANCE_KEY,
            project_recorded_snapshot,
        )
        from tests.test_project_audio_copy import TEXT, source_snapshot

        self._plan_with_takes()
        with self.database.session() as session:
            segment = session.scalars(
                select(GenerationSegment).order_by(GenerationSegment.ordinal)
            ).all()[1]
            segment.text = segment.optimized_text = TEXT
            take = session.scalar(
                select(AudioTake).where(AudioTake.generation_segment_id == segment.id)
            )
            take.generation_run_id = None
            source = source_snapshot(segment_id=segment.id)
            entry = source["generation_control_snapshot"]["segments"][segment.id]
            entry["speech_xml"] = entry["speech_xml"].replace(
                f'<segment id="{segment.id}">',
                f'<segment id="{segment.id}"><event kind="sigh"/>',
                1,
            )
            snapshot = project_recorded_snapshot(
                source,
                entry_id=segment.id,
                segment_id=segment.id,
                revision_id=segment.plan_revision_id,
                text=TEXT,
            )
            artifact = session.get(Artifact, take.artifact_id)
            artifact.metadata_json = {
                **(artifact.metadata_json or {}),
                PROVENANCE_KEY: {"version": 1, "segments": {segment.id: snapshot}},
            }
        queued = assemblies_of(self.generation).create(
            self.record.id,
            run_override={
                "audio": {"trailing_breath_removal_enabled": True},
                "output": {"format": "wav"},
            },
        )
        result = WorkflowHandlers(self.database, self.paths).assemble_generation_output(
            {"output_assembly_id": queued["id"]},
            lambda *_: None,
            threading.Event(),
        )
        artifact, _path = ArtifactService(self.database, self.paths).resolve(result["artifact_id"])
        # The copied take is directed, so only the other segment is inspected.
        self.assertEqual(1, artifact.metadata_json["trailing_breath_removal"]["eligible_count"])

    def test_completed_run_breath_removal_mutes_only_the_reported_range(self):
        self._check_completed_run_breath_removal(24000, eligible=True)

    def test_completed_run_breath_removal_skips_low_sample_rates(self):
        self._check_completed_run_breath_removal(8000, eligible=False)

    def _check_completed_run_breath_removal(self, rate, *, eligible):
        t = np.arange(rate // 2) / rate
        voice = 6000 * np.sin(2 * np.pi * 180 * t)
        pause = np.zeros(rate // 4)
        noise = np.random.default_rng(73).normal(size=t.size)
        breath = np.convolve(noise, [75, 120, 75], mode="same") * np.sin(2 * np.pi * t) ** 2
        tail = np.concatenate([voice, pause, breath, pause]).astype("<i2")
        first = Sine(440, sample_rate=rate).to_audio_segment(duration=100)
        second = AudioSegment(tail.tobytes(), sample_width=2, frame_rate=rate, channels=1)
        run_id, *_ = self._legacy_completed_run_assembly(samples=[first, second])
        originals = {path: path.read_bytes() for path in self.session_dir.glob("take-*.wav")}
        self.assertEqual(2, len(originals))
        expected = np.concatenate(
            [
                np.frombuffer(first.raw_data, "<i2"),
                np.zeros(rate * 180 // 1000, "<i2"),
                tail,
            ]
        )
        offset = expected.size - tail.size
        center = offset + rate
        key = "trailing_breath_removal"
        for revision, enabled in enumerate((True, False)):
            self.settings.update(
                self.record.id,
                "audio",
                revision,
                {
                    "trailing_breath_removal_enabled": enabled,
                    "fade_enabled": False,
                },
            )
            queued = assemblies_of(self.generation).create(
                self.record.id, generation_run_id=run_id, run_override={"output": {"format": "wav"}}
            )
            result = WorkflowHandlers(self.database, self.paths).assemble_generation_output(
                {"output_assembly_id": queued["id"]}, lambda *_: None, threading.Event()
            )
            artifact, path = ArtifactService(self.database, self.paths).resolve(
                result["artifact_id"]
            )
            with wave.open(str(path)) as reader:
                self.assertEqual(rate, reader.getframerate())
                self.assertEqual(expected.size, reader.getnframes())
                actual = np.frombuffer(reader.readframes(reader.getnframes()), "<i2")
            for source, original in originals.items():
                self.assertEqual(original, source.read_bytes())
            first_row, second_row = artifact.metadata_json["takes"]
            self.assertEqual(offset, second_row["start_frame"])
            self.assertEqual(expected.size, second_row["end_frame"])
            self.assertNotIn(key, first_row)
            if enabled:
                summary = artifact.metadata_json[key]
                self.assertEqual(summary, result[key])
                self.assertEqual(rate, summary["sample_rate_hz"])
                self.assertEqual(2 if eligible else 0, summary["eligible_count"])
                self.assertEqual(1 if eligible else 0, summary["removed_count"])
                if not eligible:
                    self.assertEqual([], summary["ranges"])
            else:
                self.assertNotIn(key, artifact.metadata_json)
                self.assertNotIn(key, result)
            if enabled and eligible:
                bounds = second_row[key]
                self.assertEqual([bounds], summary["ranges"])
                start, end = bounds["start_frame"], bounds["end_frame"]
                self.assertGreaterEqual(start, offset + voice.size)
                self.assertLessEqual(end, expected.size)
                self.assertEqual(round((end - start) * 1000 / rate), summary["duration_ms"])
                np.testing.assert_array_equal(actual[:start], expected[:start])
                np.testing.assert_array_equal(actual[end:], expected[end:])
                middle = slice(center - rate // 20, center + rate // 20)
                self.assertTrue(expected[middle].any())
                np.testing.assert_array_equal(actual[middle], 0)
            else:
                self.assertNotIn(key, second_row)
                np.testing.assert_array_equal(actual, expected)

        if not eligible:
            return
        # Split the positive fixture at breath onset. The preceding voice
        # belongs to another speaker even when the pause is zero.
        source_id = second_row["artifact_id"]
        onset = voice.size + pause.size
        from pandrator.logic.speech_performance import compile_for_provider

        for policy in (
            None,
            "assembly-v1",
            "expressive-source",
            "expressive-prepared",
            "authored-sigh",
        ):
            parts = [
                {"speaker": "Alice", "start_frame": 0, "end_frame": onset},
                {"speaker": "Bob", "start_frame": onset, "end_frame": tail.size},
            ]
            if policy == "assembly-v1":
                for part in parts:
                    part.update(silence_policy=policy, sample_rate_hz=rate, silence_before_ms=0)
            with self.database.session() as session:
                source = session.get(Artifact, source_id)
                if policy == "authored-sigh":
                    source.metadata_json = {"synthesized_text": "Second."}
                    run = session.get(GenerationRun, run_id)
                    run.settings_snapshot_json = {
                        **run.settings_snapshot_json,
                        "performance_snapshot": {
                            "schema_version": 1,
                            "annotations": {
                                second_row["segment_id"]: {
                                    "annotation": {
                                        "events": [{"kind": "sigh", "position": "after"}]
                                    },
                                },
                            },
                        },
                    }
                elif policy in ("expressive-source", "expressive-prepared"):
                    segment = plan_blocks.block_by_id(session, second_row["segment_id"])
                    segment.text = "Second?" if policy == "expressive-source" else "Second."
                    prepared = compile_for_provider(
                        "Second?" if policy == "expressive-prepared" else "Second.",
                        {
                            "service": "audio_cpp",
                            "xtts_model": "breeze_tts_2_q8_0",
                            "language": "en",
                        },
                        {"adapter": "audio_cpp"},
                    )
                    source.metadata_json = {"synthesized_text": prepared.input}
                else:
                    source.metadata_json = {"render_parts": parts}
            queued = assemblies_of(self.generation).create(
                self.record.id,
                generation_run_id=run_id,
                run_override={
                    "audio": {
                        "trailing_breath_removal_enabled": True,
                        "in_segment_voice_change_silence_ms": 0,
                    },
                    "output": {"format": "wav"},
                },
            )
            result = WorkflowHandlers(self.database, self.paths).assemble_generation_output(
                {"output_assembly_id": queued["id"]}, lambda *_: None, threading.Event()
            )
            artifact, path = ArtifactService(self.database, self.paths).resolve(
                result["artifact_id"]
            )
            summary = artifact.metadata_json[key]
            self.assertEqual(2 if policy == "assembly-v1" else 1, summary["eligible_count"])
            self.assertEqual(0, summary["removed_count"])
            self.assertEqual([], summary["ranges"])
            self.assertNotIn(key, artifact.metadata_json["takes"][1])
            with wave.open(str(path)) as reader:
                actual = np.frombuffer(reader.readframes(reader.getnframes()), "<i2")
            np.testing.assert_array_equal(actual, expected)

    def test_legacy_assembly_without_the_algorithm_stamp_is_not_reused(self):
        run_id, legacy_snapshot, _legacy_hash, assembly_id = self._legacy_completed_run_assembly(
            stamped=False
        )
        with self.database.session() as session:
            assembly = session.get(OutputAssembly, assembly_id)
            self.assertNotIn("assembly_algorithm", assembly.settings_json["resolved"])
            matched, _snapshot, _hash = find_matching_output_assembly(
                session,
                session_id=self.record.id,
                run=session.get(GenerationRun, run_id),
                resolved_settings_snapshot=legacy_snapshot,
            )
        self.assertIsNone(matched)

        # The export chain refuses the pre-version assembly instead of reusing
        # output that earlier assembly code rendered.
        with self.assertRaisesRegex(ValueError, "Reassemble"):
            WorkflowHandlers(self.database, self.paths).export(
                {
                    "session_id": self.record.id,
                    "settings": {
                        **dict(legacy_snapshot["output"]),
                        "generation_run_id": run_id,
                    },
                    "resolved_settings_snapshot": legacy_snapshot,
                },
                lambda *_args: None,
                threading.Event(),
            )

    def test_direct_export_rejects_legacy_assembly_after_output_settings_change(self):
        run_id, legacy_snapshot, _legacy_hash, _assembly_id = self._legacy_completed_run_assembly()
        changed_snapshot = deepcopy(legacy_snapshot)
        changed_bitrate = "64k" if changed_snapshot["output"]["bitrate"] != "64k" else "128k"
        changed_snapshot["output"]["bitrate"] = changed_bitrate

        with self.assertRaisesRegex(ValueError, "settings changed.*Reassemble"):
            WorkflowHandlers(self.database, self.paths).export(
                {
                    "session_id": self.record.id,
                    "settings": {
                        **dict(changed_snapshot["output"]),
                        "generation_run_id": run_id,
                    },
                    "resolved_settings_snapshot": changed_snapshot,
                },
                lambda *_args: None,
                threading.Event(),
            )

    def test_direct_export_rejects_assembly_after_boundary_change(self):
        run_id, legacy_snapshot, _legacy_hash, assembly_id = self._legacy_completed_run_assembly()
        with self.database.session() as session:
            assembly = session.get(OutputAssembly, assembly_id)
            manifest = list((assembly.settings_json or {}).get("takes") or [])
            self.assertGreaterEqual(len(manifest), 2)
            # The first block's manual pause changes, so the pause assembly
            # would give there no longer matches the stored manifest.
            first = plan_blocks.block_by_id(session, str(manifest[0]["segment_id"]))
            first.speech_plan_json = {
                **dict(first.speech_plan_json or {}),
                "silence_override_ms": int(manifest[0].get("silence_after_ms") or 0) + 250,
            }

        with self.assertRaisesRegex(
            ValueError,
            "synchronization/output settings changed.*Reassemble",
        ):
            WorkflowHandlers(self.database, self.paths).export(
                {
                    "session_id": self.record.id,
                    "settings": {
                        **dict(legacy_snapshot["output"]),
                        "generation_run_id": run_id,
                    },
                    "resolved_settings_snapshot": legacy_snapshot,
                },
                lambda *_args: None,
                threading.Event(),
            )

    def test_batch_segment_update_is_atomic_on_revision_conflict(self):
        plan = self.generation.create_plan(
            self.record.id,
            source_revision_id=None,
            segments=[{"text": "First"}, {"text": "Second"}],
        )
        with self.database.session() as session:
            segments = list(
                session.scalars(
                    select(GenerationSegment)
                    .where(GenerationSegment.plan_revision_id == plan["active_revision_id"])
                    .order_by(GenerationSegment.ordinal)
                ).all()
            )
            original = [(item.id, item.text, item.revision) for item in segments]

        with self.assertRaises(RevisionConflict):
            self.generation.update_segments(
                self.record.id,
                [
                    {
                        "id": original[0][0],
                        "revision": original[0][2],
                        "changes": {"text": "Changed first"},
                    },
                    {
                        "id": original[1][0],
                        "revision": original[1][2] + 1,
                        "changes": {"text": "Changed second"},
                    },
                ],
            )

        with self.database.session() as session:
            stored = [
                plan_blocks.block_by_id(session, segment_id)
                for segment_id, _text, _revision in original
            ]
            self.assertEqual(
                [(text, revision) for _id, text, revision in original],
                [(item.text, item.revision) for item in stored],
            )

    def test_batch_segment_update_commits_all_changes_together(self):
        plan = self.generation.create_plan(
            self.record.id,
            source_revision_id=None,
            segments=[{"text": "First"}, {"text": "Second"}],
        )
        with self.database.session() as session:
            segments = list(
                session.scalars(
                    select(GenerationSegment)
                    .where(GenerationSegment.plan_revision_id == plan["active_revision_id"])
                    .order_by(GenerationSegment.ordinal)
                ).all()
            )
            updates = [
                {
                    "id": item.id,
                    "revision": item.revision,
                    "changes": {"text": f"Changed {index + 1}"},
                }
                for index, item in enumerate(segments)
            ]

        result = self.generation.update_segments(self.record.id, updates)

        self.assertEqual(["Changed 1", "Changed 2"], [item["text"] for item in result["items"]])
        self.assertEqual([2, 2], [item["revision"] for item in result["items"]])

    def test_m4b_assembly_preserves_generation_chapters(self):
        self._plan_with_takes()
        current = self.settings.get(self.record.id, "output")
        self.settings.update(
            self.record.id,
            "output",
            current["revision"],
            {"format": "m4b", "bitrate": "128k", "title": "Chaptered book"},
        )
        queued = assemblies_of(self.generation).create(self.record.id)
        result = WorkflowHandlers(self.database, self.paths).assemble_generation_output(
            {"output_assembly_id": queued["id"]},
            lambda *_args: None,
            threading.Event(),
        )
        artifact, output_path = ArtifactService(self.database, self.paths).resolve(
            result["artifact_id"]
        )
        self.assertEqual([{"start_ms": 0, "title": "First"}], artifact.metadata_json["chapters"])
        probe = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_chapters",
                "-of",
                "json",
                str(output_path),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        chapters = read_ffprobe_json(probe.stdout)["chapters"]
        self.assertEqual("First", chapters[0]["tags"]["title"])
        self.assertAlmostEqual(0.42, float(chapters[0]["end_time"]), places=2)

    def test_selected_takes_are_assembled_and_upstream_edits_mark_output_stale(self):
        segment_ids = self._plan_with_takes()
        queued = assemblies_of(self.generation).create(
            self.record.id, run_override={"output": {"format": "wav"}}
        )
        result = WorkflowHandlers(self.database, self.paths).assemble_generation_output(
            {"output_assembly_id": queued["id"]},
            lambda *_args: None,
            threading.Event(),
        )
        self.assertEqual(420, result["duration_ms"])
        latest = assemblies_of(self.generation).latest(self.record.id)
        self.assertEqual("completed", latest["status"])
        artifact, path = ArtifactService(self.database, self.paths).resolve(latest["artifact_id"])
        self.assertEqual(420, len(AudioSegment.from_file(path)))
        self.assertEqual("assembled_audio", artifact.role)
        snapshot = artifact.metadata_json["output_settings"]
        self.assertEqual(1, snapshot["version"])
        self.assertEqual("wav", snapshot["sections"]["output"]["format"])
        self.assertEqual(
            800,
            snapshot["sections"]["audio"]["synchronization_delay_ms"],
        )
        self.assertEqual(
            100,
            snapshot["sections"]["audio"]["synchronization_min_block_gap_ms"],
        )
        self.assertEqual(64, len(snapshot["settings_hash"]))

        with self.database.session() as session:
            segment = plan_blocks.block_by_id(session, segment_ids[0])
            revision = segment.revision
        self.generation.update_segment(segment_ids[0], revision, {"silence_after_ms": 250})
        self.assertEqual("stale", assemblies_of(self.generation).latest(self.record.id)["status"])
        with self.database.session() as session:
            self.assertEqual("stale", session.get(Artifact, artifact.id).state)

    def test_optimized_text_edit_marks_assembly_stale(self):
        segment_ids = self._plan_with_takes()
        queued = assemblies_of(self.generation).create(self.record.id)
        WorkflowHandlers(self.database, self.paths).assemble_generation_output(
            {"output_assembly_id": queued["id"]},
            lambda *_args: None,
            threading.Event(),
        )
        latest = assemblies_of(self.generation).latest(self.record.id)
        self.assertEqual("completed", latest["status"])
        artifact, _path = ArtifactService(self.database, self.paths).resolve(latest["artifact_id"])

        with self.database.session() as session:
            segment = plan_blocks.block_by_id(session, segment_ids[0])
            revision = segment.revision
        self.generation.update_segment(
            segment_ids[0], revision, {"optimized_text": "Different words"}
        )

        self.assertEqual("stale", assemblies_of(self.generation).latest(self.record.id)["status"])
        with self.database.session() as session:
            self.assertEqual("stale", session.get(Artifact, artifact.id).state)

    def test_assembly_payload_exposes_durable_job_progress_detail(self):
        self._plan_with_takes()
        queued = assemblies_of(self.generation).create(self.record.id)
        job = self.jobs.claim("assembly-progress-worker")
        self.assertEqual(queued["job_id"], job.id)
        self.jobs.heartbeat(
            job.id,
            "assembly-progress-worker",
            lease_generation=job.lease_generation,
            progress=0.42,
            detail="Loaded 1 of 2 audio segments",
        )

        latest = assemblies_of(self.generation).latest(self.record.id)

        self.assertEqual(0.42, latest["progress"])
        self.assertEqual("Loaded 1 of 2 audio segments", latest["progress_detail"])

    def test_subtitle_generation_assembly_uses_source_timestamps_without_added_pauses(
        self,
    ):
        with self.database.session() as session:
            session.get(SessionRecord, self.record.id).workflow_kind = "voiceover"
            document = Document(session_id=self.record.id, stage="translation", language="pl")
            session.add(document)
            session.flush()
            revision = DocumentRevision(
                document_id=document.id, revision_number=1, content_hash="timed"
            )
            session.add(revision)
            session.flush()
            session.add_all(
                [
                    Segment(
                        revision_id=revision.id,
                        ordinal=0,
                        start_ms=500,
                        end_ms=1000,
                        text="Pierwszy.",
                    ),
                    Segment(
                        revision_id=revision.id,
                        ordinal=1,
                        start_ms=2000,
                        end_ms=2500,
                        text="Drugi.",
                    ),
                ]
            )
            document.active_revision_id = revision.id
            revision_id = revision.id
        plan = self.generation.create_plan(
            self.record.id,
            source_revision_id=revision_id,
            segments=[
                {
                    "text": "Pierwszy.",
                    "node_kind": "subtitle_cue",
                    "source_segment_ids": [1],
                    "silence_after_ms": 0,
                },
                {
                    "text": "Drugi.",
                    "node_kind": "subtitle_cue",
                    "source_segment_ids": [2],
                    "silence_after_ms": 0,
                },
            ],
        )
        artifacts = ArtifactService(self.database, self.paths)
        with self.database.session() as session:
            segments = list(
                session.scalars(
                    select(GenerationSegment)
                    .where(GenerationSegment.plan_revision_id == plan["active_revision_id"])
                    .order_by(GenerationSegment.ordinal)
                ).all()
            )
            segment_ids = [segment.id for segment in segments]
        for index, (segment_id, duration) in enumerate(zip(segment_ids, (100, 150), strict=False)):
            path = self.session_dir / f"subtitle-take-{index}.wav"
            Sine(440 + index * 110).to_audio_segment(duration=duration).export(
                path, format="wav"
            ).close()
            with wave.open(str(path)) as reader:
                frames, rate = reader.getnframes(), reader.getframerate()
            artifact = artifacts.register(
                path,
                kind="audio",
                role="generation_take",
                session_id=self.record.id,
                metadata={
                    "render_parts": [
                        {
                            "start_frame": 0,
                            "end_frame": frames // 2,
                            "sample_rate_hz": rate,
                            "silence_before_ms": 0,
                            "silence_policy": "assembly-v1",
                        },
                        {
                            "start_frame": frames // 2,
                            "end_frame": frames,
                            "sample_rate_hz": rate,
                            "silence_before_ms": 1000,
                            "silence_policy": "assembly-v1",
                        },
                    ]
                },
            )
            with self.database.session() as session:
                segment = plan_blocks.block_by_id(session, segment_id)
                segment.status = "completed"
                session.add(
                    AudioTake(
                        generation_segment_id=segment_id,
                        artifact_id=artifact.id,
                        kind="tts",
                        status="completed",
                        duration_ms=duration,
                        is_active=True,
                    )
                )

        queued = assemblies_of(self.generation).create(self.record.id)
        with mock.patch("pandrator.logic.media.audio_assembly.check_wav_output_limit") as wav_limit:
            result = WorkflowHandlers(self.database, self.paths).assemble_generation_output(
                {"output_assembly_id": queued["id"]}, lambda *_args: None, threading.Event()
            )
        # The WAV limit is judged by the output's own length, not by the room
        # reserved on the disk, which adds the takes to the timeline.
        self.assertEqual(2500, wav_limit.call_args_list[0].args[1])

        # Both short takes can now slow down. Their transformed sample counts
        # need not land on whole milliseconds; allow rounding across two clips.
        self.assertAlmostEqual(2500, result["duration_ms"], delta=2)
        artifact, output_path = artifacts.resolve(result["artifact_id"])
        self.assertAlmostEqual(2500, len(AudioSegment.from_file(output_path)), delta=2)
        self.assertEqual(
            [500, 2000],
            [item["target_start_ms"] for item in artifact.metadata_json["takes"]],
        )
        self.assertTrue(
            all(item["silence_after_ms"] == 0 for item in artifact.metadata_json["takes"])
        )
        self.assertNotIn("audio_timeline", artifact.metadata_json)
        self.assertTrue(
            all(
                "start_frame" in item and "end_frame" in item
                for item in artifact.metadata_json["takes"]
            )
        )
        with self.database.session() as session:
            assembly = session.get(OutputAssembly, queued["id"])
            self.assertNotIn("audio_timeline", assembly.settings_json)

    def test_subtitle_generation_assembly_joins_explicit_alignment_group_before_timing(
        self,
    ):
        with self.database.session() as session:
            document = Document(session_id=self.record.id, stage="translation", language="pl")
            session.add(document)
            session.flush()
            revision = DocumentRevision(
                document_id=document.id,
                revision_number=1,
                content_hash="explicit-alignment-group",
            )
            session.add(revision)
            session.flush()
            cues = [
                Segment(
                    revision_id=revision.id,
                    ordinal=0,
                    start_ms=500,
                    end_ms=1000,
                    text="Pierwsza część.",
                ),
                Segment(
                    revision_id=revision.id,
                    ordinal=1,
                    start_ms=1000,
                    end_ms=1500,
                    text="Druga część.",
                ),
            ]
            session.add_all(cues)
            session.flush()
            cue_ids = [cue.id for cue in cues]
            document.active_revision_id = revision.id
            revision_id = revision.id
        plan = self.generation.create_plan(
            self.record.id,
            source_revision_id=revision_id,
            segments=[
                {
                    "text": "Pierwsza część.",
                    "node_kind": "subtitle_cue",
                    "source_segment_ids": [cue_ids[0]],
                    "alignment_group": "a0001",
                    "silence_after_ms": 0,
                },
                {
                    "text": "Druga część.",
                    "node_kind": "subtitle_cue",
                    "source_segment_ids": [cue_ids[1]],
                    "alignment_group": "a0001",
                    "silence_after_ms": 0,
                },
            ],
        )
        artifacts = ArtifactService(self.database, self.paths)
        with self.database.session() as session:
            segments = list(
                session.scalars(
                    select(GenerationSegment)
                    .where(GenerationSegment.plan_revision_id == plan["active_revision_id"])
                    .order_by(GenerationSegment.ordinal)
                ).all()
            )
            segment_ids = [segment.id for segment in segments]
        for index, segment_id in enumerate(segment_ids):
            path = self.session_dir / f"explicit-group-take-{index}.wav"
            Sine(440 + index * 110).to_audio_segment(duration=100).export(
                path, format="wav"
            ).close()
            artifact = artifacts.register(
                path,
                kind="audio",
                role="generation_take",
                session_id=self.record.id,
            )
            with self.database.session() as session:
                segment = plan_blocks.block_by_id(session, segment_id)
                segment.status = "completed"
                session.add(
                    AudioTake(
                        generation_segment_id=segment_id,
                        artifact_id=artifact.id,
                        kind="tts",
                        status="completed",
                        duration_ms=100,
                        is_active=True,
                    )
                )

        queued = assemblies_of(self.generation).create(self.record.id)
        result = WorkflowHandlers(self.database, self.paths).assemble_generation_output(
            {"output_assembly_id": queued["id"]},
            lambda *_args: None,
            threading.Event(),
        )

        self.assertEqual("subtitle_timed", result["synchronization"]["mode"])
        self.assertEqual(1, result["synchronization"]["block_count"])
        self.assertEqual(100, result["synchronization"]["configured_min_block_gap_ms"])
        artifact, _output_path = artifacts.resolve(result["artifact_id"])
        self.assertEqual(
            0, artifact.metadata_json["synchronization"]["blocks"][0]["min_block_gap_ms"]
        )
        self.assertEqual(
            ["a0001", "a0001"],
            [item["alignment_group"] for item in artifact.metadata_json["takes"]],
        )

    def test_subtitle_generation_assembly_reports_speech_timing_and_late_cues(self):
        with self.database.session() as session:
            session.get(SessionRecord, self.record.id).workflow_kind = "voiceover"
            document = Document(session_id=self.record.id, stage="translation", language="nl")
            session.add(document)
            session.flush()
            revision = DocumentRevision(
                document_id=document.id, revision_number=1, content_hash="timing-drift"
            )
            session.add(revision)
            session.flush()
            session.add_all(
                [
                    Segment(
                        revision_id=revision.id,
                        ordinal=0,
                        start_ms=500,
                        end_ms=1000,
                        text="Eerste deel.",
                    ),
                    # The pause between these two cues cannot survive one
                    # continuous take, so the second cue can only appear late.
                    Segment(
                        revision_id=revision.id,
                        ordinal=1,
                        start_ms=5000,
                        end_ms=5500,
                        text="Tweede deel.",
                    ),
                    Segment(
                        revision_id=revision.id,
                        ordinal=2,
                        start_ms=6000,
                        end_ms=6500,
                        text="Derde deel.",
                    ),
                ]
            )
            document.active_revision_id = revision.id
            revision_id = revision.id
        plan = self.generation.create_plan(
            self.record.id,
            source_revision_id=revision_id,
            segments=[
                {
                    "text": "Eerste deel.",
                    "node_kind": "subtitle_cue",
                    "source_segment_ids": [1],
                    "alignment_group": "a0001",
                    "silence_after_ms": 0,
                },
                {
                    "text": "Tweede deel.",
                    "node_kind": "subtitle_cue",
                    "source_segment_ids": [2],
                    "alignment_group": "a0001",
                    "silence_after_ms": 0,
                },
                {
                    "text": "Derde deel.",
                    "node_kind": "subtitle_cue",
                    "source_segment_ids": [3],
                    "silence_after_ms": 0,
                },
            ],
        )
        artifacts = ArtifactService(self.database, self.paths)
        with self.database.session() as session:
            segments = list(
                session.scalars(
                    select(GenerationSegment)
                    .where(GenerationSegment.plan_revision_id == plan["active_revision_id"])
                    .order_by(GenerationSegment.ordinal)
                ).all()
            )
            segment_ids = [segment.id for segment in segments]
        for index, segment_id in enumerate(segment_ids):
            path = self.session_dir / f"timing-drift-take-{index}.wav"
            Sine(440 + index * 110).to_audio_segment(duration=100).export(
                path, format="wav"
            ).close()
            artifact = artifacts.register(
                path, kind="audio", role="generation_take", session_id=self.record.id
            )
            with self.database.session() as session:
                segment = plan_blocks.block_by_id(session, segment_id)
                segment.status = "completed"
                session.add(
                    AudioTake(
                        generation_segment_id=segment_id,
                        artifact_id=artifact.id,
                        kind="tts",
                        status="completed",
                        duration_ms=100,
                        is_active=True,
                    )
                )

        queued = assemblies_of(self.generation).create(self.record.id)
        result = WorkflowHandlers(self.database, self.paths).assemble_generation_output(
            {"output_assembly_id": queued["id"]},
            lambda *_args: None,
            threading.Event(),
        )

        self.assertEqual("subtitle_timed", result["synchronization"]["mode"])
        artifact, _output_path = artifacts.resolve(result["artifact_id"])
        details = artifact.metadata_json["synchronization"]["blocks"]
        merged, separate = details
        # Two segments in one alignment group merge into one numbered block,
        # and the merged block keeps both cue windows.
        self.assertEqual("0001-0002", merged["block"])
        # The first block starts at its own cue with no accumulated drift, so
        # its speech simply follows the configured start delay.
        self.assertEqual(0, merged["drift_before_ms"])
        self.assertEqual(500 + merged["start_delay_ms"], merged["speech_start_ms"])
        self.assertEqual(
            merged["speech_start_ms"] + merged["processed_audio_ms"],
            merged["speech_end_ms"],
        )
        self.assertGreaterEqual(separate["speech_start_ms"], 6000)
        self.assertEqual(2, merged["cue_count"])
        self.assertEqual(1, merged["late_cue_count"])
        self.assertEqual(5000 - merged["speech_end_ms"], merged["worst_cue_lag_ms"])
        self.assertEqual("0003", separate["block"])
        self.assertEqual(1, separate["cue_count"])
        self.assertEqual(0, separate["late_cue_count"])
        self.assertEqual(0, separate["worst_cue_lag_ms"])
        # The cue windows themselves never reach the metadata.
        self.assertNotIn("cues", merged)

        expected_drift = {
            "worst_block_lag_ms": 0,
            "worst_block": None,
            "blocks_late_over_1s": 0,
            "blocks_late_over_3s": 0,
            "blocks_late_over_10s": 0,
            "final_drift_ms": 0,
            "blocks": 2,
            "late_cues": 1,
            "worst_cue_lag_ms": 5000 - merged["speech_end_ms"],
            "cues": 3,
        }
        self.assertEqual(expected_drift, artifact.metadata_json["synchronization"]["timing_drift"])
        self.assertEqual(expected_drift, result["synchronization"]["timing_drift"])
        self.assertNotIn("blocks", result["synchronization"])
        with self.database.session() as session:
            assembly = session.get(OutputAssembly, queued["id"])
            self.assertEqual(
                expected_drift, assembly.settings_json["synchronization"]["timing_drift"]
            )

    def test_merged_segments_count_a_shared_cue_once(self):
        with self.database.session() as session:
            document = Document(session_id=self.record.id, stage="translation", language="pl")
            session.add(document)
            session.flush()
            revision = DocumentRevision(
                document_id=document.id, revision_number=1, content_hash="shared-cue"
            )
            session.add(revision)
            session.flush()
            cues = [
                Segment(
                    revision_id=revision.id,
                    ordinal=0,
                    start_ms=500,
                    end_ms=1000,
                    text="Pierwsza część.",
                ),
                Segment(
                    revision_id=revision.id,
                    ordinal=1,
                    start_ms=1000,
                    end_ms=1500,
                    text="Druga część.",
                ),
            ]
            session.add_all(cues)
            session.flush()
            cue_ids = [cue.id for cue in cues]
            document.active_revision_id = revision.id
            revision_id = revision.id
        plan = self.generation.create_plan(
            self.record.id,
            source_revision_id=revision_id,
            segments=[
                # The first segment covers both cues, the second repeats the
                # second one; the merged block must keep each cue once.
                {
                    "text": "Pierwsza część. Druga część.",
                    "node_kind": "subtitle_cue",
                    "source_segment_ids": cue_ids,
                    "alignment_group": "a0001",
                    "silence_after_ms": 0,
                },
                {
                    "text": "Druga część.",
                    "node_kind": "subtitle_cue",
                    "source_segment_ids": [cue_ids[1]],
                    "alignment_group": "a0001",
                    "silence_after_ms": 0,
                },
            ],
        )
        artifacts = ArtifactService(self.database, self.paths)
        with self.database.session() as session:
            segments = list(
                session.scalars(
                    select(GenerationSegment)
                    .where(GenerationSegment.plan_revision_id == plan["active_revision_id"])
                    .order_by(GenerationSegment.ordinal)
                ).all()
            )
            segment_ids = [segment.id for segment in segments]
        for index, segment_id in enumerate(segment_ids):
            path = self.session_dir / f"shared-cue-take-{index}.wav"
            Sine(440 + index * 110).to_audio_segment(duration=100).export(
                path, format="wav"
            ).close()
            artifact = artifacts.register(
                path, kind="audio", role="generation_take", session_id=self.record.id
            )
            with self.database.session() as session:
                segment = plan_blocks.block_by_id(session, segment_id)
                segment.status = "completed"
                session.add(
                    AudioTake(
                        generation_segment_id=segment_id,
                        artifact_id=artifact.id,
                        kind="tts",
                        status="completed",
                        duration_ms=100,
                        is_active=True,
                    )
                )

        queued = assemblies_of(self.generation).create(self.record.id)
        result = WorkflowHandlers(self.database, self.paths).assemble_generation_output(
            {"output_assembly_id": queued["id"]},
            lambda *_args: None,
            threading.Event(),
        )

        artifact, _output_path = artifacts.resolve(result["artifact_id"])
        details = artifact.metadata_json["synchronization"]["blocks"]
        self.assertEqual(1, len(details))
        self.assertEqual("0001-0002", details[0]["block"])
        self.assertEqual(2, details[0]["cue_count"])
        self.assertEqual(2, artifact.metadata_json["synchronization"]["timing_drift"]["cues"])

    def test_second_generation_run_still_applies_configured_drift_speedup(self):
        with self.database.session() as session:
            document = Document(session_id=self.record.id, stage="translation", language="pl")
            session.add(document)
            session.flush()
            revision = DocumentRevision(
                document_id=document.id, revision_number=1, content_hash="drift"
            )
            session.add(revision)
            session.flush()
            session.add(
                Segment(
                    revision_id=revision.id,
                    ordinal=0,
                    start_ms=0,
                    end_ms=400,
                    text="Długi tekst.",
                )
            )
            document.active_revision_id = revision.id
            revision_id = revision.id
        plan = self.generation.create_plan(
            self.record.id,
            source_revision_id=revision_id,
            segments=[
                {
                    "text": "Długi tekst.",
                    "node_kind": "subtitle_cue",
                    "source_segment_ids": [1],
                }
            ],
        )
        with self.database.session() as session:
            segment = session.scalar(
                select(GenerationSegment).where(
                    GenerationSegment.plan_revision_id == plan["active_revision_id"]
                )
            )
            first_run = GenerationRun(
                session_id=self.record.id,
                plan_revision_id=plan["active_revision_id"],
                sequence_number=1,
                status="completed",
            )
            second_run = GenerationRun(
                session_id=self.record.id,
                plan_revision_id=plan["active_revision_id"],
                sequence_number=2,
                status="completed",
            )
            session.add_all([first_run, second_run])
            session.flush()
            second_run_id = second_run.id
            segment_id = segment.id
            segment.status = "completed"
        take_path = self.session_dir / "second-run-drifting-take.wav"
        Sine(440).to_audio_segment(duration=900).export(take_path, format="wav").close()
        take_artifact = ArtifactService(self.database, self.paths).register(
            take_path, kind="audio", role="generation_take", session_id=self.record.id
        )
        with self.database.session() as session:
            session.add(
                AudioTake(
                    generation_segment_id=segment_id,
                    generation_run_id=second_run_id,
                    artifact_id=take_artifact.id,
                    kind="tts",
                    status="completed",
                    duration_ms=900,
                    is_active=True,
                )
            )
        audio_profile = self.settings.get(self.record.id, "audio")
        self.settings.update(
            self.record.id,
            "audio",
            audio_profile["revision"],
            {
                **audio_profile["override"],
                "synchronization_speed": 3.0,
                "synchronization_delay_ms": 0,
                "synchronization_min_block_gap_ms": 250,
            },
        )

        queued = assemblies_of(self.generation).create(
            self.record.id, generation_run_id=second_run_id
        )
        result = WorkflowHandlers(self.database, self.paths).assemble_generation_output(
            {"output_assembly_id": queued["id"]}, lambda *_args: None, threading.Event()
        )

        self.assertEqual("subtitle_timed", result["synchronization"]["mode"])
        self.assertEqual(3.0, result["synchronization"]["configured_max_speed_factor"])
        self.assertEqual(250, result["synchronization"]["configured_min_block_gap_ms"])
        self.assertEqual(1, result["synchronization"]["speed_adjusted_block_count"])

    def test_subtitle_timed_assembly_trims_padded_take_silence(self):
        with self.database.session() as session:
            document = Document(session_id=self.record.id, stage="translation", language="nl")
            session.add(document)
            session.flush()
            revision = DocumentRevision(
                document_id=document.id, revision_number=1, content_hash="trim"
            )
            session.add(revision)
            session.flush()
            session.add(
                Segment(
                    revision_id=revision.id,
                    ordinal=0,
                    start_ms=0,
                    end_ms=700,
                    text="Ja.",
                )
            )
            document.active_revision_id = revision.id
            revision_id = revision.id
        plan = self.generation.create_plan(
            self.record.id,
            source_revision_id=revision_id,
            segments=[
                {
                    "text": "Ja.",
                    "node_kind": "subtitle_cue",
                    "source_segment_ids": [1],
                }
            ],
        )
        with self.database.session() as session:
            segment = session.scalar(
                select(GenerationSegment).where(
                    GenerationSegment.plan_revision_id == plan["active_revision_id"]
                )
            )
            run = GenerationRun(
                session_id=self.record.id,
                plan_revision_id=plan["active_revision_id"],
                sequence_number=1,
                status="completed",
            )
            session.add(run)
            session.flush()
            run_id = run.id
            segment_id = segment.id
            segment.status = "completed"
        take_path = self.session_dir / "padded-take.wav"
        (
            AudioSegment.silent(duration=300, frame_rate=24_000)
            + Sine(440, sample_rate=24_000).to_audio_segment(duration=270)
            + AudioSegment.silent(duration=400, frame_rate=24_000)
        ).export(take_path, format="wav").close()
        take_artifact = ArtifactService(self.database, self.paths).register(
            take_path, kind="audio", role="generation_take", session_id=self.record.id
        )
        with self.database.session() as session:
            session.add(
                AudioTake(
                    generation_segment_id=segment_id,
                    generation_run_id=run_id,
                    artifact_id=take_artifact.id,
                    kind="tts",
                    status="completed",
                    duration_ms=970,
                    is_active=True,
                )
            )
        audio_profile = self.settings.get(self.record.id, "audio")
        self.settings.update(
            self.record.id,
            "audio",
            audio_profile["revision"],
            {
                **audio_profile["override"],
                "synchronization_speed": 1.15,
                "synchronization_delay_ms": 0,
                "synchronization_min_block_gap_ms": 0,
                "synchronization_slowdown_enabled": False,
            },
        )

        queued = assemblies_of(self.generation).create(self.record.id, generation_run_id=run_id)
        result = WorkflowHandlers(self.database, self.paths).assemble_generation_output(
            {"output_assembly_id": queued["id"]}, lambda *_args: None, threading.Event()
        )

        self.assertEqual("subtitle_timed", result["synchronization"]["mode"])
        self.assertEqual(580, result["synchronization"]["silence_trimmed_ms"])
        self.assertEqual(1, result["synchronization"]["silence_trimmed_block_count"])
        self.assertEqual(0, result["synchronization"]["speed_adjusted_block_count"])
        self.assertEqual(700, result["duration_ms"])
        with self.database.session() as session:
            assembly = session.get(OutputAssembly, queued["id"])
            block = assembly.settings_json["synchronization"]["blocks"][0]
        self.assertEqual(260, block["trimmed_lead_ms"])
        self.assertEqual(320, block["trimmed_tail_ms"])
        self.assertEqual(390, block["original_audio_ms"])

    def test_selected_run_assembles_its_cumulative_take_snapshot(self):
        segment_ids = self._plan_with_takes()
        with self.database.session() as session:
            segments = list(
                session.scalars(select(GenerationSegment).order_by(GenerationSegment.ordinal)).all()
            )
            first_run = GenerationRun(
                session_id=self.record.id,
                plan_revision_id=segments[0].plan_revision_id,
                sequence_number=1,
                status="completed",
                settings_snapshot_json={"tts": {"service": "Kokoro", "voice": "Ada"}},
            )
            second_run = GenerationRun(
                session_id=self.record.id,
                plan_revision_id=segments[0].plan_revision_id,
                sequence_number=2,
                status="completed",
                settings_snapshot_json={"tts": {"service": "Kokoro", "voice": "Bob"}},
            )
            session.add_all([first_run, second_run])
            session.flush()
            for take in session.scalars(select(AudioTake).order_by(AudioTake.created_at)).all():
                take.generation_run_id = first_run.id
            first_run_id = first_run.id
            second_run_id = second_run.id

        replacement_path = self.session_dir / "take-replacement.wav"
        Sine(880).to_audio_segment(duration=200).export(replacement_path, format="wav").close()
        replacement_artifact = ArtifactService(self.database, self.paths).register(
            replacement_path,
            kind="audio",
            role="generation_take",
            session_id=self.record.id,
        )
        with self.database.session() as session:
            for take in session.scalars(
                select(AudioTake).where(AudioTake.generation_segment_id == segment_ids[0])
            ).all():
                take.is_active = False
            session.add(
                AudioTake(
                    generation_segment_id=segment_ids[0],
                    generation_run_id=second_run_id,
                    artifact_id=replacement_artifact.id,
                    kind="tts",
                    status="completed",
                    duration_ms=200,
                    is_active=True,
                )
            )

        first_assembly = assemblies_of(self.generation).create(
            self.record.id, generation_run_id=first_run_id
        )
        first_result = WorkflowHandlers(self.database, self.paths).assemble_generation_output(
            {"output_assembly_id": first_assembly["id"]},
            lambda *_args: None,
            threading.Event(),
        )
        second_assembly = assemblies_of(self.generation).create(
            self.record.id, generation_run_id=second_run_id
        )
        second_result = WorkflowHandlers(self.database, self.paths).assemble_generation_output(
            {"output_assembly_id": second_assembly["id"]},
            lambda *_args: None,
            threading.Event(),
        )

        self.assertEqual(420, first_result["duration_ms"])
        self.assertEqual(520, second_result["duration_ms"])

    def test_chapter_edit_stales_only_the_assembly_and_preserves_the_audio_take(self):
        segment_ids = self._plan_with_takes()
        queued = assemblies_of(self.generation).create(self.record.id)
        WorkflowHandlers(self.database, self.paths).assemble_generation_output(
            {"output_assembly_id": queued["id"]},
            lambda *_args: None,
            threading.Event(),
        )
        with self.database.session() as session:
            segment = plan_blocks.block_by_id(session, segment_ids[1])
            revision = segment.revision
            take = session.scalar(
                select(AudioTake).where(AudioTake.generation_segment_id == segment.id)
            )
            take_id = take.id

        updated = self.generation.update_segment(
            segment_ids[1], revision, {"node_kind": "chapter_marker"}
        )

        self.assertEqual("completed", updated["status"])
        self.assertEqual("stale", assemblies_of(self.generation).latest(self.record.id)["status"])
        with self.database.session() as session:
            self.assertEqual("completed", session.get(AudioTake, take_id).status)

    def test_stale_selected_take_is_rejected_and_failure_is_persisted(self):
        segment_ids = self._plan_with_takes()
        with self.database.session() as session:
            take = session.scalar(
                select(AudioTake).where(AudioTake.generation_segment_id == segment_ids[0])
            )
            take.status = "stale"
        queued = assemblies_of(self.generation).create(self.record.id)
        with self.assertRaisesRegex(ValueError, "no current completed audio take"):
            WorkflowHandlers(self.database, self.paths).assemble_generation_output(
                {"output_assembly_id": queued["id"]},
                lambda *_args: None,
                threading.Event(),
            )
        with self.database.session() as session:
            assembly = session.get(OutputAssembly, queued["id"])
            self.assertEqual("failed", assembly.status)
            self.assertIn("Segment 1", assembly.error_message)

    def test_mp3_assembly_embeds_metadata_and_cover(self):
        self._plan_with_takes()
        cover_path = self.session_dir / "cover.png"
        Image.new("RGB", (64, 64), color=(92, 52, 35)).save(cover_path)
        cover = ArtifactService(self.database, self.paths).register(
            cover_path,
            kind="image",
            role="cover",
            session_id=self.record.id,
        )
        current = self.settings.get(self.record.id, "output")
        self.settings.update(
            self.record.id,
            "output",
            current["revision"],
            {
                "format": "mp3",
                "bitrate": "128k",
                "title": "Assembly title",
                "artist": "Narrator",
                "album": "Assembly album",
                "genre": "Audiobook",
                "language": "en",
                "cover_artifact_id": cover.id,
            },
        )
        queued = assemblies_of(self.generation).create(self.record.id)
        result = WorkflowHandlers(self.database, self.paths).assemble_generation_output(
            {"output_assembly_id": queued["id"]},
            lambda *_args: None,
            threading.Event(),
        )
        artifact, output_path = ArtifactService(self.database, self.paths).resolve(
            result["artifact_id"]
        )
        tags = ID3(output_path)
        self.assertEqual("Assembly title", str(tags["TIT2"]))
        self.assertEqual("Narrator", str(tags["TPE1"]))
        self.assertEqual("en", str(tags["TLAN"]))
        self.assertTrue(tags.getall("APIC"))
        with self.database.session() as session:
            edge = session.get(ArtifactEdge, (cover.id, artifact.id))
            self.assertIsNotNone(edge)

    def test_voiceover_assembly_ignores_audiobook_metadata_and_cover_overrides(self):
        self._plan_with_takes()
        with self.database.session() as session:
            session.get(SessionRecord, self.record.id).workflow_kind = "voiceover"
        cover_path = self.session_dir / "irrelevant-cover.png"
        Image.new("RGB", (64, 64), color=(92, 52, 35)).save(cover_path)
        cover = ArtifactService(self.database, self.paths).register(
            cover_path,
            kind="image",
            role="cover",
            session_id=self.record.id,
        )
        current = self.settings.get(self.record.id, "output")
        self.settings.update(
            self.record.id,
            "output",
            current["revision"],
            {
                "format": "mp3",
                "title": "Must not be embedded",
                "album": "Not an audiobook",
                "genre": "Audiobook",
                "cover_artifact_id": cover.id,
            },
        )

        queued = assemblies_of(self.generation).create(self.record.id)
        result = WorkflowHandlers(self.database, self.paths).assemble_generation_output(
            {"output_assembly_id": queued["id"]},
            lambda *_args: None,
            threading.Event(),
        )
        artifact, output_path = ArtifactService(self.database, self.paths).resolve(
            result["artifact_id"]
        )

        self.assertEqual({}, artifact.metadata_json["metadata"])
        self.assertIsNone(artifact.metadata_json["cover_artifact_id"])
        self.assertNotIn("TIT2", ID3(output_path))
        with self.database.session() as session:
            self.assertIsNone(session.get(ArtifactEdge, (cover.id, artifact.id)))

    def test_cancellation_is_persisted_on_the_assembly(self):
        self._plan_with_takes()
        queued = assemblies_of(self.generation).create(self.record.id)
        canceled = threading.Event()
        canceled.set()
        result = WorkflowHandlers(self.database, self.paths).assemble_generation_output(
            {"output_assembly_id": queued["id"]},
            lambda *_args: None,
            canceled,
        )
        self.assertEqual({}, result)
        with self.database.session() as session:
            self.assertEqual("canceled", session.get(OutputAssembly, queued["id"]).status)

    def test_current_selection_assembly_refuses_to_start_after_plan_change(self):
        self._plan_with_takes()
        queued = assemblies_of(self.generation).create(self.record.id)
        self.generation.create_plan(
            self.record.id,
            source_revision_id=None,
            segments=[{"text": "Replacement plan"}],
        )

        result = WorkflowHandlers(self.database, self.paths).assemble_generation_output(
            {"output_assembly_id": queued["id"]},
            lambda *_args: None,
            threading.Event(),
        )

        self.assertEqual({}, result)
        with self.database.session() as session:
            assembly = session.get(OutputAssembly, queued["id"])
            self.assertEqual("canceled", assembly.status)
            self.assertIsNone(assembly.artifact_id)

    def test_assembly_canceled_before_registration_removes_rendered_output(self):
        self._plan_with_takes()
        queued = assemblies_of(self.generation).create(self.record.id)
        canceled = threading.Event()
        reported = []

        def cancel_before_registration(value, detail=None):
            reported.append(value)
            if value == 0.96:
                canceled.set()

        result = WorkflowHandlers(self.database, self.paths).assemble_generation_output(
            {"output_assembly_id": queued["id"]},
            cancel_before_registration,
            canceled,
        )

        self.assertEqual({}, result)
        self.assertIn(0.96, reported)
        self.assertNotIn(1.0, reported)
        destination = self.session_dir / "assemblies" / f"assembly-{queued['id']}.wav"
        self.assertFalse(destination.exists())
        with self.database.session() as session:
            assembly = session.get(OutputAssembly, queued["id"])
            self.assertEqual("canceled", assembly.status)
            self.assertIsNone(assembly.artifact_id)
            self.assertIsNone(
                session.scalar(
                    select(Artifact.id).where(
                        Artifact.session_id == self.record.id,
                        Artifact.role == "assembled_audio",
                    )
                )
            )

    def test_assembly_canceled_after_registration_retains_only_a_stale_artifact(self):
        self._assert_assembly_invalidated_after_registration("cancel")

    def test_assembly_plan_changed_before_publication_registers_no_artifact(self):
        self._assert_assembly_invalidated_after_registration("replace_plan")

    def _assert_assembly_invalidated_after_registration(self, invalidation):
        self._plan_with_takes()
        queued = assemblies_of(self.generation).create(self.record.id)
        canceled = threading.Event()
        handlers = WorkflowHandlers(self.database, self.paths)
        register = handlers.artifacts.register_in_session
        prepare = handlers.artifacts.prepare_registration
        registered = []
        reported = []

        def register_then_invalidate(*args, **kwargs):
            artifact = register(*args, **kwargs)
            registered.append(artifact.id)
            canceled.set()
            return artifact

        def prepare_then_replace_plan(*args, **kwargs):
            prepared = prepare(*args, **kwargs)
            # Concurrent writers serialize with publication now. A real plan
            # edit can race the preparation, before the publication writer.
            self.generation.create_plan(
                self.record.id,
                source_revision_id=None,
                segments=[{"text": "A new plan before publication."}],
            )
            return prepared

        target = "register_in_session" if invalidation == "cancel" else "prepare_registration"
        callback = (
            register_then_invalidate if invalidation == "cancel" else prepare_then_replace_plan
        )
        with mock.patch.object(handlers.artifacts, target, side_effect=callback):
            result = handlers.assemble_generation_output(
                {"output_assembly_id": queued["id"]},
                lambda value, _detail=None: reported.append(value),
                canceled,
            )

        self.assertEqual({}, result)
        self.assertEqual(1 if invalidation == "cancel" else 0, len(registered))
        self.assertNotIn(1.0, reported)
        with self.database.session() as session:
            assembly = session.get_one(OutputAssembly, queued["id"])
            self.assertEqual("canceled", assembly.status)
            if invalidation == "cancel":
                self.assertEqual(registered[0], assembly.artifact_id)
                artifact = session.get_one(Artifact, registered[0])
                self.assertEqual("stale", artifact.state)
                self.assertTrue(self.paths.managed_path(artifact.relative_path).is_file())
            else:
                self.assertIsNone(assembly.artifact_id)


if __name__ == "__main__":
    unittest.main()
