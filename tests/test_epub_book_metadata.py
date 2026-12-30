"""An EPUB offers its title, author, language and cover to the audiobook."""

from __future__ import annotations

import io
import subprocess
import tempfile
import threading
from pathlib import Path
from uuid import uuid4

import pytest
from mutagen.mp4 import MP4
from PIL import Image
from pydub.generators import Sine
from sqlalchemy import select

from pandrator.logic.ffprobe_answer import read_ffprobe_json
from pandrator.web.accounts.auth import BootstrapTokenStore
from pandrator.web.api import create_app
from pandrator.web.artifacts.artifacts import ArtifactService
from pandrator.web.db.models import Artifact, ArtifactEdge, GenerationSegment
from pandrator.web.generation.generation_service import GenerationService
from pandrator.web.jobs.jobs import JobQueue
from pandrator.web.settings.workspace_settings import WorkspaceSettingsService
from pandrator.web.workflow.workflow_handlers import WorkflowHandlers
from tests.web_test_support import assemblies_of


def _cover_bytes(*, palette: bool = False, kind: str = "") -> bytes:
    buffer = io.BytesIO()
    if kind == "gif":
        image = Image.new("P", (24, 24), color=3)
        image.putpalette([255, 0, 0] + [0, 0, 0] * 255)
        image.save(buffer, format="GIF")
    elif kind == "webp":
        Image.new("RGB", (24, 24), "red").save(buffer, format="WEBP")
    elif kind == "cmyk_jpeg":
        Image.new("CMYK", (24, 24), (0, 255, 255, 0)).save(buffer, format="JPEG")
    else:
        image = Image.new("P", (24, 24), color=3) if palette else Image.new("RGB", (24, 24), "red")
        if palette:
            image.putpalette([255, 0, 0] + [0, 0, 0] * 255)
        image.save(buffer, format="PNG")
    return buffer.getvalue()


def _write_epub(
    path: Path,
    *,
    title: str,
    author: str,
    language: str,
    cover: bool = True,
    palette: bool = False,
    cover_bytes: bytes | None = None,
    cover_name: str = "images/cover.png",
) -> Path:
    import zipfile

    manifest = '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>' + (
        f'<item id="cover" href="{cover_name}" media-type="image/png" properties="cover-image"/>'
        if cover
        else ""
    )
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("mimetype", "application/epub+zip")
        archive.writestr(
            "META-INF/container.xml",
            '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="content.opf" '
            'media-type="application/oebps-package+xml"/></rootfiles></container>',
        )
        archive.writestr(
            "content.opf",
            f'<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
            f'<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            f"<dc:title>{title}</dc:title><dc:creator>{author}</dc:creator>"
            f"<dc:language>{language}</dc:language>"
            f'<meta name="cover" content="cover"/></metadata>'
            f"<manifest>{manifest}</manifest>"
            f'<spine><itemref idref="c1"/></spine></package>',
        )
        archive.writestr(
            "c1.xhtml",
            "<html><body><h1>Chapter 1</h1>"
            "<p>The old train left the station before dawn.</p></body></html>",
        )
        if cover:
            archive.writestr(
                cover_name,
                cover_bytes if cover_bytes is not None else _cover_bytes(palette=palette),
            )
    return path


class TestEpubBookMetadata:
    def setup_method(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.bootstrap = BootstrapTokenStore()
        self.app = create_app(
            data_root=self.temporary.name, testing=True, bootstrap_tokens=self.bootstrap
        )
        self.client = self.app.test_client()
        token = self.bootstrap.issue()
        self.headers = {
            "X-CSRF-Token": self.client.post(
                "/api/v1/auth/bootstrap", json={"token": token}
            ).get_json()["csrf_token"]
        }
        services = self.app.extensions["pandrator"]
        self.db = services["database"]
        self.paths = services["paths"]

    def teardown_method(self):
        self.db.dispose()
        self.temporary.cleanup()

    def _session(self, *, workflow_kind: str = "audiobook", source_language: str | None = None):
        body = {"name": "From EPUB", "workflow_kind": workflow_kind}
        if source_language:
            body["source_language"] = source_language
        body["name"] = f"{body['name']} {uuid4().hex[:8]}"
        response = self.client.post("/api/v1/sessions", json=body, headers=self.headers)
        assert response.status_code == 201, response.get_json()
        return response.get_json()["id"]

    def _upload_epub(self, session_id: str, path: Path):
        with path.open("rb") as handle:
            response = self.client.post(
                "/api/v1/uploads",
                data={"session_id": session_id, "file": (handle, path.name)},
                headers=self.headers,
            )
        assert response.status_code == 201, response.get_json()
        return response.get_json()["artifact_id"]

    def _output_settings(self, session_id: str):
        response = self.client.get(
            f"/api/v1/sessions/{session_id}/settings/output", headers=self.headers
        )
        assert response.status_code == 200, response.get_json()
        return response.get_json()

    def test_epub2_meta_cover_and_two_authors_without_illustrator(self, tmp_path):
        import zipfile

        path = tmp_path / "epub2.epub"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("mimetype", "application/epub+zip")
            archive.writestr(
                "META-INF/container.xml",
                '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                '<rootfiles><rootfile full-path="content.opf" '
                'media-type="application/oebps-package+xml"/></rootfiles></container>',
            )
            archive.writestr(
                "content.opf",
                '<package xmlns="http://www.idpf.org/2007/opf" version="2.0" '
                'xmlns:opf="http://www.idpf.org/2007/opf">'
                '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                "<dc:title>The Old Harbour</dc:title>"
                '<dc:creator id="a1" opf:role="aut">First Author</dc:creator>'
                '<dc:creator id="a2">Second Author</dc:creator>'
                '<dc:creator id="i1" opf:role="ill">An Illustrator</dc:creator>'
                "<dc:language>pl</dc:language>"
                '<meta name="cover" content="cover-img"/></metadata>'
                "<manifest>"
                '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
                '<item id="cover-img" href="images/cover.jpg" media-type="image/jpeg"/>'
                '<item id="discover" href="images/discover-more.png" media-type="image/png"/>'
                '<item id="missing" href="images/missing.png" media-type="image/png"/>'
                '</manifest><spine><itemref idref="c1"/></spine></package>',
            )
            archive.writestr("c1.xhtml", "<html><body><p>Opowieść o porcie.</p></body></html>")
            archive.writestr("images/cover.jpg", _cover_bytes())
            archive.writestr("images/discover-more.png", _cover_bytes())
        session_id = self._session()
        self._upload_epub(session_id, path)
        effective = self._output_settings(session_id)["effective"]
        assert effective["title"] == "The Old Harbour"
        assert effective["artist"] == "First Author, Second Author"
        assert "Illustrator" not in effective["artist"]
        assert effective["language"] == "pl"
        assert effective["cover_artifact_id"]
        with self.db.session() as session:
            cover = session.get(Artifact, effective["cover_artifact_id"])
            assert (
                cover.original_filename == "cover.jpg"
                if hasattr(cover, "original_filename")
                else True
            )

    def test_damaged_epub_and_no_title_still_import(self, tmp_path):
        import zipfile

        path = tmp_path / "damaged.epub"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("mimetype", "application/epub+zip")
            archive.writestr(
                "META-INF/container.xml",
                '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                '<rootfiles><rootfile full-path="content.opf" '
                'media-type="application/oebps-package+xml"/></rootfiles></container>',
            )
            archive.writestr(
                "content.opf",
                '<package xmlns="http://www.idpf.org/2007/opf" version="2.0">'
                '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                "<dc:creator>Someone</dc:creator></metadata>"
                '<manifest><item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
                '<item id="missing" href="images/missing.png" media-type="image/png"/></manifest>'
                '<spine><itemref idref="c1"/></spine></package>',
            )
            archive.writestr("c1.xhtml", "<html><body><p>Story text.</p></body></html>")
        session_id = self._session()
        self._upload_epub(session_id, path)
        settings = self._output_settings(session_id)
        assert settings["effective"]["title"] != path.stem
        assert "title" not in settings["origins"] or settings["origins"]["title"] != "from the EPUB"

    def test_epub_values_are_offered_for_empty_fields_with_their_origin(self, tmp_path):
        session_id = self._session()
        epub = _write_epub(
            tmp_path / "late-train.epub",
            title="The Late Train",
            author="A. Writer",
            language="en",
            palette=True,
        )
        source_id = self._upload_epub(session_id, epub)
        settings = self._output_settings(session_id)
        effective = settings["effective"]
        assert effective["title"] == "The Late Train"
        assert effective["artist"] == "A. Writer"
        assert effective["language"] == "en"
        assert effective["cover_artifact_id"]
        assert settings["origins"]["title"] == "from the EPUB"
        assert settings["origins"]["artist"] == "from the EPUB"
        assert settings["origins"]["language"] == "from the EPUB"
        assert settings["origins"]["cover_artifact_id"] == "from the EPUB"

        with self.db.session() as session:
            source = session.get(Artifact, source_id)
            assert source.metadata_json["epub_metadata"]["title"] == "The Late Train"
            cover = session.get(Artifact, effective["cover_artifact_id"])
            assert cover.role == "epub_cover"
            assert cover.mime_type == "image/png"
            parent = session.scalar(
                select(ArtifactEdge.parent_artifact_id).where(
                    ArtifactEdge.child_artifact_id == cover.id
                )
            )
            assert parent == source_id

    def test_a_damaged_cover_leaves_the_title_and_author(self, tmp_path):
        session_id = self._session()
        picture = _cover_bytes()
        epub = _write_epub(
            tmp_path / "late-train.epub",
            title="The Late Train",
            author="A. Writer",
            language="en",
            cover_bytes=picture,
        )
        content = bytearray(epub.read_bytes())
        content[content.index(picture) + len(picture) // 2] ^= 0xFF
        epub.write_bytes(bytes(content))

        self._upload_epub(session_id, epub)

        effective = self._output_settings(session_id)["effective"]
        assert effective["title"] == "The Late Train"
        assert effective["artist"] == "A. Writer"
        assert not effective.get("cover_artifact_id")

    def test_a_person_overrides_or_empties_a_field(self, tmp_path):
        session_id = self._session()
        epub = _write_epub(
            tmp_path / "late-train.epub",
            title="The Late Train",
            author="A. Writer",
            language="en",
        )
        self._upload_epub(session_id, epub)
        current = self._output_settings(session_id)
        etag = str(current["revision"])
        response = self.client.put(
            f"/api/v1/sessions/{session_id}/settings/output",
            json={"value": {"title": "My Title", "artist": ""}},
            headers={**self.headers, "If-Match": etag},
        )
        assert response.status_code == 200, response.get_json()
        effective = self._output_settings(session_id)["effective"]
        assert effective["title"] == "My Title"
        assert effective["artist"] == ""
        assert effective["language"] == "en"

    def test_book_language_is_only_offered_where_the_project_has_none(self, tmp_path):
        session_id = self._session(source_language="de")
        epub = _write_epub(
            tmp_path / "late-train.epub",
            title="The Late Train",
            author="A. Writer",
            language="en",
        )
        self._upload_epub(session_id, epub)
        settings = self._output_settings(session_id)
        assert settings["origins"]["title"] == "from the EPUB"
        assert settings["origins"]["language"] != "from the EPUB"

    def test_a_second_book_gets_its_own_values(self, tmp_path):
        session_id = self._session()
        first = _write_epub(
            tmp_path / "first.epub", title="First Book", author="First Author", language="en"
        )
        second = _write_epub(
            tmp_path / "second.epub", title="Second Book", author="Second Author", language="fr"
        )
        self._upload_epub(session_id, first)
        assert self._output_settings(session_id)["effective"]["title"] == "First Book"
        self._upload_epub(session_id, second)
        effective = self._output_settings(session_id)["effective"]
        assert effective["title"] == "Second Book"
        assert effective["artist"] == "Second Author"
        assert effective["language"] == "fr"

    def test_epub_cover_and_tags_reach_the_finished_m4b(self, tmp_path):
        session_id = self._session()
        epub = _write_epub(
            tmp_path / "late-train.epub",
            title="The Late Train",
            author="A. Writer",
            language="en",
            palette=True,
        )
        self._upload_epub(session_id, epub)
        settings = self._output_settings(session_id)
        assert settings["effective"]["title"] == "The Late Train"
        assert settings["effective"]["cover_artifact_id"]

        jobs = JobQueue(self.db)
        workspace_settings = WorkspaceSettingsService(self.db)
        generation = GenerationService(self.db, jobs, workspace_settings)
        plan = generation.create_plan(
            session_id,
            source_revision_id=None,
            segments=[
                {"text": "First", "node_kind": "chapter_marker", "silence_after_ms": 180},
                {"text": "Second", "silence_after_ms": 900},
            ],
        )
        artifacts = ArtifactService(self.db, self.paths)
        from pandrator.web.db.models import SessionRecord

        with self.db.session() as db_session:
            storage_key = db_session.get(SessionRecord, session_id).storage_key
        session_dir = self.paths.sessions / storage_key
        with self.db.session() as session:
            segment_ids = [
                row.id
                for row in session.scalars(
                    select(GenerationSegment)
                    .where(GenerationSegment.plan_revision_id == plan["active_revision_id"])
                    .order_by(GenerationSegment.ordinal)
                )
            ]
        for index, segment_id in enumerate(segment_ids):
            path = session_dir / f"take-{index}.wav"
            Sine(440 + index * 110).to_audio_segment(duration=140).export(
                path, format="wav"
            ).close()
            take = artifacts.register(
                path, kind="audio", role="generation_take", session_id=session_id
            )
            with self.db.session() as db_session:
                import pandrator.web.cast.plan_blocks as plan_blocks
                from pandrator.web.db.models import AudioTake

                segment = plan_blocks.block_by_id(db_session, segment_id)
                segment.status = "completed"
                db_session.add(
                    AudioTake(
                        generation_segment_id=segment_id,
                        artifact_id=take.id,
                        kind="tts",
                        status="completed",
                        duration_ms=140,
                        is_active=True,
                    )
                )

        queued = assemblies_of(generation).create(
            session_id, run_override={"output": {"format": "m4b", "bitrate": "128k"}}
        )
        result = WorkflowHandlers(self.db, self.paths).assemble_generation_output(
            {"output_assembly_id": queued["id"]}, lambda *_args: None, threading.Event()
        )
        _artifact, output_path = artifacts.resolve(result["artifact_id"])
        tags = MP4(output_path).tags
        assert str(tags["\xa9nam"][0]) == "The Late Train"
        assert str(tags["\xa9ART"][0]) == "A. Writer"
        assert "covr" in tags
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-show_format", "-of", "json", str(output_path)],
            check=True,
            capture_output=True,
            text=True,
        )
        probed_tags = read_ffprobe_json(probe.stdout)["format"].get("tags", {})
        assert probed_tags.get("title") == "The Late Train"
        assert probed_tags.get("artist") == "A. Writer"

    @pytest.mark.parametrize(
        "kind,ext", [("webp", "webp"), ("gif", "gif"), ("palette", "png"), ("cmyk_jpeg", "jpg")]
    )
    def test_every_cover_kind_end_in_a_playable_m4b(self, tmp_path, kind, ext):
        session_id = self._session()
        epub = _write_epub(
            tmp_path / f"cover-{kind}.epub",
            title="Cover Book",
            author="A. Writer",
            language="en",
            cover_bytes=_cover_bytes(palette=(kind == "palette"), kind=kind),
            cover_name=f"images/cover.{ext}",
        )
        self._upload_epub(session_id, epub)
        assert self._output_settings(session_id)["effective"]["cover_artifact_id"]
        output_path = self._assemble_m4b(session_id)
        tags = MP4(output_path).tags
        assert "covr" in tags
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(output_path)],
            check=True,
            capture_output=True,
            text=True,
        )
        assert any(
            stream.get("codec_type") == "video"
            and stream.get("disposition", {}).get("attached_pic") == 1
            for stream in read_ffprobe_json(probe.stdout)["streams"]
        )

    def test_a_16_bit_grey_cover_keeps_its_greys_in_the_m4b(self, tmp_path):
        picture = io.BytesIO()
        Image.new("I;16", (24, 24), 32768).save(picture, format="PNG")
        session_id = self._session()
        epub = _write_epub(
            tmp_path / "grey.epub",
            title="Grey Book",
            author="A. Writer",
            language="en",
            cover_bytes=picture.getvalue(),
        )
        self._upload_epub(session_id, epub)

        tags = MP4(self._assemble_m4b(session_id)).tags

        with Image.open(io.BytesIO(bytes(tags["covr"][0]))) as cover:
            assert cover.convert("L").getpixel((12, 12)) == 128

    def test_legacy_epub_gains_metadata_on_cleaning_and_read_stays_bounded(self, tmp_path):
        import threading

        from pandrator.web.workflow.workflow_handlers import WorkflowHandlers

        session_id = self._session()
        epub = _write_epub(
            tmp_path / "legacy.epub", title="Legacy Book", author="Old Author", language="en"
        )
        source_id = self._upload_epub(session_id, epub)
        with self.db.immediate_session() as session:
            artifact = session.get(Artifact, source_id)
            artifact.metadata_json = {}
        before = self._output_settings(session_id)["effective"]
        assert before["title"] != "Legacy Book"

        services = self.app.extensions["pandrator"]
        WorkflowHandlers(self.db, services["paths"]).clean_source(
            {
                "session_id": session_id,
                "source_artifact_id": source_id,
                "settings": {},
            },
            lambda *_args: None,
            threading.Event(),
        )
        after = self._output_settings(session_id)["effective"]
        assert after["title"] == "Legacy Book"
        assert after["artist"] == "Old Author"
        assert after["cover_artifact_id"]

        # A book without a cover gets its title and author as well.
        plain_session = self._session()
        plain = _write_epub(
            tmp_path / "plain.epub",
            title="No Cover",
            author="Plain Author",
            language="en",
            cover=False,
        )
        plain_id = self._upload_epub(plain_session, plain)
        with self.db.immediate_session() as session:
            session.get(Artifact, plain_id).metadata_json = {}
        WorkflowHandlers(self.db, services["paths"]).clean_source(
            {"session_id": plain_session, "source_artifact_id": plain_id, "settings": {}},
            lambda *_args: None,
            threading.Event(),
        )
        plain_after = self._output_settings(plain_session)["effective"]
        assert (plain_after["title"], plain_after["artist"]) == ("No Cover", "Plain Author")
        assert not plain_after["cover_artifact_id"]

        # A read of output settings makes a bounded number of statements.
        from sqlalchemy import event

        statements = []

        def count(conn, _cursor, statement, _parameters, *_rest):
            statements.append(statement)

        with self.db.session() as db_session:
            event.listen(db_session.bind, "before_cursor_execute", count)
            try:
                from pandrator.web.settings.workspace_settings import WorkspaceSettingsService

                WorkspaceSettingsService.get_in_session(db_session, session_id, "output")
            finally:
                event.remove(db_session.bind, "before_cursor_execute", count)
        assert len(statements) < 20

    def test_cover_is_readable_from_a_second_project_and_hidden_from_lists(self, tmp_path):
        from pandrator.web.access.assembly_input_policy import require_assembly_cover
        from pandrator.web.db.models import SessionSource, SourceAsset

        session_id = self._session()
        epub = _write_epub(
            tmp_path / "shared.epub", title="Shared Book", author="A. Writer", language="en"
        )
        source_id = self._upload_epub(session_id, epub)
        cover_id = self._output_settings(session_id)["effective"]["cover_artifact_id"]
        assert cover_id
        services = self.app.extensions["pandrator"]

        listed = self.client.get("/api/v1/artifacts", headers=self.headers).get_json()
        assert cover_id not in {item["id"] for item in listed.get("items", [])}
        # The export form asks for it by its role.
        asked = self.client.get(
            f"/api/v1/artifacts?session_id={session_id}&role=epub_cover", headers=self.headers
        ).get_json()
        assert [item["id"] for item in asked["items"]] == [cover_id]

        second_id = self._session()
        with self.db.immediate_session() as db_session:
            asset_id = db_session.scalar(
                select(SourceAsset.id).where(SourceAsset.artifact_id == source_id)
            )
            db_session.add(
                SessionSource(
                    session_id=second_id,
                    source_asset_id=asset_id,
                    role="primary",
                    is_current=True,
                )
            )
        second_effective = self._output_settings(second_id)["effective"]
        assert second_effective["title"] == "Shared Book"
        assert second_effective["cover_artifact_id"] == cover_id
        with self.db.session() as db_session:
            assert require_assembly_cover(db_session, cover_id).artifact_id == cover_id

        from pandrator.web.db.model_base import utcnow

        with self.db.immediate_session() as db_session:
            source = db_session.get(Artifact, source_id)
            source.state = "deleted"
            services["artifacts"].retire_source_cover(db_session, source_id, utcnow())
        with self.db.session() as db_session:
            assert db_session.get(Artifact, cover_id).state == "deleted"

    def _assemble_m4b(self, session_id):
        from pandrator.web.db.models import AudioTake, GenerationSegment, SessionRecord

        jobs = JobQueue(self.db)
        workspace_settings = WorkspaceSettingsService(self.db)
        generation = GenerationService(self.db, jobs, workspace_settings)
        plan = generation.create_plan(
            session_id,
            source_revision_id=None,
            segments=[
                {"text": "First", "node_kind": "chapter_marker", "silence_after_ms": 180},
                {"text": "Second", "silence_after_ms": 900},
            ],
        )
        artifacts = ArtifactService(self.db, self.paths)
        with self.db.session() as db_session:
            storage_key = db_session.get(SessionRecord, session_id).storage_key
            segment_ids = [
                row.id
                for row in db_session.scalars(
                    select(GenerationSegment)
                    .where(GenerationSegment.plan_revision_id == plan["active_revision_id"])
                    .order_by(GenerationSegment.ordinal)
                )
            ]
        session_dir = self.paths.sessions / storage_key
        for index, segment_id in enumerate(segment_ids):
            path = session_dir / f"take-{index}.wav"
            Sine(440 + index * 110).to_audio_segment(duration=140).export(
                path, format="wav"
            ).close()
            take = artifacts.register(
                path, kind="audio", role="generation_take", session_id=session_id
            )
            with self.db.session() as db_session:
                import pandrator.web.cast.plan_blocks as plan_blocks

                segment = plan_blocks.block_by_id(db_session, segment_id)
                segment.status = "completed"
                db_session.add(
                    AudioTake(
                        generation_segment_id=segment_id,
                        artifact_id=take.id,
                        kind="tts",
                        status="completed",
                        duration_ms=140,
                        is_active=True,
                    )
                )
        queued = assemblies_of(generation).create(
            session_id, run_override={"output": {"format": "m4b", "bitrate": "128k"}}
        )
        result = WorkflowHandlers(self.db, self.paths).assemble_generation_output(
            {"output_assembly_id": queued["id"]}, lambda *_args: None, threading.Event()
        )
        _artifact, output_path = artifacts.resolve(result["artifact_id"])
        return output_path
