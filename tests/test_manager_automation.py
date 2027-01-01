import base64
import hashlib
import re
import tempfile
import unittest
import uuid
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit

from pandrator_manager.api import create_api
from pandrator_manager.api.app import _scoped_recovery_cookie_name
from pandrator_manager.application import create_application
from pandrator_manager.auth import (
    ManagerAutomationRateLimiter,
    RecoverySessionManager,
    derive_browser_session_keys,
)
from pandrator_manager.models import (
    DesiredComponentState,
    OperationKind,
    OperationRecord,
    OperationState,
)
from pandrator_manager.network import AccessMode, EndpointExposure
from pandrator_manager.supervisor import ProcessSupervisor


class ManagerAutomationApiTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.application = create_application(self.temporary.name)
        self.application.instance_id = str(uuid.uuid4())
        self.supervisor = ProcessSupervisor(
            self.application.context,
            self.application.store,
            manager_instance_id=self.application.instance_id,
        )
        self.sessions = RecoverySessionManager(
            store=self.application.store,
            security_context="automation-test",
        )
        self.permanent_secret = "p" * 43
        self.exposure = EndpointExposure(
            mode=AccessMode.HTTPS_PROXY,
            bind_host="127.0.0.1",
            port=8098,
            public_url="https://setup.example",
            proxy_hops=1,
        )
        self.api = create_api(
            self.application,
            self.supervisor,
            client_secret=self.permanent_secret,
            recovery_sessions=self.sessions,
            manager_exposure=self.exposure,
        )
        self.client = self.api.test_client()
        self.forwarded = {
            "Host": "setup.example",
            "X-Forwarded-For": "198.51.100.44",
            "X-Forwarded-Proto": "https",
        }
        launched = self.sessions.exchange(
            self.sessions.mint_launch_token(),
            remember=False,
            user_agent="automation test",
        )
        self.assertIsNotNone(launched)
        self.browser_session = launched
        security_context, _csrf_secret = derive_browser_session_keys(
            self.permanent_secret,
            self.exposure.model_dump(mode="json"),
        )
        self.client.set_cookie(
            _scoped_recovery_cookie_name(security_context),
            launched.session_id,
            domain="setup.example",
            secure=True,
        )

    def tearDown(self):
        self.supervisor.shutdown(stop_children=True)
        self.temporary.cleanup()

    @staticmethod
    def _pkce():
        verifier = (
            base64.urlsafe_b64encode(
                hashlib.sha256(uuid.uuid4().bytes).digest()
                + hashlib.sha256(uuid.uuid4().bytes).digest()
            )
            .rstrip(b"=")
            .decode("ascii")
        )
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
            .rstrip(b"=")
            .decode("ascii")
        )
        return verifier, challenge

    def _post_from_page(self, page, *, decision):
        """Send the form as a browser does: it names the origin only if the page allows it."""

        nonce = re.search(
            r'name="authorization_nonce" value="([^"]+)"', page.get_data(as_text=True)
        )
        self.assertIsNotNone(nonce)
        told = page.headers["Referrer-Policy"] != "no-referrer"
        return self.client.post(
            "/v1/automation/authorize",
            data={
                "authorization_nonce": nonce.group(1),
                "csrf_token": self.browser_session.csrf_token,
                "decision": decision,
            },
            headers={**self.forwarded, "Origin": "https://setup.example" if told else "null"},
        )

    def _authorize(self, *, scopes=("manager.read",), decision="approve"):
        verifier, challenge = self._pkce()
        client_id = str(uuid.uuid4())
        redirect_uri = "http://127.0.0.1:43123/callback"
        state = uuid.uuid4().hex
        response = self.client.get(
            "/v1/automation/authorize",
            query_string={
                "client_id": client_id,
                "client_name": "Pandrator MCP test",
                "subject": "owner",
                "application_instance_id": str(uuid.uuid4()),
                "canonical_application_origin": ("https://pandrator.example"),
                "canonical_recovery_origin": "https://setup.example",
                "scope": " ".join(scopes),
                "expires_in_seconds": "3600",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "redirect_uri": redirect_uri,
                "state": state,
            },
            headers=self.forwarded,
        )
        self.assertEqual(200, response.status_code, response.get_json())
        self.consent = response.get_data(as_text=True)
        approved = self._post_from_page(response, decision=decision)
        self.assertEqual(302, approved.status_code, approved.get_json())
        callback = urlsplit(approved.headers["Location"])
        parameters = parse_qs(callback.query)
        self.assertEqual([state], parameters["state"])
        if decision != "approve":
            return parameters
        exchanged = self.client.post(
            "/v1/automation/token",
            json={
                "client_id": client_id,
                "grant_code": parameters["code"][0],
                "code_verifier": verifier,
                "manager_instance_id": self.application.instance_id,
            },
            headers=self.forwarded,
        )
        self.assertEqual(200, exchanged.status_code, exchanged.get_json())
        return exchanged.get_json()

    def test_remote_recovery_enrollment_scope_and_revocation(self):
        identity = self.client.get(
            "/v1/automation/identity",
            headers=self.forwarded,
        )
        self.assertEqual(200, identity.status_code)
        self.assertTrue(identity.get_json()["automation_enabled"])
        self.assertEqual(
            "https://setup.example",
            identity.get_json()["canonical_recovery_origin"],
        )

        remote_permanent = self.api.test_client().get(
            "/v1/status",
            headers={
                **self.forwarded,
                "Authorization": f"Bearer {self.permanent_secret}",
            },
        )
        self.assertEqual(401, remote_permanent.status_code)

        enrollment = self._authorize(scopes=("manager.read",))
        access_token = enrollment["access_token"]
        principal = enrollment["principal"]
        authorization = {
            **self.forwarded,
            "Authorization": f"Bearer {access_token}",
        }

        for path in ("/v1/status", "/v1/computer"):
            self.assertEqual(
                200,
                self.client.get(path, headers=authorization).status_code,
            )
        inspected = self.client.get(
            "/v1/automation/principal",
            headers=authorization,
        )
        self.assertEqual(200, inspected.status_code)
        self.assertNotIn(
            access_token,
            inspected.get_data(as_text=True),
        )
        denied_scope = self.client.post(
            "/v1/application/start",
            json={},
            headers={
                **authorization,
                "Idempotency-Key": "automation-runtime-denied",
            },
        )
        self.assertEqual(403, denied_scope.status_code)
        self.assertEqual(
            "scope_denied",
            denied_scope.get_json()["error"]["code"],
        )
        denied_route = self.client.get(
            "/v1/network",
            headers=authorization,
        )
        self.assertEqual(403, denied_route.status_code)
        self.assertEqual(
            "automation_route_denied",
            denied_route.get_json()["error"]["code"],
        )
        denied_diagnostics = self.client.get(
            "/v1/diagnostics/bundle",
            headers=authorization,
        )
        self.assertEqual(403, denied_diagnostics.status_code)
        self.assertEqual(
            "automation_route_denied",
            denied_diagnostics.get_json()["error"]["code"],
        )

        listed = self.client.get(
            "/v1/automation/clients",
            headers=self.forwarded,
        )
        self.assertEqual(200, listed.status_code)
        self.assertEqual(
            principal["client_id"],
            listed.get_json()["items"][0]["client_id"],
        )
        revoked = self.client.delete(
            f"/v1/automation/clients/{principal['client_id']}",
            headers={
                **self.forwarded,
                "X-CSRF-Token": self.browser_session.csrf_token,
                "Idempotency-Key": "revoke-manager-automation-client",
            },
        )
        self.assertEqual(200, revoked.status_code)
        self.assertEqual(
            401,
            self.client.get(
                "/v1/automation/principal",
                headers=authorization,
            ).status_code,
        )

        database_files = list(self.application.context.layout.state.glob("manager.sqlite3*"))
        persisted = b"".join(path.read_bytes() for path in database_files if path.is_file())
        self.assertNotIn(access_token.encode("utf-8"), persisted)

    def test_the_access_page_says_what_an_assistant_may_do(self):
        refused = self._authorize(scopes=("manager.read",), decision="deny")
        self.assertEqual(["access_denied"], refused["error"])
        self.assertNotIn("code", refused)
        self.assertIn("see what is installed", self.consent)
        self.assertNotIn("carry out what was prepared", self.consent)
        self.assertIn("cannot uninstall Pandrator", self.consent)
        self.assertIn("For 1 hour it could", self.consent)

        stranger = self.api.test_client().get("/v1/automation/authorize", headers=self.forwarded)
        self.assertEqual(401, stranger.status_code)
        self.assertIn("pandrator-manager open --recovery", stranger.get_data(as_text=True))
        self.assertNotIn("<form", stranger.get_data(as_text=True))

    def test_only_a_person_uninstalls(self):
        enrollment = self._authorize(scopes=("manager.read", "manager.mutate"))
        client = self.api.test_client()

        def as_assistant(path, body):
            return client.post(
                path,
                json=body,
                headers={
                    **self.forwarded,
                    "Authorization": f"Bearer {enrollment['access_token']}",
                    "Idempotency-Key": uuid.uuid4().hex,
                },
            )

        refused = [as_assistant("/v1/uninstall/plans", {"purge_data": True})]

        def submission_of(plan):
            return {
                "plan_id": plan.id,
                "plan_digest": plan.digest,
                "accepted_confirmations": [item.key for item in plan.confirmations],
            }

        # Nor what the owner has planned, or tried before.
        plan = self.application.uninstall_plan(purge_data=False)
        submission = submission_of(plan)
        refused.append(as_assistant("/v1/operations", submission))
        # To remove the program itself is the same by another name.
        gone = plan.model_copy(
            update={
                "id": str(uuid.uuid4()),
                "kind": OperationKind.REMOVE,
                "desired": {"pandrator": DesiredComponentState(present=False)},
            }
        )
        self.application.store.save_plan(gone)
        refused.append(as_assistant("/v1/operations", submission_of(gone)))
        self.assertEqual([], self.application.store.list_operations())
        now = datetime.now(UTC)
        operation, _created = self.application.store.begin_operation(
            plan,
            OperationRecord(
                id=str(uuid.uuid4()),
                plan_id=plan.id,
                kind=plan.kind,
                state=OperationState.FAILED,
                created_at=now,
                updated_at=now,
            ),
            idempotency_key="the owner's own",
            request_payload=submission,
            now=now,
            actual_revision=self.application.store.configuration_revision(),
        )
        refused.append(as_assistant(f"/v1/operations/{operation.id}/retry", {}))
        for answer in refused:
            self.assertEqual(403, answer.status_code, answer.get_json())
            self.assertEqual("automation_route_denied", answer.get_json()["error"]["code"])

    def test_what_an_assistant_looks_at_does_not_fill_the_activity(self):
        enrollment = self._authorize(scopes=("manager.read",))
        authorization = {
            **self.forwarded,
            "Authorization": f"Bearer {enrollment['access_token']}",
        }

        def requests_in_activity():
            return [
                event
                for event in self.application.store.recent_events(limit=200)
                if event.event_type == "automation.request"
            ]

        with self.assertLogs("pandrator_manager.api.app", level="INFO") as log:
            for _ in range(20):
                self.client.get("/v1/status", headers=authorization)
        self.assertEqual(20, len(log.records))
        self.assertEqual([], requests_in_activity())
        # What is refused or changes something still shows.
        self.client.get("/v1/network", headers=authorization)
        self.assertEqual([403], [item.payload["status_code"] for item in requests_in_activity()])

    def test_openapi_distinguishes_local_browser_and_automation_authority(
        self,
    ):
        response = self.client.get(
            "/v1/openapi.json",
            headers=self.forwarded,
        )
        self.assertEqual(200, response.status_code)
        document = response.get_json()
        schemes = document["components"]["securitySchemes"]
        self.assertEqual(
            {
                "managerAutomationBearer",
                "managerBrowserSession",
                "managerLocalBearer",
            },
            set(schemes),
        )
        self.assertEqual(
            "/v1/automation/authorize",
            schemes["managerAutomationBearer"]["flows"]["authorizationCode"]["authorizationUrl"],
        )
        self.assertNotIn(
            "security",
            document["paths"]["/v1/automation/identity"]["get"],
        )
        self.assertIn(
            {"managerAutomationBearer": ["manager.read"]},
            document["paths"]["/v1/status"]["get"]["security"],
        )
        self.assertIn(
            "429",
            document["paths"]["/v1/status"]["get"]["responses"],
        )
        self.assertNotIn(
            {"managerAutomationBearer": ["manager.read"]},
            document["paths"]["/v1/network"]["get"]["security"],
        )
        self.assertNotIn(
            {"managerAutomationBearer": ["manager.read"]},
            document["paths"]["/v1/diagnostics/bundle"]["get"]["security"],
        )
        for path, method in (
            ("/v1/automation/authorize", "get"),
            ("/v1/automation/authorize", "post"),
            ("/v1/session", "delete"),
            ("/v1/browser-sessions", "delete"),
        ):
            self.assertEqual(
                [{"managerBrowserSession": []}],
                document["paths"][path][method]["security"],
            )
        for path, method in (
            ("/v1/automation/clients", "get"),
            ("/v1/automation/clients/{client_id}", "delete"),
        ):
            self.assertEqual(
                [
                    {"managerLocalBearer": []},
                    {"managerBrowserSession": []},
                ],
                document["paths"][path][method]["security"],
            )

    def test_local_manager_client_can_revoke_recovery_client(self):
        enrollment = self._authorize(scopes=("manager.read",))
        principal = enrollment["principal"]
        access_token = enrollment["access_token"]
        local_client = self.api.test_client()
        owner_headers = {
            "Host": "setup.example",
            "Authorization": f"Bearer {self.permanent_secret}",
        }

        listed = local_client.get(
            "/v1/automation/clients",
            headers=owner_headers,
        )
        self.assertEqual(200, listed.status_code, listed.get_json())
        self.assertEqual(
            principal["client_id"],
            listed.get_json()["items"][0]["client_id"],
        )
        revoked = local_client.delete(
            f"/v1/automation/clients/{principal['client_id']}",
            headers={
                **owner_headers,
                "Idempotency-Key": "local-owner-revoke-client",
            },
        )
        self.assertEqual(200, revoked.status_code, revoked.get_json())
        self.assertEqual(
            401,
            self.client.get(
                "/v1/automation/principal",
                headers={
                    **self.forwarded,
                    "Authorization": f"Bearer {access_token}",
                },
            ).status_code,
        )

    def test_authenticated_recovery_clients_are_rate_limited(self):
        enrollment = self._authorize(scopes=("manager.read",))
        now = [1000.0]
        limited_api = create_api(
            self.application,
            self.supervisor,
            client_secret=self.permanent_secret,
            recovery_sessions=self.sessions,
            manager_exposure=self.exposure,
            automation_rate_limiter=ManagerAutomationRateLimiter(
                maximum_requests=1,
                window_seconds=30,
                clock=lambda: now[0],
            ),
        )
        authorization = {
            **self.forwarded,
            "Authorization": f"Bearer {enrollment['access_token']}",
        }
        client = limited_api.test_client()

        self.assertEqual(
            200,
            client.get("/v1/status", headers=authorization).status_code,
        )
        now[0] += 12
        limited = client.get("/v1/status", headers=authorization)

        self.assertEqual(429, limited.status_code)
        self.assertEqual(
            "automation_rate_limited",
            limited.get_json()["error"]["code"],
        )
        self.assertEqual("18", limited.headers["Retry-After"])


if __name__ == "__main__":
    unittest.main()
