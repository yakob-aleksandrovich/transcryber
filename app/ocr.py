"""Read the text in an image (OCR).

Tesseract always runs first: it is fast on a CPU and good at screenshots and
printed documents. When a vision model is set up in Ollama (`ocr.vision_model`)
and Tesseract finds no text, or is not sure of it (average word confidence
below `ocr.min_confidence`), the vision model reads the image again and its
text is used instead. If Ollama fails, Tesseract's text is kept.

Tesseract runs as a program (the `tesseract` command, installed in the
Dockerfile). Its TSV output gives every word with its block, paragraph and
line, so the text keeps the layout of the image.

With languages in several scripts (e.g. English, Russian and Georgian), Tesseract
sometimes picks a look-alike letter from the wrong script ("А" in Cyrillic for
"A" in Latin). So when nearly all letters of the first result are in one script,
Tesseract runs again with only the languages of that script.
"""

import csv
import io
import logging
import re
import subprocess
import unicodedata
from collections import Counter

from . import config, ollama
from .transcribe import UnsupportedMediaError

logger = logging.getLogger("transcryber.ocr")

TESSERACT_TIMEOUT = 600  # seconds; a very large photo can take a while

VISION_PROMPT = (
    "Copy all the text in this image exactly as it is written, in its original "
    "language. Keep the line breaks, and put an empty line between paragraphs. "
    "Do not translate, explain, describe or add anything. If the image has no "
    "text, give an empty answer."
)

# Script of each Tesseract language we know. Codes not listed here are never
# left out by the second run.
SCRIPTS = {
    "eng": "LATIN", "nld": "LATIN", "spa": "LATIN", "deu": "LATIN", "fra": "LATIN",
    "ita": "LATIN", "por": "LATIN", "rus": "CYRILLIC", "ukr": "CYRILLIC",
    "kat": "GEORGIAN",
}
ONE_SCRIPT_SHARE = 0.9  # share of letters in one script that starts a second run
SECOND_RUN_MARGIN = 5  # the second run may score this much lower and still win

# HEIF/AVIF brands (ISO media "ftyp" box). Tesseract cannot read these.
_HEIF_BRANDS = {b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"mif1", b"msf1", b"avif", b"avis"}


def image_format(path: str) -> str | None:
    """Return the image format of a file ("png", "jpeg", …), or None.

    Looks at the first bytes, not the file name. HEIC/AVIF photos return
    "heif", which Tesseract cannot read.
    """
    with open(path, "rb") as f:
        head = f.read(16)
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head[:4] in (b"II*\x00", b"MM\x00*"):
        return "tiff"
    if head.startswith(b"BM"):
        return "bmp"
    if head.startswith(b"\x00\x00\x00\x0cjP  \r\n\x87\n") or head.startswith(b"\xff\x4f\xff\x51"):
        return "jpeg2000"
    if head[4:8] == b"ftyp" and head[8:12] in _HEIF_BRANDS:
        return "heif"
    return None


def is_image(path: str) -> bool:
    return image_format(path) is not None


def _tesseract(path: str, languages: list[str]) -> tuple[str, float | None]:
    """Run Tesseract; return (text, average word confidence 0-100 or None)."""
    cmd = ["tesseract", path, "stdout", "-l", "+".join(languages), "tsv"]
    try:
        run = subprocess.run(cmd, capture_output=True, timeout=TESSERACT_TIMEOUT, check=False)
    except FileNotFoundError as exc:
        raise RuntimeError("Tesseract is not installed (the 'tesseract' command was not found).") from exc
    if run.returncode != 0:
        err = run.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(f"Tesseract failed: {err[-500:]}")

    text = io.StringIO()
    confidences = []
    last = None  # (block, paragraph, line) of the previous word
    rows = csv.DictReader(
        io.StringIO(run.stdout.decode("utf-8", "replace")), delimiter="\t", quoting=csv.QUOTE_NONE
    )
    for row in rows:
        word = (row.get("text") or "").strip()
        if row.get("level") != "5" or not word:
            continue
        where = (row["page_num"], row["block_num"], row["par_num"], row["line_num"])
        if last is not None:
            if where[:3] != last[:3]:
                text.write("\n\n")  # new block or paragraph
            elif where != last:
                text.write("\n")  # new line
            else:
                text.write(" ")
        text.write(word)
        last = where
        try:
            conf = float(row["conf"])
        except (TypeError, ValueError):
            continue
        if conf >= 0:
            confidences.append(conf)
    confidence = sum(confidences) / len(confidences) if confidences else None
    return text.getvalue().strip(), confidence


def _main_script(text: str) -> str | None:
    """The script of nearly all letters in `text` (e.g. "LATIN"), or None."""
    counts = Counter(
        unicodedata.name(ch, "").split(" ")[0] for ch in text if ch.isalpha()
    )
    total = sum(counts.values())
    if not total:
        return None
    script, n = counts.most_common(1)[0]
    return script if n / total >= ONE_SCRIPT_SHARE else None


def _tesseract_best(path: str) -> tuple[str, float | None]:
    """Run Tesseract with all languages, then again with one script if that helps."""
    languages = config.OCR_LANGUAGES
    text, confidence = _tesseract(path, languages)
    script = _main_script(text)
    narrow = [code for code in languages if SCRIPTS.get(code, script) == script]
    if script is None or not narrow or narrow == languages:
        return text, confidence
    text2, confidence2 = _tesseract(path, narrow)
    logger.info(
        "Tesseract: second run with %s only (%s): confidence %s -> %s.",
        "+".join(narrow), script.lower(), _fmt(confidence), _fmt(confidence2),
    )
    # A one-script run often scores a point lower even when it reads better,
    # so it wins unless it is clearly worse.
    if text2 and (confidence2 or 0) >= (confidence or 0) - SECOND_RUN_MARGIN:
        return text2, confidence2
    return text, confidence


def _fmt(confidence: float | None) -> str:
    return f"{confidence:.0f}" if confidence is not None else "n/a"


def _clean_vision_text(text: str) -> str:
    """Remove a code fence a model may put around its answer."""
    text = text.strip()
    fence = re.fullmatch(r"```[^\n]*\n(.*?)\n?```", text, flags=re.DOTALL)
    return (fence.group(1) if fence else text).strip()


def read_text(path: str) -> dict:
    """Read the text in an image file.

    Returns {"text", "engine" ("tesseract" or "vision"), "confidence"}.
    Raises UnsupportedMediaError for an image format Tesseract can't read.
    """
    fmt = image_format(path)
    if fmt == "heif":
        raise UnsupportedMediaError(
            "HEIC/AVIF photos are not supported. Please send the picture as JPEG or PNG."
        )
    text, confidence = _tesseract_best(path)
    logger.info("Tesseract: %d chars, confidence %s.", len(text), _fmt(confidence))
    result = {"text": text, "engine": "tesseract", "confidence": confidence}

    poor = not text or (confidence is not None and confidence < config.OCR_MIN_CONFIDENCE)
    if poor and ollama.vision_enabled():
        logger.info("Tesseract result is poor; asking vision model '%s'.", config.OCR_VISION_MODEL)
        try:
            vision_text = _clean_vision_text(ollama.read_image(path, VISION_PROMPT))
        except (ollama.OllamaUnavailable, OSError) as exc:
            logger.warning("Vision model failed (%s); keeping Tesseract's text.", exc)
        else:
            if vision_text:
                result = {"text": vision_text, "engine": "vision", "confidence": None}
    return result


def paragraphs(text: str) -> list[str]:
    """Split image text into paragraphs, joining the lines inside each one.

    Paragraphs are separated by empty lines. A line that ends in a hyphen is
    joined to the next one without a space (the hyphen is kept).
    """
    result = []
    for block in re.split(r"\n\s*\n", text or ""):
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        if not lines:
            continue
        joined = lines[0]
        for line in lines[1:]:
            joined += line if joined.endswith("-") else " " + line
        result.append(joined)
    return result
