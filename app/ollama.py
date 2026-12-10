"""Small client for an Ollama server.

Used for two optional things:
- paragraph splitting with an embedding model (app/paragraphs.py);
- reading text from images with a vision model, when Tesseract does poorly
  (app/ocr.py).

Ollama runs as its own service (its own container, possibly shared with other
apps); Transcryber only needs its URL (`ollama.url`). The URL alone turns
nothing on: each use is on only when its own model is set too. If Ollama is
down, both uses fall back (heuristic paragraphs, Tesseract text).
"""

import base64
import logging
import threading
import time

import requests

from . import config

logger = logging.getLogger("transcryber.ollama")

CONNECT_TIMEOUT = 3  # seconds; keeps a view fast when Ollama is down
READ_TIMEOUT = 300  # seconds; a cold model load plus a long transcript
VISION_READ_TIMEOUT = 900  # seconds; a vision model on CPU is slow
PULL_TIMEOUT = 3600  # seconds; downloading a model can take a while
BATCH_SIZE = 64  # pieces per embedding request
RETRY_SECONDS = 60  # after a failure, don't try again for this long

# Per server URL: don't call it again before this time (after a failure).
_retry_after: dict[str, float] = {}
_lock = threading.Lock()


class OllamaUnavailable(Exception):
    """Ollama is not configured, not reachable, or returned an error."""


def enabled() -> bool:
    """Is Ollama set up for paragraph splitting?"""
    return bool(config.OLLAMA_URL and config.PARAGRAPHS_EMBEDDING_MODEL)


def vision_enabled() -> bool:
    """Is a vision model set up for image OCR?"""
    return bool(config.OLLAMA_URL and config.OCR_VISION_MODEL)


def _check_retry(base_url: str) -> None:
    with _lock:
        if time.monotonic() < _retry_after.get(base_url, 0.0):
            raise OllamaUnavailable("failed recently; will try again later")


def _mark_failed(base_url: str) -> None:
    with _lock:
        _retry_after[base_url] = time.monotonic() + RETRY_SECONDS


def embed(texts: list[str]) -> list[list[float]]:
    """Return one embedding vector per text, in order.

    Sends `keep_alive` with every request, so Ollama unloads the model that
    long after the last use. Raises OllamaUnavailable on any failure; after a
    failure, further calls fail at once for RETRY_SECONDS.
    """
    if not enabled():
        raise OllamaUnavailable("embeddings not configured")
    base_url = config.OLLAMA_URL
    _check_retry(base_url)
    vectors: list[list[float]] = []
    try:
        for i in range(0, len(texts), BATCH_SIZE):
            batch = texts[i : i + BATCH_SIZE]
            r = requests.post(
                base_url + "/api/embed",
                json={
                    "model": config.PARAGRAPHS_EMBEDDING_MODEL,
                    "input": batch,
                    "keep_alive": config.PARAGRAPHS_KEEP_ALIVE,
                },
                timeout=(CONNECT_TIMEOUT, READ_TIMEOUT),
            )
            if r.status_code != 200:
                raise OllamaUnavailable(f"HTTP {r.status_code}: {r.text[:200]}")
            got = r.json()["embeddings"]
            if len(got) != len(batch):
                raise OllamaUnavailable(f"expected {len(batch)} vectors, got {len(got)}")
            vectors.extend(got)
    except (requests.RequestException, KeyError, ValueError, OllamaUnavailable) as exc:
        _mark_failed(base_url)
        if isinstance(exc, OllamaUnavailable):
            raise
        raise OllamaUnavailable(str(exc)) from exc
    return vectors


def read_image(path: str, prompt: str) -> str:
    """Ask the vision model about an image file; return its answer.

    Raises OllamaUnavailable on any failure (same retry rule as `embed`).
    """
    if not vision_enabled():
        raise OllamaUnavailable("no vision model configured")
    base_url = config.OLLAMA_URL
    _check_retry(base_url)
    with open(path, "rb") as f:
        image = base64.b64encode(f.read()).decode("ascii")
    try:
        r = requests.post(
            base_url + "/api/chat",
            json={
                "model": config.OCR_VISION_MODEL,
                "messages": [{"role": "user", "content": prompt, "images": [image]}],
                "stream": False,
                "keep_alive": config.OCR_KEEP_ALIVE,
                # Copy the text, don't be creative.
                "options": {"temperature": 0},
            },
            timeout=(CONNECT_TIMEOUT, VISION_READ_TIMEOUT),
        )
        if r.status_code != 200:
            raise OllamaUnavailable(f"HTTP {r.status_code}: {r.text[:200]}")
        return r.json()["message"]["content"]
    except (requests.RequestException, KeyError, TypeError, ValueError, OllamaUnavailable) as exc:
        _mark_failed(base_url)
        if isinstance(exc, OllamaUnavailable):
            raise
        raise OllamaUnavailable(str(exc)) from exc


def ensure_model(base_url: str, model: str, purpose: str) -> None:
    """Download a model into Ollama if it isn't there yet.

    Runs once at startup, in a background thread. A pull of a model that is
    already present returns quickly, but we check first to keep the log quiet.
    """
    try:
        r = requests.post(base_url + "/api/show", json={"model": model}, timeout=(CONNECT_TIMEOUT, 30))
        if r.status_code == 200:
            logger.info("Ollama at %s has %s model '%s'.", base_url, purpose, model)
            return
        logger.info("Ollama: downloading %s model '%s' (one time)…", purpose, model)
        r = requests.post(
            base_url + "/api/pull",
            json={"model": model, "stream": False},
            timeout=(CONNECT_TIMEOUT, PULL_TIMEOUT),
        )
        if r.status_code != 200:
            logger.warning("Ollama: could not download '%s': HTTP %s %s", model, r.status_code, r.text[:200])
            return
        logger.info("Ollama: %s model '%s' is ready.", purpose, model)
        with _lock:
            _retry_after.pop(base_url, None)
    except requests.RequestException as exc:
        logger.warning(
            "Ollama at %s is not reachable (%s). The %s model is downloaded on "
            "the next restart.",
            base_url,
            exc,
            purpose,
        )


def _ensure_models() -> None:
    if enabled():
        ensure_model(config.OLLAMA_URL, config.PARAGRAPHS_EMBEDDING_MODEL, "embedding")
    if vision_enabled():
        ensure_model(config.OLLAMA_URL, config.OCR_VISION_MODEL, "vision")


def start_ensure_model() -> None:
    if not config.OLLAMA_URL:
        logger.info("ollama.url not set: paragraphs use the heuristic, images use Tesseract only.")
    else:
        if not enabled():
            logger.info("paragraphs.embedding_model not set: paragraphs use the heuristic.")
        if not vision_enabled():
            logger.info("ocr.vision_model not set: images are read with Tesseract only.")
    if enabled() or vision_enabled():
        threading.Thread(target=_ensure_models, name="ollama-pull", daemon=True).start()
