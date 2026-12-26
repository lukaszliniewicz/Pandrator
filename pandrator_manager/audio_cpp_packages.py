"""audio.cpp package records shared by inventory and component catalogues."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, fields
from difflib import get_close_matches
from pathlib import Path

AUDIO_CPP_MODEL_REPOSITORY = "audio-cpp/audio.cpp-gguf"
AUDIO_CPP_MODEL_REVISION = "dc6fecccc2b0c6bdda0a8b2f38fa61394fee0b9c"


# Files audio.cpp finds beside a backbone; the server is given the backbone.
_LFM_SIBLING_PREFIXES = ("mmproj-", "vocoder-", "tokenizer-")
_ZONOS_SIBLINGS = frozenset(
    {"dac.gguf", "spk-encoder.gguf", "zac-keep2.gguf", "zac-encoder.gguf", "ssl-teacher.gguf"}
)


def _is_sibling_gguf(family: str, path: str) -> bool:
    name = Path(path).name
    if family in {"lfm2_audio", "lfm3_audio"}:
        return name.startswith(_LFM_SIBLING_PREFIXES)
    if family in {"zonos2", "zonos3"}:
        return name in _ZONOS_SIBLINGS
    return False


@dataclass(frozen=True, slots=True)
class AudioCppModelPackage:
    """A package id and its pinned model-spec output layout."""

    id: str
    family: str
    target_directory: str
    files: tuple[str, ...]
    sha256: tuple[str, ...]
    task: str
    mode: str = "offline"
    load_options: dict[str, str] | None = None
    session_options: dict[str, str] | None = None
    # Inventory-backed packages carry their own immutable source pin and
    # exact-file staging contract. Manual packages retain the historical
    # audio.cpp repository/revision defaults.
    label: str = ""
    precision: str | None = None
    download_kind: str = "huggingface_snapshot"
    repository: str = AUDIO_CPP_MODEL_REPOSITORY
    revision: str = AUDIO_CPP_MODEL_REVISION
    download_files: tuple[str, ...] = ()
    strip_prefix: str = ""
    role: str = "model"

    def __setstate__(self, state: list[object] | tuple[object, ...]) -> None:
        """Read slot pickles made before the optional role field existed."""

        names = tuple(field.name for field in fields(self))
        if not isinstance(state, (list, tuple)) or len(state) not in {len(names) - 1, len(names)}:
            raise ValueError("Invalid audio.cpp package pickle state.")
        for name, value in zip(names, state, strict=False):
            object.__setattr__(self, name, value)
        if len(state) == len(names) - 1:
            object.__setattr__(self, "role", "model")

    @property
    def config_path(self) -> str:
        if self.family in {"pocket_tts", "minimax_music3", "xtts_v2"} or (
            # YuE2 3B is a folder of components; RS-FTW 4.6B is one file.
            self.family == "yue2" and len(self.files) > 1
        ):
            return f"models/{self.target_directory}"
        if self.family == "minimax_h3":
            dit_file = {
                "minimax_h3_q4_k": "dit.gguf",
                "minimax_h3_q4_k_int8_dit": "dit_int8.gguf",
            }[self.id]
            return f"models/{self.target_directory}/{dit_file}"
        gguf = next(
            path for path in self.files
            if path.casefold().endswith(".gguf") and not _is_sibling_gguf(self.family, path)
        )
        return f"models/{self.target_directory}/{gguf}"

    def marker_path(self, models_root: Path) -> Path:
        return models_root / self.target_directory / f".audiocpp-package-{self.id}.json"

    def required_paths(self, models_root: Path) -> tuple[Path, ...]:
        root = models_root / self.target_directory
        return tuple(root / relative for relative in self.files)


def unknown_models_message(unknown: Iterable[str], supported: Iterable[str]) -> str:
    """Say which names were refused, the nearest real ones, and how to list them."""

    known = sorted(supported)
    lines = []
    for name in unknown:
        close = get_close_matches(str(name), known, n=3)
        hint = ""
        if close:
            listed = close[0] if len(close) == 1 else f"{', '.join(close[:-1])} or {close[-1]}"
            hint = f" Did you mean {listed}?"
        lines.append(f"Unknown model: {name}.{hint}")
    lines.append("List the model names with: pandrator-manager models")
    return "\n".join(lines)


# Preserve the historical class path for serialized package records.
AudioCppModelPackage.__module__ = "pandrator_manager.components.audiocpp"
