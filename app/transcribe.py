"""Thin wrapper around faster-whisper.

The model is loaded lazily on first use and cached as a process-wide
singleton, so the (potentially slow) first load / download happens only once.
All tunables come from config.yaml (see app/config.py).
"""

import logging
import os
import threading
import time
from typing import Callable

import av
from faster_whisper import WhisperModel

from . import config

try:
    # Maps a size name ("small") to its Hugging Face repo id.
    from faster_whisper.utils import _MODELS
except Exception:  # pragma: no cover - internal name may change
    _MODELS = {}

logger = logging.getLogger("transcryber.model")

_model = None
_model_lock = threading.Lock()
_token_configured = False


def _configure_hf_token() -> bool:
    """Expose the configured token to huggingface_hub via the env it reads.

    Returns True if a token is configured. Never logs the token value.
    """
    global _token_configured
    if config.HF_TOKEN:
        os.environ["HF_TOKEN"] = config.HF_TOKEN  # huggingface_hub reads this
        if not _token_configured:
            logger.info("HuggingFace token configured (downloads will be authenticated).")
            _token_configured = True
        return True
    return False


def _is_model_cached(name: str) -> bool:
    """Best-effort check: is the model already present locally (no download)?"""
    if os.path.isdir(name):  # a local path was given
        return True
    repo_id = _MODELS.get(name, name)
    try:
        from huggingface_hub import snapshot_download

        snapshot_download(repo_id, local_files_only=True)
        return True
    except Exception:
        return False


def get_model() -> WhisperModel:
    """Return the shared WhisperModel, loading it on first call."""
    global _model
    if _model is None:
        with _model_lock:
            if _model is None:
                _configure_hf_token()
                name = config.WHISPER_MODEL
                cached = _is_model_cached(name)
                if cached:
                    logger.info("Model '%s' is already available locally; loading…", name)
                else:
                    logger.info(
                        "Model '%s' is NOT cached — downloading now, this may take a while…",
                        name,
                    )

                start = time.time()
                _model = WhisperModel(
                    name,
                    device=config.WHISPER_DEVICE,
                    compute_type=config.WHISPER_COMPUTE_TYPE,
                )
                elapsed = time.time() - start

                if not cached:
                    logger.info("Model '%s' download finished.", name)
                logger.info(
                    "Model '%s' loaded and ready in %.1fs (device=%s, compute=%s).",
                    name,
                    elapsed,
                    config.WHISPER_DEVICE,
                    config.WHISPER_COMPUTE_TYPE,
                )
    return _model


def get_model_info() -> dict:
    return {
        "model": config.WHISPER_MODEL,
        "device": config.WHISPER_DEVICE,
        "compute_type": config.WHISPER_COMPUTE_TYPE,
        "beam_size": config.WHISPER_BEAM_SIZE,
        "loaded": _model is not None,
        "hf_token": bool(config.HF_TOKEN),
    }


class UnsupportedMediaError(ValueError):
    """The uploaded file can't be transcribed (not media, or no audio track).

    The message is meant for the end user and is shown as-is in the UI.
    """


def check_has_audio(path: str) -> bool:
    """Raise UnsupportedMediaError unless the file has a readable audio stream.

    Without this, a video with no audio track fails deep inside PyAV with an
    unhelpful "IndexError: tuple index out of range".

    Returns True if the file is a video: it has a picture stream that is not
    just cover art (an MP3 or M4A with an album picture is still audio).
    """
    try:
        with av.open(path) as container:
            has_audio = bool(container.streams.audio)
            has_video = any(
                not (stream.disposition & av.stream.Disposition.attached_pic)
                for stream in container.streams.video
            )
    except av.FFmpegError as exc:
        raise UnsupportedMediaError(
            "This file could not be read as audio or video."
        ) from exc
    if not has_audio:
        raise UnsupportedMediaError(
            "This file has no audio track, so there is nothing to transcribe."
        )
    return has_video


def transcribe_file(path: str, on_progress: Callable[[int], None] | None = None) -> dict:
    """Transcribe an audio or video file.

    Returns text, language, duration, segments and is_video. For video files,
    only the audio track is used (PyAV extracts it).

    `on_progress(percent)` is called with 0 when the real transcription starts
    (model loaded, audio read), then after each segment. Whisper works through
    the audio in parts of up to 30 seconds, so the percentage goes up in steps.
    """
    is_video = check_has_audio(path)
    model = get_model()
    segments, info = model.transcribe(
        path,
        beam_size=config.WHISPER_BEAM_SIZE,
        vad_filter=config.WHISPER_VAD_FILTER,
        # faster-whisper waits for 2 s of silence by default; 1 s also catches
        # normal pauses between paragraphs.
        vad_parameters={"min_silence_duration_ms": 1000},
    )

    if on_progress:
        on_progress(0)
    seg_list = []
    texts = []
    for seg in segments:  # generator — consuming it runs the transcription
        line = seg.text.strip()
        seg_list.append({
            "start": round(seg.start, 2),
            "end": round(seg.end, 2),
            "text": line,
        })
        texts.append(line)
        if on_progress and info.duration > 0:
            on_progress(min(100, int(100 * seg.end / info.duration)))

    return {
        "text": " ".join(texts).strip(),
        "language": info.language,
        "duration": round(info.duration, 2),
        "segments": seg_list,
        "is_video": is_video,
    }
