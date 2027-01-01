"""The Manager and Pandrator on one address of a private network, and on all of IPv6.

127.0.0.2 stands for the address of a network: it is another address than the
loopback one that the programs of this computer use, and every computer has it.
"""

from __future__ import annotations

import http.client
import json
import logging
import os
import socket
import sys
import threading
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest
from waitress.server import TcpWSGIServer

from pandrator.web import api_server, cli
from pandrator_manager.api import create_api
from pandrator_manager.application import create_application
from pandrator_manager.application_runtime import ApplicationRuntime
from pandrator_manager.client import ManagerClient
from pandrator_manager.context import WorkspaceLayout
from pandrator_manager.daemon import _close_api_connections, create_manager_server
from pandrator_manager.network import (
    AccessMode,
    EndpointExposure,
    NetworkConfiguration,
    save_network_configuration,
)
from pandrator_manager.runtime_specs import PANDRATOR_API_SERVICE, pandrator_runtime_specs
from pandrator_manager.supervisor import ProcessSupervisor

SECRET = "n" * 43
REPOSITORY = Path(__file__).resolve().parents[1]
# The real program, which must not reach a speech service of this computer.
SERVE = """
import sys
from scripts.closed_speech_ports import close_speech_ports
close_speech_ports()
from pandrator.web.cli import main
raise SystemExit(main(sys.argv[1:]))
"""

NETWORK = "127.0.0.2"
# An address of the documentation's own network, which no computer has.
ABSENT = "192.0.2.77"


def _ipv6_available():
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as probe:
            probe.bind(("::1", 0))
    except OSError:
        return False
    return True


def _second_loopback_available():
    try:
        with closing(socket.create_server((NETWORK, 0))):
            return True
    except OSError:
        return False


needs_network = pytest.mark.skipif(
    not _second_loopback_available(), reason="this system has only one loopback address"
)
needs_ipv6 = pytest.mark.skipif(not _ipv6_available(), reason="no IPv6 on this computer")
ADDRESSES = [
    pytest.param(NETWORK, marks=needs_network),
    pytest.param("::", marks=needs_ipv6),
]


def _free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _private(host, port, *, name=None, **more):
    return EndpointExposure(
        mode=AccessMode.PRIVATE_NETWORK,
        bind_host=host,
        port=port,
        public_url=f"http://{name or host}:{port}",
        allow_insecure_remote=True,
        **more,
    )


def _listening(port, pid=None):
    return {
        connection.laddr.ip
        for connection in psutil.Process(pid).net_connections(kind="inet")
        if connection.status == psutil.CONN_LISTEN and connection.laddr.port == port
    }


def _ask(host, port, method="GET", path="/v1/health", headers=None, body=None):
    with closing(http.client.HTTPConnection(host, port, timeout=10)) as connection:
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        return response.status, response.read()


def _ready(answer):
    return json.loads(answer).get("ready") is True


def _api(directory, exposure):
    application = create_application(directory)
    application.instance_id = "one-address"
    supervisor = ProcessSupervisor(
        application.context, application.store, manager_instance_id="one-address"
    )
    return create_api(application, supervisor, client_secret=SECRET, manager_exposure=exposure)


@pytest.fixture
def serve_manager(tmp_path):
    """A Manager's server as the daemon starts and ends it."""

    running = []

    def serve(exposure):
        server = create_manager_server(_api(tmp_path, exposure), exposure)
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        running.append((server, thread))
        return server

    def stop():
        while running:
            server, thread = running.pop()
            server.trigger.pull_trigger(
                lambda selected=server: _close_api_connections(selected._map)
            )
            thread.join(30)
            assert not thread.is_alive()
            server.task_dispatcher.shutdown()

    serve.stop = stop
    yield serve
    stop()


@needs_network
def test_the_manager_listens_on_the_chosen_address_and_on_loopback(serve_manager):
    port = _free_port()
    serve_manager(_private(NETWORK, port))
    assert _listening(port) == {"127.0.0.1", NETWORK}
    assert _ask("127.0.0.1", port)[0] == 200
    assert _ask(NETWORK, port)[0] == 200
    # A name that nobody has chosen is refused on both.
    for host in ("127.0.0.1", NETWORK):
        assert _ask(host, port, headers={"Host": "attacker.example"})[0] == 400
    serve_manager.stop()
    assert _listening(port) == set()


@pytest.mark.parametrize(
    ("exposure", "addresses"),
    [
        (EndpointExposure(port=0), {"127.0.0.1"}),
        ("0.0.0.0", {"0.0.0.0"}),
        pytest.param("::", {"::", "127.0.0.1"}, marks=needs_ipv6),
    ],
)
def test_nothing_else_listens_anywhere_new(serve_manager, exposure, addresses):
    if isinstance(exposure, str):
        exposure = _private(exposure, _free_port(), name="gpu-box.local")
    server = serve_manager(exposure)
    assert _listening(int(server.effective_port)) == addresses


def test_the_manager_runs_when_the_chosen_address_is_missing(serve_manager, caplog):
    """A VPN that connects later must not keep the Manager away."""

    port = _free_port()
    with caplog.at_level(logging.WARNING):
        serve_manager(_private(ABSENT, port))
    assert ABSENT in caplog.text
    assert _ask("127.0.0.1", port)[0] == 200
    assert _listening(port) == {"127.0.0.1"}


@pytest.mark.parametrize("host", ADDRESSES)
def test_a_manager_on_one_address_is_reached_and_stopped(tmp_path, monkeypatch, host):
    for name in [key for key in os.environ if key.startswith("PANDRATOR_MANAGER_")]:
        monkeypatch.delenv(name)
    layout = WorkspaceLayout.from_value(tmp_path / "workspace")
    layout.ensure_base_directories()
    port = _free_port()
    save_network_configuration(
        layout,
        NetworkConfiguration(
            manager=_private(host, port, name="gpu-box.local"),
            application=EndpointExposure(port=_free_port()),
        ),
    )
    client = ManagerClient.ensure_running(layout.workspace, timeout_seconds=30)
    try:
        assert client.status()["workspace"] == str(layout.workspace)
        assert client.recovery_page_ready()
        assert client.recovery_url().startswith(f"http://gpu-box.local:{port}/recovery#token=")
    finally:
        client.stop_manager()
        assert client._wait_for_shutdown_confirmation(timeout_seconds=30)


@pytest.mark.parametrize("host", ADDRESSES)
def test_pandrator_on_one_address_starts_opens_and_stops(tmp_path, monkeypatch, host):
    """The real program, started and opened by the real supervisor."""

    monkeypatch.chdir(REPOSITORY)
    monkeypatch.setenv("PYTHONPATH", str(REPOSITORY))
    application = create_application(tmp_path / "workspace")
    application.instance_id = "one-address"
    layout = application.context.layout
    layout.ensure_base_directories()
    layout.credential.write_text(SECRET, encoding="utf-8")
    port = _free_port()
    exposure = _private(host, port, name="gpu-box.local")
    spec = pandrator_runtime_specs(
        layout,
        exposure=exposure,
        preferences={"PANDRATOR_OWNER_PASSWORD": "one-address-owner-2027"},
        mcp_supported=False,
    )[0]
    assert spec.arguments[:2] == ("-m", "pandrator")
    spec = spec.model_copy(
        update={
            "executable": sys.executable,
            "arguments": ("-c", SERVE, *spec.arguments[2:]),
            "startup_timeout_seconds": 60,
        }
    )
    supervisor = ProcessSupervisor(
        application.context, application.store, manager_instance_id="one-address"
    )
    supervisor.register(spec)
    runtime = ApplicationRuntime(
        application,
        supervisor,
        client_secret=SECRET,
        manager_exposure=EndpointExposure(port=0),
        exposure=exposure,
        environment={},
        shutdown_event=threading.Event(),
    )
    try:
        service = supervisor.start(PANDRATOR_API_SERVICE)
        assert service.endpoint == spec.readiness.url.removesuffix("/api/v1/health")
        assert service.process is not None
        assert _listening(port, service.process.pid) == {host, "127.0.0.1"}
        # Another program would be told that the port is taken.
        with pytest.raises(RuntimeError, match=f"port {port} is in use"):
            supervisor._check_ports(spec)
        deadline = time.monotonic() + 60
        # While it prepares itself the answer has the same field.
        while not _ready(_ask(spec.readiness.local_host, port, path="/api/v1/health")[1]):
            assert time.monotonic() < deadline
            time.sleep(0.2)
        opened = runtime._browser_url(runtime.snapshot())
        assert opened.startswith(f"http://gpu-box.local:{port}/")
    finally:
        supervisor.stop(PANDRATOR_API_SERVICE)
        supervisor.shutdown(stop_children=True)
    supervisor._check_ports(spec)


@needs_network
def test_pandrator_closes_both_addresses(monkeypatch):
    port, stop = _free_port(), threading.Event()
    monkeypatch.setattr(api_server.signal, "signal", lambda *_args: None)

    def app(_environ, start_response):
        start_response("200 OK", [("Content-Type", "text/plain")])
        return [b"here"]

    listening = threading.Event()
    thread = threading.Thread(
        target=api_server.serve_api,
        args=(app,),
        kwargs={
            "host": NETWORK,
            "port": port,
            "threads": 2,
            "url_scheme": "http",
            "loopback_too": True,
            "on_listening": listening.set,
            "stop_event": stop,
        },
        daemon=True,
    )
    thread.start()
    try:
        assert listening.wait(30)
        assert _listening(port) == {"127.0.0.1", NETWORK}
        assert _ask("127.0.0.1", port) == _ask(NETWORK, port) == (200, b"here")
    finally:
        stop.set()
        thread.join(30)
    assert not thread.is_alive()
    assert _listening(port) == set()


@needs_network
def test_any_free_port_is_the_same_at_both_addresses():
    channels = {}
    server = api_server.create_api_server(
        lambda _environ, _start: [], channels, host=NETWORK, port=0, loopback_too=True
    )
    try:
        addresses = {
            listener.socket.getsockname()
            for listener in channels.values()
            if isinstance(listener, TcpWSGIServer)
        }
        (port,) = {port for _host, port in addresses}
        assert addresses == {("127.0.0.1", port), (NETWORK, port)}
    finally:
        api_server.close_waitress_connections(channels)
        server.task_dispatcher.shutdown()


@needs_network
def test_a_taken_loopback_port_leaves_nothing_open():
    with closing(socket.create_server(("127.0.0.1", 0))) as other:
        port = other.getsockname()[1]
        with pytest.raises(OSError):
            api_server.create_api_server(
                lambda _environ, _start: [], {}, host=NETWORK, port=port, loopback_too=True
            )
        assert _listening(port) == {"127.0.0.1"}


def test_pandrator_says_that_the_chosen_address_is_missing(tmp_path, capsys):
    port = _free_port()
    code = cli.main(
        [
            "--data-dir",
            str(tmp_path / "data"),
            "serve",
            "--host",
            ABSENT,
            "--port",
            str(port),
            "--public-url",
            f"http://{ABSENT}:{port}",
            "--allow-insecure-remote",
            "--no-open-browser",
        ]
    )
    assert code == 1
    assert f"does not have the address {ABSENT}" in capsys.readouterr().err


def _exchange(api, host, origin, *, remote="192.0.2.44", scheme="http"):
    """Sign a browser in, as the page does with the link from this computer."""

    client = api.test_client()
    issued = client.post(
        "/v1/recovery-sessions",
        headers={
            "Host": "localhost",
            "Authorization": f"Bearer {SECRET}",
            "Idempotency-Key": f"{host}-{origin}-{remote}-{scheme}",
        },
        json={},
        environ_overrides={"REMOTE_ADDR": "127.0.0.1"},
    )
    assert issued.status_code == 200
    token = issued.get_json()["url"].partition("#token=")[2]
    answer = client.post(
        "/v1/recovery/exchange",
        headers={"Host": host, "Origin": origin},
        json={"token": token},
        environ_overrides={"REMOTE_ADDR": remote, "wsgi.url_scheme": scheme},
    )
    code = (answer.get_json().get("error") or {}).get("code")
    return answer.status_code, code


def test_a_trusted_host_signs_in_and_a_foreign_page_does_not(tmp_path):
    api = _api(
        tmp_path,
        _private("0.0.0.0", 8098, name="gpu-box.local", trusted_hosts=("192.168.1.5",)),
    )
    refused = (403, "invalid_origin")
    trusted, public = "192.168.1.5:8098", "gpu-box.local:8098"
    assert _exchange(api, public, f"http://{public}")[0] == 200
    assert _exchange(api, trusted, f"http://{trusted}")[0] == 200
    # A proxy may name this Manager by another accepted host.
    assert _exchange(api, trusted, f"http://{public}")[0] == 200
    for host, origin in (
        (trusted, "http://attacker.example"),
        (trusted, "http://192.168.1.5:9000"),
        (trusted, f"https://{trusted}"),
        (trusted, "null"),
        (trusted, "http://[broken"),
        (public, f"http://{trusted}"),
        (public, "http://attacker.example"),
    ):
        assert _exchange(api, host, origin) == refused, (host, origin)
    assert _exchange(api, "attacker.example", "http://attacker.example") == (400, "invalid_host")
    # The browser on this computer, and a page on a visitor's own computer.
    own = "localhost:8098"
    assert _exchange(api, own, f"http://{own}", remote="127.0.0.1")[0] == 200
    assert _exchange(api, own, f"http://{own}") == refused


def test_behind_an_https_proxy_only_this_computer_comes_without_https(tmp_path):
    api = _api(
        tmp_path,
        EndpointExposure(
            mode=AccessMode.HTTPS_PROXY,
            port=8098,
            public_url="https://setup.example",
            trusted_hosts=("other.example",),
            proxy_hops=1,
        ),
    )
    refused = (403, "invalid_origin")
    assert _exchange(api, "other.example", "https://other.example", scheme="https")[0] == 200
    # A proxy that does not say that the visitor came by HTTPS.
    assert _exchange(api, "other.example", "https://other.example")[0] == 200
    assert _exchange(api, "other.example", "http://other.example") == refused
    assert _exchange(api, "setup.example", "http://setup.example") == refused
    own = "localhost:8098"
    assert _exchange(api, own, f"http://{own}", remote="127.0.0.1")[0] == 200
    # One that passes the request on under the local name.
    assert _exchange(api, own, "https://setup.example")[0] == 200


def test_a_chosen_address_stays_as_it_was_saved(tmp_path):
    layout = WorkspaceLayout.from_value(tmp_path)
    layout.ensure_base_directories()
    saved = NetworkConfiguration(manager=_private("100.101.102.103", 8098))
    save_network_configuration(layout, saved)
    stored = json.loads(layout.network_configuration.read_text(encoding="utf-8"))
    assert set(stored["manager"]) == {
        "mode",
        "bind_host",
        "port",
        "public_url",
        "trusted_hosts",
        "proxy_hops",
        "allow_insecure_remote",
    }
    assert stored["manager"]["bind_host"] == "100.101.102.103"
    assert SimpleNamespace(**stored["manager"]).port == 8098
