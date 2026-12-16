"""Telegram bot: send audio to the bot, get the transcript back.

Images (photos, or image files) work too: the bot sends back the text in them
(app/ocr.py).

Uses long polling (getUpdates), so the app needs no public URL. Only users
with a Telegram ID (set in the user manager) may use the bot; their
transcripts are saved to their own account and also show up in the web UI.

Files go through the normal job queue (app/jobs.py), one at a time, together
with web uploads. The Bot API lets a bot download files of at most 20 MB.

For each file the bot sends a silent status message and keeps it up to date
(app/bot_status.py). The result is a new message, so the user is notified;
after that the status message is deleted, so one reply per file remains.
"""

import json
import logging
import threading
import time
from datetime import datetime
from pathlib import Path

import requests

from . import bot_status, config, jobs, storage, users

logger = logging.getLogger("transcryber.telegram")

API_BASE = "https://api.telegram.org"
POLL_TIMEOUT = 50  # seconds Telegram holds a getUpdates request open
MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024  # Bot API getFile limit
# Telegram allows 4096 per message, counted in UTF-16 units; keep a margin.
MAX_MESSAGE_CHARS = 4000
MAX_CAPTION_CHARS = 1024  # Telegram's limit for a document caption
RETRY_MIN, RETRY_MAX = 5, 300  # seconds to wait after a failed poll

HELP_TEXT = (
    "Send me a voice message, an audio file or a video, and I will send back "
    "the transcript. Send me a picture, and I will send back the text in it. "
    "For the best result, send pictures as a file (Telegram makes photos "
    "smaller). Telegram lets me download files of at most 20 MB; please use "
    "the Transcryber web app for bigger files."
)


class TelegramError(Exception):
    """A Bot API call failed. The message never contains the bot token."""


def enabled() -> bool:
    return bool(config.TELEGRAM_BOT_TOKEN)


def _redact(text: str) -> str:
    """Remove the bot token from a message (request URLs contain it)."""
    token = config.TELEGRAM_BOT_TOKEN
    return text.replace(token, "<bot-token>") if token else text


def _call(method: str, http_timeout: float = 30, files=None, **params) -> object:
    """Call a Bot API method and return its `result`."""
    url = f"{API_BASE}/bot{config.TELEGRAM_BOT_TOKEN}/{method}"
    try:
        if files:
            r = requests.post(url, data=params, files=files, timeout=http_timeout)
        else:
            r = requests.post(url, json=params, timeout=http_timeout)
        body = r.json()
    except (requests.RequestException, ValueError) as exc:
        raise TelegramError(_redact(f"{method}: {exc}")) from None
    if not body.get("ok"):
        raise TelegramError(
            _redact(f"{method}: {body.get('error_code')} {body.get('description')}")
        )
    return body.get("result")


def _send_text(
    chat_id: int, text: str, reply_to: int | None = None, silent: bool = False
) -> int:
    """Send a message and return its id. `silent` = no sound on the phone."""
    params = {"chat_id": chat_id, "text": text}
    if silent:
        params["disable_notification"] = True
    if reply_to:
        params["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
    return _call("sendMessage", **params)["message_id"]


def _send_document(
    chat_id: int, filename: str, content: str, caption: str, reply_to: int | None = None
) -> None:
    params = {"chat_id": chat_id, "caption": caption[:MAX_CAPTION_CHARS]}
    if reply_to:
        # Form fields must be strings, so nested objects are sent as JSON.
        params["reply_parameters"] = json.dumps(
            {"message_id": reply_to, "allow_sending_without_reply": True}
        )
    files = {"document": (filename, content.encode("utf-8"), "text/plain")}
    _call("sendDocument", http_timeout=120, files=files, **params)


# ---- Messages ----------------------------------------------------------
def _media(message: dict) -> tuple[dict, str] | None:
    """Return (file object, file name) for a message with audio, video or an image."""
    stamp = datetime.fromtimestamp(message.get("date") or time.time()).strftime("%Y-%m-%d %H.%M")
    if message.get("photo"):
        # Telegram sends several sizes of a photo; the last one is the largest.
        return message["photo"][-1], f"Photo {stamp}.jpg"
    if "voice" in message:
        return message["voice"], f"Voice message {stamp}.ogg"
    if "video_note" in message:
        return message["video_note"], f"Video message {stamp}.mp4"
    for kind in ("audio", "video", "document"):
        if kind in message:
            obj = message[kind]
            return obj, obj.get("file_name") or f"Telegram {kind} {stamp}"
    return None


def _handle_message(message: dict) -> None:
    chat_id = message["chat"]["id"]
    msg_id = message.get("message_id")
    sender = (message.get("from") or {}).get("id")

    # Looked up for every message, so changes in the user manager apply at once.
    account = users.by_telegram_id(sender) if sender else None
    if account is None:
        logger.info("Telegram: refused a message from unknown user %s.", sender)
        _send_text(
            chat_id,
            "Sorry, you may not use this bot. If you should have access, give "
            f"the administrator your Telegram ID: {sender}",
        )
        return

    media = _media(message)
    if media is None:
        _send_text(chat_id, HELP_TEXT)
        return
    file_obj, filename = media
    user_id, username = account["id"], account["username"]

    size = file_obj.get("file_size") or 0
    if size > MAX_DOWNLOAD_BYTES:
        _send_text(
            chat_id,
            f"This file is {size / 1024 / 1024:.0f} MB. Telegram lets me download "
            "files of at most 20 MB. Please use the Transcryber web app for bigger files.",
            msg_id,
        )
        return

    info = _call("getFile", file_id=file_obj["file_id"])
    remote_path = info.get("file_path") or ""
    suffix = Path(filename).suffix or Path(remote_path).suffix
    job_id, audio_path = jobs.new_upload_path(suffix)
    _download(remote_path, audio_path)

    logger.info("Telegram: queued '%s' for user '%s' (job %s).", filename, username, job_id)
    status_id = _send_status(chat_id, msg_id, job_id)

    def on_done(_job_id: str, job: dict) -> None:
        bot_status.untrack(job_id)
        try:
            _reply_with_result(chat_id, msg_id, user_id, job)
        except Exception:
            if status_id:
                _edit_text(
                    chat_id,
                    status_id,
                    "Sorry, I could not send the result here. Please look in the "
                    "Transcryber web app.",
                )
            raise  # logged by the job worker
        # Last, so a problem here can never cost the user the result.
        if status_id:
            _delete_message(chat_id, status_id)

    jobs.submit(job_id, audio_path, filename, user_id, on_done=on_done)


def _send_status(chat_id: int, msg_id: int | None, job_id: str) -> int | None:
    """Send the status message for a file and keep it up to date.

    Returns its message id, or None if it could not be sent; the file is
    handled anyway.
    """
    text = bot_status.status_text(job_id)
    try:
        status_id = _send_text(chat_id, text, msg_id, silent=True)
    except TelegramError as exc:
        logger.warning("Telegram: could not send a status message: %s", exc)
        return None
    bot_status.track(job_id, text, lambda new: _edit_text(chat_id, status_id, new))
    return status_id


def _edit_text(chat_id: int, message_id: int, text: str) -> None:
    _call("editMessageText", chat_id=chat_id, message_id=message_id, text=text)


def _delete_message(chat_id: int, message_id: int) -> None:
    try:
        _call("deleteMessage", chat_id=chat_id, message_id=message_id)
    except TelegramError as exc:
        logger.warning("Telegram: could not delete a status message: %s", exc)


def _download(remote_path: str, local_path: str) -> None:
    url = f"{API_BASE}/file/bot{config.TELEGRAM_BOT_TOKEN}/{remote_path}"
    try:
        with requests.get(url, stream=True, timeout=(10, 120)) as r:
            r.raise_for_status()
            with open(local_path, "wb") as f:
                for chunk in r.iter_content(1024 * 1024):
                    f.write(chunk)
    except requests.RequestException as exc:
        Path(local_path).unlink(missing_ok=True)
        raise TelegramError(_redact(f"download: {exc}")) from None


def _fmt_duration(seconds: float) -> str:
    """Seconds as "m:ss", or "h:mm:ss" from one hour up (same as the web app)."""
    minutes, secs = divmod(round(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def _header(rec: dict) -> str:
    """First line of a reply: language, length and how long the work took."""
    if rec.get("kind") == "image":
        bits, verb = ["Text from picture"], "Read"
    else:
        bits = [
            f"Language: {rec.get('language')}",
            f"Length: {_fmt_duration(rec.get('duration') or 0)}",
        ]
        verb = "Transcribed"
    if rec.get("processing_seconds"):
        bits.append(f"{verb} in {_fmt_duration(rec['processing_seconds'])}")
    return " · ".join(bits)


def _reply_with_result(chat_id: int, msg_id: int | None, user_id: int, job: dict) -> None:
    """Runs in the job worker when the transcription is finished."""
    is_image = job.get("kind") == "image"
    if job.get("status") != "done":
        if job.get("user_error"):
            what = "read this picture" if is_image else "transcribe this"
            text = f"Sorry, I could not {what}. {job.get('error')}"
        elif is_image:
            text = "Sorry, something went wrong while reading this picture."
        else:
            text = "Sorry, something went wrong while transcribing this file."
        _send_text(chat_id, text, msg_id)
        return

    rec = storage.load_transcript(user_id, job["transcript_id"])
    if rec is None:  # deleted in the web UI in the meantime
        return
    header = _header(rec)
    if is_image:
        # Keep the lines as in the picture: screenshots often are lists or chats.
        body = (rec.get("text") or "").strip()
        nothing = "I did not find any text in this picture."
    else:
        body = "\n\n".join(jobs.transcript_paragraphs(user_id, rec)[0]).strip()
        nothing = "I did not hear any speech in this file."

    if not body:
        _send_text(chat_id, f"{header}\n\n{nothing}", msg_id)
    elif len(header) + 2 + len(body) <= MAX_MESSAGE_CHARS:
        _send_text(chat_id, f"{header}\n\n{body}", msg_id)
    else:
        stem = Path(rec.get("original_name") or "transcript").stem
        preview = body[:300].rsplit(" ", 1)[0] + " …"
        _send_document(chat_id, f"{stem}.txt", body, f"{header}\n\n{preview}", msg_id)


# ---- Polling -----------------------------------------------------------
def _poll_forever() -> None:
    try:
        me = _call("getMe")
    except TelegramError as exc:
        logger.error("Telegram bot not started: %s", exc)
        return
    logger.info(
        "Telegram bot @%s is running for %d user(s).",
        me.get("username"),
        users.telegram_user_count(),
    )

    offset = None
    wait = RETRY_MIN
    while True:
        try:
            params = {"timeout": POLL_TIMEOUT, "allowed_updates": ["message"]}
            if offset is not None:
                params["offset"] = offset
            updates = _call("getUpdates", http_timeout=POLL_TIMEOUT + 10, **params)
            wait = RETRY_MIN
        except Exception as exc:  # noqa: BLE001 - the bot thread must keep running
            exc = _redact(str(exc))
            if " 409 " in exc:
                logger.error(
                    "Telegram: %s. Another copy of the bot is polling, or a webhook "
                    "is set for this token.", exc,
                )
            else:
                logger.warning("Telegram: polling failed (%s); retrying in %ds.", exc, wait)
            time.sleep(wait)
            wait = min(wait * 2, RETRY_MAX)
            continue

        for update in updates:
            offset = update["update_id"] + 1
            message = update.get("message")
            if not message:
                continue
            try:
                _handle_message(message)
            except Exception as exc:  # noqa: BLE001 - one bad message must not stop the bot
                logger.error("Telegram: could not handle a message: %s", _redact(str(exc)))
                try:
                    _send_text(
                        message["chat"]["id"],
                        "Sorry, something went wrong. Please try again later.",
                        message.get("message_id"),
                    )
                except Exception:  # noqa: BLE001
                    pass


def start() -> None:
    if not enabled():
        logger.info("telegram.bot_token not set: Telegram bot is off.")
        return
    threading.Thread(target=_poll_forever, name="telegram-bot", daemon=True).start()
