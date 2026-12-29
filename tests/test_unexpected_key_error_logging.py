"""A plain KeyError in a route mapper is written to the log once per place."""

from __future__ import annotations

import logging
import tempfile
import unittest
from unittest.mock import patch

from pandrator.web import generation_recast
from pandrator.web.access.contracts import ProjectNotFound
from pandrator.web.api import create_app


class _LogCollector(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


class UnexpectedKeyErrorLoggingTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.app = create_app(
            data_root=self.temporary.name,
            testing=False,
            background_maintenance=False,
        )
        self.services = self.app.extensions["pandrator"]
        # Windows removes no file that is still open.
        self.addCleanup(self.services["database"].dispose)
        self.session_id = self.services["sessions"].create("Fault project").id
        issued = self.services["auth"].create_api_token(
            "tester", scopes=["app.read", "app.write", "app.run"]
        )
        token = (
            issued
            if isinstance(issued, str)
            else next(item for item in issued if isinstance(item, str) and len(item) > 20)
        )
        self.headers = {"Authorization": "Bearer " + token}
        self.client = self.app.test_client()
        self.collector = _LogCollector()
        self.app.logger.addHandler(self.collector)
        self.addCleanup(self.app.logger.removeHandler, self.collector)

    def test_not_found_exceptions_share_the_not_found_base(self):
        from pandrator.web.access.artifact_policy import ArtifactNotFound
        from pandrator.web.access.contracts import ProjectNotFound, WorkspaceNotFound
        from pandrator.web.access.folder_policy import FolderNotFound
        from pandrator.web.access.job_policy import JobNotFound
        from pandrator.web.access.not_found import NotFound
        from pandrator.web.access.private_transcription_policy import PrivateTranscriptionNotFound
        from pandrator.web.access.session_policy import SessionNotFound
        from pandrator.web.evidence_access import SubtitleEvidenceNotFound
        from pandrator.web.knowledge_access import KnowledgeLedgerNotFound

        for kind in (
            ArtifactNotFound, FolderNotFound, JobNotFound, KnowledgeLedgerNotFound,
            PrivateTranscriptionNotFound, ProjectNotFound, SessionNotFound,
            SubtitleEvidenceNotFound, WorkspaceNotFound,
        ):
            with self.subTest(kind=kind.__name__):
                self.assertTrue(issubclass(kind, NotFound))
                self.assertTrue(issubclass(kind, KeyError))

    def test_plain_key_error_in_a_mapper_is_logged_once_per_place(self):
        def broken(*args, **kwargs):
            return {}["a_key_the_code_forgot"]

        with patch.object(generation_recast, "prepare_recast", broken):
            for _ in range(2):
                response = self.client.post(
                    f"/api/v1/sessions/{self.session_id}/generation-recast/preview",
                    json={},
                    headers=self.headers,
                )
                self.assertEqual(404, response.status_code)
                self.assertEqual("not_found", response.get_json()["error"]["code"])
                self.assertEqual(
                    "Project, plan or audio version not found.",
                    response.get_json()["error"]["message"],
                )
        faults = [
            record for record in self.collector.records
            if "a_key_the_code_forgot" in record.getMessage()
        ]
        self.assertEqual(1, len(faults))
        self.assertEqual(logging.ERROR, faults[0].levelno)
        # The way there, without a second copy of the error that nobody has redacted.
        self.assertIn("in broken", faults[0].getMessage())
        self.assertIsNone(faults[0].exc_info)

    def test_typed_not_found_is_not_logged_as_a_fault(self):
        def missing(*args, **kwargs):
            raise ProjectNotFound()

        with patch.object(generation_recast, "prepare_recast", missing):
            response = self.client.post(
                f"/api/v1/sessions/{self.session_id}/generation-recast/preview",
                json={},
                headers=self.headers,
            )
        self.assertEqual(404, response.status_code)
        self.assertEqual("not_found", response.get_json()["error"]["code"])
        self.assertFalse([
            record for record in self.collector.records
            if record.levelno == logging.ERROR
        ])

    def test_a_refusal_on_purpose_is_no_fault_and_hides_none(self):
        def missing(*args, **kwargs):
            raise KeyError("run-of-the-request")

        def broken(*args, **kwargs):
            return {}["a_key_only_this_test_forgets"]

        for prepare in (missing, broken):
            with patch.object(generation_recast, "prepare_recast", prepare):
                response = self.client.post(
                    f"/api/v1/sessions/{self.session_id}/generation-recast/preview",
                    json={},
                    headers=self.headers,
                )
            self.assertEqual(404, response.status_code)
        (fault,) = [record for record in self.collector.records if record.levelno == logging.ERROR]
        self.assertIn("a_key_only_this_test_forgets", fault.getMessage())
        self.assertNotIn("run-of-the-request", fault.getMessage())

    def test_access_to_an_item_keeps_the_place_of_a_fault(self):
        from pandrator.web.access import route_resources

        def broken(*args, **kwargs):
            return {}["a_key_of_the_access_rules"]

        address = "/api/v1/projects/unknown/links"
        self.assertEqual(404, self.client.get(address, headers=self.headers).status_code)
        self.assertFalse([r for r in self.collector.records if r.levelno == logging.ERROR])
        with patch.object(route_resources, "_require_item_access", broken):
            self.assertEqual(404, self.client.get(address, headers=self.headers).status_code)
        (fault,) = [r for r in self.collector.records if r.levelno == logging.ERROR]
        self.assertIn("a_key_of_the_access_rules", fault.getMessage())


if __name__ == "__main__":
    unittest.main()
