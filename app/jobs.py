"""Background transcription jobs, shared by the web API and the Telegram bot.

One worker thread processes one file at a time, so a low-resource box isn't
swamped. Web uploads and Telegram messages wait in the same queue.

A job is audio or video (transcribed by Whisper) or an image (text read by
OCR, app/ocr.py). Which one is decided by the file's content, not its name.
The kind is saved with the transcript ("audio", "video" or "image").

While a job has status "processing", its `phase` says what is going on:
"preparing" (loading the model, reading the audio), "transcribing" (with
`progress`, 0-100), "paragraphs" (only when embeddings are set up), or
"reading" (the text in an image).
"""

import logging
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Callable

from . import ocr, ollama, paragraphs, storage
from .config import DATA_DIR
from .transcribe import UnsupportedMediaError, transcribe_file

logger = logging.getLogger("transcryber")

UPLOAD_DIR = DATA_DIR / "uploads"
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

executor = ThreadPoolExecutor(max_workers=1)
jobs: dict[str, dict] = {}
jobs_lock = threading.Lock()

# Called in the worker thread when a job ends: on_done(job_id, job_dict).
# job_dict has status "done" (with transcript_id) or "error" (with error and,
# for an expected user error, user_error=True).
DoneCallback = Callable[[str, dict], None]


def new_upload_path(suffix: str) -> tuple[str, str]:
    """Return (job_id, path) for a new upload file in UPLOAD_DIR."""
    job_id = uuid.uuid4().hex
    return job_id, str(UPLOAD_DIR / f"{job_id}{suffix}")


def submit(
    job_id: str,
    audio_path: str,
    original_name: str,
    user_id: int,
    on_done: DoneCallback | None = None,
) -> None:
    """Queue a transcription or OCR. The file is deleted when the job ends."""
    with jobs_lock:
        jobs[job_id] = {"status": "queued", "filename": original_name, "user_id": user_id}
        # Inside the lock, so `jobs` has the same order as the queue (see ahead).
        executor.submit(_run_job, job_id, audio_path, original_name, user_id, on_done)


def get(job_id: str) -> dict | None:
    with jobs_lock:
        job = jobs.get(job_id)
        return dict(job) if job else None


def ahead(job_id: str) -> int:
    """How many files must finish before this one starts (from all users).

    For a job that is not submitted yet, this counts all files in the queue.
    """
    count = 0
    with jobs_lock:
        for other_id, job in jobs.items():
            if other_id == job_id:
                break
            if job["status"] in ("queued", "processing"):
                count += 1
    return count


def _update(job_id: str, **fields) -> None:
    with jobs_lock:
        jobs[job_id].update(fields)


def _run_job(
    job_id: str,
    audio_path: str,
    original_name: str,
    user_id: int,
    on_done: DoneCallback | None,
) -> None:
    try:
        is_image = ocr.is_image(audio_path)
    except OSError:
        is_image = False  # transcribe_file reports the real problem
    _update(
        job_id,
        status="processing",
        kind="image" if is_image else "audio",
        phase="reading" if is_image else "preparing",
    )
    if is_image:
        _run_ocr_job(job_id, audio_path, original_name, user_id, on_done)
        return
    logger.info("Job %s: transcribing '%s'…", job_id, original_name)
    started = time.monotonic()
    try:
        result = transcribe_file(
            audio_path,
            on_progress=lambda pct: _update(job_id, phase="transcribing", progress=pct),
        )
        # From start of processing to transcript ready; excludes queue wait.
        processing_seconds = round(time.monotonic() - started, 2)
        kind = "video" if result["is_video"] else "audio"
        logger.info(
            "Job %s: done — %s, %.1fs of audio, %d chars, took %.1fs.",
            job_id,
            result["language"],
            result["duration"],
            len(result["text"]),
            processing_seconds,
        )
        # Paragraph breaks from the embedding model; None means the heuristic
        # is used for now and the transcript gets them on a later view.
        if ollama.enabled():
            _update(job_id, phase="paragraphs")
        try:
            breaks = paragraphs.compute_breaks(result["segments"], result["text"])
        except Exception:  # noqa: BLE001 - never lose a transcript over paragraphs
            logger.exception("Job %s: paragraph breaks failed; using the heuristic.", job_id)
            breaks = None
        record = storage.save_transcript(
            user_id=user_id,
            original_name=original_name,
            text=result["text"],
            language=result["language"],
            duration=result["duration"],
            segments=result["segments"],
            processing_seconds=processing_seconds,
            paragraph_breaks=breaks,
            kind=kind,
        )
        with jobs_lock:
            jobs[job_id].update(status="done", kind=kind, transcript_id=record["id"])
    except UnsupportedMediaError as exc:
        _fail(job_id, exc, user_error=True)
    except Exception as exc:  # noqa: BLE001 - surface any failure to the UI
        _fail(job_id, exc)
    finally:
        _remove(audio_path)
    _finish(job_id, on_done)


def _run_ocr_job(
    job_id: str,
    image_path: str,
    original_name: str,
    user_id: int,
    on_done: DoneCallback | None,
) -> None:
    logger.info("Job %s: reading the text in image '%s'…", job_id, original_name)
    started = time.monotonic()
    try:
        result = ocr.read_text(image_path)
        processing_seconds = round(time.monotonic() - started, 2)
        logger.info(
            "Job %s: done — %s, %d chars, took %.1fs.",
            job_id,
            result["engine"],
            len(result["text"]),
            processing_seconds,
        )
        record = storage.save_transcript(
            user_id=user_id,
            original_name=original_name,
            text=result["text"],
            language=None,
            duration=None,
            segments=[],
            processing_seconds=processing_seconds,
            kind="image",
        )
        with jobs_lock:
            jobs[job_id].update(status="done", transcript_id=record["id"])
    except UnsupportedMediaError as exc:
        _fail(job_id, exc, user_error=True)
    except Exception as exc:  # noqa: BLE001 - surface any failure to the UI
        _fail(job_id, exc)
    finally:
        _remove(image_path)
    _finish(job_id, on_done)


def _fail(job_id: str, exc: Exception, user_error: bool = False) -> None:
    if user_error:
        # Expected user error (e.g. a video with no sound): no stack trace.
        logger.info("Job %s: rejected — %s", job_id, exc)
    else:
        logger.exception("Job %s: failed — %s", job_id, exc)
    with jobs_lock:
        jobs[job_id].update(status="error", error=str(exc), user_error=user_error)


def _remove(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


def _finish(job_id: str, on_done: DoneCallback | None) -> None:
    if on_done:
        try:
            on_done(job_id, get(job_id))
        except Exception:  # noqa: BLE001 - a callback must not kill the worker
            logger.exception("Job %s: on_done callback failed.", job_id)


def transcript_paragraphs(user_id: int, rec: dict) -> tuple[list[str], str]:
    """Paragraphs for a transcript, working out and saving breaks if needed.

    Transcripts made before embeddings were set up (or while Ollama was down)
    get their breaks here, on first view. If that fails, the heuristic is used.
    """
    segments, text = rec["segments"], rec["text"] or ""
    breaks = rec.pop("paragraph_breaks", None)
    if rec.get("kind") == "image":
        return ocr.paragraphs(text), "image"
    if paragraphs.is_current(breaks, segments, text):
        return paragraphs.split_paragraphs(segments, text, breaks)
    try:
        new = paragraphs.compute_breaks(segments, text)
    except Exception:  # noqa: BLE001 - a view must not fail over paragraphs
        logger.exception("Paragraph breaks failed for %s; using the heuristic.", rec["id"])
        new = None
    if new:
        storage.set_paragraph_breaks(user_id, rec["id"], new)
        breaks = new
    return paragraphs.split_paragraphs(segments, text, breaks)
