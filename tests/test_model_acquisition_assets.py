"""Local model acquisition checks use tiny synthetic pins and fake openers."""

from __future__ import annotations

import hashlib
import io
import os
import threading
from pathlib import Path
from typing import Any

import pytest

from pandrator.logic import audio_cpp_assets
from pandrator.logic.dubbing import crispasr_qwen_assets, pinned_models, qwen_alignment
from pandrator.logic.model_acquisition import (
    ModelAcquisitionDenied,
    host_model_acquisition_scope,
    model_acquisition_scope,
)


def _pinned_spec(payload: bytes) -> dict[str, Any]:
    return {
        "id": "synthetic-probe",
        "label": "Synthetic probe",
        "family": "test",
        "cli_task": "sep",
        "cli_family": "test",
        "directory": "Synthetic",
        "filename": "probe.gguf",
        "kind": "gguf",
        "repo": "example/model",
        "revision": "0" * 40,
        "url": "https://huggingface.co/example/model/resolve/" + "0" * 40 + "/probe.gguf",
        "size_bytes": len(payload),
        "sha256": hashlib.sha256(payload).hexdigest(),
        "utility": None,
        "notes": "synthetic test pin",
    }


def _unexpected_opener(*_args: object, **_kwargs: object) -> object:
    raise AssertionError("network opener ran without an acquisition grant")


def _authorizer_state() -> tuple[list[bool], list[None], Any]:
    allowed = [True]
    calls: list[None] = []

    def authorize() -> None:
        calls.append(None)
        if not allowed[0]:
            raise PermissionError("authorization was revoked")

    return allowed, calls, authorize


def test_audio_cpp_denies_corrupt_miss_but_allows_verified_cache_and_manager_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = b"tiny synthetic audio.cpp GGUF"
    spec = _pinned_spec(payload)
    denied_path = tmp_path / "denied" / "probe.gguf"
    denied_path.parent.mkdir()
    denied_path.write_bytes(b"preserve this corrupt file")

    with monkeypatch.context() as patcher:
        patcher.setattr(
            audio_cpp_assets.shutil,
            "disk_usage",
            lambda _path: pytest.fail("disk-space work ran before authorization"),
        )
        with pytest.raises(ModelAcquisitionDenied):
            audio_cpp_assets._ensure_trusted_file_locked(
                spec, denied_path, None, None, opener=_unexpected_opener, manager_source=None
            )
        with pytest.raises(ModelAcquisitionDenied):
            audio_cpp_assets._ensure_trusted_file_locked(
                spec,
                tmp_path / "missing" / "probe.gguf",
                None,
                None,
                opener=_unexpected_opener,
                manager_source=None,
            )
    assert denied_path.read_bytes() == b"preserve this corrupt file"

    manager_source = tmp_path / "manager" / "probe.gguf"
    manager_source.parent.mkdir()
    manager_source.write_bytes(payload)
    reused_path = audio_cpp_assets._ensure_trusted_file_locked(
        spec,
        tmp_path / "reused" / "probe.gguf",
        None,
        None,
        opener=_unexpected_opener,
        manager_source=manager_source,
    )
    assert reused_path.read_bytes() == payload

    allowed, authorization_calls, authorize = _authorizer_state()
    downloaded_path = tmp_path / "downloaded" / "probe.gguf"
    opens: list[None] = []

    def opener(*_args: object, **_kwargs: object) -> io.BytesIO:
        opens.append(None)
        return io.BytesIO(payload)

    with model_acquisition_scope(authorize):
        assert (
            audio_cpp_assets._ensure_trusted_file_locked(
                spec, downloaded_path, None, None, opener=opener, manager_source=None
            ).read_bytes()
            == payload
        )
    assert len(opens) == 1
    assert len(authorization_calls) == 1

    # A verified cache hit does not consult the authorizer or opener.
    assert (
        audio_cpp_assets._ensure_trusted_file_locked(
            spec, downloaded_path, None, None, opener=_unexpected_opener, manager_source=None
        ).read_bytes()
        == payload
    )
    assert len(authorization_calls) == 1

    allowed[0] = False
    with model_acquisition_scope(authorize), pytest.raises(ModelAcquisitionDenied):
        audio_cpp_assets._ensure_trusted_file_locked(
            spec,
            tmp_path / "revoked" / "probe.gguf",
            None,
            None,
            opener=_unexpected_opener,
            manager_source=None,
        )
    assert len(authorization_calls) == 2
    assert len(opens) == 1


def test_qwen_alignment_denies_corrupt_miss_and_allows_local_gguf_and_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = b"GGUF synthetic aligner"
    monkeypatch.setattr(qwen_alignment, "MODEL_SIZE", len(payload))
    monkeypatch.setattr(qwen_alignment, "MODEL_SHA256", hashlib.sha256(payload).hexdigest())
    monkeypatch.setattr(qwen_alignment, "MODEL_URL", "https://huggingface.co/example/aligner")

    denied_settings = {"qwen_aligner_cache_dir": str(tmp_path / "denied")}
    denied_path = qwen_alignment.cache_path(denied_settings)
    denied_path.parent.mkdir(parents=True)
    denied_path.write_bytes(b"preserve this corrupt file")
    with monkeypatch.context() as patcher:
        patcher.setattr(
            pinned_models.shutil,
            "disk_usage",
            lambda _path: pytest.fail("disk-space work ran before authorization"),
        )
        with pytest.raises(ModelAcquisitionDenied):
            qwen_alignment.ensure_model(denied_settings, opener=_unexpected_opener)
        with pytest.raises(ModelAcquisitionDenied):
            qwen_alignment.ensure_model(
                {"qwen_aligner_cache_dir": str(tmp_path / "missing")},
                opener=_unexpected_opener,
            )
    assert denied_path.read_bytes() == b"preserve this corrupt file"

    local_model = tmp_path / "custom.gguf"
    local_model.write_bytes(payload)
    assert (
        qwen_alignment.ensure_model(
            {"qwen_aligner_model_path": str(local_model)}, opener=_unexpected_opener
        )
        == local_model.resolve()
    )

    allowed, authorization_calls, authorize = _authorizer_state()
    opens: list[None] = []

    def opener(*_args: object, **_kwargs: object) -> io.BytesIO:
        opens.append(None)
        return io.BytesIO(payload)

    settings = {"qwen_aligner_cache_dir": str(tmp_path / "downloaded")}
    with model_acquisition_scope(authorize):
        downloaded_path = qwen_alignment.ensure_model(settings, opener=opener)
    assert downloaded_path.read_bytes() == payload
    assert len(opens) == 1
    assert len(authorization_calls) == 1

    assert qwen_alignment.ensure_model(settings, opener=_unexpected_opener) == downloaded_path
    assert len(authorization_calls) == 1

    allowed[0] = False
    with model_acquisition_scope(authorize), pytest.raises(ModelAcquisitionDenied):
        qwen_alignment.ensure_model(
            {"qwen_aligner_cache_dir": str(tmp_path / "revoked")},
            opener=_unexpected_opener,
        )
    assert len(authorization_calls) == 2
    assert len(opens) == 1


def test_crispasr_asset_denies_corrupt_miss_and_reuses_verified_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = b"tiny pinned CrispASR GGUF"
    asset = crispasr_qwen_assets.PinnedAsset(
        "example/model",
        "abc123",
        "model.gguf",
        len(payload),
        hashlib.sha256(payload).hexdigest(),
    )
    monkeypatch.setitem(crispasr_qwen_assets.ASSETS, "synthetic", asset)

    denied_settings = {"crispasr_cache_dir": str(tmp_path / "denied")}
    denied_path = crispasr_qwen_assets.cache_path(asset, denied_settings)
    denied_path.parent.mkdir(parents=True)
    denied_path.write_bytes(b"preserve this corrupt file")
    with pytest.raises(ModelAcquisitionDenied):
        crispasr_qwen_assets.ensure_asset("synthetic", denied_settings, opener=_unexpected_opener)
    with pytest.raises(ModelAcquisitionDenied):
        crispasr_qwen_assets.ensure_asset(
            "synthetic",
            {"crispasr_cache_dir": str(tmp_path / "missing")},
            opener=_unexpected_opener,
        )
    assert denied_path.read_bytes() == b"preserve this corrupt file"

    allowed, authorization_calls, authorize = _authorizer_state()
    opens: list[None] = []

    def opener(*_args: object, **_kwargs: object) -> io.BytesIO:
        opens.append(None)
        return io.BytesIO(payload)

    settings = {"crispasr_cache_dir": str(tmp_path / "downloaded")}
    with model_acquisition_scope(authorize):
        downloaded_path = crispasr_qwen_assets.ensure_asset("synthetic", settings, opener=opener)
    assert downloaded_path.read_bytes() == payload
    assert len(opens) == 1
    assert len(authorization_calls) == 1

    assert (
        crispasr_qwen_assets.ensure_asset("synthetic", settings, opener=_unexpected_opener)
        == downloaded_path
    )
    assert len(authorization_calls) == 1

    allowed[0] = False
    with model_acquisition_scope(authorize), pytest.raises(ModelAcquisitionDenied):
        crispasr_qwen_assets.ensure_asset(
            "synthetic",
            {"crispasr_cache_dir": str(tmp_path / "revoked")},
            opener=_unexpected_opener,
        )
    assert len(authorization_calls) == 2
    assert len(opens) == 1


def _small_qwen_model(
    monkeypatch: pytest.MonkeyPatch, folder: Path, content: bytes
) -> tuple[dict[str, Any], Path]:
    pin = crispasr_qwen_assets.PinnedAsset(
        "example/model", "abc123", "model.gguf", len(content), hashlib.sha256(content).hexdigest()
    )
    monkeypatch.setitem(crispasr_qwen_assets.ASSETS, "test", pin)
    settings = {"crispasr_cache_dir": str(folder)}
    return settings, crispasr_qwen_assets.cache_path(pin, settings)


def test_a_model_is_read_once_and_again_only_when_its_file_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    content = b"GGUF as it should be"
    settings, model = _small_qwen_model(monkeypatch, tmp_path, content)
    model.parent.mkdir(parents=True, exist_ok=True)
    model.write_bytes(content)
    read: list[Path] = []
    open_file = Path.open

    def opened(path: Path, *args: Any, **kwargs: Any) -> Any:
        if path == model and args == ("rb",):
            read.append(path)
        return open_file(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", opened)
    for _run in range(3):
        found = crispasr_qwen_assets.ensure_asset("test", settings, opener=_unexpected_opener)
        assert found == model
    assert len(read) == 1

    # Another file of the same size in its place is not taken for the one that was read.
    model.write_bytes(content[::-1])
    os.utime(model, (1, 1))
    assert crispasr_qwen_assets.cached_path("test", settings) is None
    assert len(read) == 2


def test_two_runs_at_once_fetch_a_model_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    content = b"GGUF fetched once"
    settings, model = _small_qwen_model(monkeypatch, tmp_path, content)
    requests: list[str] = []
    first, second = threading.Event(), threading.Event()
    found: list[Path] = []

    def opener(request: Any, **_kwargs: object) -> io.BytesIO:
        requests.append(request.full_url)
        if len(requests) == 1:
            first.set()
            # Long enough for the other run to ask as well, if nothing keeps it from that.
            second.wait(2.0)
        else:
            second.set()
        return io.BytesIO(content)

    def run() -> None:
        with host_model_acquisition_scope():
            found.append(crispasr_qwen_assets.ensure_asset("test", settings, opener=opener))

    runs = [threading.Thread(target=run) for _ in range(2)]
    runs[0].start()
    assert first.wait(30)
    runs[1].start()
    for thread in runs:
        thread.join(30)
    assert found == [model, model]
    assert len(requests) == 1
    assert model.read_bytes() == content


def test_a_full_disk_is_named_before_anything_is_fetched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_model_acquisition: None
) -> None:
    settings, _model = _small_qwen_model(monkeypatch, tmp_path, b"GGUF")
    full = type("Usage", (), {"free": 1000})
    monkeypatch.setattr(pinned_models.shutil, "disk_usage", lambda _path: full)
    with pytest.raises(ValueError, match="Not enough free space"):
        crispasr_qwen_assets.ensure_asset("test", settings, opener=_unexpected_opener)
