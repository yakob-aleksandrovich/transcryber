"""Application configuration, loaded from a single YAML file.

Settings live in config.yaml (path overridable via the CONFIG_FILE env var,
which is the only env var the app itself reads). The file holds all app settings
plus the first admin account. See config.example.yaml.

Infra paths (DATA_DIR, HF_HOME) remain environment-driven because they describe
where the container stores things, not application behaviour.
"""

import logging
import os
from pathlib import Path

import yaml

logger = logging.getLogger("transcryber.config")

CONFIG_FILE = os.getenv("CONFIG_FILE", "config.yaml")


def _load_raw() -> dict:
    path = Path(CONFIG_FILE)
    if path.is_file():
        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        logger.info("Loaded configuration from %s", path.resolve())
        return data
    logger.warning(
        "Config file '%s' not found — using built-in defaults (SQLite, no "
        "admin, ephemeral SECRET_KEY).",
        path,
    )
    return {}


_raw = _load_raw()

# --- Paths (infra, env-driven) ---------------------------------------------
DATA_DIR = Path(
    _raw.get("data_dir") or os.getenv("DATA_DIR") or (Path(__file__).resolve().parent.parent / "data")
)
DATA_DIR.mkdir(parents=True, exist_ok=True)

# --- Core ------------------------------------------------------------------
SECRET_KEY = _raw.get("secret_key") or None  # falsy -> main.py generates ephemeral
DATABASE_URL = _raw.get("database_url") or f"sqlite:///{DATA_DIR / 'transcryber.db'}"

# --- Whisper ---------------------------------------------------------------
_whisper = _raw.get("whisper") or {}
WHISPER_MODEL = _whisper.get("model", "small")
WHISPER_DEVICE = _whisper.get("device", "cpu")
WHISPER_COMPUTE_TYPE = _whisper.get("compute_type", "int8")
WHISPER_BEAM_SIZE = int(_whisper.get("beam_size", 5))
# Skip silence before transcribing. This also makes real pauses visible as gaps
# between segments, which paragraph splitting uses (app/paragraphs.py).
WHISPER_VAD_FILTER = bool(_whisper.get("vad_filter", True))

# --- Ollama ----------------------------------------------------------------
# Where the Ollama server is (app/ollama.py). The URL alone turns nothing on:
# each feature below uses Ollama only when its own model is set.
_ollama = _raw.get("ollama") or {}
_para = _raw.get("paragraphs") or {}
_ocr = _raw.get("ocr") or {}


def _url(value) -> str:
    return (value or "").strip().rstrip("/")


OLLAMA_URL = _url(_ollama.get("url"))
# Older configs set the URL per feature. Still read, for configs without
# ollama.url; ollama.url wins when both are set.
_legacy_para_url = _url(_para.get("ollama_url"))
_legacy_ocr_url = _url(_ocr.get("ollama_url"))
if not OLLAMA_URL and (_legacy_para_url or _legacy_ocr_url):
    OLLAMA_URL = _legacy_para_url or _legacy_ocr_url
    logger.warning(
        "paragraphs.ollama_url / ocr.ollama_url are deprecated; set ollama.url "
        "instead (see config.example.yaml)."
    )
if _legacy_para_url and _legacy_ocr_url and _legacy_para_url != _legacy_ocr_url:
    logger.warning(
        "paragraphs.ollama_url and ocr.ollama_url differ; only one Ollama "
        "server is used now: %s",
        OLLAMA_URL,
    )

# --- Paragraphs ------------------------------------------------------------
# Paragraph splitting with an embedding model served by Ollama.
# Empty model (or no Ollama URL): paragraphs use the heuristic (app/paragraphs.py).
PARAGRAPHS_EMBEDDING_MODEL = (_para.get("embedding_model") or "").strip()
# How long Ollama keeps the model loaded after the last request: a duration
# like "5m", 0 to unload at once, or -1 to keep it loaded.
PARAGRAPHS_KEEP_ALIVE = _para.get("keep_alive", "5m")

# --- Image OCR -------------------------------------------------------------
# Text from images (app/ocr.py). Tesseract always runs first. With a vision
# model, Ollama reads the image again when Tesseract finds little or nothing.
# Tesseract language codes. Each one makes OCR a little slower.
OCR_LANGUAGES = [str(code) for code in (_ocr.get("languages") or ["eng", "nld", "spa", "rus", "kat"])]
# Empty model (or no Ollama URL): Tesseract only.
OCR_VISION_MODEL = (_ocr.get("vision_model") or "").strip()
# Below this average word confidence (0-100), Tesseract's text counts as poor.
OCR_MIN_CONFIDENCE = float(_ocr.get("min_confidence", 60))
OCR_KEEP_ALIVE = _ocr.get("keep_alive", "5m")

# --- HuggingFace -----------------------------------------------------------
_hf = _raw.get("huggingface") or {}
HF_TOKEN = _hf.get("token") or None

# --- Telegram bot ----------------------------------------------------------
# Optional. With a bot token, the app polls Telegram for audio messages and
# replies with the transcript (app/telegram.py). Who may use the bot is set per
# user (Telegram ID), in the web app's user manager.
_tg = _raw.get("telegram") or {}
TELEGRAM_BOT_TOKEN = (_tg.get("bot_token") or "").strip() or None

# --- Users -----------------------------------------------------------------
# Users live in the database and are managed in the web app (or the CLI).
# ADMIN: {username, password_hash}; created if missing, always made an admin.
ADMIN = _raw.get("admin") or {}
# Old style list of {username, password_hash, telegram_id?}. Imported into the
# database once (app/users.py), then ignored.
USERS = _raw.get("users") or []
