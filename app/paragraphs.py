"""Split a transcript into paragraphs, using sentence ends and speech pauses.

Whisper segments often end in the middle of a sentence, so we split each
segment into pieces at sentence ends and group the pieces into paragraphs.

A paragraph ends after a sentence when:
- there is a pause after it (a gap before the next segment) and the paragraph
  already has a few sentences, or
- the paragraph has reached the maximum number of sentences.

Real pauses only show up when Whisper runs with the VAD filter on. Without it
(older transcripts) all gaps are about zero, so only the sentence count is used.
If the text has no sentence punctuation at all, we still break at a segment end
once a paragraph gets very long.
"""

import re

PAUSE_SECONDS = 0.5  # gap after a sentence that counts as a pause
MIN_SENTENCES = 2  # a pause only ends a paragraph after this many sentences
MAX_SENTENCES = 6  # always end a paragraph after this many sentences
MAX_CHARS = 1000  # fallback for text without sentence punctuation

# A word ends a sentence if it ends in . ? ! … (or a CJK full stop), maybe
# followed by closing quotes or brackets. Text is only split at white space,
# so languages written without spaces (e.g. Chinese) break at segment ends.
_ENDS_SENTENCE = re.compile(r"""[.?!…。？！]["'”’»)\]]*$""")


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


def _pieces(segments: list[dict]):
    """Yield (text, ends_sentence, pause_after, is_segment_end) per piece."""
    for i, seg in enumerate(segments):
        text = (seg.get("text") or "").strip()
        if not text:
            continue
        nxt = segments[i + 1] if i + 1 < len(segments) else None
        pause = max(0.0, nxt["start"] - seg["end"]) if nxt else 0.0
        parts = _split_sentences(text)
        for j, part in enumerate(parts):
            last = j == len(parts) - 1
            yield (
                part,
                bool(_ENDS_SENTENCE.search(part)),
                pause if last else 0.0,
                last,
            )


def split_paragraphs(segments: list[dict], text: str = "") -> list[str]:
    """Return the transcript as a list of paragraphs.

    Falls back to `text` as one segment when there are no segments.
    """
    if not segments:
        segments = [{"start": 0.0, "end": 0.0, "text": text}]

    paragraphs: list[str] = []
    current: list[str] = []
    sentences = 0
    chars = 0

    for part, ends_sentence, pause, segment_end in _pieces(segments):
        current.append(part)
        chars += len(part) + 1
        if ends_sentence:
            sentences += 1
            if (pause >= PAUSE_SECONDS and sentences >= MIN_SENTENCES) or (
                sentences >= MAX_SENTENCES
            ):
                paragraphs.append(" ".join(current))
                current, sentences, chars = [], 0, 0
        elif segment_end and chars >= MAX_CHARS:
            paragraphs.append(" ".join(current))
            current, sentences, chars = [], 0, 0

    if current:
        paragraphs.append(" ".join(current))
    return paragraphs
