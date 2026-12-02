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

# --- Paragraphs ------------------------------------------------------------
# Paragraph splitting with an embedding model served by Ollama (app/ollama.py).
# Empty URL: no Ollama, paragraphs use the heuristic (app/paragraphs.py).
_para = _raw.get("paragraphs") or {}
PARAGRAPHS_OLLAMA_URL = (_para.get("ollama_url") or "").rstrip("/")
PARAGRAPHS_EMBEDDING_MODEL = _para.get("embedding_model") or "bge-m3"
# How long Ollama keeps the model loaded after the last request: a duration
# like "5m", 0 to unload at once, or -1 to keep it loaded.
PARAGRAPHS_KEEP_ALIVE = _para.get("keep_alive", "5m")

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
