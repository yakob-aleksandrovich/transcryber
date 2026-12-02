"""Turn Whisper segments into subtitles (SRT or WebVTT).

Whisper segments can be long (up to about 30 seconds of speech), which is too
much text for one subtitle. So a long segment is split into several cues of at
most two lines. A cue's time is a share of the segment's time, in proportion
to its number of characters: Whisper gives no exact time per word here, so the
times inside a segment are an estimate. Segment start and end times are exact.
"""

import re

LINE_CHARS = 42  # common maximum line length for subtitles
CUE_CHARS = 2 * LINE_CHARS  # a cue has at most two lines
MIN_CUE_SECONDS = 0.5

# A word after which a cue may end nicely (sentence end or clause break).
_SOFT_END = re.compile(r"""[.,;:?!…。，？！]["'”’»)\]]*$""")


def _words(text: str) -> list[tuple[str, str]]:
    """Split at white space into (glue, word) pairs; glue goes before the word.

    An over-long "word" (e.g. Chinese text, written without spaces) is cut
    into pieces that are joined again without a space.
    """
    out = []
    for word in text.split():
        glue = " "
        while len(word) > LINE_CHARS:
            out.append((glue, word[:LINE_CHARS]))
            word, glue = word[LINE_CHARS:], ""
        if word:
            out.append((glue, word))
    return out


def _join(words: list[tuple[str, str]]) -> str:
    return "".join(glue + word for glue, word in words).lstrip(" ")


def _chunks(text: str) -> list[str]:
    """Split segment text into cue texts of at most CUE_CHARS characters.

    Prefers to end a cue after punctuation once it is at least half full.
    """
    chunks, current = [], []
    for glue, word in _words(text):
        if current and len(_join(current + [(glue, word)])) > CUE_CHARS:
            chunks.append(_join(current))
            current = []
        current.append((glue, word))
        if _SOFT_END.search(word) and len(_join(current)) >= CUE_CHARS // 2:
            chunks.append(_join(current))
            current = []
    if current:
        chunks.append(_join(current))
    return chunks


def _wrap(text: str) -> str:
    """Break a cue into two lines of about equal length, if it is too long.

    Breaks at the space nearest the middle; text without spaces is cut there.
    """
    if len(text) <= LINE_CHARS:
        return text
    middle = len(text) // 2
    spaces = [i for i, ch in enumerate(text) if ch == " "]
    if not spaces:
        return text[:middle] + "\n" + text[middle:]
    cut = min(spaces, key=lambda i: abs(i - middle))
    return text[:cut] + "\n" + text[cut + 1 :]


def cues(segments: list[dict]) -> list[tuple[float, float, str]]:
    """Return (start, end, text) cues, in order and not overlapping."""
    out: list[tuple[float, float, str]] = []
    last_end = 0.0
    for seg in segments:
        text = (seg.get("text") or "").strip()
        if not text:
            continue
        start = max(float(seg.get("start") or 0.0), last_end)
        end = max(float(seg.get("end") or 0.0), start + MIN_CUE_SECONDS)
        parts = _chunks(text)
        total = sum(len(p) for p in parts)
        t = start
        for i, part in enumerate(parts):
            if i == len(parts) - 1:
                part_end = end
            else:
                part_end = t + (end - start) * len(part) / total
            out.append((t, part_end, _wrap(part)))
            t = part_end
        last_end = end
    return out


def _timestamp(seconds: float, sep: str) -> str:
    ms = int(round(seconds * 1000))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}{sep}{ms:03d}"


def to_srt(segments: list[dict]) -> str:
    blocks = [
        f"{n}\n{_timestamp(a, ',')} --> {_timestamp(b, ',')}\n{text}\n"
        for n, (a, b, text) in enumerate(cues(segments), start=1)
    ]
    return "\n".join(blocks)


def to_vtt(segments: list[dict]) -> str:
    blocks = [
        f"{_timestamp(a, '.')} --> {_timestamp(b, '.')}\n{text}\n"
        for a, b, text in cues(segments)
    ]
    return "WEBVTT\n\n" + "\n".join(blocks)
