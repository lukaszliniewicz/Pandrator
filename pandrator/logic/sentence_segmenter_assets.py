"""Local-cache discovery and authorized acquisition for wtpsplit-lite assets."""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass
from os import PathLike
from pathlib import Path

from .model_acquisition import require_model_acquisition
from .preparation_control import raise_if_stopped, report_wait

__all__ = [
    "SENTENCE_SEGMENTER_DOWNLOAD_BYTES",
    "SENTENCE_SEGMENTER_FILE_SIZES",
    "WTPSPLIT_MODEL",
    "SentenceSegmenterAssets",
    "cached_sentence_segmenter_identity",
    "resolve_sentence_segmenter_assets",
]

WTPSPLIT_MODEL = "sat-12l-sm"
_MODEL_REPOSITORY = "segment-any-text/sat-12l-sm"
_TOKENIZER_REPOSITORY = "facebookAI/xlm-roberta-base"
# The versions a new computer downloads, so that a text is divided the same way
# everywhere. One that is already in the cache goes on being used.
_COMMITS = {
    _MODEL_REPOSITORY: "d70c72a9331b2d5a9e82baad00c64964a23a09bb",
    _TOKENIZER_REPOSITORY: "e73636d4f797dec63c3081bb6ed5c7b0bb3f2089",
}
_MODEL_FILENAME = "model_optimized.onnx"
_CONFIG_FILENAME = "config.json"
_TOKENIZER_FILENAME = "tokenizer.json"
# Published sizes at the pinned revisions above.
SENTENCE_SEGMENTER_FILE_SIZES = {
    (_MODEL_REPOSITORY, _MODEL_FILENAME): 556_287_754,
    (_MODEL_REPOSITORY, _CONFIG_FILENAME): 967,
    (_TOKENIZER_REPOSITORY, _TOKENIZER_FILENAME): 9_096_718,
}
SENTENCE_SEGMENTER_DOWNLOAD_BYTES = sum(SENTENCE_SEGMENTER_FILE_SIZES.values())
_WORTH_REPORTING_BYTES = 20_000_000
_INCOMPLETE_CACHE_MESSAGE = "The sentence segmentation model cache is incomplete."


def _default_cache() -> Path | None:
    """Hugging Face's own folder in the user's profile.

    The Manager gives Pandrator a folder inside the installation. A model that
    an earlier version downloaded is still here, and is used from here.
    """
    try:
        return Path.home() / ".cache" / "huggingface" / "hub"
    except RuntimeError:
        return None


def try_to_load_from_cache(*, repo_id: str, filename: str) -> object:
    from huggingface_hub import _CACHED_NO_EXIST
    from huggingface_hub import try_to_load_from_cache as load_from_cache

    for cache_dir in (None, _default_cache()):
        # A file fetched by its commit is not found under the branch's name.
        for revision in (None, _COMMITS[repo_id]):
            cached = load_from_cache(
                repo_id=repo_id, filename=filename, cache_dir=cache_dir, revision=revision
            )
            if cached is not None and cached is not _CACHED_NO_EXIST:
                return cached
    return None


def hf_hub_download(
    *,
    repo_id: str,
    filename: str,
    revision: str | None = None,
    cache_dir: Path | None = None,
) -> str:
    """Download a file, saying how far it is; a cancelled job does not wait for it.

    The transfer cannot be interrupted from outside. It goes on in its own
    thread, so the next preparation finds the file, or waits for the rest of it.
    """
    from huggingface_hub import hf_hub_download as download
    from huggingface_hub.utils.tqdm import tqdm

    received = {"done": 0, "total": 0}

    class Received(tqdm):
        def __init__(self, *args, **kwargs):
            received["done"] = int(kwargs.get("initial") or 0)
            received["total"] = int(kwargs.get("total") or 0)
            super().__init__(*args, **{**kwargs, "disable": True})

        def update(self, n: float | None = 1) -> bool | None:
            received["done"] += int(n or 0)
            return super().update(n)

    outcome: dict[str, str | BaseException] = {}

    def transfer() -> None:
        try:
            outcome["path"] = download(
                repo_id=repo_id,
                filename=filename,
                revision=revision,
                cache_dir=cache_dir,
                tqdm_class=Received,
            )
        except BaseException as error:
            outcome["error"] = error

    thread = threading.Thread(target=transfer, name="sentence-model-download", daemon=True)
    thread.start()
    reported = -1
    while thread.is_alive():
        thread.join(0.5)
        raise_if_stopped()
        total = received["total"]
        step = received["done"] * 20 // total if total else 0
        if total >= _WORTH_REPORTING_BYTES and step != reported:
            reported = step
            report_wait(
                "Downloading the model that finds sentences "
                f"({received['done'] // 1_000_000} of {total // 1_000_000} MB). "
                "This happens once."
            )
    error = outcome.get("error")
    if isinstance(error, BaseException):
        raise error
    return str(outcome["path"])


@dataclass(frozen=True, slots=True)
class SentenceSegmenterAssets:
    model_directory: Path
    tokenizer_path: Path


def _validated_file(value: object, filename: str) -> Path:
    if not isinstance(value, (str, PathLike)):
        raise RuntimeError(_INCOMPLETE_CACHE_MESSAGE)
    try:
        path = Path(value)
    except (OSError, TypeError, ValueError):
        raise RuntimeError(_INCOMPLETE_CACHE_MESSAGE) from None
    try:
        valid = (
            path.is_absolute()
            and path.name == filename
            and path.is_file()
            and path.stat().st_size > 0
        )
    except OSError:
        valid = False
    if not valid:
        raise RuntimeError(_INCOMPLETE_CACHE_MESSAGE)
    return path


def _cached_file(repository: str, filename: str) -> Path | None:
    cached = try_to_load_from_cache(repo_id=repository, filename=filename)
    if cached is None:
        return None
    return _validated_file(cached, filename)


def _model_snapshot(onnx_path: Path) -> tuple[Path, str]:
    snapshot_directory = onnx_path.parent
    commit = snapshot_directory.name
    if (
        snapshot_directory.parent.name != "snapshots"
        or re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", commit) is None
    ):
        raise RuntimeError(_INCOMPLETE_CACHE_MESSAGE)
    return snapshot_directory, commit


def resolve_sentence_segmenter_assets() -> SentenceSegmenterAssets:
    """Return a complete local bundle, acquiring only after per-file approval."""
    onnx_path = _cached_file(_MODEL_REPOSITORY, _MODEL_FILENAME)
    if onnx_path is None:
        require_model_acquisition()
        onnx_path = _validated_file(
            hf_hub_download(
                repo_id=_MODEL_REPOSITORY,
                filename=_MODEL_FILENAME,
                revision=_COMMITS[_MODEL_REPOSITORY],
            ),
            _MODEL_FILENAME,
        )

    model_directory, commit = _model_snapshot(onnx_path)
    config_path = model_directory / _CONFIG_FILENAME
    if config_path.exists():
        config_path = _validated_file(config_path, _CONFIG_FILENAME)
    else:
        require_model_acquisition()
        downloaded_config = _validated_file(
            hf_hub_download(
                repo_id=_MODEL_REPOSITORY,
                filename=_CONFIG_FILENAME,
                revision=commit,
                # Beside the model, whichever folder that is in.
                cache_dir=model_directory.parents[2],
            ),
            _CONFIG_FILENAME,
        )
        if downloaded_config.parent != model_directory:
            raise RuntimeError(_INCOMPLETE_CACHE_MESSAGE)
        config_path = downloaded_config

    tokenizer_path = _cached_file(_TOKENIZER_REPOSITORY, _TOKENIZER_FILENAME)
    if tokenizer_path is None:
        require_model_acquisition()
        tokenizer_path = _validated_file(
            hf_hub_download(
                repo_id=_TOKENIZER_REPOSITORY,
                filename=_TOKENIZER_FILENAME,
                revision=_COMMITS[_TOKENIZER_REPOSITORY],
            ),
            _TOKENIZER_FILENAME,
        )

    return SentenceSegmenterAssets(
        model_directory=model_directory,
        tokenizer_path=tokenizer_path,
    )


def cached_sentence_segmenter_identity() -> dict[str, object] | None:
    """The model and tokenizer the local cache holds, without acquiring any.

    None when either is not cached: the caller then asks the model, which
    acquires it as it always has.
    """
    try:
        onnx_path = _cached_file(_MODEL_REPOSITORY, _MODEL_FILENAME)
        tokenizer_path = _cached_file(_TOKENIZER_REPOSITORY, _TOKENIZER_FILENAME)
        if onnx_path is None or tokenizer_path is None:
            return None
        _model_directory, commit = _model_snapshot(onnx_path)
        size = onnx_path.stat().st_size
    except (OSError, RuntimeError):
        return None
    return {
        "model": _MODEL_REPOSITORY,
        "model_commit": commit,
        "model_bytes": size,
        "tokenizer": _TOKENIZER_REPOSITORY,
        "tokenizer_commit": tokenizer_path.parent.name,
    }
