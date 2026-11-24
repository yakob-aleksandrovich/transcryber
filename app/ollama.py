"""Small client for an Ollama server that serves the embedding model.

Used for paragraph splitting (app/paragraphs.py). Ollama runs as its own
service (its own container, possibly shared with other apps); Transcryber only
needs its URL. With no URL configured, everything here is switched off.
"""

import logging
import threading
import time

import requests

from . import config

logger = logging.getLogger("transcryber.ollama")

CONNECT_TIMEOUT = 3  # seconds; keeps a view fast when Ollama is down
READ_TIMEOUT = 300  # seconds; a cold model load plus a long transcript
PULL_TIMEOUT = 3600  # seconds; downloading a model can take a while
BATCH_SIZE = 64  # pieces per embedding request
RETRY_SECONDS = 60  # after a failure, don't try again for this long

_retry_after = 0.0
_lock = threading.Lock()


class OllamaUnavailable(Exception):
    """Ollama is not configured, not reachable, or returned an error."""


def enabled() -> bool:
    return bool(config.PARAGRAPHS_OLLAMA_URL)


def _url(path: str) -> str:
    return config.PARAGRAPHS_OLLAMA_URL + path


def embed(texts: list[str]) -> list[list[float]]:
    """Return one embedding vector per text, in order.

    Sends `keep_alive` with every request, so Ollama unloads the model that
    long after the last use. Raises OllamaUnavailable on any failure; after a
    failure, further calls fail at once for RETRY_SECONDS.
    """
    global _retry_after
    if not enabled():
        raise OllamaUnavailable("no ollama_url configured")
    with _lock:
        if time.monotonic() < _retry_after:
            raise OllamaUnavailable("failed recently; will try again later")
    vectors: list[list[float]] = []
    try:
        for i in range(0, len(texts), BATCH_SIZE):
            batch = texts[i : i + BATCH_SIZE]
            r = requests.post(
                _url("/api/embed"),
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
        with _lock:
            _retry_after = time.monotonic() + RETRY_SECONDS
        if isinstance(exc, OllamaUnavailable):
            raise
        raise OllamaUnavailable(str(exc)) from exc
    return vectors


def ensure_model() -> None:
    """Download the embedding model into Ollama if it isn't there yet.

    Runs once at startup, in a background thread. A pull of a model that is
    already present returns quickly, but we check first to keep the log quiet.
    """
    global _retry_after
    model = config.PARAGRAPHS_EMBEDDING_MODEL
    try:
        r = requests.post(_url("/api/show"), json={"model": model}, timeout=(CONNECT_TIMEOUT, 30))
        if r.status_code == 200:
            logger.info("Ollama at %s has embedding model '%s'.", config.PARAGRAPHS_OLLAMA_URL, model)
            return
        logger.info("Ollama: downloading embedding model '%s' (one time)…", model)
        r = requests.post(
            _url("/api/pull"),
            json={"model": model, "stream": False},
            timeout=(CONNECT_TIMEOUT, PULL_TIMEOUT),
        )
        if r.status_code != 200:
            logger.warning("Ollama: could not download '%s': HTTP %s %s", model, r.status_code, r.text[:200])
            return
        logger.info("Ollama: embedding model '%s' is ready.", model)
        with _lock:
            _retry_after = 0.0
    except requests.RequestException as exc:
        logger.warning(
            "Ollama at %s is not reachable (%s). Paragraphs use the heuristic "
            "until it is; the model is downloaded on the next restart.",
            config.PARAGRAPHS_OLLAMA_URL,
            exc,
        )


def start_ensure_model() -> None:
    if enabled():
        threading.Thread(target=ensure_model, name="ollama-pull", daemon=True).start()
    else:
        logger.info("paragraphs.ollama_url not set: paragraphs use the heuristic.")
