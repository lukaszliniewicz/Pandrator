import os
import ssl
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import certifi
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from dulwich.client import default_urllib3_manager

from pandrator_manager.context import WorkspaceLayout
from pandrator_manager.errors import ManagerError
from pandrator_manager.operations.source_errors import _is_tls_verification_error
from pandrator_manager.runtime_specs import pandrator_runtime_specs
from pandrator_manager.tls import (
    SERVER_AUTHENTICATION_OID,
    ca_bundle_environment,
    dulwich_config_with_ca,
    refresh_ca_bundle,
    select_ca_bundle,
)


def _certificate_der(name: str, *, expired: bool = False) -> bytes:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.now(timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=10 if expired else 1))
        .not_valid_after(now - timedelta(days=1) if expired else now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    return certificate.public_bytes(serialization.Encoding.DER)


class ManagerTLSConfigurationTests(unittest.TestCase):
    def test_dulwich_pool_uses_selected_ca_bundle(self):
        configured = str(Path(certifi.where()).resolve())
        config, selection = dulwich_config_with_ca({"PANDRATOR_CA_BUNDLE": configured})

        pool = default_urllib3_manager(
            config,
            base_url="https://github.com/lukaszliniewicz/Pandrator.git",
        )

        self.assertEqual(selection.path, Path(configured))
        self.assertEqual(
            pool.connection_pool_kw["ca_certs"],
            configured,
        )
        self.assertEqual(
            pool.connection_pool_kw["cert_reqs"],
            "CERT_REQUIRED",
        )

    def test_system_bundle_precedes_packaged_certifi(self):
        with mock.patch("pandrator_manager.tls._WINDOWS", False):
            selected = select_ca_bundle(
                {},
                system_candidates=(Path(certifi.where()),),
            )

        self.assertEqual(selected.source, "system")
        self.assertEqual(selected.path, Path(certifi.where()).resolve())

    def test_default_selection_honors_process_environment(self):
        configured = str(Path(certifi.where()).resolve())
        with mock.patch.dict(
            os.environ,
            {"PANDRATOR_CA_BUNDLE": configured},
            clear=False,
        ):
            selected = select_ca_bundle()

        self.assertEqual(
            selected.source,
            "environment:PANDRATOR_CA_BUNDLE",
        )
        self.assertEqual(selected.path, Path(configured))

    def test_invalid_explicit_bundle_is_rejected(self):
        with tempfile.TemporaryDirectory() as raw:
            invalid = Path(raw) / "invalid.pem"
            invalid.write_text("not a certificate", encoding="utf-8")

            with self.assertRaises(ManagerError) as raised:
                select_ca_bundle({"SSL_CERT_FILE": str(invalid)})

        self.assertEqual(raised.exception.code, "invalid_ca_bundle")
        self.assertEqual(
            raised.exception.details["environment_key"],
            "SSL_CERT_FILE",
        )

    def test_windows_store_is_merged_with_certifi(self):
        extra = _certificate_der("company root")
        expired = _certificate_der("expired root", expired=True)
        client_only = _certificate_der("client root")
        entries = {
            "ROOT": [
                (extra, "x509_asn", frozenset({SERVER_AUTHENTICATION_OID})),
                (expired, "x509_asn", True),
                (_certificate_der("signed message"), "pkcs_7_asn", True),
            ],
            "CA": [(client_only, "x509_asn", frozenset({"1.3.6.1.5.5.7.3.2"}))],
        }
        with tempfile.TemporaryDirectory() as raw:
            state = Path(raw).resolve() / "state"
            with (
                mock.patch("pandrator_manager.tls._WINDOWS", True),
                mock.patch(
                    "ssl.enum_certificates",
                    lambda store: entries.get(store, []),
                    create=True,
                ),
            ):
                selected = refresh_ca_bundle(state, environment={}, force=True)
                self.assertIsNotNone(selected)
                self.assertEqual(selected.source, "windows-store")
                self.assertEqual(selected.path, state / "ca-bundle.pem")
                pem = selected.path.read_text(encoding="utf-8")
                extra_pem = (
                    x509.load_der_x509_certificate(extra)
                    .public_bytes(serialization.Encoding.PEM)
                    .decode("ascii")
                )
                expired_pem = (
                    x509.load_der_x509_certificate(expired)
                    .public_bytes(serialization.Encoding.PEM)
                    .decode("ascii")
                )
                client_pem = (
                    x509.load_der_x509_certificate(client_only)
                    .public_bytes(serialization.Encoding.PEM)
                    .decode("ascii")
                )
                self.assertIn(extra_pem.strip(), pem)
                self.assertNotIn(expired_pem.strip(), pem)
                self.assertNotIn(client_pem.strip(), pem)
                self.assertGreater(pem.count("BEGIN CERTIFICATE"), 1)
                self.assertEqual(select_ca_bundle({}).path, selected.path)
                self.assertEqual(
                    ca_bundle_environment({}),
                    {
                        "SSL_CERT_FILE": str(selected.path),
                        "REQUESTS_CA_BUNDLE": str(selected.path),
                        "CURL_CA_BUNDLE": str(selected.path),
                    },
                )
                with mock.patch.dict(
                    os.environ,
                    {
                        key: ""
                        for key in (
                            "PANDRATOR_CA_BUNDLE",
                            "SSL_CERT_FILE",
                            "REQUESTS_CA_BUNDLE",
                            "CURL_CA_BUNDLE",
                        )
                    },
                ):
                    layout = WorkspaceLayout.from_value(Path(raw))
                    spec = pandrator_runtime_specs(layout, mcp_supported=False)[0]
                self.assertEqual(spec.environment["SSL_CERT_FILE"], str(selected.path))

    @unittest.skipUnless(os.name == "nt", "reads the certificate store of Windows")
    def test_the_store_of_this_computer_is_read(self):
        with tempfile.TemporaryDirectory() as raw:
            selected = refresh_ca_bundle(Path(raw), environment={}, force=True)
            assert selected is not None
            pem = selected.path.read_text(encoding="utf-8")
        certifi_pem = Path(certifi.where()).read_text(encoding="utf-8")
        self.assertGreater(pem.count("BEGIN CERTIFICATE"), certifi_pem.count("BEGIN CERTIFICATE"))

    def test_unreadable_windows_store_falls_back_to_certifi(self):
        with tempfile.TemporaryDirectory() as raw:
            state = Path(raw).resolve() / "state"
            with (
                mock.patch("pandrator_manager.tls._WINDOWS", True),
                mock.patch(
                    "ssl.enum_certificates",
                    side_effect=OSError("blocked"),
                    create=True,
                ),
                self.assertLogs("pandrator_manager.tls", level="WARNING") as logs,
            ):
                self.assertIsNone(refresh_ca_bundle(state, environment={}, force=True))
                self.assertTrue(any("certifi" in line for line in logs.output))
                self.assertEqual(select_ca_bundle({}).source, "certifi")

    def test_refresh_never_raises_on_a_full_disk(self):
        with tempfile.TemporaryDirectory() as raw:
            state = Path(raw).resolve() / "state"
            entries = {"ROOT": [(_certificate_der("company root"), "x509_asn", True)]}
            with (
                mock.patch("pandrator_manager.tls._WINDOWS", True),
                mock.patch(
                    "ssl.enum_certificates",
                    lambda store: entries.get(store, []),
                    create=True,
                ),
                mock.patch(
                    "pandrator_manager.tls._atomic_write_bundle",
                    side_effect=OSError(28, "No space left on device"),
                ) as write,
                self.assertLogs("pandrator_manager.tls", level="WARNING") as logs,
            ):
                self.assertIsNone(refresh_ca_bundle(state, environment={}, force=True))
                write.assert_called_once()
                self.assertTrue(any("certifi" in line for line in logs.output))
                self.assertEqual(select_ca_bundle({}).source, "certifi")

    def test_malformed_certificate_falls_back_to_certifi(self):
        with tempfile.TemporaryDirectory() as raw:
            state = Path(raw).resolve() / "state"
            entries = {"ROOT": [(b"not a certificate", "x509_asn", True)]}
            with (
                mock.patch("pandrator_manager.tls._WINDOWS", True),
                mock.patch(
                    "ssl.enum_certificates",
                    lambda store: entries.get(store, []),
                    create=True,
                ),
                self.assertLogs("pandrator_manager.tls", level="WARNING"),
            ):
                self.assertIsNone(refresh_ca_bundle(state, environment={}, force=True))
                self.assertEqual(select_ca_bundle({}).source, "certifi")

    def test_unreadable_bundle_path_falls_back_to_certifi_with_a_log_line(self):
        with tempfile.TemporaryDirectory() as raw:
            state = Path(raw).resolve() / "state"
            state.mkdir()
            entries = {"ROOT": [(_certificate_der("company root"), "x509_asn", True)]}
            bundle = state / "ca-bundle.pem"
            original_stat = Path.stat

            def unreadable(path, *args, **kwargs):
                if Path(path) == bundle:
                    raise PermissionError("access denied")
                return original_stat(path, *args, **kwargs)

            with (
                mock.patch("pandrator_manager.tls._WINDOWS", True),
                mock.patch(
                    "ssl.enum_certificates",
                    lambda store: entries.get(store, []),
                    create=True,
                ),
                mock.patch.object(Path, "stat", autospec=True, side_effect=unreadable),
                self.assertLogs("pandrator_manager.tls", level="WARNING") as logs,
            ):
                self.assertIsNone(refresh_ca_bundle(state, environment={}))
                self.assertTrue(any("certifi" in line for line in logs.output))
                self.assertEqual(select_ca_bundle({}).source, "certifi")

    def test_failed_renewal_keeps_an_existing_valid_bundle_regardless_of_age(self):
        with tempfile.TemporaryDirectory() as raw:
            state = Path(raw).resolve() / "state"
            entries = {"ROOT": [(_certificate_der("company root"), "x509_asn", True)]}
            with (
                mock.patch("pandrator_manager.tls._WINDOWS", True),
                mock.patch(
                    "ssl.enum_certificates",
                    lambda store: entries.get(store, []),
                    create=True,
                ),
            ):
                first = refresh_ca_bundle(state, environment={}, force=True)
                self.assertIsNotNone(first)
                assert first is not None
                target = first.path
                payload = target.read_bytes()
                os.utime(target, (0, 0))
                with (
                    mock.patch(
                        "pandrator_manager.tls._windows_store_pem",
                        side_effect=OSError("store unavailable"),
                    ),
                    self.assertLogs("pandrator_manager.tls", level="WARNING") as logs,
                ):
                    second = refresh_ca_bundle(state, environment={})
                self.assertTrue(any("certifi" in line for line in logs.output))
                self.assertIsNotNone(second)
                assert second is not None
                self.assertEqual(second.path, target)
                self.assertEqual(second.source, "windows-store")
                self.assertEqual(target.read_bytes(), payload)

    def test_ca_bundle_environment_changes_nothing_on_linux(self):
        with mock.patch("pandrator_manager.tls._WINDOWS", False):
            self.assertEqual(ca_bundle_environment({}), {})

    def test_personal_ca_setting_stays_first_on_windows(self):
        with tempfile.TemporaryDirectory() as raw:
            state = Path(raw).resolve() / "state"
            configured = str(Path(certifi.where()).resolve())
            with (
                mock.patch("pandrator_manager.tls._WINDOWS", True),
                mock.patch(
                    "ssl.enum_certificates",
                    side_effect=AssertionError("must not read"),
                    create=True,
                ),
            ):
                self.assertIsNone(
                    refresh_ca_bundle(
                        state,
                        environment={"PANDRATOR_CA_BUNDLE": configured},
                        force=True,
                    )
                )
                self.assertEqual(
                    select_ca_bundle({"PANDRATOR_CA_BUNDLE": configured}).source,
                    "environment:PANDRATOR_CA_BUNDLE",
                )

    def test_nested_certificate_failures_are_recognized(self):
        inner = ssl.SSLCertVerificationError("unable to get local issuer certificate")
        outer = RuntimeError("clone failed", inner)

        self.assertTrue(_is_tls_verification_error(outer))
        self.assertFalse(_is_tls_verification_error(RuntimeError("connection reset")))


if __name__ == "__main__":
    unittest.main()
