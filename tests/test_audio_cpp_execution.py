"""Local audio.cpp execution coordination without a running server or model."""

from __future__ import annotations

import errno
import io
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
from contextlib import contextmanager
from pathlib import Path

import pytest

from pandrator.logic import audio_cpp_execution as guard
from pandrator.logic import tts_handler
from pandrator.logic.cancellable_process import ProcessCancelled


@pytest.fixture(autouse=True)
def isolated_lock(monkeypatch, tmp_path):
    monkeypatch.setattr(guard, "_lock_path", lambda: tmp_path / "execution.lock")


def _command(tmp_path: Path, backend: str = "vulkan") -> list[str]:
    return [str(tmp_path / "audiocpp_cli"), "--backend", backend]


def _responses(monkeypatch, *values):
    calls = []
    queue = iter(values)

    def open_response(request, *, timeout):
        calls.append((request, timeout))
        value = next(queue)
        if isinstance(value, BaseException):
            raise value
        return io.BytesIO(json.dumps(value).encode("utf-8"))

    monkeypatch.setattr(guard.urllib.request, "urlopen", open_response)
    return calls


def test_nested_lock_and_exception_release():
    with guard.local_audio_cpp_lock():
        with guard.local_audio_cpp_lock(timeout=0.01):
            pass
    with pytest.raises(RuntimeError, match="boom"):
        with guard.local_audio_cpp_lock():
            raise RuntimeError("boom")
    with guard.local_audio_cpp_lock(timeout=0.1):
        pass


def test_threads_serialize_and_cancellation_releases():
    entered = threading.Event()
    finished = threading.Event()
    cancellation = threading.Event()
    result = []

    def waiter():
        entered.set()
        try:
            with guard.local_audio_cpp_lock(cancellation, timeout=2):
                result.append("entered")
        except ProcessCancelled:
            result.append("cancelled")
        finally:
            finished.set()

    with guard.local_audio_cpp_lock():
        thread = threading.Thread(target=waiter)
        thread.start()
        assert entered.wait(30)
        cancellation.set()
        assert finished.wait(30)
        assert result == ["cancelled"]
    thread.join(timeout=30)
    with guard.local_audio_cpp_lock(timeout=0.1):
        pass


def test_cancel_after_acquisition_releases():
    cancellation = threading.Event()
    with guard.local_audio_cpp_lock(cancellation):
        cancellation.set()
    with pytest.raises(ProcessCancelled):
        with guard.local_audio_cpp_lock(cancellation):
            pass
    with guard.local_audio_cpp_lock(timeout=0.1):
        pass


@pytest.mark.parametrize("timeout", [0, -1, float("inf"), float("nan"), True, "5"])
def test_invalid_timeout(timeout):
    with pytest.raises(ValueError):
        with guard.local_audio_cpp_lock(timeout=timeout):
            pass


def test_elapsed_timeout():
    done = threading.Event()
    result = []

    def waiter():
        try:
            with guard.local_audio_cpp_lock(timeout=0.06):
                result.append("entered")
        except guard.AudioCppExecutionError:
            result.append("timeout")
        finally:
            done.set()

    with guard.local_audio_cpp_lock():
        thread = threading.Thread(target=waiter)
        thread.start()
        assert done.wait(30)
    thread.join(timeout=30)
    assert result == ["timeout"]


_LOCKS = {
    "execution": "from pandrator.logic import audio_cpp_execution as g\n"
    "g._lock_path = lambda: path\n"
    "lock = g.local_audio_cpp_lock\n",
    "model download": "from pandrator.logic.audio_cpp_assets import _model_lock\n"
    "lock = lambda: _model_lock(path, 'model', None)\n",
    "alignment download": "from pandrator.logic.dubbing.qwen_alignment import _download_lock\n"
    "lock = lambda: _download_lock(path, None)\n",
}


@pytest.mark.parametrize("kind", _LOCKS)
def test_processes_wait_for_each_other(tmp_path, kind):
    """Windows also keeps others from reading what a process has locked."""
    script = tmp_path / "waiter.py"
    script.write_text(
        "import pathlib, sys\n"
        "path = pathlib.Path(sys.argv[1])\n"
        f"{_LOCKS[kind]}"
        "print('ready', flush=True)\n"
        "sys.stdin.readline()\n"
        "with lock():\n"
        "    print('entered', flush=True)\n"
        "    sys.stdin.readline()\n",
        encoding="utf-8",
    )
    root = Path(__file__).resolve().parents[1]
    environment = {**os.environ, "PYTHONPATH": str(root)}

    def start():
        process = subprocess.Popen(
            [sys.executable, str(script), str(tmp_path / "shared")],
            cwd=root,
            env=environment,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        started.append(process)
        assert process.stdout.readline().strip() == "ready"
        process.stdin.write("go\n")
        process.stdin.flush()
        return process

    started = []
    try:
        first = start()
        assert first.stdout.readline().strip() == "entered"
        second = start()
        answers = []
        reader = threading.Thread(target=lambda: answers.append(second.stdout.readline()))
        reader.start()
        reader.join(0.5)
        assert not answers and second.poll() is None
        first.communicate("done\n", timeout=30)
        reader.join(30)
        assert answers == ["entered\n"]
        second.communicate("done\n", timeout=30)
        assert first.returncode == second.returncode == 0
    finally:
        for process in started:
            if process.poll() is None:
                process.kill()
                process.wait()
            for stream in (process.stdin, process.stdout):
                stream.close()


@pytest.mark.parametrize(
    "url,expected",
    [
        ("http://127.0.0.1:8060", True),
        ("http://localhost:8060", True),
        ("http://[::1]:8060", True),
        ("https://example.org:8060", False),
        ("http://192.0.2.1:8060", False),
    ],
)
def test_tts_only_local(monkeypatch, url, expected):
    calls = []

    @contextmanager
    def fake_lock(_event=None, **_kwargs):
        calls.append("lock")
        yield

    monkeypatch.setattr(guard, "local_audio_cpp_lock", fake_lock)
    with guard.local_tts_audio_cpp_guard(url):
        pass
    assert bool(calls) is expected


def test_tts_endpoint_guard_wraps_existing_endpoint_lock(monkeypatch):
    order = []

    @contextmanager
    def shared(url, cancel_event=None):
        order.append(("shared-in", url))
        yield
        order.append(("shared-out", url))

    @contextmanager
    def endpoint(url):
        order.append(("endpoint-in", url))
        yield
        order.append(("endpoint-out", url))

    monkeypatch.setattr(
        tts_handler,
        "resolve_openai_audio_endpoint",
        lambda _settings: (
            {"adapter": "audio_cpp", "base_url": "http://localhost:8060"},
            None,
        ),
    )
    monkeypatch.setattr(tts_handler, "local_tts_audio_cpp_guard", shared)
    monkeypatch.setattr(tts_handler, "_audio_cpp_endpoint_lock_for", endpoint)
    with tts_handler.audio_cpp_endpoint_lock({}):
        order.append(("yield", ""))
    assert [item[0] for item in order] == [
        "shared-in",
        "endpoint-in",
        "yield",
        "endpoint-out",
        "shared-out",
    ]


def test_remote_tts_cancellation_interrupts_endpoint_lock_wait(monkeypatch):
    base_url = "http://203.0.113.8:8060"
    # Measure cancellation at the held lock, independently of catalogue setup.
    monkeypatch.setattr(
        tts_handler,
        "resolve_openai_audio_endpoint",
        lambda _settings: ({"adapter": "audio_cpp", "base_url": base_url}, None),
    )
    cancel = threading.Event()
    waiting = threading.Event()
    finished = threading.Event()
    errors = []
    original_lock_for = tts_handler._audio_cpp_endpoint_lock_for
    lock = original_lock_for(base_url)

    def observed_lock_for(url):
        endpoint_lock = original_lock_for(url)
        waiting.set()
        return endpoint_lock

    def request(*_args, **_kwargs):
        pytest.fail("Cancelled synthesis must not send a request")

    def synthesize():
        try:
            tts_handler.text_to_audio(
                "Test.",
                {"service": "audio_cpp", "audio_cpp_base_url": base_url},
                cancel_event=cancel,
            )
        except BaseException as error:
            errors.append(error)
        finally:
            finished.set()

    monkeypatch.setattr(tts_handler, "_audio_cpp_endpoint_lock_for", observed_lock_for)
    monkeypatch.setattr(tts_handler.requests, "post", request)
    thread = threading.Thread(target=synthesize)
    try:
        with lock:
            thread.start()
            assert waiting.wait(30)
            cancel.set()
            assert finished.wait(30), "Cancellation must finish while the endpoint is still held"
            assert len(errors) == 1
            assert isinstance(errors[0], ProcessCancelled)
    finally:
        thread.join(timeout=30)
        assert not thread.is_alive()


def test_remote_tts_precancellation_does_not_enter_synthesis(monkeypatch):
    cancel = threading.Event()
    cancel.set()

    def request(*_args, **_kwargs):
        pytest.fail("Cancelled synthesis must not send a request")

    monkeypatch.setattr(tts_handler.requests, "post", request)
    with pytest.raises(ProcessCancelled):
        tts_handler.text_to_audio(
            "Test.",
            {"service": "audio_cpp", "audio_cpp_base_url": "http://203.0.113.9:8060"},
            cancel_event=cancel,
        )


def test_cpu_skips_residency_http(monkeypatch, tmp_path):
    monkeypatch.setattr(
        guard.urllib.request, "urlopen", lambda *_args, **_kwargs: pytest.fail("HTTP")
    )
    with guard.native_audio_cpp_guard(_command(tmp_path, "cpu")):
        pass


def test_missing_backend_checks_residency(monkeypatch, tmp_path):
    calls = _responses(monkeypatch, {"data": []})
    with guard.native_audio_cpp_guard([str(tmp_path / "audiocpp_cli")]):
        pass
    assert len(calls) == 1


def test_gpu_empty_models_proceeds_without_unload(monkeypatch, tmp_path):
    calls = _responses(monkeypatch, {"data": []})
    with guard.native_audio_cpp_guard(_command(tmp_path)):
        pass
    assert len(calls) == 1
    assert calls[0][1] == 5


def test_gpu_releases_only_loaded_ids_and_verifies(monkeypatch, tmp_path):
    calls = _responses(
        monkeypatch,
        {"data": [{"id": "active", "loaded": True}, {"id": "idle", "loaded": False}]},
        {"unloaded": ["active"], "not_found": []},
        {"data": [{"id": "active", "loaded": False}]},
    )
    with guard.native_audio_cpp_guard(_command(tmp_path)):
        pass
    assert len(calls) == 3
    assert isinstance(calls[1][0], guard.urllib.request.Request)
    assert calls[1][0].get_method() == "POST"
    assert json.loads(calls[1][0].data) == {"model_ids": ["active"]}
    assert calls[1][1] == 10


@pytest.mark.parametrize(
    "responses",
    [
        ({"data": [{"id": "x"}]},),
        ({"data": "bad"},),
        ({"data": [{"id": "x", "loaded": "true"}]},),
        ({"data": [{"id": "", "loaded": True}]},),
        ({"data": [{"id": "x", "loaded": True}]}, {"error": "unsupported"}),
        (
            {"data": [{"id": "x", "loaded": True}]},
            {"unloaded": [], "not_found": []},
            {"data": [{"id": "x", "loaded": True}]},
        ),
    ],
)
def test_gpu_invalid_residency_fails_closed(monkeypatch, tmp_path, responses):
    _responses(monkeypatch, *responses)
    with pytest.raises(guard.AudioCppExecutionError):
        with guard.native_audio_cpp_guard(_command(tmp_path)):
            pass


@pytest.mark.parametrize(
    "error",
    [
        urllib.error.URLError(TimeoutError("timed out")),
        urllib.error.HTTPError("http://127.0.0.1", 404, "missing", {}, None),
        TimeoutError("timed out"),
    ],
)
def test_gpu_probe_errors_fail_closed(monkeypatch, tmp_path, error):
    _responses(monkeypatch, error)
    with pytest.raises(guard.AudioCppExecutionError):
        with guard.native_audio_cpp_guard(_command(tmp_path)):
            pass


@pytest.mark.parametrize(
    "error",
    [
        urllib.error.HTTPError("http://127.0.0.1", 404, "missing", {}, None),
        urllib.error.URLError(TimeoutError("timed out")),
    ],
)
def test_gpu_unload_errors_fail_closed(monkeypatch, tmp_path, error):
    calls = _responses(monkeypatch, {"data": [{"id": "active", "loaded": True}]}, error)
    with pytest.raises(
        guard.AudioCppExecutionError, match="stop its service or choose CPU"
    ):
        with guard.native_audio_cpp_guard(_command(tmp_path)):
            pass
    assert len(calls) == 2


def test_unload_waits_until_the_server_says_nothing_is_loaded(monkeypatch):
    still = {"data": [{"id": "active", "loaded": True}]}
    calls = _responses(
        monkeypatch,
        still,
        {"unloaded": ["active"], "not_found": []},
        still,
        {"data": [{"id": "active", "loaded": False}]},
    )
    guard.unload_loaded_models("http://127.0.0.1:8060")
    assert len(calls) == 4


def test_speech_unload_asks_nothing_it_may_not_or_need_not_ask(monkeypatch):
    settings = {"service": "audio_cpp", "audio_cpp_base_url": "http://127.0.0.1:8060"}
    calls = _responses(monkeypatch)
    # Another computer's server may be working for others.
    tts_handler._release_audio_cpp_models(
        {**settings, "audio_cpp_base_url": "http://192.168.1.20:8060"}
    )
    cancelled = threading.Event()
    cancelled.set()
    tts_handler._release_audio_cpp_models(settings, cancelled)
    tts_handler._release_audio_cpp_models(settings, None, lambda: 0.0)

    def refuse():
        raise tts_handler.TtsIoDenied("no longer authorized")

    monkeypatch.setattr(tts_handler, "check_tts_io", refuse)
    with pytest.raises(tts_handler.TtsIoDenied):
        tts_handler._release_audio_cpp_models(settings)
    assert calls == []


def test_speech_unload_keeps_to_the_time_that_is_left(monkeypatch):
    calls = _responses(
        monkeypatch,
        {"data": [{"id": "active", "loaded": True}]},
        {"unloaded": ["active"], "not_found": []},
        {"data": []},
    )
    guard.unload_loaded_models("http://127.0.0.1:8060", time_left=lambda: 2.5)
    assert [call[1] for call in calls] == [2.5, 2.5, 2.5]


def test_speech_unload_waits_no_longer_than_the_time_that_is_left(monkeypatch):
    loaded = {"data": [{"id": "active", "loaded": True}]}
    _responses(monkeypatch, loaded, {"unloaded": ["active"], "not_found": []}, loaded)
    deadlines = []

    def wait(_cancel, deadline):
        deadlines.append(deadline - time.monotonic())
        raise guard.AudioCppExecutionError("over")

    monkeypatch.setattr(guard, "_wait", wait)
    with pytest.raises(guard.AudioCppExecutionError, match="over"):
        guard.unload_loaded_models("http://127.0.0.1:8060", time_left=lambda: 0.005)
    assert deadlines[0] < 0.006


def test_speech_unload_leaves_a_server_without_the_route_alone(monkeypatch):
    calls = _responses(
        monkeypatch,
        {"data": [{"id": "active", "loaded": True}]},
        urllib.error.HTTPError("http://127.0.0.1", 404, "missing", {}, None),
    )
    tts_handler._release_audio_cpp_models(
        {"service": "audio_cpp", "audio_cpp_base_url": "http://127.0.0.1:8060"}
    )
    assert [call[0] if isinstance(call[0], str) else call[0].full_url for call in calls] == [
        "http://127.0.0.1:8060/v1/models",
        "http://127.0.0.1:8060/v1/tasks/unload_models",
    ]


def test_gpu_oversize_response_fails_closed(monkeypatch, tmp_path):
    monkeypatch.setattr(
        guard.urllib.request,
        "urlopen",
        lambda *_args, **_kwargs: io.BytesIO(b"x" * (1024 * 1024 + 1)),
    )
    with pytest.raises(guard.AudioCppExecutionError, match="too large"):
        with guard.native_audio_cpp_guard(_command(tmp_path)):
            pass


@pytest.mark.parametrize(
    "error",
    [
        urllib.error.URLError(ConnectionRefusedError(errno.ECONNREFUSED, "refused")),
        ConnectionRefusedError(errno.ECONNREFUSED, "refused"),
    ],
)
def test_connection_refused_allows_stopped_service(monkeypatch, tmp_path, error):
    calls = _responses(monkeypatch, error)
    with guard.native_audio_cpp_guard(_command(tmp_path)):
        pass
    assert len(calls) == 1


@pytest.mark.parametrize(
    "host,port,expected",
    [
        ("127.0.0.1", 9876, "http://127.0.0.1:9876"),
        ("0.0.0.0", 9876, "http://127.0.0.1:9876"),
        ("::", 9876, "http://[::1]:9876"),
        ("::1", 9876, "http://[::1]:9876"),
    ],
)
def test_server_config_address(tmp_path, host, port, expected):
    (tmp_path / "server.json").write_text(json.dumps({"host": host, "port": port}))
    assert guard._server_url(_command(tmp_path)) == expected


@pytest.mark.parametrize(
    "config",
    [
        {"host": "example.org", "port": 8060},
        {"host": "127.0.0.1", "port": 0},
        {"host": "127.0.0.1", "port": 65536},
        {"host": "127.0.0.1", "port": "8060"},
        {"host": "127.0.0.1", "port": True},
        {"host": "127.0.0.1"},
        [],
    ],
)
def test_invalid_server_config_fails_closed(tmp_path, config):
    (tmp_path / "server.json").write_text(json.dumps(config))
    with pytest.raises(guard.AudioCppExecutionError):
        guard._server_url(_command(tmp_path))
