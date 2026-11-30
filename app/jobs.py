"""Background transcription jobs, shared by the web API and the Telegram bot.

One worker thread processes one file at a time, so a low-resource box isn't
swamped. Web uploads and Telegram messages wait in the same queue.
"""

import logging
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Callable

from . import paragraphs, storage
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
    """Queue a transcription. The audio file is deleted when the job ends."""
    with jobs_lock:
        jobs[job_id] = {"status": "queued", "filename": original_name, "user_id": user_id}
    executor.submit(_run_job, job_id, audio_path, original_name, user_id, on_done)


def get(job_id: str) -> dict | None:
    with jobs_lock:
        job = jobs.get(job_id)
        return dict(job) if job else None


def _run_job(
    job_id: str,
    audio_path: str,
    original_name: str,
    user_id: int,
    on_done: DoneCallback | None,
) -> None:
    with jobs_lock:
        jobs[job_id]["status"] = "processing"
    logger.info("Job %s: transcribing '%s'…", job_id, original_name)
    started = time.monotonic()
    try:
        result = transcribe_file(audio_path)
        # From start of processing to transcript ready; excludes queue wait.
        processing_seconds = round(time.monotonic() - started, 2)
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
        )
        with jobs_lock:
            jobs[job_id].update(status="done", transcript_id=record["id"])
    except UnsupportedMediaError as exc:
        # Expected user error (e.g. a video with no sound): no stack trace.
        logger.info("Job %s: rejected — %s", job_id, exc)
        with jobs_lock:
            jobs[job_id].update(status="error", error=str(exc), user_error=True)
    except Exception as exc:  # noqa: BLE001 - surface any failure to the UI
        logger.exception("Job %s: failed — %s", job_id, exc)
        with jobs_lock:
            jobs[job_id].update(status="error", error=str(exc))
    finally:
        try:
            os.remove(audio_path)
        except OSError:
            pass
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
