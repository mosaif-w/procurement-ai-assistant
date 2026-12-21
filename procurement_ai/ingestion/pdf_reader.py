"""Layout-aware PDF reading.

Every page becomes rows of positioned text. Digital pages use the PDF's own text;
pages that are only a picture go through OCR and are straightened first. Both
give the same Row objects, so the parsers do not care which one was used.
"""

import math
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from statistics import fmean, median

import numpy as np
import pymupdf

MIN_TEXT_CHARS = 20
OCR_DPI = 200


@dataclass(frozen=True)
class Word:
    text: str
    x0: float
    x1: float
    y: float  # vertical centre
    height: float


@dataclass(frozen=True)
class Row:
    words: tuple[Word, ...]

    @property
    def text(self) -> str:
        return " ".join(word.text for word in self.words)


@dataclass(frozen=True)
class Page:
    number: int  # starts at 1, as printed
    rows: tuple[Row, ...]
    used_ocr: bool
    confidence: float

    @property
    def text(self) -> str:
        return "\n".join(row.text for row in self.rows)


def group_rows(words: list[Word]) -> tuple[Row, ...]:
    """Words whose centres are at about the same height form one row, read left to right."""
    rows: list[list[Word]] = []
    for word in sorted(words, key=lambda w: w.y):
        if rows and word.y - fmean(w.y for w in rows[-1]) < 0.45 * min(word.height, rows[-1][0].height):
            rows[-1].append(word)
        else:
            rows.append([word])
    return tuple(Row(tuple(sorted(row, key=lambda w: w.x0))) for row in rows)


@lru_cache(maxsize=1)
def _ocr_engine():
    from rapidocr import RapidOCR  # slow to load, so only when a scan turns up

    return RapidOCR(params={"Global.log_level": "warning"})


def _ocr_words(page: pymupdf.Page, dpi: int) -> tuple[list[Word], float]:
    pixmap = page.get_pixmap(dpi=dpi)
    image = np.frombuffer(pixmap.samples, np.uint8).reshape(pixmap.height, pixmap.width, pixmap.n)
    result = _ocr_engine()(image[:, :, ::-1])
    if result.boxes is None or len(result.boxes) == 0:
        return [], 0.0
    boxes = np.asarray(result.boxes, dtype=float) * 72 / dpi

    # A crooked scan tilts every row. Measure the tilt on the widest boxes, then undo it.
    tops = boxes[:, 1] - boxes[:, 0]
    widest = np.argsort(tops[:, 0])[-15:]
    angle = -median(math.atan2(dy, dx) for dx, dy in tops[widest])
    rotation = np.array([[math.cos(angle), -math.sin(angle)], [math.sin(angle), math.cos(angle)]])
    boxes = boxes @ rotation.T

    words = [
        Word(text.strip(), box[:, 0].min(), box[:, 0].max(), box[:, 1].mean(), np.ptp(box[:, 1]))
        for box, text in zip(boxes, result.txts) if text.strip()
    ]
    return words, fmean(result.scores)


def read_pdf(path: Path, ocr_dpi: int = OCR_DPI) -> list[Page]:
    pages = []
    with pymupdf.open(path) as document:
        for number, page in enumerate(document, start=1):
            words = [Word(w[4], w[0], w[2], (w[1] + w[3]) / 2, w[3] - w[1]) for w in page.get_text("words")]
            used_ocr = sum(len(w.text) for w in words) < MIN_TEXT_CHARS
            confidence = 1.0
            if used_ocr:
                words, confidence = _ocr_words(page, ocr_dpi)
            pages.append(Page(number, group_rows(words), used_ocr, confidence))
    return pages
