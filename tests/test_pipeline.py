"""Read the whole data set into a temporary database and compare it with the answer key."""

import json
import shutil
import sqlite3
from decimal import Decimal

import pytest

from procurement_ai.analytics.anomalies import find_anomalies
from procurement_ai.analytics.forecast import forecast, what_if
from procurement_ai.config import RAW_DIR, ROOT
from procurement_ai.database import connect
from procurement_ai.ingestion.pipeline import ingest

KEY = json.loads((ROOT / "tests" / "golden" / "answer_key.json").read_text(encoding="utf-8"))
TABLES = ("documents", "files", "pages", "vendors", "vendor_aliases", "contracts", "contract_prices",
          "invoices", "line_items", "document_issues")


def fils(text):
    return int(Decimal(text) * 100)


def snapshot(path):
    db = connect(path)
    rows = {t: [tuple(r) for r in db.execute(f"SELECT * FROM {t} ORDER BY 1, 2")] for t in TABLES}
    db.close()
    return rows


@pytest.fixture(scope="module")
def db_path(tmp_path_factory):
    path = tmp_path_factory.mktemp("db") / "test.db"
    assert ingest(RAW_DIR, path).failed == {}
    return path


@pytest.fixture
def db(db_path):
    connection = connect(db_path)
    yield connection
    connection.close()


def test_every_invoice_matches_the_answer_key(db):
    stored = {r["invoice_number"]: r for r in db.execute(
        "SELECT i.*, v.name AS vendor FROM invoices i JOIN vendors v ON v.id = i.vendor_id")}
    assert len(stored) == len(KEY["invoices"])
    for expected in KEY["invoices"]:
        row = stored[expected["invoice"]]
        assert (row["vendor"], row["issued"], row["net_days"], row["subtotal_fils"], row["vat_fils"],
                row["total_fils"]) == (expected["vendor"], expected["date"], expected["net_days"],
                                       fils(expected["subtotal"]), fils(expected["vat"]), fils(expected["total"]))


def test_every_line_item_matches_the_answer_key(db):
    for expected in KEY["invoices"]:
        rows = db.execute("SELECT l.* FROM line_items l JOIN invoices i ON i.id = l.invoice_id "
                          "WHERE i.invoice_number = ? ORDER BY line_no", (expected["invoice"],)).fetchall()
        assert [(r["sku"], r["site"], r["quantity"], r["unit_price_fils"], r["amount_fils"]) for r in rows] == [
            (l["sku"], l["site"], l["qty"], fils(l["unit_price"]), fils(l["amount"])) for l in expected["lines"]
        ], expected["invoice"]


def test_scans_went_through_ocr_and_add_up(db):
    used = [r["path"].split("/")[-1] for r in db.execute(
        "SELECT f.path FROM files f JOIN documents d ON d.id = f.document_id WHERE d.used_ocr ORDER BY f.path")]
    assert used == KEY["scanned_files"]
    assert db.execute("SELECT COUNT(*) FROM document_issues").fetchone()[0] == 0


def test_duplicate_files_are_found_but_stored_once(db):
    found = {r["path"].split("/")[-1] for r in db.execute("SELECT path FROM v_files WHERE is_duplicate")}
    assert found == {d["file"] for d in KEY["duplicate_files"]}


def test_all_spellings_lead_to_six_suppliers(db):
    assert db.execute("SELECT COUNT(*) FROM vendors").fetchone()[0] == 6
    aliases = {r["alias"]: r["name"] for r in db.execute(
        "SELECT a.alias, v.name FROM vendor_aliases a JOIN vendors v ON v.id = a.vendor_id")}
    assert aliases == KEY["vendor_aliases"]


def test_links_between_tables_are_enforced(db):
    assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("INSERT INTO line_items VALUES (999999, 1, 'X', 'X', NULL, 1, 1, 1, 1)")


def test_second_run_changes_nothing(db_path):
    before = snapshot(db_path)
    summary = ingest(RAW_DIR, db_path)
    assert (summary.added, summary.removed_documents) == (0, 0)
    assert snapshot(db_path) == before


def test_bad_changed_and_removed_files(tmp_path):
    raw, path = tmp_path / "raw", tmp_path / "test.db"
    raw.mkdir()
    for name in ("INV-ACM-0001.pdf", "INV-ACM-0002.pdf"):
        shutil.copy(RAW_DIR / "invoices" / name, raw)
    (raw / "broken.pdf").write_bytes(b"this is not a PDF")
    summary = ingest(raw, path)
    assert summary.added == 2 and list(summary.failed) == ["broken.pdf"]

    (raw / "INV-ACM-0002.pdf").unlink()
    assert ingest(raw, path).removed_documents == 1
    assert len(snapshot(path)["invoices"]) == 1

    (raw / "INV-ACM-0001.pdf").unlink()
    (raw / "broken.pdf").unlink()
    with pytest.raises(FileNotFoundError):  # an empty folder must not wipe the database
        ingest(raw, path)
    assert len(snapshot(path)["invoices"]) == 1


def test_anomalies_match_the_answer_key_exactly(db):
    found = find_anomalies(db)
    by_kind = lambda kind: [a for a in found if a.kind == kind]
    assert {(a.invoices[0], a.sku) for a in by_kind("price spike")} == {
        (s["invoice"], s["sku"]) for s in KEY["price_spikes"]}
    assert {a.citations[0].split(" | ")[0].strip("[") for a in by_kind("duplicate billing")} == {
        d["file"] for d in KEY["duplicate_files"]}
    assert [set(a.invoices) for a in by_kind("order burst")] == [set(b["invoices"]) for b in KEY["order_bursts"]]


def test_forecast_and_what_if_agree_with_each_other(db):
    report = forecast(db)
    assert sum(c.spend_aed.expected for c in report.categories) == pytest.approx(report.total_aed.expected)
    assert report.total_aed.low < report.total_aed.expected < report.total_aed.high
    top = report.main_driver
    change = what_if(db, report, category=top.category, price_change_pct=10)
    assert change.difference_aed == pytest.approx(top.spend_aed.expected * 0.10)
    assert what_if(db, report).difference_aed == 0
    with pytest.raises(ValueError):
        what_if(db, report, sku="NO-SUCH-1", price_change_pct=10)
