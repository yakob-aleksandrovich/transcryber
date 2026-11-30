"""Telegram bot: send audio to the bot, get the transcript back.

Uses long polling (getUpdates), so the app needs no public URL. Only users in
the config users list with a telegram_id may use the bot; their transcripts
are saved to their own account and also show up in the web UI.

Files go through the normal job queue (app/jobs.py), one at a time, together
with web uploads. The Bot API lets a bot download files of at most 20 MB.
"""

import json
import logging
import threading
import time
from datetime import datetime
from pathlib import Path

import requests

from . import config, jobs, storage
from .db import SessionLocal, User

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
    "the transcript. Files can be at most 20 MB."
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


def _send_text(chat_id: int, text: str, reply_to: int | None = None) -> None:
    params = {"chat_id": chat_id, "text": text}
    if reply_to:
        params["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
    _call("sendMessage", **params)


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


# ---- Users -------------------------------------------------------------
def _user_map() -> dict[int, str]:
    """Telegram user ID -> Transcryber username, from the config users list."""
    out: dict[int, str] = {}
    for entry in config.USERS:
        entry = entry or {}
        username, tg_id = entry.get("username"), entry.get("telegram_id")
        if not username or tg_id in (None, ""):
            continue
        try:
            tg_id = int(tg_id)
        except (TypeError, ValueError):
            logger.warning("User '%s': telegram_id %r is not a number; skipping.", username, tg_id)
            continue
        if tg_id in out:
            logger.warning(
                "User '%s': telegram_id %s is already used by '%s'; skipping.",
                username, tg_id, out[tg_id],
            )
            continue
        out[tg_id] = str(username)
    return out


def _account_id(username: str) -> int | None:
    with SessionLocal() as session:
        user = session.query(User).filter(User.username == username).first()
        return user.id if user else None


# ---- Messages ----------------------------------------------------------
def _media(message: dict) -> tuple[dict, str] | None:
    """Return (file object, file name) for a message with audio, else None."""
    stamp = datetime.fromtimestamp(message.get("date") or time.time()).strftime("%Y-%m-%d %H.%M")
    if "voice" in message:
        return message["voice"], f"Voice message {stamp}.ogg"
    if "video_note" in message:
        return message["video_note"], f"Video message {stamp}.mp4"
    for kind in ("audio", "video", "document"):
        if kind in message:
            obj = message[kind]
            return obj, obj.get("file_name") or f"Telegram {kind} {stamp}"
    return None


def _handle_message(message: dict, users: dict[int, str]) -> None:
    chat_id = message["chat"]["id"]
    msg_id = message.get("message_id")
    sender = (message.get("from") or {}).get("id")

    username = users.get(sender)
    if username is None:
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

    user_id = _account_id(username)
    if user_id is None:
        logger.warning(
            "Telegram user %s belongs to '%s', but that account does not exist "
            "(check its password_hash in config).",
            sender, username,
        )
        _send_text(chat_id, "Your Transcryber account is not set up yet. Ask the administrator.", msg_id)
        return

    size = file_obj.get("file_size") or 0
    if size > MAX_DOWNLOAD_BYTES:
        _send_text(
            chat_id,
            f"This file is {size / 1024 / 1024:.0f} MB. Telegram lets me download "
            "files of at most 20 MB. Please use the web app for bigger files.",
            msg_id,
        )
        return

    info = _call("getFile", file_id=file_obj["file_id"])
    remote_path = info.get("file_path") or ""
    suffix = Path(filename).suffix or Path(remote_path).suffix
    job_id, audio_path = jobs.new_upload_path(suffix)
    _download(remote_path, audio_path)

    logger.info("Telegram: queued '%s' for user '%s' (job %s).", filename, username, job_id)
    _send_text(chat_id, "Got it. I will send the transcript when it is ready.", msg_id)

    def on_done(_job_id: str, job: dict) -> None:
        _reply_with_result(chat_id, msg_id, user_id, job)

    jobs.submit(job_id, audio_path, filename, user_id, on_done=on_done)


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


def _reply_with_result(chat_id: int, msg_id: int | None, user_id: int, job: dict) -> None:
    """Runs in the job worker when the transcription is finished."""
    if job.get("status") != "done":
        if job.get("user_error"):
            text = f"Sorry, I could not transcribe this. {job.get('error')}"
        else:
            text = "Sorry, something went wrong while transcribing this file."
        _send_text(chat_id, text, msg_id)
        return

    rec = storage.load_transcript(user_id, job["transcript_id"])
    if rec is None:  # deleted in the web UI in the meantime
        return
    body = "\n\n".join(jobs.transcript_paragraphs(user_id, rec)[0]).strip()
    minutes, seconds = divmod(round(rec.get("duration") or 0), 60)
    header = f"Language: {rec.get('language')} · Length: {minutes}:{seconds:02d}"

    if not body:
        _send_text(chat_id, f"{header}\n\nI did not hear any speech in this file.", msg_id)
    elif len(header) + 2 + len(body) <= MAX_MESSAGE_CHARS:
        _send_text(chat_id, f"{header}\n\n{body}", msg_id)
    else:
        stem = Path(rec.get("original_name") or "transcript").stem
        preview = body[:300].rsplit(" ", 1)[0] + " …"
        _send_document(chat_id, f"{stem}.txt", body, f"{header}\n\n{preview}", msg_id)


# ---- Polling -----------------------------------------------------------
def _poll_forever() -> None:
    users = _user_map()
    try:
        me = _call("getMe")
    except TelegramError as exc:
        logger.error("Telegram bot not started: %s", exc)
        return
    logger.info(
        "Telegram bot @%s is running for %d user(s).", me.get("username"), len(users)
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
                _handle_message(message, users)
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
