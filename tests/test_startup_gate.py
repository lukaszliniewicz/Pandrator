"""The application ``serve`` listens with while it prepares, and workers' wait.

A server binds its port before its database is opened and upgraded, so that
the Manager sees a healthy server within seconds: health answers at once with
``"ready": false`` and what the server is doing, the rest of the API says
``starting``, and a browser gets a page that opens the app when it is ready.
Workers wait for such a server instead of upgrading the same database again.
"""

from __future__ import annotations

import gzip
import json
import os
import secrets
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from wsgiref.types import StartResponse, WSGIEnvironment

import pytest
import requests
from werkzeug.test import Client

from pandrator.runtime import DataPaths, startup_status
from pandrator.web import cli
from pandrator.web.api import create_app, static_directory
from pandrator.web.auth import BootstrapTokenStore
from pandrator.web.database import SCHEMA_HEAD
from pandrator.web.startup_gate import MANAGER_BROWSER_BOOTSTRAP_PATH, StartupGate

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/schema-0089-cast-book.sql.gz"
STATIC = static_directory()
PAGE_TEXT = "Pandrator is getting ready"
BASE = "http://127.0.0.1:{port}"
WINDOWS = sys.platform == "win32"


def restore_0089(paths: DataPaths) -> Path:
    """Put the recorded 0089 database into a data folder as its web database."""

    dump = gzip.decompress(FIXTURE.read_bytes())
    with sqlite3.connect(paths.database) as db:
        db.executescript(dump.decode("utf-8"))
        assert db.execute("SELECT version_num FROM alembic_version").fetchone() == (
            "0089_job_progress_state",
        )
    return paths.database


def data_folder_with_0089(tmp_path: Path, name: str) -> DataPaths:
    """A data folder that takes the marker branch of ``import_legacy_data``."""

    paths = DataPaths.from_value(tmp_path / name).ensure()
    restore_0089(paths)
    paths.migration_marker.write_text(
        json.dumps({"version": 1, "status": "complete"}), encoding="utf-8"
    )
    return paths


def subprocess_environment() -> dict[str, str]:
    environment = dict(os.environ)
    inherited = environment.get("PYTHONPATH")
    environment["PYTHONPATH"] = (
        os.pathsep.join([str(ROOT), inherited]) if inherited else str(ROOT)
    )
    environment["PYTHONNOUSERSITE"] = "1"
    # A test never starts a remote server with an owner password it did not set.
    environment.pop("PANDRATOR_OWNER_PASSWORD", None)
    return environment


def free_port() -> int:
    """A port the OS has free right now; 8098 belongs to a developer's tunnel."""

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


class ServeRun:
    """A real ``serve`` process of this tree, stopped however its test ends."""

    def __init__(
        self,
        paths: DataPaths,
        port: int,
        *arguments: str,
        environment: dict[str, str] | None = None,
    ) -> None:
        self.paths = paths
        self.port = port
        self.arguments = arguments
        self.environment = environment or {}
        self.stdout_path = paths.root / "serve.stdout.log"
        self.stderr_path = paths.root / "serve.stderr.log"
        self.process: subprocess.Popen[bytes] | None = None
        self._handles: list[Any] = []

    def command(self) -> list[str]:
        return [
            sys.executable,
            "-m",
            "pandrator",
            "--data-dir",
            str(self.paths.root),
            "serve",
            "--host",
            "127.0.0.1",
            "--port",
            str(self.port),
            *self.arguments,
        ]

    def __enter__(self) -> "ServeRun":
        self._handles = [
            self.stdout_path.open("wb"),
            self.stderr_path.open("wb"),
        ]
        self.process = subprocess.Popen(
            self.command(),
            stdin=subprocess.DEVNULL,
            stdout=self._handles[0],
            stderr=self._handles[1],
            env={**subprocess_environment(), **self.environment},
        )
        return self

    def __exit__(self, *_error: object) -> None:
        if self.poll() is None:
            assert self.process is not None
            self.process.kill()
            self.process.wait(timeout=60)
        for handle in self._handles:
            handle.close()
        self._handles = []

    @property
    def pid(self) -> int:
        assert self.process is not None
        return self.process.pid

    def poll(self) -> int | None:
        assert self.process is not None
        return self.process.poll()

    def wait(self, timeout: float = 60) -> int:
        assert self.process is not None
        return self.process.wait(timeout=timeout)

    def terminate(self, timeout: float = 30) -> int:
        """Ask the server to stop as the Manager and a person would."""

        assert self.process is not None
        self.process.send_signal(signal.SIGTERM)
        return self.process.wait(timeout=timeout)

    def stderr_text(self) -> str:
        return self.stderr_path.read_text(encoding="utf-8", errors="replace")


def wait_for_health(
    run: ServeRun,
    matches: Callable[[dict[str, Any]], bool],
    *,
    timeout: float = 60,
) -> dict[str, Any]:
    """The first health answer that satisfies ``matches``, or why none came."""

    deadline = time.monotonic() + timeout
    last: object = "no answer"
    while time.monotonic() < deadline:
        if run.poll() is not None:
            raise AssertionError(
                f"the server ended before it answered: {run.stderr_text()}"
            )
        try:
            response = requests.get(
                BASE.format(port=run.port) + "/api/v1/health", timeout=2
            )
            if response.status_code == 200:
                payload = response.json()
                if matches(payload):
                    return payload
                last = payload
        except (requests.RequestException, ValueError) as error:
            last = error
        time.sleep(0.1)
    raise AssertionError(
        f"health never answered as expected: {last}; {run.stderr_text()}"
    )


def gate_for(*, remote: bool = False, static_dir: Path = STATIC) -> StartupGate:
    return StartupGate(
        trusted_hosts=[],
        remote=remote,
        static_dir=static_dir,
        database_name="pandrator.sqlite3",
    )


def tiny_app(
    environ: WSGIEnvironment, start_response: StartResponse
) -> Iterable[bytes]:
    start_response("200 OK", [("Content-Type", "text/plain")])
    return [b"the app"]


@pytest.fixture
def reporter(tmp_path: Path):
    """An active reporter on a data folder of its own, stopped afterwards."""

    startup_status._reset()
    paths = DataPaths.from_value(tmp_path).ensure()
    startup_status.activate(paths)
    try:
        yield paths
    finally:
        startup_status.finish()
        startup_status._reset()


def test_g1_the_gate_answers_for_a_server_that_is_not_ready_yet(
    reporter: DataPaths, tmp_path: Path
) -> None:
    startup_status.report(
        startup_status.MIGRATING,
        step="0092",
        step_index=3,
        step_count=5,
        detail="d",
    )
    gate = gate_for()
    client = Client(gate)

    health = client.get("/api/v1/health")
    assert health.status_code == 200
    payload = health.get_json()
    assert payload["status"] == "ok"
    assert payload["service"] == "pandrator"
    assert payload["protocol_version"] == "v1"
    assert payload["database"] == "pandrator.sqlite3"
    assert payload["ready"] is False
    assert payload["migration"] == "running"
    startup = payload["startup"]
    assert startup["phase"] == startup_status.MIGRATING
    assert (
        startup["step"],
        startup["step_index"],
        startup["step_count"],
        startup["detail"],
    ) == ("0092", 3, 5, "d")
    assert isinstance(startup["started_at"], float)
    assert isinstance(startup["elapsed_s"], float)
    assert startup["elapsed_s"] >= 0
    assert startup["error"] is None

    sessions = client.get("/api/v1/sessions")
    assert sessions.status_code == 503
    assert sessions.headers["Retry-After"] == "5"
    assert sessions.headers["Cache-Control"] == "no-store"
    error = sessions.get_json()["error"]
    assert error["code"] == "starting"
    assert "getting ready" in error["message"]

    for path in ("/", "/library/some-book"):
        page = client.get(path)
        assert page.status_code == 200
        assert page.headers["Content-Type"].startswith("text/html")
        assert "charset=utf-8" in page.headers["Content-Type"]
        assert PAGE_TEXT in page.data.decode("utf-8")
        assert page.headers["Cache-Control"] == "no-store"
        assert page.headers["X-Content-Type-Options"] == "nosniff"
        assert page.headers["Referrer-Policy"] == "no-referrer"
        policy = page.headers["Content-Security-Policy"]
        assert "default-src 'none'" in policy
        assert "script-src 'unsafe-inline'" in policy
        assert "frame-ancestors 'none'" in policy

    assert client.get("/_app/x.js").status_code == 503

    assert client.get("/", headers={"Host": "evil.example"}).status_code == 400
    assert (
        client.get("/favicon-32.png", headers={"Host": "evil.example"}).status_code
        == 400
    )

    icon = client.get("/favicon-32.png")
    assert icon.status_code == 200
    assert icon.headers["Content-Type"] == "image/png"
    assert icon.data == (STATIC / "favicon-32.png").read_bytes()
    logo = client.get("/pandrator-logo.webp")
    assert logo.headers["Content-Type"] == "image/webp"
    assert logo.data == (STATIC / "pandrator-logo.webp").read_bytes()
    assert Client(gate_for(static_dir=tmp_path / "no-assets")).get(
        "/favicon-32.png"
    ).status_code == 404

    startup_status.fail("boom")
    failed = client.get("/api/v1/health").get_json()
    assert failed["migration"] == "failed"
    assert failed["startup"]["phase"] == startup_status.FAILED
    assert failed["startup"]["error"] == "boom"
    # A server exposed beyond the loopback interface hides its own paths.
    remote = Client(gate_for(remote=True)).get("/api/v1/health").get_json()
    assert remote["startup"]["phase"] == startup_status.FAILED
    assert remote["startup"]["error"] is None

    gate.open(tiny_app)
    assert gate.app is tiny_app
    for path in ("/", "/api/v1/health", "/api/v1/sessions"):
        reached = client.get(path)
        assert reached.status_code == 200
        assert reached.data == b"the app"


def test_g2_a_server_prepares_behind_a_held_lock_and_then_serves(tmp_path: Path) -> None:
    startup_status._reset()
    paths = data_folder_with_0089(tmp_path, "g2")
    run = ServeRun(paths, free_port(), "--no-open-browser")
    with run:
        # The upgrade's own BEGIN IMMEDIATE waits on this writer.
        lock = sqlite3.connect(paths.database, isolation_level=None)
        try:
            lock.execute("BEGIN IMMEDIATE")
            payload = wait_for_health(
                run,
                lambda answer: answer["startup"]["phase"]
                in {startup_status.BACKUP, startup_status.MIGRATING},
            )
            assert payload["ready"] is False
            assert payload["migration"] == "running"

            url = BASE.format(port=run.port)
            page = requests.get(url + "/", timeout=10)
            assert page.status_code == 200
            assert PAGE_TEXT in page.text
            sessions = requests.get(url + "/api/v1/sessions", timeout=10)
            assert sessions.status_code == 503
            assert sessions.json()["error"]["code"] == "starting"

            record = startup_status.read(paths)
            assert record is not None
            assert record["pid"] == run.pid
            preparing = startup_status.server_preparing(paths)
            assert preparing is not None
            assert preparing["pid"] == run.pid
        finally:
            lock.execute("ROLLBACK")
            lock.close()

        ready = wait_for_health(
            run, lambda answer: answer["ready"] is True, timeout=300
        )
        assert ready["ready"] is True
        index = requests.get(BASE.format(port=run.port) + "/", timeout=10)
        assert index.text == (STATIC / "index.html").read_text(encoding="utf-8")

        with sqlite3.connect(paths.database) as db:
            assert db.execute("SELECT version_num FROM alembic_version").fetchall() == [
                (SCHEMA_HEAD,)
            ]
        assert len(list(paths.backups.glob("pre-web-*"))) == 1

        code = run.terminate()
        if WINDOWS:
            assert code is not None
        else:
            assert code == 0


def test_g3_a_failed_preparation_keeps_the_server_up(tmp_path: Path) -> None:
    startup_status._reset()
    paths = data_folder_with_0089(tmp_path, "g3")
    with sqlite3.connect(paths.database) as db:
        db.execute("UPDATE alembic_version SET version_num = 'zzzz_unknown'")
        db.commit()

    run = ServeRun(paths, free_port(), "--no-open-browser")
    with run:
        payload = wait_for_health(
            run, lambda answer: answer["startup"]["phase"] == startup_status.FAILED
        )
        assert payload["ready"] is False
        assert payload["migration"] == "failed"
        assert "This library was last used by a newer Pandrator." in payload["startup"]["error"]
        assert "Traceback" not in payload["startup"]["error"]
        assert "CommandError" not in payload["startup"]["error"]
        page = requests.get(BASE.format(port=run.port) + "/", timeout=10)
        assert page.status_code == 200
        assert PAGE_TEXT in page.text

        time.sleep(5)
        assert run.poll() is None, run.stderr_text()

        code = run.terminate()
        if WINDOWS:
            assert code is not None
        else:
            assert code == 3


@pytest.mark.skipif(WINDOWS, reason="terminate() ends the process without a signal")
def test_g4_a_server_stopped_while_preparing_leaves_the_upgrade_to_the_next_run(
    tmp_path: Path,
) -> None:
    startup_status._reset()
    paths = data_folder_with_0089(tmp_path, "g4")
    run = ServeRun(paths, free_port(), "--no-open-browser")
    with run:
        lock = sqlite3.connect(paths.database, isolation_level=None)
        try:
            lock.execute("BEGIN IMMEDIATE")
            # Held by this writer, so the server is in its upgrade and waiting.
            wait_for_health(
                run,
                lambda answer: answer["startup"]["phase"]
                in {startup_status.BACKUP, startup_status.MIGRATING},
            )
            code = run.terminate()
            assert code == 3
            assert "Stopped while preparing" in run.stderr_text()
        finally:
            lock.execute("ROLLBACK")
            lock.close()

    migrated = subprocess.run(
        [
            sys.executable,
            "-m",
            "pandrator",
            "--data-dir",
            str(paths.root),
            "migrate",
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=300,
        env=subprocess_environment(),
    )
    assert migrated.returncode == 0, migrated.stderr
    with sqlite3.connect(paths.database) as db:
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert db.execute("SELECT version_num FROM alembic_version").fetchall() == [
            (SCHEMA_HEAD,)
        ]


def test_g5_a_worker_waits_while_the_server_prepares(tmp_path: Path) -> None:
    startup_status._reset()
    paths = DataPaths.from_value(tmp_path / "served").ensure()
    startup_status.activate(paths)
    lines: list[str] = []
    returned = threading.Event()

    def wait() -> None:
        startup_status.wait_while_server_prepares(paths, poll_s=0.05, say=lines.append)
        returned.set()

    try:
        startup_status.report(startup_status.MIGRATING, step_index=2, step_count=5)
        waiter = threading.Thread(target=wait, daemon=True)
        waiter.start()
        try:
            time.sleep(0.3)
            assert not returned.is_set()
            assert len(lines) == 1
            assert f"PID {os.getpid()}" in lines[0]
            assert "step 2 of 5" in lines[0]
            startup_status.finish()
            assert returned.wait(30)
        finally:
            returned.set()
            waiter.join(timeout=30)
    finally:
        startup_status._reset()

    # No record at all: nothing to wait for, and nothing to say.
    quiet = DataPaths.from_value(tmp_path / "quiet").ensure()
    startup_status.wait_while_server_prepares(quiet, poll_s=0.05, say=lines.append)
    assert len(lines) == 1


def test_g6_remote_serve_without_an_owner_password_stops_with_3(tmp_path: Path) -> None:
    paths = DataPaths.from_value(tmp_path / "g6").ensure()
    port = free_port()
    with ServeRun(
        paths,
        port,
        "--public-url",
        BASE.format(port=port),
        "--allow-insecure-remote",
        "--no-open-browser",
    ) as run:
        code = run.wait(timeout=60)
        assert code == 3
        assert (
            "Remote mode requires an initialized owner password."
            in run.stderr_text()
        )


def test_serve_listens_before_it_prepares(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The order the gate exists for: the line, then the work, then the app."""

    built: list[str] = []
    closed: list[str] = []
    application = SimpleNamespace(
        extensions={
            "pandrator": {
                "services": SimpleNamespace(close=lambda: closed.append("closed"))
            }
        }
    )
    monkeypatch.setattr(
        cli,
        "serve_network_profile",
        lambda _args: cli.ServeNetworkProfile(
            public_url="",
            public_scheme="",
            remote=False,
            trusted_hosts=("localhost", "127.0.0.1", "[::1]"),
            browser_url="http://127.0.0.1:8791",
        ),
    )

    def build_app(**_kwargs):
        built.append("app")
        return application

    monkeypatch.setattr(cli, "create_app", build_app)
    monkeypatch.delenv("PANDRATOR_BOOTSTRAP_TOKEN", raising=False)

    def serve(gate, **kwargs):
        assert gate.app is None
        # Without --proxy-hops no peer may say who the client is.
        assert kwargs["trust_loopback_proxy"] is False
        kwargs["on_listening"]()
        deadline = time.monotonic() + 60
        while gate.app is None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert built == ["app"]

    monkeypatch.setattr(cli, "waitress_serve", serve)
    arguments = SimpleNamespace(
        data_dir=str(tmp_path),
        command="serve",
        host="127.0.0.1",
        port=8791,
        public_url="",
        proxy_hops=0,
        trusted_host=[],
        allow_insecure_remote=False,
        open_browser=False,
        threads=6,
    )
    try:
        assert cli.command_serve(arguments) == 0
    finally:
        startup_status._reset()
    assert closed == ["closed"]
    assert (
        "Pandrator API listening on http://127.0.0.1:8791 (getting ready)"
        in capsys.readouterr().out
    )


MANAGER_SECRET = "synthetic-local-manager-secret"


def manager_credential(tmp_path: Path) -> Path:
    credential = tmp_path / "manager-credential"
    credential.write_text(MANAGER_SECRET + "\n", encoding="utf-8")
    return credential


def test_h1_the_manager_gets_a_browser_token_while_the_server_prepares(
    reporter: DataPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Open in the Manager asks for a sign-in token; the gate checks and holds it."""

    monkeypatch.setenv("PANDRATOR_MANAGER_CREDENTIAL", str(manager_credential(tmp_path)))
    gate = StartupGate(
        trusted_hosts=[],
        remote=False,
        static_dir=STATIC,
        database_name="pandrator.sqlite3",
        manager_handoff=True,
    )
    client = Client(gate)
    manager = {"Authorization": f"Bearer {MANAGER_SECRET}"}
    loopback = {"REMOTE_ADDR": "127.0.0.1"}

    handed = client.post(
        MANAGER_BROWSER_BOOTSTRAP_PATH, headers=manager, environ_base=loopback
    )
    assert handed.status_code == 200
    payload = handed.get_json()
    assert payload["expires_in_seconds"] == 120
    token = payload["token"]
    assert len(token) >= 32

    # The app's own credential rule, before the app exists.
    wrong = client.post(
        MANAGER_BROWSER_BOOTSTRAP_PATH,
        headers={"Authorization": "Bearer not-the-secret"},
        environ_base=loopback,
    )
    assert wrong.status_code == 401
    assert wrong.get_json()["error"]["code"] == "manager_authentication_failed"
    elsewhere = client.post(
        MANAGER_BROWSER_BOOTSTRAP_PATH,
        headers=manager,
        environ_base={"REMOTE_ADDR": "192.0.2.7"},
    )
    assert elsewhere.status_code == 401

    # Behind a proxy the peer is the proxy, so the gate hands out nothing.
    proxied = Client(gate_for())
    held = proxied.post(
        MANAGER_BROWSER_BOOTSTRAP_PATH, headers=manager, environ_base=loopback
    )
    assert held.status_code == 503
    assert held.get_json()["error"]["code"] == "starting"

    granted: list[list[str]] = []
    gate.open(tiny_app, grant_pending=granted.append)
    assert granted == [[token]]
    # From now on the app answers the handoff itself.
    after = client.post(
        MANAGER_BROWSER_BOOTSTRAP_PATH, headers=manager, environ_base=loopback
    )
    assert after.get_data() == b"the app"

    monkeypatch.delenv("PANDRATOR_MANAGER_CREDENTIAL")
    unmanaged = Client(
        StartupGate(
            trusted_hosts=[],
            remote=False,
            static_dir=STATIC,
            database_name="pandrator.sqlite3",
            manager_handoff=True,
        )
    )
    refused = unmanaged.post(
        MANAGER_BROWSER_BOOTSTRAP_PATH, headers=manager, environ_base=loopback
    )
    assert refused.status_code == 503
    assert refused.get_json()["error"]["code"] == "manager_not_configured"


def test_h2_a_token_handed_out_while_preparing_signs_the_browser_in_once(
    tmp_path: Path,
) -> None:
    bootstrap = BootstrapTokenStore()
    app = create_app(data_root=tmp_path, testing=True, bootstrap_tokens=bootstrap)
    try:
        token = secrets.token_urlsafe(32)
        cli.grant_pending_browser_tokens(app, bootstrap, [token])
        browser = app.test_client()
        signed_in = browser.post("/api/v1/auth/bootstrap", json={"token": token})
        assert signed_in.status_code == 200, signed_in.get_json()
        again = app.test_client().post("/api/v1/auth/bootstrap", json={"token": token})
        assert again.status_code == 401
    finally:
        app.extensions["pandrator"]["services"].close()


def test_h3_a_token_taken_while_preparing_counts_its_time_from_the_open() -> None:
    store = BootstrapTokenStore()
    upgraded_for = 600.0
    raw = store.issue()
    unpostponed = BootstrapTokenStore()
    stale = unpostponed.issue()
    # Issued before an upgrade that took longer than a token lives.
    for held, token in ((store, raw), (unpostponed, stale)):
        held._tokens[token[:12]].expires_at = time.monotonic() + 120 - upgraded_for
    before = store._tokens[raw[:12]].expires_at
    store.postpone(-5)
    assert store._tokens[raw[:12]].expires_at == before
    store.postpone(upgraded_for)
    assert store.consume_grant(raw) is not None
    assert unpostponed.consume_grant(stale) is None


def test_h4_open_in_the_manager_during_an_upgrade_signs_the_browser_in(
    tmp_path: Path,
) -> None:
    startup_status._reset()
    paths = data_folder_with_0089(tmp_path, "h4")
    credential = manager_credential(tmp_path)
    run = ServeRun(
        paths,
        free_port(),
        "--no-open-browser",
        environment={"PANDRATOR_MANAGER_CREDENTIAL": str(credential)},
    )
    url = BASE.format(port=run.port)
    manager = {"Authorization": f"Bearer {MANAGER_SECRET}"}
    with run:
        lock = sqlite3.connect(paths.database, isolation_level=None)
        try:
            lock.execute("BEGIN IMMEDIATE")
            wait_for_health(
                run,
                lambda answer: answer["startup"]["phase"]
                in {startup_status.BACKUP, startup_status.MIGRATING},
            )
            handed = requests.post(
                url + MANAGER_BROWSER_BOOTSTRAP_PATH, headers=manager, timeout=10
            )
            assert handed.status_code == 200, handed.text
            token = handed.json()["token"]
        finally:
            lock.execute("ROLLBACK")
            lock.close()

        wait_for_health(run, lambda answer: answer["ready"] is True, timeout=300)
        browser = requests.Session()
        signed_in = browser.post(
            url + "/api/v1/auth/bootstrap", json={"token": token}, timeout=10
        )
        assert signed_in.status_code == 200, signed_in.text
        assert browser.get(url + "/api/v1/sessions", timeout=10).status_code == 200
        # And the app's own handoff, now that it is open.
        later = requests.post(
            url + MANAGER_BROWSER_BOOTSTRAP_PATH, headers=manager, timeout=10
        )
        assert later.status_code == 200
        assert later.json()["token"] != token
        run.terminate()
