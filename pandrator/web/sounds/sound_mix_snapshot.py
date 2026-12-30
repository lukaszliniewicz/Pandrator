"""Prepared sound-mix snapshot, fingerprint, and file-pin verification."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable

from sqlalchemy.orm import Session

from pandrator.runtime import DataPaths

from ..artifacts.artifacts import ArtifactService, sha256_file
from ..db.database import Database
from ..settings.settings_policy import RevisionConflict, stable_hash
from .sound_mix_anchors import _cue_snapshots
from .sound_mix_inputs import (
    _load_snapshot,
    _require_audio_artifact,
    _snapshot_pins,
)
from .sound_mix_manifest import _base_geometry

SOUND_MIX_RENDERER_VERSION = "sound-mix-render-v2"


@dataclass(frozen=True, slots=True)
class PreparedSoundMix:
    """Path-bearing, process-local snapshot; never serialize this object."""

    session_id: str
    workflow_kind: str
    storage_key: str
    sound_plan_id: str | None
    sound_plan_revision: int
    speech_plan_revision_id: str | None
    base_artifact_id: str
    base_content_hash: str
    base_path: Path
    base_metadata: dict[str, Any]
    timeline_artifact_id: str | None
    timeline_content_hash: str | None
    timeline_path: Path | None
    rate: int
    channels: int
    base_frames: int
    fixed_timeline: bool
    cues: tuple[dict[str, Any], ...]
    source_paths: dict[str, Path]
    source_take_ids: tuple[str, ...]
    pins: dict[str, Any]
    request_fingerprint: str
    payload: dict[str, Any]
    sizes: dict[str, int | None] = field(default_factory=dict)
    cache_artifact_id: str | None = None
    cache_artifact_hash: str | None = None

    @property
    def has_cues(self) -> bool:
        return bool(self.cues)


def prepare_sound_mix(
    database: Database,
    paths: DataPaths,
    artifacts: ArtifactService,
    session_id: str,
    base_artifact_id: str,
    *,
    timeline_artifact_id: str | None = None,
    expected_revision: int | None = None,
    before_io: Callable[[], None] | None = None,
    authorization_guard: Callable[[Session], None] | None = None,
    authorize_input: Callable[[Session, str], None] | None = None,
    verify_hashes: bool = True,
) -> PreparedSoundMix:
    """Freeze all database pins, then inspect inputs without writes."""

    with database.snapshot_session() as session:
        snapshot = _load_snapshot(
            session,
            session_id,
            base_artifact_id,
            timeline_artifact_id,
            authorization_guard=authorization_guard,
            authorize_input=authorize_input,
        )
    if expected_revision is not None and snapshot["plan"]["revision"] != expected_revision:
        raise RevisionConflict("The sound plan changed. Review the current cues before rendering.")
    session_record = snapshot["session"]
    base = _require_audio_artifact(snapshot["base"], session_id=session_id, label="base artifact")
    timeline = (
        _require_audio_artifact(
            snapshot["timeline"], session_id=session_id, label="timeline artifact"
        )
        if timeline_artifact_id
        else None
    )
    base_path = paths.managed_path(str(base["relative_path"]))
    timeline_path = paths.managed_path(str(timeline["relative_path"])) if timeline else None
    pins = _snapshot_pins(snapshot)
    if not snapshot["included_cues"]:
        fingerprint = stable_hash(
            {"renderer_version": SOUND_MIX_RENDERER_VERSION, "pins": pins, "cues": []}
        )
        return PreparedSoundMix(
            session_id=session_id,
            workflow_kind=session_record["workflow_kind"],
            storage_key=session_record["storage_key"],
            sound_plan_id=snapshot["plan"]["id"],
            sound_plan_revision=snapshot["plan"]["revision"],
            speech_plan_revision_id=snapshot["plan"]["speech_plan_revision_id"],
            base_artifact_id=base["id"],
            base_content_hash=str(base["content_hash"]),
            base_path=base_path,
            base_metadata=deepcopy(base.get("metadata_json") or {}),
            timeline_artifact_id=timeline["id"] if timeline else None,
            timeline_content_hash=timeline["content_hash"] if timeline else None,
            timeline_path=timeline_path,
            rate=0,
            channels=0,
            base_frames=0,
            fixed_timeline=session_record["workflow_kind"] != "audiobook",
            cues=(),
            source_paths={},
            source_take_ids=(),
            pins=pins,
            request_fingerprint=fingerprint,
            payload={
                "session_id": session_id,
                "base_artifact_id": base["id"],
                "base_content_hash": base["content_hash"],
                "timeline_artifact_id": timeline["id"] if timeline else None,
                "timeline_content_hash": timeline["content_hash"] if timeline else None,
                "sound_plan_id": snapshot["plan"]["id"],
                "sound_plan_revision": snapshot["plan"]["revision"],
                "speech_plan_revision_id": snapshot["plan"]["speech_plan_revision_id"],
                "request_fingerprint": fingerprint,
            },
        )
    if before_io is not None:
        before_io()
    if not base_path.is_file():
        raise ValueError("The base audio artifact is missing from managed storage.")
    if timeline_path is not None and not timeline_path.is_file():
        raise ValueError("The timeline audio artifact is missing from managed storage.")
    rate, channels, base_frames, fixed_timeline = _base_geometry(
        base,
        session_record["workflow_kind"],
        base_path,
        before_io=before_io,
    )
    anchor_source = snapshot["timeline"] if timeline_artifact_id else snapshot["base"]
    anchor_metadata = deepcopy((anchor_source or {}).get("metadata_json") or {})
    cues, cue_paths = _cue_snapshots(
        snapshot,
        anchor_metadata=anchor_metadata,
        source_is_base=not bool(timeline_artifact_id),
        paths=paths,
        rate=rate,
        channels=channels,
        base_frames=base_frames,
        before_io=before_io,
    )
    prepared = PreparedSoundMix(
        session_id=session_id,
        workflow_kind=session_record["workflow_kind"],
        storage_key=session_record["storage_key"],
        sound_plan_id=snapshot["plan"]["id"],
        sound_plan_revision=snapshot["plan"]["revision"],
        speech_plan_revision_id=snapshot["plan"]["speech_plan_revision_id"],
        base_artifact_id=base["id"],
        base_content_hash=str(base["content_hash"]),
        base_path=base_path,
        base_metadata=deepcopy(base.get("metadata_json") or {}),
        timeline_artifact_id=timeline["id"] if timeline else None,
        timeline_content_hash=timeline["content_hash"] if timeline else None,
        timeline_path=timeline_path,
        rate=rate,
        channels=channels,
        base_frames=base_frames,
        fixed_timeline=fixed_timeline,
        cues=cues,
        source_paths=cue_paths,
        source_take_ids=snapshot["source_take_ids"],
        pins=pins,
        request_fingerprint="",
        payload={},
    )
    variants = snapshot.get("variants") or {}
    take_data = snapshot.get("take_data") or {}
    sizes: dict[str, int | None] = {"base": base.get("size_bytes")}
    if prepared.timeline_path is not None:
        sizes["timeline"] = timeline.get("size_bytes") if timeline else None
    for cue in cues:
        variant = variants.get(str(cue["variant_id"])) or {}
        sizes[f"cue:{cue['cue_id']}"] = (variant.get("artifact") or {}).get("size_bytes")
    for take_id in prepared.source_take_ids:
        if prepared.source_paths.get(f"take:{take_id}") is not None:
            take = take_data.get(take_id) or {}
            sizes[f"take:{take_id}"] = (take.get("artifact") or {}).get("size_bytes")
    prepared = replace(prepared, sizes=sizes)
    verify_prepared_files(prepared, before_io=before_io, verify_hashes=verify_hashes)
    fingerprint_inputs = {
        "renderer_version": SOUND_MIX_RENDERER_VERSION,
        "pins": pins,
        "rate": rate,
        "channels": channels,
        "expected_base_frames": base_frames,
        "fixed_timeline": fixed_timeline,
        "cues": [
            {
                key: cue[key]
                for key in (
                    "cue_id",
                    "variant_id",
                    "artifact_id",
                    "content_hash",
                    "anchor_frame",
                    "anchor_pin",
                    "mode",
                    "offset_ms",
                    "gain_db",
                    "trim_start_seconds",
                    "trim_end_seconds",
                    "fade_in_ms",
                    "fade_out_ms",
                    "playback_json",
                    "anchor_json",
                )
            }
            for cue in cues
        ],
    }
    request_fingerprint = stable_hash(fingerprint_inputs)
    payload = {
        "session_id": session_id,
        "base_artifact_id": base["id"],
        "base_content_hash": base["content_hash"],
        "timeline_artifact_id": timeline["id"] if timeline else None,
        "timeline_content_hash": timeline["content_hash"] if timeline else None,
        "sound_plan_id": snapshot["plan"]["id"],
        "sound_plan_revision": snapshot["plan"]["revision"],
        "speech_plan_revision_id": snapshot["plan"]["speech_plan_revision_id"],
        "request_fingerprint": request_fingerprint,
    }
    prepared = replace(prepared, request_fingerprint=request_fingerprint, payload=payload)
    return prepared


def _prepared_inputs(prepared: PreparedSoundMix) -> dict[str, tuple[Path, str | None]]:
    inputs: dict[str, tuple[Path, str | None]] = {
        "base": (prepared.base_path, prepared.base_content_hash),
    }
    if prepared.timeline_path is not None:
        inputs["timeline"] = (
            prepared.timeline_path,
            prepared.timeline_content_hash,
        )
    for cue in prepared.cues:
        inputs[f"cue:{cue['cue_id']}"] = (
            prepared.source_paths[cue["cue_id"]],
            str(cue["content_hash"]),
        )
    take_hashes = {
        str(row.get("take_id")): row.get("artifact_hash")
        for row in prepared.pins.get("takes", [])
        if isinstance(row, dict)
    }
    for take_id in prepared.source_take_ids:
        path = prepared.source_paths.get(f"take:{take_id}")
        if path is not None:
            inputs[f"take:{take_id}"] = (path, take_hashes.get(take_id))
    return inputs


def verify_prepared_files(
    prepared: PreparedSoundMix,
    *,
    before_io: Callable[[], None] | None = None,
    verify_hashes: bool = True,
) -> None:
    """Recheck all file pins outside a database writer transaction."""

    if not prepared.has_cues:
        return
    for label, (path, expected_hash) in _prepared_inputs(prepared).items():
        if before_io is not None:
            before_io()
        if not expected_hash or not path.is_file():
            raise ValueError(f"Sound-mix input content hash changed: {label}.")
        if verify_hashes:
            if sha256_file(path) != expected_hash:
                raise ValueError(f"Sound-mix input content hash changed: {label}.")
        else:
            expected_size = prepared.sizes.get(label)
            if expected_size is not None:
                try:
                    size = path.stat().st_size
                except OSError:
                    size = None
                if size != expected_size:
                    raise ValueError(f"Sound-mix input content hash changed: {label}.")


__all__ = [
    "PreparedSoundMix",
    "SOUND_MIX_RENDERER_VERSION",
    "prepare_sound_mix",
    "verify_prepared_files",
]
