"""Sound-mix reads stay bounded while the rendered bytes stay identical."""

from __future__ import annotations

from typing import Any

import pytest

from pandrator.web.sounds import sound_mix_publication, sound_mix_snapshot
from tests.test_sound_mix_service import _render
from tests.test_sound_mix_service import domain as domain  # noqa: F401


def _project_with_cue(value: Any) -> dict[str, Any]:
    project = value.audiobook
    value.add_cue(
        project,
        {"kind": "before_segment", "segment_id": project["segment_ids"][1]},
        {"mode": "insert", "fade_in_ms": 0, "fade_out_ms": 0},
    )
    return project


def test_matching_pcm_base_renders_byte_for_byte_without_copy(domain, monkeypatch) -> None:
    project = _project_with_cue(domain)
    expected = _render(domain, project)
    expected_bytes = domain.paths.managed_path(expected.relative_path).read_bytes()

    calls: list[str] = []
    original = sound_mix_publication.normalize_mix_audio

    def track(source, destination, **kwargs):
        calls.append(source.name)
        return original(source, destination, **kwargs)

    monkeypatch.setattr(sound_mix_publication, "normalize_mix_audio", track)
    monkeypatch.setattr(sound_mix_publication, "_matching_pcm_base", lambda *a, **k: False)
    monkeypatch.setattr(sound_mix_publication, "_cached_artifact", lambda *a, **k: None)
    normalized = _render(domain, project)
    normalized_bytes = domain.paths.managed_path(normalized.relative_path).read_bytes()

    assert expected_bytes == normalized_bytes
    assert calls == ["base.wav", "effect.wav"]
    assert (
        expected.metadata_json["sound_mix"]["mix_signature"]
        == (normalized.metadata_json["sound_mix"]["mix_signature"])
    )


def test_request_checks_registered_size_and_job_hashes(domain, monkeypatch) -> None:
    project = _project_with_cue(domain)
    hashes: list[str] = []
    original = sound_mix_snapshot.sha256_file

    def track(path):
        hashes.append(path.name)
        return original(path)

    monkeypatch.setattr(sound_mix_snapshot, "sha256_file", track)
    prepared = domain.service.prepare(
        project["session_id"], project["base"].id, verify_hashes=False
    )
    assert hashes == []
    assert prepared.has_cues
    sound_mix_snapshot.verify_prepared_files(prepared, verify_hashes=False)
    assert hashes == []

    base_path = prepared.base_path
    original_bytes = base_path.read_bytes()
    base_path.write_bytes(original_bytes[:-1])
    with pytest.raises(ValueError, match="content hash changed"):
        domain.service.prepare(project["session_id"], project["base"].id, verify_hashes=False)
    assert hashes == []

    changed = bytearray(original_bytes)
    changed[-1] ^= 1
    base_path.write_bytes(bytes(changed))
    assert domain.service.prepare(
        project["session_id"], project["base"].id, verify_hashes=False
    ).has_cues
    assert hashes == []
    with pytest.raises(ValueError, match="content hash changed"):
        domain.service.prepare(project["session_id"], project["base"].id)
    assert hashes


def test_job_and_publication_each_hash_inputs_once(domain, monkeypatch) -> None:
    project = _project_with_cue(domain)
    prepared = domain.service.prepare(project["session_id"], project["base"].id)
    inputs = len(sound_mix_snapshot._prepared_inputs(prepared))
    hashes: list[str] = []
    original = sound_mix_snapshot.sha256_file

    def track(path):
        hashes.append(path.name)
        return original(path)

    monkeypatch.setattr(sound_mix_snapshot, "sha256_file", track)
    _render(domain, project)
    assert len(hashes) == 2 * inputs
