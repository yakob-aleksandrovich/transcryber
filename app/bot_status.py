"""Live status messages for chat bots (Telegram now, other bots later).

A bot sends one status message per file and calls `track` with a function that
changes the text of that message. One background thread then keeps the message
up to date: the place in the queue, the percentage, the phase. When the job
ends, the bot calls `untrack`, sends the result and removes the status message.

Nothing here knows about a specific chat service. The thread is separate from
the job worker, so a slow chat service never slows down a transcription.
"""

import logging
import threading
import time
from typing import Callable

from . import jobs

logger = logging.getLogger("transcryber.bot_status")

INTERVAL = 5  # seconds between two rounds of updates
EDIT_GAP = 1  # seconds between two edits; Telegram asks for at most 1 per second
RETRY_AFTER = 30  # seconds to leave a message alone after a failed edit

EditCallback = Callable[[str], None]

_lock = threading.Lock()
_tracked: dict[str, dict] = {}  # job_id -> {"edit", "text", "not_before"}
_thread: threading.Thread | None = None


def waiting_text(ahead: int) -> str:
    if not ahead:
        return "Starting…"
    return f"Waiting: {ahead} file{'' if ahead == 1 else 's'} before yours"


def status_text(job_id: str) -> str | None:
    """What a job is doing now, for the user. None when it has ended.

    Also works just before `jobs.submit`: then it says how many files are
    waiting already.
    """
    job = jobs.get(job_id)
    if job is None or job["status"] == "queued":
        return waiting_text(jobs.ahead(job_id))
    if job["status"] != "processing":
        return None
    phase = job.get("phase")
    if phase == "reading":
        return "Reading the text in the picture…"
    if phase == "paragraphs":
        return "Splitting into paragraphs…"
    if phase == "transcribing":
        # No "0%": a short file has only one step, so it would stay at 0.
        percent = job.get("progress")
        return f"Transcribing… {percent}%" if percent else "Transcribing…"
    return "Preparing…"


def track(job_id: str, text: str, edit: EditCallback) -> None:
    """Keep a status message up to date. `text` is what it says now."""
    global _thread
    with _lock:
        _tracked[job_id] = {"edit": edit, "text": text, "not_before": 0.0}
        if _thread is None:
            _thread = threading.Thread(target=_run, name="bot-status", daemon=True)
            _thread.start()


def untrack(job_id: str) -> None:
    with _lock:
        _tracked.pop(job_id, None)


def _run() -> None:
    while True:
        time.sleep(INTERVAL)
        with _lock:
            job_ids = list(_tracked)
        for job_id in job_ids:
            try:
                if _update(job_id):
                    time.sleep(EDIT_GAP)
            except Exception:  # noqa: BLE001 - this thread must keep running
                logger.exception("Status update failed for job %s.", job_id)


def _update(job_id: str) -> bool:
    """Edit one status message if its text changed. True if an edit was sent."""
    text = status_text(job_id)
    with _lock:
        entry = _tracked.get(job_id)  # gone if the job ended in the meantime
    if entry is None or text is None or text == entry["text"]:
        return False
    if time.monotonic() < entry["not_before"]:
        return False
    try:
        entry["edit"](text)
        entry["text"] = text
    except Exception as exc:  # noqa: BLE001 - a status is never worth an error
        logger.info("Could not update the status for job %s: %s", job_id, exc)
        entry["not_before"] = time.monotonic() + RETRY_AFTER
    return True
