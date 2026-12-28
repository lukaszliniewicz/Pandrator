"""HTTP client and local model-file management for the RVC service."""

from __future__ import annotations

import io
import logging
import os
import re
import shutil
import tempfile

import requests
from pydub import AudioSegment

RVC_API_URL = os.environ.get("PANDRATOR_RVC_API_URL", "http://127.0.0.1:8050").rstrip("/")
RVC_HEALTH_TIMEOUT_SECONDS = 1.0
RVC_REQUEST_TIMEOUT_SECONDS = 600.0


def _response_error_message(response: requests.Response) -> str:
    try:
        payload = response.json()
        error = payload.get("error", {})
        return str(error.get("message") or error.get("code") or response.text)
    except Exception:
        return response.text or f"HTTP {response.status_code}"


def is_rvc_available() -> bool:
    """Return whether the selected RVC service is online and ready."""
    try:
        response = requests.get(f"{RVC_API_URL}/health", timeout=RVC_HEALTH_TIMEOUT_SECONDS)
        response.raise_for_status()
        return bool(response.json().get("ready"))
    except (requests.RequestException, ValueError):
        return False


def get_rvc_models(rvc_models_dir: str) -> list[str]:
    """Return model names reported by the RVC service."""
    del rvc_models_dir
    try:
        response = requests.get(
            f"{RVC_API_URL}/v1/models",
            timeout=RVC_HEALTH_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        return [str(model) for model in response.json().get("models", [])]
    except (requests.RequestException, ValueError) as exc:
        logging.warning("Could not list RVC models from %s: %s", RVC_API_URL, exc)
        return []


def process_with_rvc(audio_segment: AudioSegment, settings: dict) -> AudioSegment:
    """Convert an audio segment using the selected model and parameters."""
    model_name = str(settings.get("rvc_model") or "").strip()
    if not model_name:
        logging.warning("No RVC model selected. Skipping RVC processing.")
        return audio_segment

    audio_buffer = io.BytesIO()
    audio_segment.export(audio_buffer, format="wav")
    audio_buffer.seek(0)

    data = {
        "model": model_name,
        "pitch": int(settings.get("pitch", 0)),
        "f0_method": str(settings.get("f0_method", "rmvpe")),
        "index_rate": float(settings.get("index_rate", 0.3)),
        "filter_radius": int(settings.get("filter_radius", 3)),
        "volume_envelope": float(settings.get("volume_envelope", 1.0)),
        "protect": float(settings.get("protect", 0.3)),
        "resample_sr": 40000,
    }

    try:
        response = requests.post(
            f"{RVC_API_URL}/v1/convert",
            files={"audio": ("input.wav", audio_buffer, "audio/wav")},
            data=data,
            timeout=RVC_REQUEST_TIMEOUT_SECONDS,
        )
        if not response.ok:
            raise RuntimeError(_response_error_message(response))
        return AudioSegment.from_file(io.BytesIO(response.content), format="wav")
    except (requests.RequestException, RuntimeError, ValueError) as exc:
        logging.error("RVC processing failed: %s", exc)
        if settings.get("raise_on_error"):
            raise RuntimeError(f"RVC processing failed: {exc}") from exc
        return audio_segment


_MODEL_RESERVED_NAMES = frozenset({
    "CON", "PRN", "AUX", "NUL",
    *(f"{prefix}{digit}" for prefix in ("COM", "LPT") for digit in "123456789¹²³"),
})


def _clean_model_name(value: str) -> str:
    cleaned = re.sub(r"\s+", "_", str(value or "").strip())
    cleaned = "".join(
        character if character.isalnum() or character in "_-." else "_"
        for character in cleaned
    ).strip("._-")
    cleaned = cleaned.encode("utf-8")[:100].decode("utf-8", "ignore").rstrip("._-")
    if not cleaned:
        return "model"
    # Windows keeps "CON.v1" for the device as well.
    if cleaned.split(".", 1)[0].upper() in _MODEL_RESERVED_NAMES:
        return f"_{cleaned}"
    return cleaned


def rvc_model_name(original_filename: str) -> str:
    """Return a safe model folder name, keeping Unicode letters."""
    base = str(original_filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    base = re.sub(r"[\x00-\x1f\x7f]", "", base)
    stem = os.path.splitext(base)[0]
    return _clean_model_name(stem)


def upload_rvc_model(
    pth_file: str,
    index_file: str,
    rvc_models_dir: str,
    *,
    model_name: str | None = None,
) -> str:
    """Put a model into the shared model directory and refresh the service.

    The files are copied beside the directory first, so a failed copy changes
    nothing. The model that had the name before is kept until
    ``discard_replaced_rvc_model`` or ``restore_replaced_rvc_model``.
    """
    model_name = (
        _clean_model_name(model_name)
        if model_name is not None
        else rvc_model_name(os.path.basename(pth_file))
    )
    model_dir = os.path.join(rvc_models_dir, model_name)
    os.makedirs(rvc_models_dir, exist_ok=True)
    replaced = _replaced_model_dir(rvc_models_dir, model_name)
    os.makedirs(os.path.dirname(replaced), exist_ok=True)
    if os.path.isdir(replaced):
        # An installation was broken off before anybody recorded its model.
        if os.path.isdir(model_dir):
            shutil.rmtree(model_dir)
        os.replace(replaced, model_dir)
    staged = tempfile.mkdtemp(prefix="new-", dir=os.path.dirname(replaced))
    try:
        os.chmod(staged, 0o755)
        shutil.copy(pth_file, os.path.join(staged, f"{model_name}.pth"))
        index_ext = os.path.splitext(index_file)[1]
        shutil.copy(index_file, os.path.join(staged, f"{model_name}{index_ext}"))
        had_model = os.path.isdir(model_dir)
        if had_model:
            os.replace(model_dir, replaced)
        try:
            os.replace(staged, model_dir)
        except OSError:
            if had_model:
                os.replace(replaced, model_dir)
            raise
    finally:
        shutil.rmtree(staged, ignore_errors=True)
    _refresh_rvc_models()
    return model_name


def _replaced_model_dir(rvc_models_dir: str, model_name: str) -> str:
    # Beside the model directory: the service lists every folder inside it.
    return os.path.join(
        os.path.dirname(os.path.abspath(rvc_models_dir)), ".rvc-replaced", model_name
    )


def replaced_rvc_model_is_kept(rvc_models_dir: str, model_name: str) -> bool:
    """Whether an installation of this name ended before it was settled."""
    return os.path.isdir(_replaced_model_dir(rvc_models_dir, model_name))


def discard_replaced_rvc_model(rvc_models_dir: str, model_name: str) -> None:
    """The new model is recorded: the one before it is not needed any more."""
    shutil.rmtree(_replaced_model_dir(rvc_models_dir, model_name), ignore_errors=True)


def restore_replaced_rvc_model(rvc_models_dir: str, model_name: str) -> None:
    """The new model could not be recorded: take it out, and put the old one back."""
    model_dir = os.path.join(rvc_models_dir, model_name)
    replaced = _replaced_model_dir(rvc_models_dir, model_name)
    try:
        if os.path.isdir(model_dir):
            shutil.rmtree(model_dir)
        if os.path.isdir(replaced):
            os.replace(replaced, model_dir)
    except OSError as error:
        logging.error("The RVC model %s could not be put back: %s", model_name, error)
    _refresh_rvc_models()


def _refresh_rvc_models() -> None:
    try:
        response = requests.post(
            f"{RVC_API_URL}/v1/models/refresh",
            timeout=RVC_HEALTH_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
    except requests.RequestException as exc:
        logging.warning("The RVC service could not refresh its models: %s", exc)
