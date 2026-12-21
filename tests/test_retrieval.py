"""Splitting, tokenising and merging need no models. The last tests use the real index."""

import pytest

from procurement_ai.config import DB_PATH, MODELS_DIR
from procurement_ai.database import connect
from procurement_ai.retrieval.chunking import chunk_page, split_windows
from procurement_ai.retrieval.search import HybridSearch, find_identifiers, tokenize


def test_each_clause_becomes_its_own_chunk():
    chunks = chunk_page("AGREEMENT\n1. Term\nOne year.\n2. Payment\nNet 30.\nx - synthetic training document Page 1")
    assert chunks == ["AGREEMENT", "1. Term\nOne year.", "2. Payment\nNet 30."]


def test_windows_overlap_and_lose_nothing():
    rows = [f"row {n} has exactly six words" for n in range(50)]
    windows = split_windows(rows, max_words=60, overlap=12)
    assert all(sum(len(r.split()) for r in w) <= 60 for w in windows)
    assert all(a[-2:] == b[:2] for a, b in zip(windows, windows[1:]))
    assert list(dict.fromkeys(r for w in windows for r in w)) == rows


def test_one_very_long_row_does_not_hang():
    assert len(split_windows(["word " * 500, "end"], max_words=60, overlap=12)) == 2


def test_codes_stay_whole():
    assert tokenize("INV-FCO-0017") == ["inv-fco-0017", "inv", "fco", "0017"]
    assert find_identifiers("compare inv-acm-0016 with it-ton-26a day-to-day") == ["INV-ACM-0016", "IT-TON-26A"]


def test_fusion_prefers_agreement():
    assert HybridSearch.fuse([1, 2, 3], [4, 2, 5])[0] == 2


@pytest.fixture(scope="module")
def engine():
    if not (DB_PATH.exists() and MODELS_DIR.exists()):
        pytest.skip("run the ingestion first")
    db = connect(DB_PATH)
    yield HybridSearch(db)
    db.close()


def test_citation_points_to_the_right_page(engine):
    assert engine.search("notice period to end the agreement with Blue Dune")[0].citation == "[CON-BDC-2025.pdf | Page 2]"


@pytest.mark.parametrize("query", ["total on invoice INV-ACM-9999", "parental leave policy", "", "   "])
def test_finds_nothing_rather_than_guessing(engine, query):
    assert engine.search(query) == []


def test_filters(engine):
    assert {h.file.split("/")[0] for h in engine.search("payment terms", kind="contract")} == {"contracts"}


def test_blank_vendor_details_are_not_filled_in_from_a_sister_row():
    """Row 11 has no tax number. It was once indexed with the number of row 10, which made a false citation."""
    from procurement_ai.config import DB_PATH, RAW_DIR
    from procurement_ai.database import connect_read_only

    raw = (RAW_DIR / "vendors" / "vendor_master.csv").read_text(encoding="utf-8-sig").splitlines()
    db = connect_read_only(DB_PATH)
    for row in db.execute("SELECT place_no, text FROM chunks WHERE place = 'Row'"):
        written = "1000000000000" in raw[row["place_no"] - 1]
        assert ("Tax number not given" in row["text"]) is not written, raw[row["place_no"] - 1]
