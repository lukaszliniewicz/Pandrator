import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from sqlalchemy import select

from pandrator.logic.media.media_process import MediaProcessError
from pandrator.web.accounts.auth import BootstrapTokenStore
from pandrator.web.api import create_app
from pandrator.web.db.models import ApiIdempotency, Job, SessionSource, SourceAsset
from pandrator.web.settings.settings_policy import stable_hash


def active_revision(media_edit, **values):
    """Let the project have an active revision without preparing a recording."""
    revision = {"revision_number": 1, "reviewed": True, "cues": [], "keep_ranges_json": []}
    revision.update(values)
    return patch.object(
        media_edit,
        "_plan",
        side_effect=lambda *_asked: (SimpleNamespace(id="plan"), SimpleNamespace(**revision)),
    )


class MediaEditProposalRouteTests(unittest.TestCase):
    def test_render_snapshots_subtitle_settings_and_separates_video_jobs(self):
        self.extension["workspace_settings"].update(
            self.session.id,
            "subtitles",
            0,
            {
                "max_chars_per_line": 60,
                "max_duration_ms": 12000,
                "sentence_boundary_threshold": 0.4,
            },
        )
        job_ids = []
        with active_revision(self.extension["media_edit"]):
            for subtitles_only in (True, False):
                response = self.client.post(
                    f"/api/v1/sessions/{self.session.id}/media-edit/render",
                    json={"revision": 1, "subtitles_only": subtitles_only},
                    headers={"X-CSRF-Token": self.csrf},
                )
                self.assertEqual(202, response.status_code, response.get_json())
                job_ids.append(response.get_json()["id"])
                with self.extension["database"].session() as db:
                    payload = db.get(Job, job_ids[-1]).payload_json
                    self.assertEqual(subtitles_only, payload["subtitles_only"])
                    self.assertEqual(60, payload["settings"]["subtitle_max_chars_per_line"])
                    self.assertEqual(12000, payload["settings"]["subtitle_max_duration_ms"])
                    self.assertEqual(
                        0.4, payload["settings"]["subtitle_sentence_boundary_threshold"]
                    )
                    self.assertEqual(stable_hash(payload["settings"]), payload["settings_hash"])
        self.assertNotEqual(*job_ids)

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        bootstrap = BootstrapTokenStore()
        token = bootstrap.issue()
        self.app = create_app(
            data_root=self.temporary.name,
            testing=True,
            bootstrap_tokens=bootstrap,
        )
        self.client = self.app.test_client()
        self.csrf = self.client.post("/api/v1/auth/bootstrap", json={"token": token}).get_json()[
            "csrf_token"
        ]
        self.extension = self.app.extensions["pandrator"]
        self.session = self.extension["sessions"].create("Media edit", workflow_kind="media_edit")
        self.correction_settings_before = self.extension["workspace_settings"].get(
            self.session.id, "correction"
        )

    def tearDown(self):
        self.extension["database"].dispose()
        self.temporary.cleanup()

    def test_propose_job_cancelled_during_model_request_ends_cancelled(self):
        from pandrator.logic.llm_handler import ChatCompletionResult
        from pandrator.web.jobs.jobs import Worker

        services = self.extension["services"]
        job = services.jobs.enqueue(
            "media_edit.propose",
            {
                "session_id": self.session.id,
                "revision": 1,
                "instructions": "Remove pauses.",
                "settings": {},
            },
            session_id=self.session.id,
        )
        revision = {
            "plan_id": "plan-id",
            "revision_id": "revision-id",
            "revision": 1,
            "keep_ranges": [],
            "cues": [
                {
                    "id": "cue-000001",
                    "start_ms": 1000,
                    "end_ms": 2000,
                    "speaker": "Speaker",
                    "text": "Keep this.",
                }
            ],
        }
        hydrated = {
            "correction_model": "custom:provider/model",
            "llm_default_model": "custom:provider/model",
            "llm_provider_configs": [],
            "request_timeout_seconds": 30,
        }

        def completion(**kwargs):
            services.jobs.request_cancel(job.id)
            cancel = kwargs.get("cancel_event")
            self.assertIsNotNone(cancel)
            self.assertTrue(cancel.wait(30))
            return ChatCompletionResult(
                content='{"cuts":[]}',
                model="custom:provider/model",
                usage={"prompt_tokens": 2, "provider_response_count": 1},
                cost=0.01,
                cost_source="fixture",
            )

        with (
            patch.object(
                services.workflow_handlers.media_edit,
                "revision",
                return_value=revision,
            ),
            patch.object(
                services.workflow_handlers,
                "_with_database_llm_settings",
                return_value=hydrated,
            ),
            patch.object(services.workflow_handlers.usage, "record"),
            patch(
                "pandrator.logic.llm_handler.chat_completion_with_metadata",
                side_effect=completion,
            ),
        ):
            self.assertTrue(
                Worker(
                    services.jobs,
                    "media-edit-worker",
                    services.workflow_handlers.handlers(),
                ).run_once()
            )
        self.assertEqual("canceled", services.jobs.get(job.id).status)

    def test_model_override_is_job_local_and_hashed(self):
        with active_revision(self.extension["media_edit"], reviewed=False):
            response = self.client.post(
                f"/api/v1/sessions/{self.session.id}/media-edit/propose",
                json={
                    "revision": 1,
                    "instructions": "  remove pauses  ",
                    "model": "  custom/provider-model  ",
                },
                headers={"X-CSRF-Token": self.csrf},
            )

        self.assertEqual(202, response.status_code, response.get_json())
        with self.extension["database"].session() as session:
            job = session.scalar(select(Job).where(Job.kind == "media_edit.propose"))
            self.assertIsNotNone(job)
            self.assertEqual(
                "custom/provider-model",
                job.payload_json["settings"]["correction_model"],
            )
            self.assertEqual(
                stable_hash(job.payload_json["settings"]),
                job.payload_json["settings_hash"],
            )
        correction_settings_after = self.extension["workspace_settings"].get(
            self.session.id, "correction"
        )
        self.assertEqual(
            self.correction_settings_before["global"],
            correction_settings_after["global"],
        )
        self.assertEqual(
            self.correction_settings_before["override"],
            correction_settings_after["override"],
        )

    def test_boundary_refinement_requires_revision_and_replays_with_etag(self):
        endpoint = f"/api/v1/sessions/{self.session.id}/media-edit/boundary"
        missing = self.client.patch(
            endpoint,
            json={"cut_index": 1, "edge": "start", "delta_ms": -100},
            headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(428, missing.status_code)

        result = {
            "schema_version": "1",
            "session_id": self.session.id,
            "previous_revision": 2,
            "current_revision": {
                "revision": 3,
                "revision_id": "revision-3",
                "content_hash": "hash-3",
                "reviewed": False,
            },
            "change": {
                "type": "boundary_refinement",
                "cut_index": 1,
                "edge": "start",
                "from_ms": 1_000,
                "to_ms": 900,
                "no_op": False,
            },
            "affected_cut": {"index": 1, "start_ms": 900, "end_ms": 2_000},
        }
        headers = {
            "X-CSRF-Token": self.csrf,
            "If-Match": '"2"',
            "Idempotency-Key": "boundary-test-0001",
        }
        with patch.object(
            self.extension["media_edit"],
            "refine_boundary",
            return_value=result,
        ) as refine:
            response = self.client.patch(
                endpoint,
                json={"cut_index": 1, "edge": "start", "delta_ms": -100},
                headers=headers,
            )
            replay = self.client.patch(
                endpoint,
                json={"cut_index": 1, "edge": "start", "delta_ms": -100},
                headers=headers,
            )

        self.assertEqual(200, response.status_code, response.get_json())
        self.assertEqual('"3"', response.headers["ETag"])
        self.assertEqual(200, replay.status_code, replay.get_json())
        self.assertEqual("true", replay.headers["Idempotency-Replayed"])
        self.assertEqual('"3"', replay.headers["ETag"])
        self.assertEqual(result, replay.get_json())
        refine.assert_called_once_with(
            self.session.id,
            2,
            cut_index=1,
            edge="start",
            position_ms=None,
            delta_ms=-100,
        )

    def test_cut_inspection_query_is_bounded_before_service_dispatch(self):
        endpoint = f"/api/v1/sessions/{self.session.id}/media-edit/cuts"
        with patch.object(
            self.extension["media_edit"],
            "list_cuts",
            return_value={"schema_version": "1", "cuts": []},
        ) as list_cuts:
            response = self.client.get(
                endpoint,
                query_string={
                    "revision": 2,
                    "cut_index": 1,
                    "edge": "end",
                    "context_ms": 750,
                    "cue_limit": 3,
                },
            )

        self.assertEqual(200, response.status_code, response.get_json())
        list_cuts.assert_called_once_with(
            self.session.id,
            2,
            cut_index=1,
            edge="end",
            context_ms=750,
            cue_limit=3,
        )
        too_wide = self.client.get(
            endpoint,
            query_string={
                "cut_index": 1,
                "edge": "end",
                "context_ms": 30_001,
            },
        )
        self.assertEqual(422, too_wide.status_code)

    def test_cut_edge_admission_preserves_defaults_and_rejects_unknown_values(self):
        endpoint = f"/api/v1/sessions/{self.session.id}/media-edit/cuts"
        with patch.object(
            self.extension["media_edit"], "list_cuts", return_value={"cuts": []}
        ) as list_cuts:
            for edge in (None, "start", "end"):
                with self.subTest(edge=edge):
                    query = {} if edge is None else {"edge": edge}
                    response = self.client.get(endpoint, query_string=query)
                    self.assertEqual(200, response.status_code, response.get_json())
                    self.assertEqual(edge, list_cuts.call_args.kwargs["edge"])
                    self.assertEqual(5000, list_cuts.call_args.kwargs["context_ms"])
                    self.assertEqual(40, list_cuts.call_args.kwargs["cue_limit"])
            list_cuts.reset_mock()
            for edge in ("", "START", "middle"):
                with self.subTest(edge=edge):
                    response = self.client.get(endpoint, query_string={"edge": edge})
                    self.assertEqual(422, response.status_code)
                    self.assertEqual(
                        "edge must be 'start' or 'end'.", response.get_json()["error"]["message"]
                    )
            list_cuts.assert_not_called()

    def test_failed_detached_prepare_releases_reservation_for_same_key_retry(self):
        endpoint = f"/api/v1/sessions/{self.session.id}/media-edit/prepare"
        headers = {"X-CSRF-Token": self.csrf, "Idempotency-Key": "prepare-contract-retry"}
        with patch.object(
            self.extension["media_edit"], "prepare", side_effect=ValueError("fixture rejected")
        ):
            failed = self.client.post(endpoint, json={}, headers=headers)
        self.assertEqual(422, failed.status_code, failed.get_json())
        with self.extension["database"].session() as db:
            self.assertIsNone(
                db.scalar(
                    select(ApiIdempotency).where(
                        ApiIdempotency.operation_id == "prepareMediaEdit",
                        ApiIdempotency.idempotency_key == "prepare-contract-retry",
                    )
                )
            )
        plan = {"plan_id": "fixture-plan", "revision": 1, "revision_id": "fixture-revision"}
        result = {"plan": plan}
        with (
            patch.object(self.extension["media_edit"], "state", return_value=result) as state,
            patch.object(self.extension["media_edit"], "prepare", return_value=result) as prepare,
        ):
            success = self.client.post(endpoint, json={}, headers=headers)
            # Saying the default aloud is the same request.
            replay = self.client.post(endpoint, json={"keep_cuts": True}, headers=headers)
            other = self.client.post(endpoint, json={"keep_cuts": False}, headers=headers)
        self.assertEqual(409, other.status_code, other.get_json())
        self.assertEqual(201, success.status_code, success.get_json())
        self.assertEqual(201, replay.status_code, replay.get_json())
        self.assertEqual("true", replay.headers["Idempotency-Replayed"])
        self.assertEqual(result, replay.get_json())
        state.assert_called_once_with(self.session.id, "fixture-revision")
        prepare.assert_called_once_with(self.session.id, force=False, keep_cuts=True)

    def test_saving_changed_cuts_ends_the_review_that_a_render_needs(self):
        endpoint = f"/api/v1/sessions/{self.session.id}/media-edit"
        for name, content, kind, role in (
            ("talk.mp4", b"recording", "video", "primary"),
            ("talk.srt", b"1\n00:00:01,000 --> 00:00:02,000\nHello.\n", "srt", "transcript"),
        ):
            path = self.extension["paths"].root / name
            path.write_bytes(content)
            artifact = self.extension["artifacts"].register(
                path, kind=kind, role="upload", session_id=self.session.id
            )
            with self.extension["database"].session() as db:
                asset = SourceAsset(
                    workspace_id=artifact.workspace_id,
                    artifact_id=artifact.id,
                    display_name=name,
                    kind=kind,
                    state="current",
                )
                db.add(asset)
                db.flush()
                db.add(
                    SessionSource(
                        session_id=self.session.id,
                        source_asset_id=asset.id,
                        role=role,
                        is_current=True,
                    )
                )

        def save(revision, end_ms, **review):
            response = self.client.put(
                endpoint,
                json={"keep_ranges": [{"start_ms": 3000, "end_ms": end_ms}], **review},
                headers={
                    "X-CSRF-Token": self.csrf,
                    "If-Match": f'"{revision}"',
                    "Idempotency-Key": f"save-{revision}-{end_ms}",
                },
            )
            self.assertEqual(200, response.status_code, response.get_json())
            plan = response.get_json()["plan"]
            self.assertEqual(f'"{plan["revision"]}"', response.headers["ETag"])
            return plan

        with patch.object(self.extension["media_edit"], "duration_probe", return_value=5000):
            prepared = self.client.post(
                f"{endpoint}/prepare", json={}, headers={"X-CSRF-Token": self.csrf}
            )
        self.assertEqual(201, prepared.status_code, prepared.get_json())
        revision = prepared.get_json()["plan"]["revision"]
        reviewed = save(revision, 5000, reviewed=True)
        self.assertTrue(reviewed["reviewed"])
        with self.extension["database"].session() as db:
            receipt = db.scalar(
                select(ApiIdempotency).where(ApiIdempotency.operation_id == "updateMediaEdit")
            )
            self.assertEqual(
                {"session_id": self.session.id, "answered_revision_id": reviewed["revision_id"]},
                receipt.response_json,
            )
        self.assertEqual(reviewed, save(revision, 5000, reviewed=True))
        # A plain Save in the editor says nothing about a review.
        changed = save(reviewed["revision"], 4000)
        self.assertFalse(changed["reviewed"])
        refused = self.client.post(
            f"{endpoint}/render",
            json={"revision": changed["revision"]},
            headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(422, refused.status_code, refused.get_json())
        self.assertIn("must be reviewed", refused.get_json()["error"]["message"])
        with patch.object(self.extension["media_edit"], "duration_probe", return_value=5000):
            for body, start_ms in (
                ({"force": True}, 3000),
                ({"force": True, "keep_cuts": False}, 0),
            ):
                rebuilt = self.client.post(
                    f"{endpoint}/prepare", json=body, headers={"X-CSRF-Token": self.csrf}
                )
                self.assertEqual(200, rebuilt.status_code, rebuilt.get_json())
                self.assertEqual(start_ms, rebuilt.get_json()["plan"]["keep_ranges"][0]["start_ms"])

    def test_anonymous_media_mutations_do_not_reserve_or_invoke_service(self):
        anonymous = self.app.test_client()
        with (
            patch.object(self.extension["services"].idempotency, "begin") as begin,
            patch.object(self.extension["media_edit"], "prepare") as prepare,
        ):
            for verb, suffix in (("post", "prepare"), ("patch", "boundary")):
                with self.subTest(suffix=suffix):
                    response = getattr(anonymous, verb)(
                        f"/api/v1/sessions/{self.session.id}/media-edit/{suffix}",
                        json={},
                        headers={"Idempotency-Key": "anonymous-media-request"},
                    )
                    self.assertEqual(401, response.status_code, response.get_json())
                    self.assertEqual(
                        "authentication_required", response.get_json()["error"]["code"]
                    )
            begin.assert_not_called()
            prepare.assert_not_called()

    def test_prepare_reports_no_sound_track_as_422_and_logs_unexpected_errors(self):
        from tests import test_web_media_edit as _media_edit_fixture

        fixture = _media_edit_fixture.MediaEditServiceTests()
        fixture.setUp()
        # The application opens the same file. Windows removes none that is open.
        fixture.database.dispose()
        bootstrap = BootstrapTokenStore()
        app = create_app(
            data_root=str(fixture.paths.root),
            testing=True,
            bootstrap_tokens=bootstrap,
        )
        try:
            client = app.test_client()
            csrf = client.post(
                "/api/v1/auth/bootstrap", json={"token": bootstrap.issue()}
            ).get_json()["csrf_token"]
            services = app.extensions["pandrator"]
            fixture.database = services["database"]
            fixture.artifacts = services["artifacts"]
            fixture.session_id = (
                services["sessions"].create("Silent recording", workflow_kind="media_edit").id
            )
            fixture._seed_external()
            endpoint = f"/api/v1/sessions/{fixture.session_id}/media-edit/prepare"
            with patch.object(
                services["media_edit"],
                "duration_probe",
                side_effect=MediaProcessError(
                    "No usable audio stream metadata was found for silent.mp4."
                ),
            ):
                response = client.post(endpoint, json={}, headers={"X-CSRF-Token": csrf})
            self.assertEqual(422, response.status_code, response.get_json())
            self.assertEqual("media_process_failed", response.get_json()["error"]["code"])
            self.assertIn("no sound track", response.get_json()["error"]["message"].lower())

            with (
                patch.object(
                    services["media_edit"],
                    "duration_probe",
                    side_effect=RuntimeError("probe exploded"),
                ),
                patch("pandrator.web.media_edit.media_edit_routes.logger.exception") as logged,
            ):
                unexpected = client.post(endpoint, json={}, headers={"X-CSRF-Token": csrf})
            self.assertEqual(500, unexpected.status_code)
            self.assertEqual("media_edit_error", unexpected.get_json()["error"]["code"])
            logged.assert_called_once()
        finally:
            app.extensions["pandrator"]["database"].dispose()
            fixture.tearDown()


if __name__ == "__main__":
    unittest.main()
