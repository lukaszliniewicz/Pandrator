import html
import json
import os
import re
import ssl
import tempfile
import threading
import unittest
import uuid
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import pytest
import requests
from werkzeug.serving import make_server

from pandrator.web.api import create_app
from pandrator_mcp.__main__ import _shell_argument, main
from pandrator_mcp.credentials import (
    CredentialReference,
    CredentialResolver,
    SecretValue,
)
from pandrator_mcp.enrollment import enroll_target
from pandrator_mcp.network_policy import TargetMode
from pandrator_mcp.targets import (
    TargetIdentityExpectation,
    TargetProfile,
    TargetRegistry,
    TargetStore,
)
from tests.test_mcp_application_client import create_test_ca
from tests.web_test_support import prepare_web_test_data_root


class MemoryCredentialBackend:
    name = "keyring"

    def __init__(self):
        self.values = {}

    def resolve(self, reference: CredentialReference) -> SecretValue:
        return SecretValue(self.values[reference.reference])

    def store(
        self,
        reference: CredentialReference,
        value: SecretValue,
    ) -> None:
        self.values[reference.reference] = value.reveal()

    def delete(self, reference: CredentialReference) -> None:
        self.values.pop(reference.reference, None)


class McpEnrollmentTests(unittest.TestCase):
    def test_browser_pkce_enrollment_pins_identity_and_hides_secret(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data_root = root / "data"
            prepare_web_test_data_root(data_root)
            ca_path, certificate_path, key_path = create_test_ca(root)
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls.load_cert_chain(certificate_path, key_path)

            app = create_app(
                data_root=data_root,
                testing=True,
                trusted_hosts=["127.0.0.1"],
                public_origin="https://127.0.0.1:1",
            )
            app.extensions["pandrator"]["auth"].initialize_owner(
                "correct horse battery staple"
            )
            server = make_server(
                "127.0.0.1",
                0,
                app,
                threaded=True,
                ssl_context=tls,
            )
            origin = f"https://127.0.0.1:{server.server_port}"
            app.extensions["pandrator"]["identity"].public_origin = origin
            thread = threading.Thread(
                target=server.serve_forever,
                daemon=True,
            )
            thread.start()
            try:
                config = root / "targets.json"
                client_id = str(uuid.uuid4())
                profile = TargetProfile(
                    name="private",
                    mode=TargetMode.PRIVATE_NETWORK,
                    application_origin=origin,
                    allowed_private_cidrs=("127.0.0.0/8",),
                    ca_bundle=str(ca_path),
                    automation_client_id=client_id,
                    requested_application_scopes=(
                        "app.read",
                        "app.cancel",
                    ),
                )
                store = TargetStore(config)
                store.put(profile)
                registry = TargetRegistry(store.load())
                backend = MemoryCredentialBackend()
                credentials = CredentialResolver((backend,))

                def approve(url):
                    browser = requests.Session()
                    page = browser.get(
                        url,
                        verify=str(ca_path),
                        timeout=10,
                    )
                    nonce = re.search(
                        r'name="authorization_nonce" value="([^"]+)"',
                        page.text,
                    ).group(1)
                    consent = browser.post(
                        url,
                        data={
                            "authorization_nonce": nonce,
                            "decision": "approve",
                            "password": ("correct horse battery staple"),
                        },
                        verify=str(ca_path),
                        allow_redirects=False,
                        timeout=10,
                    )
                    self.assertEqual(302, consent.status_code)
                    callback = browser.get(
                        consent.headers["Location"],
                        timeout=10,
                    )
                    self.assertEqual(200, callback.status_code)
                    return True

                with patch(
                    "pandrator_mcp.enrollment.webbrowser.open",
                    side_effect=approve,
                ):
                    summary = enroll_target(
                        profile=profile,
                        binding=registry.bind("private"),
                        store=store,
                        credentials=credentials,
                        scopes=("app.read", "app.cancel"),
                        expires_in_days=7,
                    )

                updated = store.load(missing_ok=False)[0]
                raw = next(iter(backend.values.values()))
                serialized = config.read_text(encoding="utf-8")
                self.assertEqual(client_id, summary.client_id)
                self.assertEqual(
                    summary.target_instance_id,
                    updated.expected_identity.application_instance_id,
                )
                self.assertEqual(
                    "automation:" + client_id,
                    updated.enrolled_subject,
                )
                self.assertTrue(raw.startswith("pan_"))
                self.assertNotIn(raw, serialized)
                self.assertNotIn(raw, repr(summary))

                rotated_profile = store.load(missing_ok=False)[0]
                rotated_registry = TargetRegistry((rotated_profile,))
                with patch(
                    "pandrator_mcp.enrollment.webbrowser.open",
                    side_effect=approve,
                ):
                    rotated = enroll_target(
                        profile=rotated_profile,
                        binding=rotated_registry.bind("private"),
                        store=store,
                        credentials=credentials,
                        scopes=("app.read", "app.cancel"),
                        expires_in_days=7,
                    )
                new_raw = next(iter(backend.values.values()))
                self.assertTrue(rotated.credential_rotated)
                self.assertNotEqual(raw, new_raw)
                old_response = requests.get(
                    f"{origin}/api/v1/system/identity",
                    headers={"Authorization": f"Bearer {raw}"},
                    verify=str(ca_path),
                    timeout=10,
                )
                new_response = requests.get(
                    f"{origin}/api/v1/system/identity",
                    headers={"Authorization": f"Bearer {new_raw}"},
                    verify=str(ca_path),
                    timeout=10,
                )
                self.assertEqual(401, old_response.status_code)
                self.assertEqual(200, new_response.status_code)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=30)
                app.extensions["pandrator"]["database"].dispose()


def test_signing_in_again_keeps_the_place_of_the_secret():
    client_id = str(uuid.uuid4())
    stored = CredentialReference(
        backend="keyring", reference="my-own-name", audience="application"
    )
    profile = TargetProfile(
        name="team",
        mode=TargetMode.EXTERNAL_HTTPS,
        application_origin="https://pandrator.example",
        automation_client_id=client_id,
        application_credential=stored,
    )

    def sign_in(**options):
        # Without scopes the enrollment stops right after the references were compared.
        with pytest.raises(ValueError) as caught:
            enroll_target(
                profile=profile, binding=None, store=None, credentials=None, scopes=(), **options
            )
        return str(caught.value)

    assert "scope is required" in sign_in()
    assert "scope is required" in sign_in(credential_reference="my-own-name")
    assert "can orphan" in sign_in(credential_reference="another-name")


def _start_local_application(
    root: Path,
    *,
    manager_instance_id: str = "manager-one",
):
    data_root = root / "data"
    prepare_web_test_data_root(data_root)
    ca_path, certificate_path, key_path = create_test_ca(root)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(certificate_path, key_path)
    with patch.dict(os.environ, {"PANDRATOR_MANAGER_INSTANCE": manager_instance_id}):
        app = create_app(
            data_root=data_root,
            testing=True,
            trusted_hosts=["127.0.0.1"],
            public_origin="https://127.0.0.1:1",
        )
    app.extensions["pandrator"]["auth"].initialize_owner(
        "correct horse battery staple"
    )
    server = make_server(
        "127.0.0.1",
        0,
        app,
        threaded=True,
        ssl_context=tls,
    )
    origin = f"https://127.0.0.1:{server.server_port}"
    app.extensions["pandrator"]["identity"].public_origin = origin
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return app, server, thread, origin, ca_path


def _headless_response(stderr_buffer: StringIO, ca_path: Path):
    def complete(_prompt: str = "") -> str:
        printed = stderr_buffer.getvalue()
        match = re.search(
            r"(https://127\.0\.0\.1:\d+/api/v1/auth/automation/authorize\?\S+)",
            printed,
        )
        assert match is not None, printed
        url = match.group(1)
        browser = requests.Session()
        page = browser.get(url, verify=str(ca_path), timeout=10)
        nonce = re.search(
            r'name="authorization_nonce" value="([^"]+)"',
            page.text,
        ).group(1)
        consent = browser.post(
            url,
            data={
                "authorization_nonce": nonce,
                "decision": "approve",
                "password": "correct horse battery staple",
            },
            verify=str(ca_path),
            allow_redirects=False,
            timeout=10,
        )
        assert consent.status_code == 200, consent.status_code
        response = re.search(r"<textarea[^>]*>([^<]+)</textarea>", consent.text)
        assert response is not None, consent.text
        return html.unescape(response.group(1))

    return complete


def _cli(arguments: list[str]) -> tuple[int, str, str]:
    output = StringIO()
    error = StringIO()
    with redirect_stdout(output), redirect_stderr(error):
        code = main(arguments)
    return code, output.getvalue(), error.getvalue()


def test_documented_remote_setup_runs_in_order_against_a_local_application(tmp_path):
    app, server, thread, origin, ca_path = _start_local_application(tmp_path)
    try:
        config = tmp_path / "targets.json"
        base = [
            "target",
            "--config",
            str(config),
        ]
        target = [
            "--mode",
            "lan",
            "--origin",
            origin,
            "--allowed-cidr",
            "127.0.0.0/8",
            "--ca-bundle",
            str(ca_path),
            "--scope",
            "app.read",
        ]
        code, _out, error = _cli([*base, "add", "team", *target])
        assert code == 0, error

        backend = MemoryCredentialBackend()
        resolver = CredentialResolver((backend,))

        def run_login(*extra: str):
            output, errors = StringIO(), StringIO()
            with (
                patch(
                    "pandrator_mcp.__main__.CredentialResolver",
                    return_value=resolver,
                ),
                patch(
                    "pandrator_mcp.enrollment.webbrowser.open",
                ) as browser_open,
                patch(
                    "pandrator_mcp.enrollment.getpass.getpass",
                    side_effect=_headless_response(errors, ca_path),
                ),
                redirect_stdout(output),
                redirect_stderr(errors),
            ):
                result = main([*base, "login", "team", "--headless", *extra])
            return result, output.getvalue(), errors.getvalue(), browser_open

        code, output, error, browser_open = run_login()
        assert code == 0, error
        browser_open.assert_not_called()
        assert origin in error
        assert "restart the mcp server" in error.lower()
        stored = TargetStore(config).load(missing_ok=False)[0]
        identity = app.extensions["pandrator"]["identity"]
        assert stored.expected_identity.application_instance_id == identity.instance_id
        assert stored.expected_identity.manager_instance_id == "manager-one"
        assert stored.application_credential is not None
        assert len(backend.values) == 1

        # An older profile may carry the pin without the Manager's instance ID.
        TargetStore(config).update_identity(
            "team",
            TargetIdentityExpectation(
                application_instance_id=identity.instance_id,
                canonical_application_origin=origin,
                manager_instance_id=None,
            ),
        )
        with patch(
            "pandrator_mcp.__main__.CredentialResolver",
            return_value=resolver,
        ):
            code, output, error = _cli([*base, "pin", "team"])
        assert code == 0, error
        assert "manager-one" in output
        pinned = TargetStore(config).load(missing_ok=False)[0]
        assert pinned.expected_identity.manager_instance_id == "manager-one"

        with (
            patch(
                "pandrator_mcp.doctor.CredentialResolver",
                return_value=resolver,
            ),
            patch(
                "pandrator_mcp.__main__.CredentialResolver",
                return_value=resolver,
            ),
        ):
            code, output, error = _cli(
                ["doctor", "--target", "team", "--config", str(config)]
            )
        assert code == 0, output + error
        assert json.loads(output)["healthy"] is True

        code, _out, error = _cli([*base, "add", "team", *target, "--replace"])
        assert code == 2
        assert (
            f"target --config {_shell_argument(config)} logout"
            in json.loads(error)["error"]["message"]
        )
        still = TargetStore(config).load(missing_ok=False)[0]
        assert still.application_credential is not None

        with patch(
            "pandrator_mcp.__main__.CredentialResolver",
            return_value=resolver,
        ):
            code, output, error = _cli([*base, "logout", "team", "--yes"])
        assert code == 0, error
        assert backend.values == {}
        assert TargetStore(config).load(missing_ok=False)[0].application_credential is None

        code, _out, error = _cli(
            [
                *base,
                "source-root-add",
                "team",
                "downloads",
                str(tmp_path / "downloads"),
            ]
        )
        assert code == 0, error
        code, _out, error = _cli(
            [*base, "output-root-set", "team", str(tmp_path / "outputs")]
        )
        assert code == 0, error
        before_replace = TargetStore(config).load(missing_ok=False)[0]
        code, _out, error = _cli([*base, "add", "team", *target, "--replace"])
        assert code == 0, error
        after_replace = TargetStore(config).load(missing_ok=False)[0]
        assert (
            after_replace.automation_client_id
            == before_replace.automation_client_id
        )
        assert (
            after_replace.local_source_roots
            == before_replace.local_source_roots
        )
        assert after_replace.local_output_root == before_replace.local_output_root

        code, output, error, browser_open = run_login()
        assert code == 0, error
        browser_open.assert_not_called()
        assert len(backend.values) == 1
        relogged = TargetStore(config).load(missing_ok=False)[0]
        assert relogged.expected_identity.application_instance_id == identity.instance_id

        TargetStore(config).update_identity(
            "team",
            TargetIdentityExpectation(
                application_instance_id="an-earlier-instance",
                canonical_application_origin=origin,
                manager_instance_id="manager-one",
            ),
        )
        code, _output, error, _browser_open = run_login()
        assert code == 2
        assert "target logout" in error
        assert "--replace" in error
        unchanged = TargetStore(config).load(missing_ok=False)[0]
        assert (
            unchanged.expected_identity.application_instance_id
            == "an-earlier-instance"
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=30)
        app.extensions["pandrator"]["database"].dispose()


if __name__ == "__main__":
    unittest.main()
