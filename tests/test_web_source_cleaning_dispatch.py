import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from threading import Event, Thread
from unittest.mock import patch

import pymupdf
from sqlalchemy import select, update

from pandrator.logic import source_cleaning
from pandrator.logic.source_cleaning import SourceBlock, SourceDocument
from pandrator.logic.source_cleaning.agent import execute_tool_action
from pandrator.logic.source_cleaning.deterministic import (
    EpubExtractionResult,
    EpubSourceProbe,
    extract_epub_with_diagnostics,
)
from pandrator.logic.source_cleaning.left_out import read_left_out
from pandrator.logic.source_cleaning.pdf_text_adapter import build_source_document_from_text
from pandrator.web.accounts.auth import BootstrapTokenStore
from pandrator.web.api import create_app
from pandrator.web.db.models import (
    Artifact,
    SessionRecord,
    SessionSource,
    SourceAsset,
    SourceCleaningDispatchBatch,
    SourceCleaningDispatchRun,
)
from pandrator.web.dispatch.dispatch import DispatchError
from pandrator.web.dispatch.dispatch_schemas import (
    SourceCleaningDispatchBatchClaimResponse,
    SourceCleaningDispatchBatchSubmitResponse,
)
from pandrator.web.dispatch.source_cleaning_dispatch import (
    _applicable_operation,
    _build_phase_packets,
)
from pandrator.web.sources.source_left_out import insert_passages, set_choices
from tests.left_out_assertions import (
    assert_before_matches_cleaned_text,
    assert_each_goes_back_to_its_own_place,
    assert_words_accounted_for,
)
from tests.recognition_test_support import calls, has_ended, install_recognition
from tests.test_source_cleaning_keeps_text import write_book
from tests.web_test_support import prepare_web_test_data_root


class SourceCleaningProposalNarrowingTests(unittest.TestCase):
    def test_passive_selector_proposal_is_dropped_unless_it_is_narrow_and_valid(self):
        document = build_source_document_from_text(
            "\n".join(f"Story line {number}." for number in range(1, 11)),
            filename="sample.pdf",
        )

        self.assertIsNone(
            _applicable_operation(
                document,
                {"op": "delete_by_selector", "selector": {"file": "toc.xhtml"}},
            )
        )
        self.assertIsNone(
            _applicable_operation(
                document,
                {"op": "delete_by_selector", "selector": {"exclude_tags": ["p"]}},
            )
        )
        kept = _applicable_operation(
            document,
            {"op": "delete_by_selector", "selector": {"text_regex": "^Story line 1\\."}},
        )
        self.assertIsNotNone(kept)


class SourceCleaningDispatchWebTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        prepare_web_test_data_root(self.temporary.name)
        bootstrap = BootstrapTokenStore()
        self.app = create_app(
            data_root=self.temporary.name,
            testing=True,
            bootstrap_tokens=bootstrap,
            background_maintenance=False,
        )
        self.client = self.app.test_client()
        token = bootstrap.issue()
        self.csrf = self.client.post("/api/v1/auth/bootstrap", json={"token": token}).get_json()[
            "csrf_token"
        ]
        self.extension = self.app.extensions["pandrator"]

    def tearDown(self):
        self.extension["database"].dispose()
        self.temporary.cleanup()

    def _headers(self, key: str | None = None):
        headers = {"X-CSRF-Token": self.csrf}
        if key:
            headers["Idempotency-Key"] = key
        return headers

    def _source(self, documents=None):
        session = self.extension["sessions"].create(
            "Passive EPUB",
            workflow_kind="audiobook",
            source_language="en",
        )
        directory = self.extension["paths"].sessions / session.storage_key
        directory.mkdir(parents=True, exist_ok=True)
        source_path = directory / "book.epub"
        if documents:
            write_book(source_path, documents)
        else:
            source_path.write_bytes(b"test-epub-placeholder")
        artifact = self.extension["artifacts"].register(
            source_path,
            kind="source",
            role="upload",
            session_id=session.id,
            metadata={"original_filename": "book.epub"},
        )
        source_asset = self.extension["source_library"].ensure_for_artifact(
            artifact.id,
            display_name="book.epub",
            kind="epub",
        )
        self.extension["source_library"].attach(session.id, source_asset.id)
        return session.id, artifact.id

    @staticmethod
    def _document(source_path: str) -> SourceDocument:
        return SourceDocument(
            source_type="epub_cleaned_text",
            source_path=source_path,
            filename="book.epub",
            language="en",
            metadata_candidates={
                "title": [{"value": "A Test Book", "source": "epub"}],
            },
            nav_titles=["Chapter One"],
            blocks=[
                SourceBlock(
                    block_id="block-0",
                    text="Table of Contents",
                    line_start=1,
                    line_end=1,
                    source_index=0,
                    href="toc.xhtml",
                    tag="nav",
                    role_candidates=["toc", "navigation"],
                ),
                SourceBlock(
                    block_id="block-1",
                    text="Chapter One",
                    line_start=2,
                    line_end=2,
                    source_index=1,
                    href="chapter-1.xhtml",
                    tag="h1",
                    role_candidates=["chapter_heading"],
                ),
                SourceBlock(
                    block_id="block-2",
                    text="Copyright 2026 Example Publisher",
                    line_start=3,
                    line_end=3,
                    source_index=2,
                    href="chapter-1.xhtml",
                    tag="p",
                    role_candidates=["copyright", "boilerplate"],
                ),
                SourceBlock(
                    block_id="block-3",
                    text="The narra tive begins here.",
                    line_start=4,
                    line_end=4,
                    source_index=3,
                    href="chapter-1.xhtml",
                    tag="p",
                ),
            ],
        )

    def _create(self, session_id: str, source_id: str):
        response = self.client.post(
            f"/api/v1/sessions/{session_id}/source-cleaning-dispatch-runs",
            json={
                "source_artifact_id": source_id,
                "instructions": "Preserve the author's voice.",
                "evidence_limit": 2_000,
            },
            headers=self._headers(f"source-cleaning-create-{session_id}"),
        )
        self.assertEqual(202, response.status_code, response.get_json())
        return response.get_json()

    def test_epub_modes_are_captured_in_dispatch_hash_and_job_input(self):
        session_id, source_id = self._source()
        settings_path = f"/api/v1/sessions/{session_id}/settings/source_cleaning"
        settings = self.client.get(settings_path).get_json()
        updated = self.client.put(
            settings_path,
            headers={
                **self._headers(),
                "If-Match": f'"{settings["revision"]}"',
            },
            json={
                "value": {
                    "epub_table_mode": "rows",
                    "epub_image_mode": "descriptions",
                },
            },
        )
        self.assertEqual(200, updated.status_code, updated.get_json())

        def create_run(body: dict[str, str], key: str) -> dict[str, object]:
            response = self.client.post(
                f"/api/v1/sessions/{session_id}/source-cleaning-dispatch-runs",
                json={"source_artifact_id": source_id, **body},
                headers=self._headers(key),
            )
            self.assertEqual(202, response.status_code, response.get_json())
            return response.get_json()

        inherited = create_run({}, "epub-modes-inherited")
        explicit = create_run(
            {"epub_table_mode": "skip", "epub_image_mode": "captions"},
            "epub-modes-explicit",
        )
        database = self.extension["database"]
        with database.session() as session:
            inherited_run = session.get(SourceCleaningDispatchRun, inherited["run_id"])
            explicit_run = session.get(SourceCleaningDispatchRun, explicit["run_id"])
            inherited_settings = dict(inherited_run.settings_json or {})
            explicit_settings = dict(explicit_run.settings_json or {})
            inherited_hash = inherited_run.input_hash
            explicit_hash = explicit_run.input_hash
        self.assertEqual("rows", inherited_settings["epub_table_mode"])
        self.assertEqual("descriptions", inherited_settings["epub_image_mode"])
        self.assertEqual("skip", explicit_settings["epub_table_mode"])
        self.assertEqual("captions", explicit_settings["epub_image_mode"])
        self.assertNotEqual(inherited_hash, explicit_hash)

        changed = self.client.put(
            settings_path,
            headers={
                **self._headers(),
                "If-Match": f'"{updated.get_json()["revision"]}"',
            },
            json={
                "value": {
                    "epub_table_mode": "headers",
                    "epub_image_mode": "skip",
                },
            },
        )
        self.assertEqual(200, changed.status_code, changed.get_json())

        document = self._document("book.epub")
        with (
            patch(
                "pandrator.web.dispatch.source_cleaning_dispatch.extract_epub_with_diagnostics",
                return_value=EpubExtractionResult.success(document.plain_text()),
            ) as extract,
            patch(
                "pandrator.web.dispatch.source_cleaning_dispatch.source_cleaning."
                "build_cleaned_epub_source_document",
                return_value=document,
            ),
            patch(
                "pandrator.web.dispatch.source_cleaning_dispatch.source_cleaning."
                "propose_embedded_chapter_operations",
                return_value=[],
            ),
        ):
            self.extension["source_cleaning_dispatch"].prepare_run(
                inherited["run_id"], lambda *_args: None, Event()
            )
        self.assertEqual("rows", extract.call_args.kwargs["epub_table_mode"])
        self.assertEqual("descriptions", extract.call_args.kwargs["epub_image_mode"])

    def test_legacy_epub_dispatch_run_defaults_to_rows_and_skip(self):
        session_id, source_id = self._source()
        created = self._create(session_id, source_id)
        database = self.extension["database"]
        with database.session() as session:
            run = session.get(SourceCleaningDispatchRun, created["run_id"])
            legacy_settings = dict(run.settings_json or {})
            legacy_settings.pop("epub_table_mode", None)
            legacy_settings.pop("epub_image_mode", None)
            run.settings_json = legacy_settings

        document = self._document("book.epub")
        with (
            patch(
                "pandrator.web.dispatch.source_cleaning_dispatch.extract_epub_with_diagnostics",
                return_value=EpubExtractionResult.success(document.plain_text()),
            ) as extract,
            patch(
                "pandrator.web.dispatch.source_cleaning_dispatch.source_cleaning."
                "build_cleaned_epub_source_document",
                return_value=document,
            ),
            patch(
                "pandrator.web.dispatch.source_cleaning_dispatch.source_cleaning."
                "propose_embedded_chapter_operations",
                return_value=[],
            ),
        ):
            prepared = self.extension["source_cleaning_dispatch"].prepare_run(
                created["run_id"], lambda *_args: None, Event()
            )

        self.assertEqual("ready", prepared["status"])
        self.assertEqual("rows", extract.call_args.kwargs["epub_table_mode"])
        self.assertEqual("skip", extract.call_args.kwargs["epub_image_mode"])

    def test_a_run_ended_while_its_text_is_read_stays_ended(self):
        session_id, source_id = self._source()
        created = self._create(session_id, source_id)
        document = self._document("book.epub")

        def read_and_be_ended(*_args, **_kwargs):
            ended = self.client.post(
                f"/api/v1/source-cleaning-dispatch-runs/{created['run_id']}/terminate",
                json={"action": "cancelled", "reason": "No longer needed."},
                headers=self._headers("end-while-preparing"),
            )
            self.assertEqual(200, ended.status_code, ended.get_json())
            return document

        with (
            patch(
                "pandrator.web.dispatch.source_cleaning_dispatch.extract_epub_with_diagnostics",
                return_value=EpubExtractionResult.success(document.plain_text()),
            ),
            patch(
                "pandrator.web.dispatch.source_cleaning_dispatch.source_cleaning."
                "build_cleaned_epub_source_document",
                side_effect=read_and_be_ended,
            ),
            self.assertRaises(DispatchError) as refused,
        ):
            self.extension["source_cleaning_dispatch"].prepare_run(
                created["run_id"], lambda _fraction, _message: None, Event()
            )
        self.assertEqual("run_terminated", refused.exception.code)
        with self.extension["database"].session() as session:
            run = session.get(SourceCleaningDispatchRun, created["run_id"])
            self.assertEqual("cancelled", run.status)
            self.assertEqual(
                [],
                list(
                    session.scalars(
                        select(SourceCleaningDispatchBatch.id).where(
                            SourceCleaningDispatchBatch.dispatch_run_id == run.id
                        )
                    )
                ),
            )

    def test_cancelling_ends_the_reading_of_a_scan(self):
        workspace = Path(self.temporary.name) / "computer"
        slot = install_recognition(workspace, "read", "wait")
        session = self.extension["sessions"].create(
            "Scan", workflow_kind="audiobook", source_language="en"
        )
        path = self.extension["paths"].sessions / session.storage_key / "scan.pdf"
        path.parent.mkdir(parents=True, exist_ok=True)
        with pymupdf.open() as pdf:
            picture = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 60, 80), False)
            for _index in range(3):
                page = pdf.new_page()
                page.insert_image(page.rect, pixmap=picture)
            pdf.save(path)
        source = self.extension["artifacts"].register(
            path, kind="source", role="upload", session_id=session.id
        )
        asset = self.extension["source_library"].ensure_for_artifact(
            source.id, display_name="scan.pdf", kind="pdf"
        )
        self.extension["source_library"].attach(session.id, asset.id)
        created = self._create(session.id, source.id)
        cancelled = Event()

        def cancel():
            for _attempt in range(3000):
                if (slot / "waiting").exists() or cancelled.wait(0.01):
                    break
            cancelled.set()

        watcher = Thread(target=cancel)
        watcher.start()
        with patch.dict(os.environ, {"PANDRATOR_WORKSPACE": str(workspace)}):
            result = self.extension["source_cleaning_dispatch"].prepare_run(
                created["run_id"], lambda _fraction, _message: None, cancelled
            )
        cancelled.set()
        watcher.join()

        self.assertEqual("cancelled", result["status"])
        self.assertEqual(2, len(calls(slot)))
        self.assertTrue(has_ended(calls(slot)[1][0]))
        with self.extension["database"].session() as database:
            run = database.get(SourceCleaningDispatchRun, created["run_id"])
            self.assertEqual(("cancelled", "preparation_cancelled"), (run.status, run.error_code))

    def test_epub_dispatch_prepares_without_provider_and_materializes_clean_text(self):
        session_id, source_id = self._source()
        created = self._create(session_id, source_id)
        self.assertEqual("preparing", created["status"])
        self.assertTrue(created["job_id"])

        premature = self.client.post(
            f"/api/v1/source-cleaning-dispatch-runs/{created['run_id']}/claim",
            json={},
            headers=self._headers("source-cleaning-premature-claim"),
        )
        self.assertEqual(409, premature.status_code)
        self.assertEqual("run_preparing", premature.get_json()["error"]["code"])

        document = self._document("book.epub")
        chapter_operation = {
            "op": "mark_chapter",
            "block_id": "block-1",
            "title": "Chapter One",
            "reason": "EPUB navigation heading",
            "confidence": 0.95,
        }
        with (
            patch(
                "pandrator.web.dispatch.source_cleaning_dispatch.extract_epub_with_diagnostics",
                return_value=EpubExtractionResult.success(document.plain_text()),
            ),
            patch(
                "pandrator.web.dispatch.source_cleaning_dispatch.source_cleaning."
                "build_cleaned_epub_source_document",
                return_value=document,
            ),
            patch(
                "pandrator.web.dispatch.source_cleaning_dispatch.source_cleaning."
                "propose_embedded_chapter_operations",
                return_value=[chapter_operation],
            ),
            patch(
                "pandrator.web.providers.provider_settings.build_llm_settings",
                side_effect=AssertionError("Passive preparation called a provider."),
            ),
        ):
            prepared = self.extension["source_cleaning_dispatch"].prepare_run(
                created["run_id"], lambda _fraction, _message: None, Event()
            )
        self.assertEqual("ready", prepared["status"])
        self.assertEqual(5, prepared["batch_count"])

        final = None
        for ordinal in range(5):
            claim = self.client.post(
                f"/api/v1/source-cleaning-dispatch-runs/{created['run_id']}/claim",
                json={"lease_seconds": 900},
                headers=self._headers(f"source-cleaning-claim-{ordinal}"),
            )
            self.assertEqual(200, claim.status_code, claim.get_json())
            claimed = claim.get_json()
            SourceCleaningDispatchBatchClaimResponse.model_validate(claimed)
            phase = claimed["task"]["phase"]
            decisions = [
                {
                    "operation_id": proposal["operation_id"],
                    "verdict": "accept",
                }
                for proposal in claimed["batch"]["proposals"]
            ]
            operations = []
            if phase == "navigation":
                self.assertIn("block-0", claimed["batch"]["valid_block_ids"])
                operations.append(
                    {
                        "op": "delete_blocks",
                        "block_ids": ["block-0"],
                        "reason": "Navigation label, not narration.",
                    }
                )
            if phase == "boilerplate":
                self.assertNotIn("block-0", claimed["batch"]["valid_block_ids"])
                self.assertIn("block-2", claimed["batch"]["valid_block_ids"])
                operations.append(
                    {
                        "op": "delete_blocks",
                        "block_ids": ["block-2"],
                        "reason": "Publisher boilerplate, not narration.",
                    }
                )
            if phase == "text_repair":
                self.assertIn("block-3", claimed["batch"]["valid_block_ids"])
                operations.append(
                    {
                        "op": "replace_block",
                        "block_id": "block-3",
                        "replacement": "The narrative begins here.",
                        "reason": "Repair an extraction split inside a word.",
                    }
                )
            submitted = self.client.post(
                f"/api/v1/source-cleaning-dispatch-batches/{claimed['batch_id']}/submit",
                json={
                    "lease_token": claimed["lease_token"],
                    "result": {
                        "kind": "source_cleaning",
                        "phase": phase,
                        "decisions": decisions,
                        "operations": operations,
                        "summary": f"Reviewed {phase}.",
                        "confidence": 0.9,
                    },
                },
                headers=self._headers(f"source-cleaning-submit-{ordinal}"),
            )
            self.assertEqual(200, submitted.status_code, submitted.get_json())
            final = submitted.get_json()
            SourceCleaningDispatchBatchSubmitResponse.model_validate(final)
            replayed_claim = self.client.post(
                f"/api/v1/source-cleaning-dispatch-runs/{created['run_id']}/claim",
                json={"lease_seconds": 900},
                headers=self._headers(f"source-cleaning-claim-{ordinal}"),
            )
            self.assertEqual(200, replayed_claim.status_code)
            self.assertEqual(claimed["lease_token"], replayed_claim.get_json()["lease_token"])
            self.assertEqual("completed", replayed_claim.get_json()["batch_status"])

        assert final is not None
        self.assertEqual("completed", final["run_status"])
        self.assertTrue(final["finalized"])
        self.assertEqual(4, final["accepted_operation_count"])
        with self.extension["database"].session() as session:
            artifact = session.get(Artifact, final["result_artifact_id"])
            self.assertIsNotNone(artifact)
            assert artifact is not None
            output = Path(self.extension["paths"].managed_path(artifact.relative_path)).read_text(
                encoding="utf-8"
            )
        self.assertIn("[[Chapter]]Chapter One", output)
        self.assertIn("The narrative begins here.", output)
        self.assertNotIn("Table of Contents", output)
        self.assertNotIn("Copyright 2026", output)

    def test_epub_dispatch_lists_what_the_extraction_left_out(self):
        legal = "Copyright 1901 by Example Press. All rights reserved."
        advert = "Also by this author: The Lighthouse, The Ferry and The Long Quay."
        chapters = [
            f"<h1>Chapter {number}</h1><p>Morning {number} came slowly over the old harbour.</p>"
            f"{middle}<p>Evening {number} found the same people on the same quay.</p>"
            for number, middle in enumerate(
                (f"<p>{legal}</p>", f"<p>{advert}</p>", f"<p>{legal}</p>"), 1
            )
        ]
        session_id, source_id = self._source(
            [(f"c{number}.xhtml", body) for number, body in enumerate(chapters)]
        )
        with self.extension["database"].session() as session:
            path = self.extension["paths"].managed_path(
                session.get(Artifact, source_id).relative_path
            )
        extraction = extract_epub_with_diagnostics(str(path))
        self.assertEqual([legal, legal], [entry.text for entry in extraction.left_out])
        source = insert_passages(extraction.text, list(extraction.left_out))[0]

        run_id = self._create(session_id, source_id)["run_id"]
        prepared = self.extension["source_cleaning_dispatch"].prepare_run(
            run_id, lambda _fraction, _message: None, Event()
        )
        final = {}
        for ordinal in range(prepared["batch_count"]):
            claimed = self.client.post(
                f"/api/v1/source-cleaning-dispatch-runs/{run_id}/claim",
                json={"lease_seconds": 900},
                headers=self._headers(f"left-out-claim-{ordinal}"),
            ).get_json()
            operations = [
                {
                    "op": "delete_blocks",
                    "block_ids": [block["block_id"]],
                    "reason": "An advertisement.",
                }
                for block in claimed["batch"]["evidence"]["candidate_blocks"]
                if claimed["task"]["phase"] == "text_repair" and advert in block["text"]
            ]
            submitted = self.client.post(
                f"/api/v1/source-cleaning-dispatch-batches/{claimed['batch_id']}/submit",
                json={
                    "lease_token": claimed["lease_token"],
                    "result": {
                        "kind": "source_cleaning",
                        "phase": claimed["task"]["phase"],
                        "decisions": [
                            {"operation_id": proposal["operation_id"], "verdict": "accept"}
                            for proposal in claimed["batch"]["proposals"]
                        ],
                        "operations": operations,
                        "summary": "Reviewed.",
                        "confidence": 0.9,
                    },
                },
                headers=self._headers(f"left-out-submit-{ordinal}"),
            )
            self.assertEqual(200, submitted.status_code, submitted.get_json())
            final = submitted.get_json()
        self.assertEqual("completed", final["run_status"])

        with self.extension["database"].session() as session:
            clean = session.get(Artifact, final["result_artifact_id"])
            left_list = session.scalar(
                select(Artifact).where(
                    Artifact.session_id == session_id, Artifact.role == "left_out_list"
                )
            )
            managed = self.extension["paths"].managed_path
            cleaned = managed(clean.relative_path).read_text(encoding="utf-8")
            left_out = read_left_out(managed(left_list.relative_path))
            metadata = clean.metadata_json
        self.assertEqual([legal, advert, legal], [entry.text for entry in left_out])
        assert_words_accounted_for(source, cleaned, left_out)
        assert_before_matches_cleaned_text(cleaned, left_out)
        whole = assert_each_goes_back_to_its_own_place(source, cleaned, left_out)
        self.assertEqual(
            source.replace("[[Chapter]]", "").split(), whole.replace("[[Chapter]]", "").split()
        )
        self.assertEqual(len(source.split()), metadata["left_out_source_words"])

        # A run prepared by an older version knows nothing of the extraction.
        older = self._document("book.epub").to_dict()
        older.pop("left_out")
        self.assertEqual([], SourceDocument.from_dict(older).left_out)

    def test_epub_dispatch_fails_before_artifacts_or_batches_for_encrypted_input(self):
        session_id, source_id = self._source()
        created = self._create(session_id, source_id)
        result = EpubExtractionResult(
            text="",
            category="encrypted",
            error_code="epub_encrypted",
            message="Encrypted narrative resources require keys.",
            probe=EpubSourceProbe(
                narrative_document_count=1,
                encrypted_narrative_resources=("EPUB/body.xhtml",),
            ),
        )

        with (
            patch(
                "pandrator.web.dispatch.source_cleaning_dispatch.extract_epub_with_diagnostics",
                return_value=result,
            ),
            self.assertRaises(DispatchError) as raised,
        ):
            self.extension["source_cleaning_dispatch"].prepare_run(
                created["run_id"], lambda _fraction, _message: None, Event()
            )

        self.assertEqual("epub_encrypted", raised.exception.code)
        with self.extension["database"].session() as db_session:
            run = db_session.get(SourceCleaningDispatchRun, created["run_id"])
            self.assertIsNotNone(run)
            assert run is not None
            self.assertEqual("failed", run.status)
            self.assertEqual("epub_encrypted", run.error_code)
            self.assertIsNone(run.baseline_artifact_id)
            self.assertIsNone(run.index_artifact_id)
            batches = list(
                db_session.scalars(
                    select(SourceCleaningDispatchBatch).where(
                        SourceCleaningDispatchBatch.dispatch_run_id == run.id
                    )
                )
            )
            self.assertFalse(batches)

    def test_a_book_without_text_is_refused_as_in_the_native_run(self):
        pdf = pymupdf.open()
        picture = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 60, 80))
        picture.clear_with(200)
        page = pdf.new_page()
        page.insert_image(page.rect, pixmap=picture)
        scan = pdf.tobytes()
        pdf.close()
        response = self.client.post(
            "/api/v1/sessions",
            json={"name": "Scan", "workflow_kind": "audiobook", "source_language": "en"},
            headers=self._headers(),
        )
        session_id = response.get_json()["id"]
        upload = self.client.post(
            "/api/v1/uploads",
            data={"session_id": session_id, "file": (io.BytesIO(scan), "scan.pdf")},
            headers=self._headers(),
        )
        self.assertEqual(201, upload.status_code, upload.get_json())
        source_id = upload.get_json()["artifact_id"]
        settings = {"pdf_ocr_mode": "off"}
        with self.assertRaises(ValueError) as native:
            self.extension["workflow_handlers"].clean_source(
                {"session_id": session_id, "source_artifact_id": source_id, "settings": settings},
                lambda *_args: None,
                Event(),
            )

        created = self.client.post(
            f"/api/v1/sessions/{session_id}/source-cleaning-dispatch-runs",
            json={"source_artifact_id": source_id, **settings},
            headers=self._headers("scan-without-text"),
        )
        self.assertEqual(202, created.status_code, created.get_json())
        run_id = created.get_json()["run_id"]
        with self.assertRaises(DispatchError) as raised:
            self.extension["source_cleaning_dispatch"].prepare_run(
                run_id, lambda _fraction, _message: None, Event()
            )

        self.assertIn("text recognition (OCR) is switched off", str(native.exception))
        self.assertTrue(str(native.exception).startswith("scan.pdf has no text of its own"))
        self.assertEqual(str(native.exception), str(raised.exception))
        with self.extension["database"].session() as db_session:
            run = db_session.get(SourceCleaningDispatchRun, run_id)
            assert run is not None
            self.assertEqual("failed", run.status)
            self.assertEqual(str(native.exception), run.error_message)
            self.assertIsNone(run.index_artifact_id)
            self.assertFalse(
                db_session.scalars(
                    select(SourceCleaningDispatchBatch).where(
                        SourceCleaningDispatchBatch.dispatch_run_id == run.id
                    )
                ).all()
            )

    def test_leased_inspection_search_promotes_returned_blocks(self):
        session_id, source_id = self._source()
        created = self._create(session_id, source_id)
        document = self._document("book.epub")
        document.blocks.extend(
            SourceBlock(
                block_id=f"filler-{index}",
                text=f"Filler paragraph {index}.",
                line_start=10 + index,
                line_end=10 + index,
                source_index=10 + index,
                href="chapter-1.xhtml",
                tag="p",
            )
            for index in range(50)
        )
        document.blocks.append(
            SourceBlock(
                block_id="distant-defect",
                text="A uniquely bro ken extraction.",
                line_start=100,
                line_end=100,
                source_index=100,
                href="chapter-2.xhtml",
                tag="p",
            )
        )
        with (
            patch(
                "pandrator.web.dispatch.source_cleaning_dispatch.extract_epub_with_diagnostics",
                return_value=EpubExtractionResult.success(document.plain_text()),
            ),
            patch(
                "pandrator.web.dispatch.source_cleaning_dispatch.source_cleaning."
                "build_cleaned_epub_source_document",
                return_value=document,
            ),
            patch(
                "pandrator.web.dispatch.source_cleaning_dispatch.source_cleaning."
                "propose_embedded_chapter_operations",
                return_value=[],
            ),
        ):
            self.extension["source_cleaning_dispatch"].prepare_run(
                created["run_id"], lambda _fraction, _message: None, Event()
            )
        claim = self.client.post(
            f"/api/v1/source-cleaning-dispatch-runs/{created['run_id']}/claim",
            json={},
            headers=self._headers("source-cleaning-inspect-claim"),
        ).get_json()
        self.assertNotIn("distant-defect", claim["batch"]["valid_block_ids"])
        accepted = claim["task"]["inspection"]["arguments"]
        self.assertEqual(
            "start_line, end_line, before, after, around_hit_id, max_blocks", accepted["preview"]
        )
        self.assertIn("commands", accepted["batch"])

        misnamed = self.client.post(
            f"/api/v1/source-cleaning-dispatch-batches/{claim['batch_id']}/inspect",
            json={
                "lease_token": claim["lease_token"],
                "action": "batch",
                "arguments": {
                    "commands": [
                        {"action": "preview", "arguments": {"start": 100}},
                        {"action": "inspect_block", "arguments": {"block_id": "block-1"}},
                    ]
                },
                "view": "baseline",
            },
            headers=self._headers("source-cleaning-inspect-misnamed"),
        ).get_json()
        self.assertEqual(
            [("preview", ["start"])],
            [(item["action"], item["ignored"]) for item in misnamed["ignored_arguments"]],
        )
        self.assertIn("start_line", misnamed["ignored_arguments"][0]["accepted"])

        response = self.client.post(
            f"/api/v1/source-cleaning-dispatch-batches/{claim['batch_id']}/inspect",
            json={
                "lease_token": claim["lease_token"],
                "action": "search",
                "arguments": {"query": "uniquely bro ken", "max_hits": 10},
                "view": "working",
            },
            headers=self._headers("source-cleaning-inspect-search"),
        )
        self.assertEqual(200, response.status_code, response.get_json())
        inspected = response.get_json()
        self.assertEqual(["distant-defect"], inspected["promoted_block_ids"])
        self.assertEqual("distant-defect", inspected["observation"][0]["block_id"])
        self.assertNotIn("ignored_arguments", inspected)
        replay = self.client.post(
            f"/api/v1/source-cleaning-dispatch-batches/{claim['batch_id']}/inspect",
            json={
                "lease_token": claim["lease_token"],
                "action": "search",
                "arguments": {"query": "uniquely bro ken", "max_hits": 10},
                "view": "working",
            },
            headers=self._headers("source-cleaning-inspect-search"),
        )
        self.assertEqual("true", replay.headers.get("Idempotency-Replayed"))
        with self.extension["database"].session() as db_session:
            batch = db_session.get(SourceCleaningDispatchBatch, claim["batch_id"])
            self.assertIsNotNone(batch)
            assert batch is not None
            self.assertIn("distant-defect", batch.input_json["valid_block_ids"])
            self.assertEqual(2, len(batch.input_json["inspection_log"]))

    def test_epub_source_inspection_is_read_only_and_does_not_promote_raw_ids(self):
        session_id, source_id = self._source()
        created = self._create(session_id, source_id)
        document = self._document("book.epub")
        source_document = SourceDocument(
            source_type="epub",
            source_path="book.epub",
            filename="book.epub",
            blocks=[
                SourceBlock(
                    block_id="raw-only",
                    text="An invented raw extraction clue.",
                    line_start=1,
                    line_end=1,
                    href="Text/chapter.xhtml",
                    tag="p",
                    raw_markup="<p>An invented raw extraction clue.</p>",
                )
            ],
        )
        document.attributes["epub_source_inspection_document"] = source_document.to_dict()
        with (
            patch(
                "pandrator.web.dispatch.source_cleaning_dispatch.extract_epub_with_diagnostics",
                return_value=EpubExtractionResult.success(document.plain_text()),
            ),
            patch(
                "pandrator.web.dispatch.source_cleaning_dispatch.source_cleaning."
                "build_cleaned_epub_source_document",
                return_value=document,
            ),
            patch(
                "pandrator.web.dispatch.source_cleaning_dispatch.source_cleaning."
                "propose_embedded_chapter_operations",
                return_value=[],
            ),
        ):
            self.extension["source_cleaning_dispatch"].prepare_run(
                created["run_id"], lambda _fraction, _message: None, Event()
            )

        claim = self.client.post(
            f"/api/v1/source-cleaning-dispatch-runs/{created['run_id']}/claim",
            json={},
            headers=self._headers("source-cleaning-raw-inspect-claim"),
        ).get_json()
        self.assertIn("source", claim["task"]["inspection"]["views"])
        self.assertTrue(claim["batch"]["capabilities"]["raw_source_inspection_available"])

        response = self.client.post(
            f"/api/v1/source-cleaning-dispatch-batches/{claim['batch_id']}/inspect",
            json={
                "lease_token": claim["lease_token"],
                "action": "search",
                "arguments": {"query": "raw extraction clue", "max_hits": 10},
                "view": "source",
            },
            headers=self._headers("source-cleaning-raw-inspect-search"),
        )

        self.assertEqual(200, response.status_code, response.get_json())
        inspected = response.get_json()
        self.assertEqual([], inspected["promoted_block_ids"])
        self.assertEqual(["raw-only"], inspected["source_only_block_ids"])
        with self.extension["database"].session() as db_session:
            batch = db_session.get(SourceCleaningDispatchBatch, claim["batch_id"])
            assert batch is not None
            self.assertNotIn("raw-only", batch.input_json["valid_block_ids"])

    def test_a_waiting_metadata_batch_of_an_earlier_run_counts_as_done(self):
        session_id, source_id = self._source()
        created = self._create(session_id, source_id)
        document = self._document("book.epub")
        with (
            # An earlier version prepared a batch for the metadata phase.
            patch(
                "pandrator.web.dispatch.source_cleaning_dispatch._DISPATCH_PHASE_ORDER",
                ["metadata", "navigation", "text_repair"],
            ),
            patch(
                "pandrator.web.dispatch.source_cleaning_dispatch._build_phase_packets",
                return_value=[],
            ),
            patch(
                "pandrator.web.dispatch.source_cleaning_dispatch.extract_epub_with_diagnostics",
                return_value=EpubExtractionResult.success(document.plain_text()),
            ),
            patch(
                "pandrator.web.dispatch.source_cleaning_dispatch.source_cleaning."
                "build_cleaned_epub_source_document",
                return_value=document,
            ),
            patch(
                "pandrator.web.dispatch.source_cleaning_dispatch.source_cleaning."
                "propose_embedded_chapter_operations",
                return_value=[],
            ),
        ):
            self.extension["source_cleaning_dispatch"].prepare_run(
                created["run_id"], lambda *_args: None, Event()
            )

        claim = self.client.post(
            f"/api/v1/source-cleaning-dispatch-runs/{created['run_id']}/claim",
            json={},
            headers=self._headers("source-cleaning-retired-claim"),
        )

        self.assertEqual(200, claim.status_code, claim.get_json())
        self.assertEqual("navigation", claim.get_json()["task"]["phase"])
        with self.extension["database"].session() as session:
            run = session.get(SourceCleaningDispatchRun, created["run_id"])
            self.assertEqual(1, run.completed_batch_count)

    def test_custom_operation_cannot_target_an_unexposed_block(self):
        session_id, source_id = self._source()
        created = self._create(session_id, source_id)
        document = self._document("book.epub")
        with (
            patch(
                "pandrator.web.dispatch.source_cleaning_dispatch.extract_epub_with_diagnostics",
                return_value=EpubExtractionResult.success(document.plain_text()),
            ),
            patch(
                "pandrator.web.dispatch.source_cleaning_dispatch.source_cleaning."
                "build_cleaned_epub_source_document",
                return_value=document,
            ),
            patch(
                "pandrator.web.dispatch.source_cleaning_dispatch.source_cleaning."
                "propose_embedded_chapter_operations",
                return_value=[],
            ),
        ):
            self.extension["source_cleaning_dispatch"].prepare_run(
                created["run_id"], lambda _fraction, _message: None, Event()
            )
        claim = self.client.post(
            f"/api/v1/source-cleaning-dispatch-runs/{created['run_id']}/claim",
            json={},
            headers=self._headers("source-cleaning-bounded-claim"),
        ).get_json()
        response = self.client.post(
            f"/api/v1/source-cleaning-dispatch-batches/{claim['batch_id']}/submit",
            json={
                "lease_token": claim["lease_token"],
                "result": {
                    "kind": "source_cleaning",
                    "phase": "navigation",
                    "decisions": [],
                    "operations": [
                        {
                            "op": "set_metadata",
                            "metadata": {"unsupported": "nope"},
                        }
                    ],
                },
            },
            headers=self._headers("source-cleaning-bounded-submit"),
        )
        self.assertEqual(422, response.status_code)
        self.assertEqual("invalid_model_response", response.get_json()["error"]["code"])

    def test_submitted_selector_operation_is_refused_in_the_passive_path(self):
        session_id, source_id = self._source()
        created = self._create(session_id, source_id)
        document = self._document("book.epub")
        with (
            patch(
                "pandrator.web.dispatch.source_cleaning_dispatch.extract_epub_with_diagnostics",
                return_value=EpubExtractionResult.success(document.plain_text()),
            ),
            patch(
                "pandrator.web.dispatch.source_cleaning_dispatch.source_cleaning."
                "build_cleaned_epub_source_document",
                return_value=document,
            ),
            patch(
                "pandrator.web.dispatch.source_cleaning_dispatch.source_cleaning."
                "propose_embedded_chapter_operations",
                return_value=[],
            ),
        ):
            self.extension["source_cleaning_dispatch"].prepare_run(
                created["run_id"], lambda _fraction, _message: None, Event()
            )
        claim = self.client.post(
            f"/api/v1/source-cleaning-dispatch-runs/{created['run_id']}/claim",
            json={},
            headers=self._headers("source-cleaning-bounded-claim"),
        ).get_json()
        response = self.client.post(
            f"/api/v1/source-cleaning-dispatch-batches/{claim['batch_id']}/submit",
            json={
                "lease_token": claim["lease_token"],
                "result": {
                    "kind": "source_cleaning",
                    "phase": "navigation",
                    "decisions": [],
                    "operations": [
                        {
                            "op": "delete_by_selector",
                            "selector": {"file": "toc.xhtml"},
                        }
                    ],
                },
            },
            headers=self._headers("source-cleaning-bounded-submit"),
        )
        self.assertEqual(422, response.status_code)
        self.assertEqual("validation_error", response.get_json()["error"]["code"])

    def test_a_deletion_of_nearly_everything_can_still_be_corrected(self):
        session_id, source_id = self._source()
        created = self._create(session_id, source_id)
        document = self._document("book.epub")
        with (
            patch(
                "pandrator.web.dispatch.source_cleaning_dispatch.extract_epub_with_diagnostics",
                return_value=EpubExtractionResult.success(document.plain_text()),
            ),
            patch(
                "pandrator.web.dispatch.source_cleaning_dispatch.source_cleaning."
                "build_cleaned_epub_source_document",
                return_value=document,
            ),
            patch(
                "pandrator.web.dispatch.source_cleaning_dispatch.source_cleaning."
                "propose_embedded_chapter_operations",
                return_value=[],
            ),
        ):
            self.extension["source_cleaning_dispatch"].prepare_run(
                created["run_id"], lambda _fraction, _message: None, Event()
            )

        def claim(key):
            return self.client.post(
                f"/api/v1/source-cleaning-dispatch-runs/{created['run_id']}/claim",
                json={},
                headers=self._headers(key),
            ).get_json()

        def submit(claimed, block_ids, key):
            phase = claimed["batch"]["phase"]
            operations = [{"op": "delete_blocks", "block_ids": block_ids}] if block_ids else []
            return self.client.post(
                f"/api/v1/source-cleaning-dispatch-batches/{claimed['batch_id']}/submit",
                json={
                    "lease_token": claimed["lease_token"],
                    "result": {
                        "kind": "source_cleaning",
                        "phase": phase,
                        "decisions": [
                            {"operation_id": item["operation_id"], "verdict": "reject"}
                            for item in claimed["batch"]["proposals"]
                        ],
                        "operations": operations,
                    },
                },
                headers=self._headers(key),
            )

        first = claim("source-cleaning-share-claim-1")
        self.assertEqual("navigation", first["batch"]["phase"])
        self.assertEqual(200, submit(first, [], "source-cleaning-share-submit-1").status_code)
        second = claim("source-cleaning-share-claim-2")
        everything = second["batch"]["valid_block_ids"]
        refused = submit(second, everything, "source-cleaning-share-submit-2")
        self.assertEqual(422, refused.status_code, refused.get_json())
        self.assertEqual("deletion_too_large", refused.get_json()["error"]["code"])
        accepted = submit(second, everything[:1], "source-cleaning-share-submit-3")
        self.assertEqual(200, accepted.status_code, accepted.get_json())

    def test_an_accepted_candidate_may_not_take_nearly_everything(self):
        session_id, source_id = self._source()
        created = self._create(session_id, source_id)
        document = SourceDocument(
            source_type="epub_cleaned_text",
            source_path="book.epub",
            filename="book.epub",
            blocks=[
                SourceBlock(
                    block_id=f"b{number}",
                    text=text,
                    line_start=number,
                    line_end=number,
                    source_index=number,
                    href="text.xhtml",
                    tag="p",
                )
                for number, text in enumerate(["The bell rang again."] * 10 + ["Silence."], start=1)
            ],
        )
        with (
            patch(
                "pandrator.web.dispatch.source_cleaning_dispatch.extract_epub_with_diagnostics",
                return_value=EpubExtractionResult.success(document.plain_text()),
            ),
            patch(
                "pandrator.web.dispatch.source_cleaning_dispatch.source_cleaning."
                "build_cleaned_epub_source_document",
                return_value=document,
            ),
            patch(
                "pandrator.web.dispatch.source_cleaning_dispatch.source_cleaning."
                "propose_embedded_chapter_operations",
                return_value=[],
            ),
        ):
            self.extension["source_cleaning_dispatch"].prepare_run(
                created["run_id"], lambda _fraction, _message: None, Event()
            )

        def claim(key):
            return self.client.post(
                f"/api/v1/source-cleaning-dispatch-runs/{created['run_id']}/claim",
                json={},
                headers=self._headers(key),
            ).get_json()

        def submit(claimed, verdict, key):
            phase = claimed["batch"]["phase"]
            return self.client.post(
                f"/api/v1/source-cleaning-dispatch-batches/{claimed['batch_id']}/submit",
                json={
                    "lease_token": claimed["lease_token"],
                    "result": {
                        "kind": "source_cleaning",
                        "phase": phase,
                        "decisions": [
                            {"operation_id": item["operation_id"], "verdict": verdict}
                            for item in claimed["batch"]["proposals"]
                        ],
                        "operations": [],
                    },
                },
                headers=self._headers(key),
            )

        for number in range(5):
            batch = claim(f"source-cleaning-candidate-claim-{number}")
            candidates = [
                item
                for item in batch["batch"]["proposals"]
                if item["operation"]["op"] == "delete_blocks"
            ]
            if candidates:
                break
            submitted = submit(batch, "reject", f"source-cleaning-candidate-submit-{number}")
            self.assertEqual(200, submitted.status_code, submitted.get_json())
        self.assertEqual("candidate", candidates[0]["origin"])
        refused = submit(batch, "accept", "source-cleaning-candidate-accept")
        self.assertEqual(422, refused.status_code, refused.get_json())
        error = refused.get_json()["error"]
        self.assertEqual("deletion_too_large", error["code"])
        self.assertIn(f"Reject proposal '{candidates[0]['operation_id']}'", error["message"])
        rejected = submit(batch, "reject", "source-cleaning-candidate-reject")
        self.assertEqual(200, rejected.status_code, rejected.get_json())

    def test_chapter_packet_exposes_heading_candidates_without_proposals(self):
        document = SourceDocument(
            source_type="epub_cleaned_text",
            source_path="book.epub",
            filename="book.epub",
            blocks=[
                SourceBlock(
                    block_id="title",
                    text="UNITARIAN CHRISTIANITY",
                    line_start=1,
                    line_end=1,
                    source_index=0,
                    href="text.xhtml",
                    tag="p",
                    role_candidates=["heading_candidate"],
                ),
                SourceBlock(
                    block_id="body",
                    text="The discourse begins here.",
                    line_start=2,
                    line_end=2,
                    source_index=1,
                    href="text.xhtml",
                    tag="p",
                ),
            ],
        )

        packets = _build_phase_packets(
            document,
            [],
            instructions="Preserve the author's voice.",
            evidence_limit=500,
        )
        chapter_packet = next(packet for packet in packets if packet["phase"] == "chapter_marking")

        self.assertEqual([], chapter_packet["proposals"])
        self.assertIn("title", chapter_packet["valid_block_ids"])
        self.assertEqual(
            "title",
            chapter_packet["evidence"]["heading_candidates"][0]["block_id"],
        )
        self.assertEqual(
            "UNITARIAN CHRISTIANITY",
            chapter_packet["evidence"]["candidate_blocks"][0]["text"],
        )

    def test_pdf_chapter_packet_filters_advisory_deterministic_headings(self):
        document = SourceDocument(
            source_type="pdf_structured",
            source_path="book.pdf",
            filename="book.pdf",
            blocks=[
                SourceBlock(
                    block_id="decorative-title-fragment",
                    text="ARTHUR",
                    line_start=1,
                    line_end=1,
                    source_index=0,
                    page=1,
                    role_candidates=["heading", "deterministic_chapter"],
                ),
                SourceBlock(
                    block_id="chapter",
                    text="CHAPTER I",
                    line_start=2,
                    line_end=2,
                    source_index=1,
                    page=2,
                    role_candidates=["heading", "deterministic_chapter"],
                ),
            ],
        )
        deterministic_operations = [
            {
                "op": "mark_chapter",
                "block_id": block.block_id,
                "title": block.text,
                "reason": "PDF heading style",
            }
            for block in document.blocks
        ]

        packets = _build_phase_packets(
            document,
            deterministic_operations,
            instructions="Preserve the author's voice.",
            evidence_limit=500,
        )
        chapter_packet = next(packet for packet in packets if packet["phase"] == "chapter_marking")

        self.assertEqual(
            ["chapter"],
            [item["operation"]["block_id"] for item in chapter_packet["proposals"]],
        )
        self.assertEqual(
            {"decorative-title-fragment", "chapter"},
            {item["block_id"] for item in chapter_packet["evidence"]["heading_candidates"]},
        )
        self.assertIn("decorative-title-fragment", chapter_packet["valid_block_ids"])

    def test_modern_source_must_still_be_attached(self):
        session_id, source_id = self._source()
        with self.extension["database"].session() as session:
            attachment = session.scalar(
                select(SessionSource)
                .join(SourceAsset, SourceAsset.id == SessionSource.source_asset_id)
                .where(
                    SessionSource.session_id == session_id,
                    SourceAsset.artifact_id == source_id,
                )
            )
            self.assertIsNotNone(attachment)
            assert attachment is not None
            attachment.is_current = False
            attachment.revision += 1
        response = self.client.post(
            f"/api/v1/sessions/{session_id}/source-cleaning-dispatch-runs",
            json={"source_artifact_id": source_id},
            headers=self._headers("source-cleaning-detached-create"),
        )
        self.assertEqual(409, response.status_code)
        self.assertEqual("source_session_mismatch", response.get_json()["error"]["code"])

    def test_terminate_cancels_an_open_run_and_refuses_late_submission(self):
        from pandrator.web.sessions.session_purge import SessionPurgeService

        session_id, source_id = self._source()
        created = self._create(session_id, source_id)
        run_id = created["run_id"]
        document = self._document("book.epub")
        with (
            patch(
                "pandrator.web.dispatch.source_cleaning_dispatch.extract_epub_with_diagnostics",
                return_value=EpubExtractionResult.success(document.plain_text()),
            ),
            patch(
                "pandrator.web.dispatch.source_cleaning_dispatch.source_cleaning."
                "build_cleaned_epub_source_document",
                return_value=document,
            ),
            patch(
                "pandrator.web.dispatch.source_cleaning_dispatch.source_cleaning."
                "propose_embedded_chapter_operations",
                return_value=[],
            ),
        ):
            prepared = self.extension["source_cleaning_dispatch"].prepare_run(
                run_id, lambda _fraction, _message: None, Event()
            )
        self.assertEqual("ready", prepared["status"])
        claimed = self.client.post(
            f"/api/v1/source-cleaning-dispatch-runs/{run_id}/claim",
            json={"lease_seconds": 900},
            headers=self._headers("source-terminate-claim"),
        )
        self.assertEqual(200, claimed.status_code, claimed.get_json())
        terminated = self.client.post(
            f"/api/v1/source-cleaning-dispatch-runs/{run_id}/terminate",
            json={},
            headers=self._headers("source-terminate-cancel"),
        )
        self.assertEqual(200, terminated.status_code, terminated.get_json())
        self.assertEqual("cancelled", terminated.get_json()["status"])
        self.assertEqual("cancelled", terminated.get_json()["termination"]["action"])

        late = self.client.post(
            f"/api/v1/source-cleaning-dispatch-batches/{claimed.get_json()['batch_id']}/submit",
            json={
                "lease_token": claimed.get_json()["lease_token"],
                "result": {
                    "kind": "source_cleaning",
                    "phase": "navigation",
                    "decisions": [],
                },
            },
            headers=self._headers("source-terminate-late-submit"),
        )
        self.assertEqual(409, late.status_code, late.get_json())
        self.assertEqual("run_terminated", late.get_json()["error"]["code"])

        with self.extension["database"].session() as session:
            purge = SessionPurgeService(self.extension["database"], self.extension["paths"])
            self.assertEqual(
                [],
                [
                    blocker
                    for blocker in purge._busy(session, session_id)
                    if "dispatch_runs" in blocker
                ],
            )

    def _prepared_long_run(self, block_count: int, extra_text: str | None = None):
        session_id, source_id = self._source()
        created = self._create(session_id, source_id)
        document = self._document("book.epub")
        document.blocks.extend(
            SourceBlock(
                block_id=f"line-{index}",
                text=f"Story paragraph {index} with ordinary words and a full stop.",
                line_start=10 + index,
                line_end=10 + index,
                source_index=10 + index,
                href="chapter-1.xhtml",
                tag="p",
            )
            for index in range(block_count)
        )
        if extra_text:
            document.blocks.append(
                SourceBlock(
                    block_id="pathological",
                    text=extra_text,
                    line_start=100 + block_count,
                    line_end=100 + block_count,
                    source_index=100 + block_count,
                    href="chapter-1.xhtml",
                    tag="p",
                )
            )
        with (
            patch(
                "pandrator.web.dispatch.source_cleaning_dispatch.extract_epub_with_diagnostics",
                return_value=EpubExtractionResult.success(document.plain_text()),
            ),
            patch(
                "pandrator.web.dispatch.source_cleaning_dispatch.source_cleaning."
                "build_cleaned_epub_source_document",
                return_value=document,
            ),
            patch(
                "pandrator.web.dispatch.source_cleaning_dispatch.source_cleaning."
                "propose_embedded_chapter_operations",
                return_value=[],
            ),
        ):
            self.extension["source_cleaning_dispatch"].prepare_run(
                created["run_id"], lambda _fraction, _message: None, Event()
            )
        return session_id, created["run_id"], document

    def test_a_save_during_a_claim_does_not_wait_for_the_phase_packet(self):
        _session_id, run_id, _document = self._prepared_long_run(60)
        entered, release = Event(), Event()
        original = _build_phase_packets

        def slow_build(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(30))
            return original(*args, **kwargs)

        outcome: dict[str, object] = {}

        def claim():
            outcome["response"] = self.client.post(
                f"/api/v1/source-cleaning-dispatch-runs/{run_id}/claim",
                json={},
                headers=self._headers("source-cleaning-save-during-claim"),
            )

        with patch(
            "pandrator.web.dispatch.source_cleaning_dispatch._build_phase_packets",
            side_effect=slow_build,
        ):
            thread = Thread(target=claim)
            thread.start()
            try:
                self.assertTrue(entered.wait(30))
                # A concurrent save takes the writer while the claim computes
                # its packet under a read snapshot.
                with self.extension["database"].immediate_session(busy_timeout_ms=0) as db_session:
                    db_session.execute(
                        update(SessionRecord)
                        .where(SessionRecord.name == "Passive EPUB")
                        .values(name="Passive EPUB renamed")
                    )
            finally:
                release.set()
            thread.join(30)
        self.assertFalse(thread.is_alive())
        response = outcome["response"]
        self.assertEqual(200, response.status_code, response.get_json())

    def test_what_was_worked_out_before_the_lock_is_not_worked_out_again(self):
        _session_id, run_id, _document = self._prepared_long_run(20)
        module = "pandrator.web.dispatch.source_cleaning_dispatch."
        with (
            patch(module + "_build_phase_packets", wraps=_build_phase_packets) as packets,
            patch(module + "execute_tool_action", wraps=execute_tool_action) as searches,
            patch(
                module + "source_cleaning.validate_cleaning_result",
                wraps=source_cleaning.validate_cleaning_result,
            ) as results,
        ):
            phases = 0
            while (claim := self._claim(run_id, f"once-claim-{phases}")).status_code == 200:
                body = claim.get_json()
                phases += 1
                self.assertEqual(200, self._look(body, f"once-look-{phases}").status_code)
                self.assertEqual(200, self._answer(body, f"once-answer-{phases}").status_code)
        self.assertEqual("completed", self._run(run_id).status)
        self.assertEqual(phases, packets.call_count)
        self.assertEqual(phases, searches.call_count)
        self.assertEqual(1, results.call_count)

    def _to_the_end(self, run_id, key):
        phases = 0
        while (claim := self._claim(run_id, f"{key}-claim-{phases}")).status_code == 200:
            body = claim.get_json()
            if "batch" not in body:
                return body
            phases += 1
            answer = self._answer(body, f"{key}-answer-{phases}")
            self.assertIn(answer.status_code, {200, 202}, answer.get_json())
        return claim.get_json()

    def test_another_name_for_the_book_changes_nothing(self):
        for kept_the_revision in (False, True):
            with self.subTest(kept_the_revision=kept_the_revision):
                session_id, run_id, _document = self._prepared_long_run(5)
                with self.extension["database"].session() as db_session:
                    attached = db_session.scalar(
                        select(SessionSource).where(SessionSource.session_id == session_id)
                    )
                    asset = db_session.get(SourceAsset, attached.source_asset_id)
                    asset_id, revision = asset.id, asset.revision
                    if kept_the_revision:
                        # As runs were stored before 0.23.2.
                        run = db_session.get(SourceCleaningDispatchRun, run_id)
                        snapshot = json.loads(json.dumps(run.selection_snapshot_json))
                        snapshot["source_attachments"][0]["asset_revision"] = revision
                        run.selection_snapshot_json = snapshot
                self.extension["source_library"].rename(asset_id, revision, "Another name")
                self._to_the_end(run_id, f"renamed-{kept_the_revision}")
                self.assertEqual("completed", self._run(run_id).status)

    def test_a_changed_book_ends_the_run_at_the_next_claim(self):
        _session_id, run_id, _document = self._prepared_long_run(5)
        body = self._claim(run_id, "changed-book-claim-1").get_json()
        self.assertEqual(200, self._answer(body, "changed-book-answer-1").status_code)
        with self.extension["database"].session() as db_session:
            run = db_session.get(SourceCleaningDispatchRun, run_id)
            db_session.get(Artifact, run.source_artifact_id).state = "superseded"
        refused = self._claim(run_id, "changed-book-claim-2")
        self.assertEqual(409, refused.status_code, refused.get_json())
        self.assertEqual("source_changed", refused.get_json()["error"]["code"])
        self.assertEqual("failed", self._run(run_id).status)
        late = self._claim(run_id, "changed-book-claim-3").get_json()["error"]
        self.assertIn("create a new one", late["message"])

    def test_a_batch_of_a_run_that_has_failed_is_not_given_out_again(self):
        _session_id, run_id, _document = self._prepared_long_run(5)
        self.assertEqual(200, self._claim(run_id, "failed-run-claim").status_code)
        with self.extension["database"].session() as db_session:
            db_session.get(SourceCleaningDispatchRun, run_id).status = "failed"
        service = self.extension["source_cleaning_dispatch"]
        with (
            self.extension["database"].session() as db_session,
            self.assertRaises(DispatchError) as refused,
        ):
            service.claim_in_session(
                db_session, run_id=run_id, claim_key="failed-run-claim", lease_seconds=900
            )
        self.assertEqual("run_terminated", refused.exception.code)

    def test_a_claim_writes_the_result_that_a_full_disk_prevented(self):
        _session_id, run_id, _document = self._prepared_long_run(5)
        service = self.extension["source_cleaning_dispatch"]
        with patch.object(service, "_materialize", side_effect=OSError("No space left on device")):
            receipt = self._to_the_end(run_id, "full-disk")
        self.assertEqual("finalizing", receipt["run_status"])
        finished = self._claim(run_id, "full-disk-again").get_json()
        self.assertNotIn("batch", finished)
        self.assertTrue(finished["finalized"])
        self.assertTrue(finished["result_artifact_id"])

    def test_a_choice_made_meanwhile_cleans_the_book_again(self):
        session_id, run_id, _document = self._prepared_long_run(20)
        dispatch = self.extension["source_cleaning_dispatch"]
        original = dispatch.prepare_submission
        chosen: list[dict[str, str]] = []

        def choose_meanwhile(*args, **kwargs):
            ahead = original(*args, **kwargs)
            chosen.append({"key": f"chosen-{len(chosen)}"})
            with self.extension["database"].immediate_session() as db_session:
                set_choices(db_session, session_id, chosen)
            return ahead

        module = "pandrator.web.dispatch.source_cleaning_dispatch."
        with (
            patch.object(dispatch, "prepare_submission", choose_meanwhile),
            patch(
                module + "source_cleaning.validate_cleaning_result",
                wraps=source_cleaning.validate_cleaning_result,
            ) as results,
        ):
            phases = 0
            while (claim := self._claim(run_id, f"choice-claim-{phases}")).status_code == 200:
                phases += 1
                answer = self._answer(claim.get_json(), f"choice-answer-{phases}")
                self.assertEqual(200, answer.status_code, answer.get_json())
        self.assertEqual("completed", self._run(run_id).status)
        self.assertEqual(2, results.call_count)

    def _claim(self, run_id, key):
        return self.client.post(
            f"/api/v1/source-cleaning-dispatch-runs/{run_id}/claim",
            json={},
            headers=self._headers(key),
        )

    def _look(self, claim, key):
        return self.client.post(
            f"/api/v1/source-cleaning-dispatch-batches/{claim['batch_id']}/inspect",
            json={
                "lease_token": claim["lease_token"],
                "action": "regex_search",
                "arguments": {"pattern": "^Story paragraph 1", "max_hits": 5},
                "view": "working",
            },
            headers=self._headers(key),
        )

    def _answer(self, claim, key):
        return self.client.post(
            f"/api/v1/source-cleaning-dispatch-batches/{claim['batch_id']}/submit",
            json={
                "lease_token": claim["lease_token"],
                "result": {
                    "kind": "source_cleaning",
                    "phase": claim["task"]["phase"],
                    "decisions": [
                        {"operation_id": item["operation_id"], "verdict": "accept"}
                        for item in claim["task"].get("proposals") or []
                    ],
                    "operations": [],
                },
            },
            headers=self._headers(key),
        )

    def _run(self, run_id):
        with self.extension["database"].snapshot_session() as db_session:
            run = db_session.get(SourceCleaningDispatchRun, run_id)
            assert run is not None
            return run

    def test_a_slow_regex_inspection_finishes_with_a_sentence(self):
        _session_id, run_id, _document = self._prepared_long_run(40, "a" * 6_000 + "!")
        claim = self.client.post(
            f"/api/v1/source-cleaning-dispatch-runs/{run_id}/claim",
            json={},
            headers=self._headers("source-cleaning-slow-regex-claim"),
        ).get_json()
        url = f"/api/v1/source-cleaning-dispatch-batches/{claim['batch_id']}/inspect"
        # The pattern from repro/V03/slow_regex.py no longer hangs under regex.
        repro = self.client.post(
            url,
            json={
                "lease_token": claim["lease_token"],
                "view": "working",
                "action": "regex_search",
                "arguments": {"pattern": "^(\\w+\\s*)+$", "max_hits": 5},
            },
            headers=self._headers("source-cleaning-slow-regex-repro"),
        )
        self.assertEqual(200, repro.status_code, repro.get_json())
        self.assertIsInstance(repro.get_json()["observation"], list)

        with patch("pandrator.logic.source_cleaning.tools.REGEX_SEARCH_TIMEOUT_SECONDS", 0.05):
            for key, payload in (
                (
                    "source-cleaning-slow-regex-direct",
                    {
                        "action": "regex_search",
                        "arguments": {"pattern": "(a+)+b", "max_hits": 5},
                    },
                ),
                (
                    "source-cleaning-slow-regex-search",
                    {
                        "action": "search",
                        "arguments": {
                            "query": "(a+)+b",
                            "mode": "regex",
                            "max_hits": 5,
                        },
                    },
                ),
            ):
                response = self.client.post(
                    url,
                    json={"lease_token": claim["lease_token"], "view": "working", **payload},
                    headers=self._headers(key),
                )
                self.assertEqual(200, response.status_code, response.get_json())
                observation = response.get_json()["observation"]
                self.assertIn("took too long", observation["error"])
                self.assertEqual([], response.get_json()["promoted_block_ids"])

    def test_five_thousand_block_phases_keep_the_same_result(self):
        _session_id, run_id, document = self._prepared_long_run(5_000)
        expected_text = document.plain_text()
        submitted = 0
        while True:
            claim = self.client.post(
                f"/api/v1/source-cleaning-dispatch-runs/{run_id}/claim",
                json={},
                headers=self._headers(f"source-cleaning-long-claim-{submitted}"),
            )
            if claim.status_code == 409:
                self.assertEqual("run_not_claimable", claim.get_json()["error"]["code"])
                break
            self.assertEqual(200, claim.status_code, claim.get_json())
            body = claim.get_json()
            inspected = self.client.post(
                f"/api/v1/source-cleaning-dispatch-batches/{body['batch_id']}/inspect",
                json={
                    "lease_token": body["lease_token"],
                    "action": "regex_search",
                    "arguments": {"pattern": "^Story paragraph 2500", "max_hits": 5},
                    "view": "working",
                },
                headers=self._headers(f"source-cleaning-long-inspect-{submitted}"),
            )
            self.assertEqual(200, inspected.status_code, inspected.get_json())
            self.assertEqual(["line-2500"], inspected.get_json()["promoted_block_ids"])
            submitted += 1
            result = self.client.post(
                f"/api/v1/source-cleaning-dispatch-batches/{body['batch_id']}/submit",
                json={
                    "lease_token": body["lease_token"],
                    "result": {
                        "kind": "source_cleaning",
                        "phase": body["task"]["phase"],
                        "decisions": [],
                        "operations": [],
                    },
                },
                headers=self._headers(f"source-cleaning-long-submit-{submitted}"),
            )
            self.assertEqual(200, result.status_code, result.get_json())
        with self.extension["database"].snapshot_session() as db_session:
            run = db_session.get(SourceCleaningDispatchRun, run_id)
            self.assertIsNotNone(run)
            assert run is not None
            self.assertEqual("completed", run.status)
            artifact = db_session.get(Artifact, run.result_artifact_id)
            self.assertIsNotNone(artifact)
            assert artifact is not None
            cleaned_path = self.extension["paths"].managed_path(artifact.relative_path)
            self.assertEqual(
                expected_text.strip(), cleaned_path.read_text(encoding="utf-8").strip()
            )
