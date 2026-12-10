"""Split a transcript into paragraphs.

Whisper segments often end in the middle of a sentence, so we first split each
segment into pieces at sentence ends. A paragraph is a run of pieces, and a new
paragraph may only start after a piece that ends a sentence.

There are two ways to choose where paragraphs start:

- **Embeddings** (when `ollama.url` and `paragraphs.embedding_model` are set): an embedding model
  (served by Ollama) turns each piece into a vector. Where the meaning of the
  pieces before a point differs most from the pieces after it, a new topic or
  speaker probably starts. This is worked out once, after transcription, and
  the result is saved with the transcript (see `compute_breaks`).
- **Heuristic** (fallback, no extra service): a paragraph ends after a pause
  (a gap before the next segment) once it has a few sentences, or when it
  reaches a maximum number of sentences. Real pauses only show up when Whisper
  runs with the VAD filter on; without it only the sentence count is used.

Both fall back to breaking at a segment end when a paragraph gets very long
and the text has no sentence punctuation.
"""

import logging
import re
import statistics
import time
from typing import NamedTuple

from . import config, ollama

logger = logging.getLogger("transcryber.paragraphs")

# Heuristic
PAUSE_SECONDS = 0.5  # gap after a sentence that counts as a pause
MIN_SENTENCES = 2  # a pause only ends a paragraph after this many sentences
MAX_SENTENCES = 6  # always end a paragraph after this many sentences

# Embeddings (values from the 2026-11 test on Dutch and English transcripts)
WINDOW = 2  # pieces on each side of a possible break that are compared
MIN_PIECES = 2  # no paragraph shorter than this many pieces (unless forced)
MAX_PIECES = 8  # always end a paragraph after this many pieces
CUT_STDEV = 0.5  # a break needs similarity below mean - CUT_STDEV * stdev

MAX_CHARS = 1000  # fallback for text without sentence punctuation

# A word ends a sentence if it ends in . ? ! … (or a CJK full stop), maybe
# followed by closing quotes or brackets. Text is only split at white space,
# so languages written without spaces (e.g. Chinese) break at segment ends.
_ENDS_SENTENCE = re.compile(r"""[.?!…。？！]["'”’»)\]]*$""")


class Piece(NamedTuple):
    text: str
    ends_sentence: bool
    pause_after: float  # seconds of silence after this piece (segment end only)
    segment_end: bool


def _split_sentences(text: str) -> list[str]:
    parts, words = [], []
    for word in text.split():
        words.append(word)
        if _ENDS_SENTENCE.search(word):
            parts.append(" ".join(words))
            words = []
    if words:
        parts.append(" ".join(words))
    return parts


def pieces(segments: list[dict], text: str = "") -> list[Piece]:
    """Split the transcript into pieces (sentences, cut at segment ends too).

    Falls back to `text` as one segment when there are no segments.
    """
    if not segments:
        segments = [{"start": 0.0, "end": 0.0, "text": text}]
    out = []
    for i, seg in enumerate(segments):
        seg_text = (seg.get("text") or "").strip()
        if not seg_text:
            continue
        nxt = segments[i + 1] if i + 1 < len(segments) else None
        pause = max(0.0, nxt["start"] - seg["end"]) if nxt else 0.0
        parts = _split_sentences(seg_text)
        for j, part in enumerate(parts):
            last = j == len(parts) - 1
            out.append(
                Piece(part, bool(_ENDS_SENTENCE.search(part)), pause if last else 0.0, last)
            )
    return out


def _group(ps: list[Piece], starts) -> list[str]:
    """Join pieces into paragraphs; `starts` are the indexes that begin one."""
    paragraphs, current = [], []
    for i, p in enumerate(ps):
        if i in starts and current:
            paragraphs.append(" ".join(current))
            current = []
        current.append(p.text)
    if current:
        paragraphs.append(" ".join(current))
    return paragraphs


def heuristic_starts(ps: list[Piece]) -> set[int]:
    starts: set[int] = set()
    sentences = chars = 0
    for i, p in enumerate(ps):
        chars += len(p.text) + 1
        if p.ends_sentence:
            sentences += 1
            if (p.pause_after >= PAUSE_SECONDS and sentences >= MIN_SENTENCES) or (
                sentences >= MAX_SENTENCES
            ):
                starts.add(i + 1)
                sentences = chars = 0
        elif p.segment_end and chars >= MAX_CHARS:
            starts.add(i + 1)
            sentences = chars = 0
    starts.discard(len(ps))
    return starts


def _cos(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = sum(x * x for x in a) ** 0.5
    nb = sum(x * x for x in b) ** 0.5
    return dot / (na * nb) if na and nb else 0.0


def _mean(vectors: list[list[float]]) -> list[float]:
    return [sum(col) / len(vectors) for col in zip(*vectors)]


def embedding_starts(ps: list[Piece], vectors: list[list[float]]) -> set[int]:
    """Choose paragraph starts where the meaning shifts most.

    For each possible break b (between piece b-1 and b) compare the mean vector
    of the WINDOW pieces before it with the WINDOW pieces after it. A break is
    taken at a local minimum of that similarity that is clearly below average.
    """
    n = len(ps)
    if n < 2:
        return set()
    sims = {
        b: _cos(_mean(vectors[max(0, b - WINDOW) : b]), _mean(vectors[b : b + WINDOW]))
        for b in range(1, n)
    }
    values = list(sims.values())
    cut = statistics.mean(values) - CUT_STDEV * (
        statistics.pstdev(values) if len(values) > 1 else 0.0
    )
    starts: set[int] = set()
    last, chars = 0, 0
    for b in range(1, n):
        prev = ps[b - 1]
        chars += len(prev.text) + 1
        if prev.ends_sentence:
            is_min = sims[b] <= sims.get(b - 1, 9) and sims[b] <= sims.get(b + 1, 9)
            if (b - last >= MIN_PIECES and is_min and sims[b] < cut) or b - last >= MAX_PIECES:
                starts.add(b)
                last, chars = b, 0
        elif prev.segment_end and chars >= MAX_CHARS:
            starts.add(b)
            last, chars = b, 0
    return starts


def compute_breaks(segments: list[dict], text: str = "") -> dict | None:
    """Work out paragraph starts with the embedding model.

    Returns a dict to save with the transcript, or None when embeddings are not
    configured or the service can't be reached (the caller then falls back to
    the heuristic). `pieces` records how many pieces the starts refer to, so a
    saved result that no longer matches the text is ignored.
    """
    if not ollama.enabled():
        return None
    ps = pieces(segments, text)
    if not ps:
        return None
    started = time.monotonic()
    try:
        vectors = ollama.embed([p.text for p in ps])
    except ollama.OllamaUnavailable as exc:
        logger.warning("Embeddings unavailable, using the heuristic for now: %s", exc)
        return None
    starts = sorted(embedding_starts(ps, vectors))
    logger.info(
        "Paragraphs: %d from %d pieces with %s in %.1fs.",
        len(starts) + 1,
        len(ps),
        config.PARAGRAPHS_EMBEDDING_MODEL,
        time.monotonic() - started,
    )
    return {
        "method": "embeddings",
        "model": config.PARAGRAPHS_EMBEDDING_MODEL,
        "pieces": len(ps),
        "starts": starts,
    }


def is_current(breaks: dict | None, segments: list[dict], text: str = "") -> bool:
    """True if saved breaks still fit the text and the configured model.

    Saved breaks from another model are kept while embeddings are switched off
    (better than the heuristic), but redone once a different model is set.
    """
    if not breaks or breaks.get("pieces") != len(pieces(segments, text)):
        return False
    if ollama.enabled() and breaks.get("model") != config.PARAGRAPHS_EMBEDDING_MODEL:
        return False
    return True


def split_paragraphs(
    segments: list[dict], text: str = "", breaks: dict | None = None
) -> tuple[list[str], str]:
    """Return (paragraphs, method). Uses saved `breaks` if they fit the text."""
    ps = pieces(segments, text)
    if breaks and breaks.get("pieces") == len(ps):
        return _group(ps, set(breaks.get("starts") or [])), breaks.get("method", "embeddings")
    return _group(ps, heuristic_starts(ps)), "heuristic"
