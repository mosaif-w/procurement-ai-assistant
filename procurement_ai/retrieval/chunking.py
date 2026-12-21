"""Splitting pages into small pieces for searching.

A piece never crosses a page, so its citation is always exact. A new piece starts
at each clause heading; long sections are cut into windows that overlap, so a
sentence at a cut is still whole in one of them.
"""

import re

MAX_WORDS = 130
OVERLAP_WORDS = 30
HEADING = re.compile(r"^(\d{1,2}\. [A-Z]|ANNEX [A-Z])")
FOOTER = re.compile(r"synthetic\s*training\s*document", re.IGNORECASE)


def split_sections(rows: list[str]) -> list[list[str]]:
    sections: list[list[str]] = [[]]
    for row in rows:
        if HEADING.match(row) and sections[-1]:
            sections.append([])
        sections[-1].append(row)
    return [section for section in sections if section]


def split_windows(rows: list[str], max_words: int = MAX_WORDS, overlap: int = OVERLAP_WORDS) -> list[list[str]]:
    """Cut between rows, repeating the last rows (about `overlap` words) in the next window."""
    windows, current = [], []
    for row in rows:
        if current and sum(len(r.split()) for r in current) + len(row.split()) > max_words:
            windows.append(current)
            kept: list[str] = []
            while sum(len(r.split()) for r in kept) < overlap and len(kept) < len(current) - 1:
                kept.insert(0, current[-1 - len(kept)])
            current = kept
        current = [*current, row]
    return [*windows, current] if current else windows


def chunk_page(text: str) -> list[str]:
    rows = [row for row in text.splitlines() if row.strip() and not FOOTER.search(row)]
    return ["\n".join(window) for section in split_sections(rows) for window in split_windows(section)]
