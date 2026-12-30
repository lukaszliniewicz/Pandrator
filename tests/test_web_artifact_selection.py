import json
import tempfile
import unittest

from sqlalchemy import select

from pandrator.runtime import DataPaths
from pandrator.web.accounts.auth import AuthService, BootstrapTokenStore
from pandrator.web.api import create_app
from pandrator.web.db.database import Database
from pandrator.web.db.models import Artifact, ArtifactEdge, Job, SessionStageSelection
from pandrator.web.openapi import build_openapi_document
from tests.web_test_support import prepare_web_test_data_root


def _edges(session):
    parents: dict[str, set[str]] = {}
    children: dict[str, set[str]] = {}
    for parent_id, child_id in session.execute(
        select(ArtifactEdge.parent_artifact_id, ArtifactEdge.child_artifact_id)
    ):
        parents.setdefault(child_id, set()).add(parent_id)
        children.setdefault(parent_id, set()).add(child_id)
    return parents, children


def _closure(seed: str, graph: dict[str, set[str]]) -> set[str]:
    found: set[str] = set()
    pending = [seed]
    while pending:
        current = pending.pop()
        for related in graph.get(current, set()):
            if related in found:
                continue
            found.add(related)
            pending.append(related)
    return found


class WebArtifactSelectionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        prepare_web_test_data_root(self.temporary.name)
        bootstrap = BootstrapTokenStore()
        token = bootstrap.issue()
        self.app = create_app(
            data_root=self.temporary.name, testing=True, bootstrap_tokens=bootstrap
        )
        self.client = self.app.test_client()
        csrf = self.client.post("/api/v1/auth/bootstrap", json={"token": token}).get_json()[
            "csrf_token"
        ]
        self.headers = {"X-CSRF-Token": csrf}
        response = self.client.post(
            "/api/v1/sessions",
            json={"name": "Artifact paths", "workflow_kind": "voiceover"},
            headers=self.headers,
        )
        self.assertEqual(201, response.status_code, response.get_json())
        self.session_id = response.get_json()["id"]
        extension = self.app.extensions["pandrator"]
        self.artifacts = extension["artifacts"]
        self.paths = extension["paths"]

    def tearDown(self):
        self.app.extensions["pandrator"]["database"].dispose()
        self.temporary.cleanup()

    def artifact(self, name, role, text, parents=()):
        path = self.paths.sessions / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return self.artifacts.register(
            path,
            kind="srt" if name.endswith(".srt") else "source",
            role=role,
            session_id=self.session_id,
            parent_ids=list(parents),
            metadata={"original_filename": name} if role == "upload" else {},
        )

    def test_rerun_preserves_history_and_can_restore_the_old_lineage(self):
        source = self.artifact("source.mp4", "upload", "media")
        transcript_one = self.artifact("transcript-v1.srt", "transcription", "one", [source.id])
        correction_one = self.artifact(
            "correction-v1.srt", "correction", "one!", [transcript_one.id]
        )
        translation_one = self.artifact(
            "translation-v1.srt", "translation", "uno", [correction_one.id]
        )

        impact = self.client.get(
            f"/api/v1/sessions/{self.session_id}/stages/transcribe/impact"
        ).get_json()
        self.assertEqual(transcript_one.id, impact["selected_artifact"]["id"])
        self.assertEqual(
            ["correct", "translate"], [item["stage_key"] for item in impact["dependent_selections"]]
        )
        self.assertGreaterEqual(impact["descendant_total"], 2)

        transcript_two = self.artifact("transcript-v2.srt", "transcription", "two", [source.id])
        workflow = self.client.get(f"/api/v1/sessions/{self.session_id}/workflow").get_json()
        by_key = {item["key"]: item for item in workflow["stages"]}
        self.assertEqual(transcript_two.id, by_key["transcribe"]["selected_artifact_id"])
        self.assertIsNone(by_key["correct"]["selected_artifact_id"])
        self.assertEqual("stale", by_key["correct"]["status"])
        self.assertEqual(2, len(by_key["transcribe"]["artifacts"]))
        self.assertTrue((self.paths.sessions / "transcript-v1.srt").is_file())
        self.assertTrue((self.paths.sessions / "translation-v1.srt").is_file())

        translation_history = self.client.get(
            f"/api/v1/sessions/{self.session_id}/stages/translate/artifacts"
        ).get_json()
        restored = self.client.put(
            f"/api/v1/sessions/{self.session_id}/stages/translate/selection",
            json={"artifact_id": translation_one.id},
            headers={**self.headers, "If-Match": f'"{translation_history["revision"]}"'},
        )
        self.assertEqual(200, restored.status_code, restored.get_json())
        self.assertEqual(transcript_one.id, restored.get_json()["restored"]["transcribe"])
        self.assertEqual(correction_one.id, restored.get_json()["restored"]["correct"])

        workflow = self.client.get(f"/api/v1/sessions/{self.session_id}/workflow").get_json()
        by_key = {item["key"]: item for item in workflow["stages"]}
        self.assertEqual(transcript_one.id, by_key["transcribe"]["selected_artifact_id"])
        self.assertEqual(correction_one.id, by_key["correct"]["selected_artifact_id"])
        self.assertEqual(translation_one.id, by_key["translate"]["selected_artifact_id"])

        queued = self.client.post(
            f"/api/v1/sessions/{self.session_id}/stages/correct/run",
            json={},
            headers=self.headers,
        )
        self.assertEqual(202, queued.status_code, queued.get_json())
        self.assertEqual(transcript_one.id, queued.get_json()["payload_json"]["source_artifact_id"])

    def _other_session(self, name):
        return self.client.post(
            "/api/v1/sessions",
            json={"name": name, "workflow_kind": "voiceover"},
            headers=self.headers,
        ).get_json()["id"]

    def _artifact_in(self, session_id, name, role, text, parents=()):
        own, self.session_id = self.session_id, session_id
        try:
            return self.artifact(name, role, text, parents)
        finally:
            self.session_id = own

    @staticmethod
    def _full_graph_walk(session, start, *, upward):
        """The walk over every edge in the database that the selection save used to make."""
        parents, children = _edges(session)
        graph = parents if upward else children
        return graph, _closure(start, graph)

    def _choose(self, stage_key, artifact_id, *, full_graph=False, commit=False):
        from contextlib import nullcontext
        from unittest import mock

        from pandrator.web.artifacts import artifact_selection

        database = self.app.extensions["pandrator"]["database"]
        walk = (
            mock.patch.object(artifact_selection, "_reachable", self._full_graph_walk)
            if full_graph
            else nullcontext()
        )
        with walk, database.session() as session:
            result = artifact_selection.choose_artifact(
                session,
                self.session_id,
                stage_key,
                artifact_id,
            )
            if not commit:
                session.rollback()
        return result

    def test_selection_walk_reads_only_the_chosen_lineage_and_artifact_roles(self):
        from sqlalchemy import event

        other = self._other_session("Other lineage")
        other_source = self._artifact_in(other, "other.mp4", "upload", "media")
        other_ids = {other_source.id}
        parent = other_source
        for index, role in enumerate(("transcription", "correction", "translation")):
            parent = self._artifact_in(
                other, f"other-{index}.srt", role, f"other {index}", [parent.id]
            )
            other_ids.add(parent.id)
        source = self.artifact("source.mp4", "upload", "media")
        transcript = self.artifact("transcript.srt", "transcription", "one", [source.id])
        correction = self.artifact("correction.srt", "correction", "one!", [transcript.id])
        translation = self.artifact("translation.srt", "translation", "uno", [correction.id])
        self.artifact("translation-2.srt", "translation", "dos", [correction.id])

        reference = self._choose("translate", translation.id, full_graph=True)
        database = self.app.extensions["pandrator"]["database"]
        edge_reads = []
        loaded = []

        def record(_connection, _cursor, statement, parameters, _context, _many):
            if "FROM artifact_edges" in statement:
                edge_reads.append((statement, parameters))

        def count_load(target, _context):
            loaded.append(target.id)

        event.listen(database.engine, "before_cursor_execute", record)
        event.listen(Artifact, "load", count_load)
        try:
            result = self._choose("translate", translation.id)
        finally:
            event.remove(database.engine, "before_cursor_execute", record)
            event.remove(Artifact, "load", count_load)
        self.assertEqual(reference, result)
        self.assertEqual(
            {"translate": translation.id, "correct": correction.id, "transcribe": transcript.id},
            result["restored"],
        )
        # Every edge read names a frontier of the chosen lineage; none reads the
        # whole table or reaches the unrelated session's artifacts.
        self.assertTrue(edge_reads)
        for statement, parameters in edge_reads:
            self.assertIn(" IN ", statement)
            values = set(parameters.values() if isinstance(parameters, dict) else parameters)
            self.assertFalse(other_ids & values, statement)
        # Only the chosen artifact is hydrated; the walk reads ids and roles.
        self.assertEqual([translation.id], loaded)

    def _foreign_hops_case(self, hops):
        """A(S) -> foreign hops -> C(S): a lineage that leaves the session and comes back."""
        source = self.artifact(f"hops-{hops}-source.mp4", "upload", "media")
        transcript = self.artifact(
            f"hops-{hops}-transcript.srt", "transcription", "one", [source.id]
        )
        parent = transcript
        for hop in range(hops):
            other = self._other_session(f"Foreign hop {hops}-{hop}")
            parent = self._artifact_in(
                other,
                f"hops-{hops}-foreign-{hop}.srt",
                "correction",
                "foreign",
                [parent.id],
            )
        correction = self.artifact(f"hops-{hops}-correction.srt", "correction", "one!", [parent.id])
        translation = self.artifact(
            f"hops-{hops}-translation.srt", "translation", "uno", [correction.id]
        )
        return transcript, correction, translation

    def test_selection_walk_restores_through_foreign_session_hops(self):
        for hops in (1, 2):
            with self.subTest(hops=hops):
                transcript, correction, translation = self._foreign_hops_case(hops)
                reference = self._choose("translate", translation.id, full_graph=True)
                result = self._choose("translate", translation.id)
                self.assertEqual(reference, result)
                # The foreign artifacts restore nothing, but the walk goes on
                # past them to the session's own transcript.
                self.assertEqual(
                    {
                        "translate": translation.id,
                        "correct": correction.id,
                        "transcribe": transcript.id,
                    },
                    result["restored"],
                )

    def test_a_later_selection_derived_through_a_foreign_hop_is_kept(self):
        transcript, _correction, translation = self._foreign_hops_case(2)
        self._choose("translate", translation.id, commit=True)
        reference = self._choose("transcribe", transcript.id, full_graph=True)
        result = self._choose("transcribe", transcript.id)
        self.assertEqual(reference, result)
        # The selected translation descends from the transcript through two
        # foreign artifacts, so choosing the transcript keeps it.
        self.assertNotIn("translate", result["cleared"])

    def test_selection_walk_passes_through_a_session_less_ancestor(self):
        from pandrator.web.artifacts import artifact_selection

        source = self.artifact("through-source.mp4", "upload", "media")
        transcript = self.artifact("through-transcript.srt", "transcription", "one", [source.id])
        shared = self.artifact("through-shared.srt", "subtitle_import", "one", [transcript.id])
        correction = self.artifact("through-correction.srt", "correction", "one!", [shared.id])
        translation = self.artifact(
            "through-translation.srt", "translation", "uno", [correction.id]
        )
        database = self.app.extensions["pandrator"]["database"]
        with database.session() as session:
            session.get(Artifact, shared.id).session_id = None
        with database.session() as session:
            result = artifact_selection.choose_artifact(
                session,
                self.session_id,
                "translate",
                translation.id,
            )
            session.rollback()
        # The walk continues past the session-less artifact, as the unscoped walk did.
        self.assertEqual(
            {"translate": translation.id, "correct": correction.id, "transcribe": transcript.id},
            result["restored"],
        )

    def test_selection_of_an_unknown_or_wrong_role_artifact_is_refused(self):
        source = self.artifact("refused-source.mp4", "upload", "media")
        transcript = self.artifact("refused-transcript.srt", "transcription", "one", [source.id])
        path = f"/api/v1/sessions/{self.session_id}/stages/translate/selection"
        revision = self.client.get(
            f"/api/v1/sessions/{self.session_id}/stages/translate/artifacts"
        ).get_json()["revision"]
        headers = {**self.headers, "If-Match": f'"{revision}"'}

        unknown = self.client.put(path, json={"artifact_id": "no-such-artifact"}, headers=headers)
        self.assertEqual(404, unknown.status_code, unknown.get_json())
        self.assertEqual("not_found", unknown.get_json()["error"]["code"])

        wrong_role = self.client.put(path, json={"artifact_id": transcript.id}, headers=headers)
        self.assertEqual(422, wrong_role.status_code, wrong_role.get_json())
        self.assertEqual("validation_error", wrong_role.get_json()["error"]["code"])
        with self.app.extensions["pandrator"]["database"].session() as session:
            self.assertIsNone(
                session.scalar(
                    select(SessionStageSelection).where(
                        SessionStageSelection.session_id == self.session_id,
                        SessionStageSelection.stage_key == "translate",
                    )
                )
            )

    def test_clear_selection_keeps_history_but_unlocks_a_fresh_path(self):
        source = self.artifact("clear-source.mp4", "upload", "media")
        transcript = self.artifact("clear-transcript.srt", "transcription", "one", [source.id])
        self.artifact("clear-correction.srt", "correction", "one!", [transcript.id])
        history = self.client.get(
            f"/api/v1/sessions/{self.session_id}/stages/transcribe/artifacts"
        ).get_json()
        response = self.client.put(
            f"/api/v1/sessions/{self.session_id}/stages/transcribe/selection",
            json={"artifact_id": None},
            headers={**self.headers, "If-Match": f'"{history["revision"]}"'},
        )
        self.assertEqual(200, response.status_code, response.get_json())
        workflow = self.client.get(f"/api/v1/sessions/{self.session_id}/workflow").get_json()
        by_key = {item["key"]: item for item in workflow["stages"]}
        self.assertIsNone(by_key["transcribe"]["selected_artifact_id"])
        self.assertIsNone(by_key["correct"]["selected_artifact_id"])
        self.assertEqual(1, len(by_key["transcribe"]["artifacts"]))
        self.assertEqual(1, len(by_key["correct"]["artifacts"]))
        self.assertTrue((self.paths.sessions / "clear-transcript.srt").is_file())
        self.assertTrue((self.paths.sessions / "clear-correction.srt").is_file())

    def test_historical_leaf_can_be_trashed_but_selected_lineage_is_protected(self):
        source = self.artifact("trash-source.mp4", "upload", "media")
        transcript_one = self.artifact(
            "trash-transcript-v1.srt",
            "transcription",
            "one",
            [source.id],
        )
        correction_one = self.artifact(
            "trash-correction-v1.srt",
            "correction",
            "one!",
            [transcript_one.id],
        )
        transcript_two = self.artifact(
            "trash-transcript-v2.srt",
            "transcription",
            "two",
            [source.id],
        )

        selected = self.client.delete(
            f"/api/v1/sessions/{self.session_id}/stages/transcribe/artifacts/{transcript_two.id}",
            headers=self.headers,
        )
        self.assertEqual(409, selected.status_code, selected.get_json())

        has_descendant = self.client.delete(
            f"/api/v1/sessions/{self.session_id}/stages/transcribe/artifacts/{transcript_one.id}",
            headers=self.headers,
        )
        self.assertEqual(409, has_descendant.status_code, has_descendant.get_json())

        removed_child = self.client.delete(
            f"/api/v1/sessions/{self.session_id}/stages/correct/artifacts/{correction_one.id}",
            headers=self.headers,
        )
        self.assertEqual(200, removed_child.status_code, removed_child.get_json())
        self.assertTrue(removed_child.get_json()["file_retained"])
        self.assertTrue((self.paths.sessions / "trash-correction-v1.srt").is_file())

        removed_parent = self.client.delete(
            f"/api/v1/sessions/{self.session_id}/stages/transcribe/artifacts/{transcript_one.id}",
            headers=self.headers,
        )
        self.assertEqual(200, removed_parent.status_code, removed_parent.get_json())
        self.assertTrue((self.paths.sessions / "trash-transcript-v1.srt").is_file())

        history = self.client.get(
            f"/api/v1/sessions/{self.session_id}/stages/transcribe/artifacts"
        ).get_json()
        self.assertEqual(1, history["total"])
        self.assertEqual([transcript_two.id], [item["id"] for item in history["items"]])
        self.assertEqual(2, history["items"][0]["version"])
        operation = self.client.get("/api/v1/openapi.json").get_json()["paths"][
            "/api/v1/sessions/{sessionId}/stages/{stageKey}/artifacts/{artifactId}"
        ]["delete"]
        self.assertIn(
            {"nativeOAuth": ["app.write"]},
            operation["security"],
        )

    def test_source_reattach_ignores_a_trashed_newer_result(self):
        source = self.artifact("reattach-source.mp4", "upload", "media")
        transcript_one = self.artifact(
            "reattach-transcript-v1.srt",
            "transcription",
            "one",
            [source.id],
        )
        transcript_two = self.artifact(
            "reattach-transcript-v2.srt",
            "transcription",
            "two",
            [source.id],
        )
        history = self.client.get(
            f"/api/v1/sessions/{self.session_id}/stages/transcribe/artifacts"
        ).get_json()
        selected = self.client.put(
            f"/api/v1/sessions/{self.session_id}/stages/transcribe/selection",
            json={"artifact_id": transcript_one.id},
            headers={
                **self.headers,
                "If-Match": f'"{history["revision"]}"',
            },
        )
        self.assertEqual(200, selected.status_code, selected.get_json())
        removed = self.client.delete(
            f"/api/v1/sessions/{self.session_id}/stages/transcribe/artifacts/{transcript_two.id}",
            headers=self.headers,
        )
        self.assertEqual(200, removed.status_code, removed.get_json())

        library = self.app.extensions["pandrator"]["source_library"]
        source_asset = library.ensure_for_artifact(
            source.id,
            display_name="reattach-source.mp4",
            kind="mp4",
        )
        attached = self.client.post(
            f"/api/v1/sessions/{self.session_id}/sources",
            json={"source_asset_id": source_asset.id},
            headers=self.headers,
        )
        self.assertEqual(201, attached.status_code, attached.get_json())
        workflow = self.client.get(f"/api/v1/sessions/{self.session_id}/workflow").get_json()
        transcribe = next(stage for stage in workflow["stages"] if stage["key"] == "transcribe")
        self.assertEqual(transcript_one.id, transcribe["selected_artifact_id"])

    def test_stage_history_is_paginated_without_losing_version_numbers(self):
        source = self.artifact(
            "pagination-source.mp4",
            "upload",
            "media",
        )
        artifacts = [
            self.artifact(
                f"pagination-transcript-{index:03d}.srt",
                "transcription",
                str(index),
                [source.id],
            )
            for index in range(65)
        ]

        workflow = self.client.get(f"/api/v1/sessions/{self.session_id}/workflow").get_json()
        transcribe = next(item for item in workflow["stages"] if item["key"] == "transcribe")
        self.assertEqual(65, transcribe["artifact_history_total"])
        self.assertEqual(10, len(transcribe["artifacts"]))
        self.assertTrue(transcribe["artifact_history_has_more"])
        self.assertEqual(
            artifacts[-1].id,
            transcribe["selected_artifact_id"],
        )
        self.assertEqual(
            list(range(65, 55, -1)),
            [item["version"] for item in transcribe["artifacts"]],
        )

        first_page = self.client.get(
            f"/api/v1/sessions/{self.session_id}/stages/transcribe/artifacts?limit=50"
        ).get_json()
        self.assertEqual(65, first_page["total"])
        self.assertEqual(50, len(first_page["items"]))
        self.assertEqual(16, first_page["next_before_version"])

        last_page = self.client.get(
            f"/api/v1/sessions/{self.session_id}/stages/transcribe/artifacts"
            f"?limit=50&before_version={first_page['next_before_version']}"
        ).get_json()
        self.assertEqual(15, len(last_page["items"]))
        self.assertFalse(last_page["has_more"])
        self.assertEqual(
            list(range(15, 0, -1)),
            [item["version"] for item in last_page["items"]],
        )

    def test_attached_library_source_is_exposed_to_the_workflow(self):
        global_path = self.paths.uploads / "library-source.srt"
        global_path.write_text("1\n00:00:00,000 --> 00:00:01,000\nHello\n", encoding="utf-8")
        source = self.artifacts.register(
            global_path,
            kind="source",
            role="upload",
            metadata={"original_filename": "library-source.srt"},
        )
        library = self.app.extensions["pandrator"]["source_library"]
        asset = library.ensure_for_artifact(
            source.id, display_name="library-source.srt", kind="srt"
        )
        attached = self.client.post(
            f"/api/v1/sessions/{self.session_id}/sources",
            json={"source_asset_id": asset.id, "role": "primary"},
            headers=self.headers,
        )
        self.assertEqual(201, attached.status_code, attached.get_json())
        workflow = self.client.get(f"/api/v1/sessions/{self.session_id}/workflow").get_json()
        self.assertEqual(source.id, workflow["sources"][0]["id"])
        self.assertEqual("library-source.srt", workflow["sources"][0]["filename"])

    def test_switching_sources_clears_and_restores_their_compatible_path(self):
        first = self.artifact("first-source.mp4", "upload", "first")
        first_transcript = self.artifact("first-source.srt", "transcription", "one", [first.id])
        first_translation = self.artifact(
            "first-translation.srt", "translation", "uno", [first_transcript.id]
        )
        second = self.artifact("second-source.mp4", "upload", "second")
        library = self.app.extensions["pandrator"]["source_library"]
        first_asset = library.ensure_for_artifact(
            first.id, display_name="first-source.mp4", kind="mp4"
        )
        second_asset = library.ensure_for_artifact(
            second.id, display_name="second-source.mp4", kind="mp4"
        )

        library.attach(self.session_id, first_asset.id)
        workflow = self.client.get(f"/api/v1/sessions/{self.session_id}/workflow").get_json()
        by_key = {item["key"]: item for item in workflow["stages"]}
        self.assertEqual(first_transcript.id, by_key["transcribe"]["selected_artifact_id"])
        self.assertEqual(first_translation.id, by_key["translate"]["selected_artifact_id"])

        library.attach(self.session_id, second_asset.id)
        workflow = self.client.get(f"/api/v1/sessions/{self.session_id}/workflow").get_json()
        by_key = {item["key"]: item for item in workflow["stages"]}
        self.assertIsNone(by_key["transcribe"]["selected_artifact_id"])
        self.assertIsNone(by_key["translate"]["selected_artifact_id"])

        library.attach(self.session_id, first_asset.id)
        workflow = self.client.get(f"/api/v1/sessions/{self.session_id}/workflow").get_json()
        by_key = {item["key"]: item for item in workflow["stages"]}
        self.assertEqual(first_transcript.id, by_key["transcribe"]["selected_artifact_id"])
        self.assertEqual(first_translation.id, by_key["translate"]["selected_artifact_id"])

    def test_selection_authentication_and_scope_precede_revision_admission(self) -> None:
        path = f"/api/v1/sessions/{self.session_id}/stages/correct/selection"
        anonymous = self.app.test_client()
        response = anonymous.put(path, json={"artifact_id": None})
        self.assertEqual(401, response.status_code, response.get_json())
        response = self.client.put(path, json={"artifact_id": None})
        self.assertEqual(403, response.status_code, response.get_json())
        self.assertEqual("csrf_failed", response.get_json()["error"]["code"])
        auth = self.app.extensions["pandrator"]["auth"]
        assert isinstance(auth, AuthService)
        for scopes, status, code in (
            (["app.read"], 403, "scope_denied"),
            (["app.read", "app.write"], 428, "precondition_required"),
        ):
            with self.subTest(scopes=scopes):
                _record, token = auth.create_api_token("Selection contract", scopes=scopes)
                response = anonymous.put(
                    path,
                    json={"artifact_id": None},
                    headers={"Authorization": f"Bearer {token}"},
                )
                self.assertEqual(status, response.status_code, response.get_json())
                self.assertEqual(code, response.get_json()["error"]["code"])
                if status == 403:
                    self.assertEqual(
                        ["app.write"], response.get_json()["error"]["details"]["required_scopes"]
                    )
        document = self.client.get("/api/v1/openapi.json").get_json()
        self.assertEqual(build_openapi_document(), document)

    def test_rejected_selection_revisions_preserve_lineage_rows_and_files(self) -> None:
        names = (
            "revision-source.mp4",
            "revision-transcript.srt",
            "revision-correction-a.srt",
            "revision-correction-b.srt",
            "revision-translation.srt",
        )
        source = self.artifact(names[0], "upload", "media")
        transcript = self.artifact(names[1], "transcription", "one", [source.id])
        correction_a = self.artifact(names[2], "correction", "one A", [transcript.id])
        correction_b = self.artifact(names[3], "correction", "one B", [transcript.id])
        self.artifact(names[4], "translation", "uno", [correction_b.id])
        history_response = self.client.get(
            f"/api/v1/sessions/{self.session_id}/stages/correct/artifacts"
        )
        self.assertEqual(200, history_response.status_code, history_response.get_json())
        history = history_response.get_json()
        assert isinstance(history, dict)
        revision = history["revision"]
        assert isinstance(revision, int)
        self.assertEqual(correction_b.id, history["selected_artifact_id"])
        database = self.app.extensions["pandrator"]["database"]
        paths = self.paths
        assert isinstance(database, Database)
        assert isinstance(paths, DataPaths)

        def capture_rows() -> dict[str, list[dict[str, object]]]:
            tables = (
                ("artifacts", Artifact.__table__),
                ("artifact_edges", ArtifactEdge.__table__),
                ("selections", SessionStageSelection.__table__),
                ("jobs", Job.__table__),
            )
            with database.session() as db_session:
                return {
                    name: [
                        dict(row)
                        for row in db_session.execute(
                            select(table).order_by(*table.primary_key)
                        ).mappings()
                    ]
                    for name, table in tables
                }

        def capture_files() -> dict[str, bytes]:
            return {name: (paths.sessions / name).read_bytes() for name in names}

        before_rows = capture_rows()
        before_files = capture_files()
        self.assertEqual(5, len(before_rows["artifacts"]))
        self.assertTrue(before_rows["artifact_edges"])
        self.assertTrue(before_rows["selections"])
        self.assertEqual([], before_rows["jobs"])
        for action, artifact_id in (("choose", correction_a.id), ("clear", None)):
            for label, header, expected_status, expected_code in (
                ("missing", None, 428, "precondition_required"),
                ("malformed", "not-a-revision", 428, "precondition_required"),
                ("stale", f'"{revision - 1}"', 409, "revision_conflict"),
            ):
                with self.subTest(action=action, revision_header=label):
                    headers = dict(self.headers)
                    if header is not None:
                        headers["If-Match"] = header
                    response = self.client.put(
                        f"/api/v1/sessions/{self.session_id}/stages/correct/selection",
                        json={"artifact_id": artifact_id},
                        headers=headers,
                    )
                    payload = response.get_json()
                    assert isinstance(payload, dict)
                    error = payload["error"]
                    assert isinstance(error, dict)
                    after_rows = capture_rows()
                    after_files = capture_files()
                    print(
                        "SELECTION_REVISION_OBSERVATION "
                        + json.dumps(
                            {
                                "action": action,
                                "header_case": label,
                                "if_match": header,
                                "original_revision": revision,
                                "status": response.status_code,
                                "error_code": error["code"],
                                "rows_unchanged": after_rows == before_rows,
                                "files_unchanged": after_files == before_files,
                                "artifact_count": len(after_rows["artifacts"]),
                                "edge_count": len(after_rows["artifact_edges"]),
                                "selection_count": len(after_rows["selections"]),
                                "job_count": len(after_rows["jobs"]),
                            },
                            sort_keys=True,
                        )
                    )
                    self.assertEqual(expected_status, response.status_code, payload)
                    self.assertEqual(expected_code, error["code"], payload)
                    self.assertEqual(before_rows, after_rows)
                    self.assertEqual(before_files, after_files)
                    self.assertEqual([], after_rows["jobs"])


class WebArtifactSelectionOpenApiTests(unittest.TestCase):
    def test_selection_put_requires_selection_revision_header(self) -> None:
        operation = build_openapi_document()["paths"][
            "/api/v1/sessions/{sessionId}/stages/{stageKey}/selection"
        ]["put"]
        self.assertEqual("selectStageArtifact", operation["operationId"])
        self.assertTrue(operation["requestBody"]["required"])
        self.assertEqual(
            "#/components/schemas/StageSelectionUpdate",
            operation["requestBody"]["content"]["application/json"]["schema"]["$ref"],
        )
        headers = [
            parameter
            for parameter in operation.get("parameters", [])
            if parameter.get("name") == "If-Match"
        ]
        self.assertEqual(1, len(headers))
        header = headers[0]
        self.assertEqual("header", header["in"])
        self.assertIs(True, header["required"])
        self.assertEqual("string", header["schema"]["type"])
        self.assertIn("selection revision", header["description"].lower())

    def test_selection_put_documents_authentication_and_write_scope(self) -> None:
        operation = build_openapi_document()["paths"][
            "/api/v1/sessions/{sessionId}/stages/{stageKey}/selection"
        ]["put"]
        self.assertEqual(
            [
                {"cookieAuth": []},
                {"bearerToken": []},
                {"nativeOAuth": ["app.write"]},
            ],
            operation.get("security"),
        )

    def test_selection_put_documents_selection_revision_precondition(self) -> None:
        responses = build_openapi_document()["paths"][
            "/api/v1/sessions/{sessionId}/stages/{stageKey}/selection"
        ]["put"]["responses"]
        self.assertIn("200", responses)
        self.assertIn("409", responses)
        self.assertIn("428", responses)
        self.assertIn("selection revision", responses["428"]["description"].lower())


if __name__ == "__main__":
    unittest.main()
