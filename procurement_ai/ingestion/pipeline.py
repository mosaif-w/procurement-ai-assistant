"""Ingestion: make the database mirror the raw folder.

Safe to run again and again. A document is identified by the SHA-256 of its
content, so unchanged files are skipped, and a copy under another name is linked
to the existing document instead of being stored twice. Each document is saved in
one transaction: it is stored completely or not at all.

Run with: python -m procurement_ai.ingestion.pipeline
"""

import csv
import hashlib
import io
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path

from ..config import DB_PATH, RAW_DIR
from ..database import connect
from ..retrieval.index import build_index
from .contract_parser import ParsedContract, parse_contract
from .invoice_parser import ParsedInvoice, parse_invoice
from .pdf_reader import Page, read_pdf
from .values import parse_date, parse_net_days, parse_tax_number
from .vendor_matching import best_match

PARSER_VERSION = 3  # raise this after changing a parser, so that files are read again
RETRY_DPI = (300, 250, 150)
ORDER = {"contract": 0, "vendor_list": 1, "invoice": 2}  # contracts hold the official names


@dataclass
class Summary:
    added: int = 0
    unchanged: int = 0
    duplicate_files: int = 0
    removed_documents: int = 0
    scanned: int = 0
    chunks_added: int = 0
    failed: dict[str, str] = field(default_factory=dict)


@dataclass
class Document:
    path: str
    sha256: str
    kind: str
    pages: list[Page]
    content: bytes
    full_path: Path


def _classify(path: Path, pages: list[Page]) -> str:
    """Decide from the content, not from the folder or file name."""
    if path.suffix.lower() == ".csv":
        return "vendor_list"
    first_page = pages[0].text.upper().replace(" ", "") if pages else ""
    if "TAXINVOICE" in first_page:
        return "invoice"
    if "SUPPLYAGREEMENT" in first_page:
        return "contract"
    raise ValueError("not an invoice, contract or vendor list")


def _resolve_vendor(db: sqlite3.Connection, name: str, tax_number: str | None, category: str | None) -> int:
    """Match on tax number first, then on name. Create the vendor if nothing fits."""
    name = " ".join(name.split())
    if tax_number:
        row = db.execute("SELECT id FROM vendors WHERE tax_number = ?", (tax_number,)).fetchone()
        if row:
            return row["id"]
    candidates: dict[int, list[str]] = {}
    # A vendor that has a different tax number is a different company, however similar the name.
    for row in db.execute(
        "SELECT id, name FROM vendors WHERE ?1 IS NULL OR tax_number IS NULL "
        "UNION SELECT v.id, a.alias FROM vendors v JOIN vendor_aliases a ON a.vendor_id = v.id "
        "WHERE ?1 IS NULL OR v.tax_number IS NULL", (tax_number,)):
        candidates.setdefault(row["id"], []).append(row["name"])
    vendor_id = best_match(name, candidates)
    if vendor_id is None:
        return db.execute("INSERT INTO vendors (name, tax_number, category) VALUES (?, ?, ?)",
                          (name, tax_number, category)).lastrowid
    db.execute("UPDATE vendors SET tax_number = COALESCE(tax_number, ?), category = COALESCE(category, ?) "
               "WHERE id = ?", (tax_number, category, vendor_id))
    return vendor_id


def _save_contract(db: sqlite3.Connection, document_id: int, contract: ParsedContract) -> None:
    vendor_id = _resolve_vendor(db, contract.vendor_name, contract.tax_number, contract.category)
    contract_id = db.execute(
        "INSERT INTO contracts (document_id, vendor_id, reference, starts, ends, net_days, net_days_page, "
        "price_cap_pct, price_cap_page, delivery_days, late_credit_pct, delivery_page) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (document_id, vendor_id, contract.reference, contract.starts.isoformat(), contract.ends.isoformat(),
         contract.net_days, contract.net_days_page, contract.price_cap_pct, contract.price_cap_page,
         contract.delivery_days, contract.late_credit_pct, contract.delivery_page)).lastrowid
    db.executemany("INSERT INTO contract_prices VALUES (?, ?, ?, ?, ?)",
                   [(contract_id, p.sku, p.description, p.unit_price_fils, p.page) for p in contract.prices])


def _save_vendor_list(db: sqlite3.Connection, document_id: int, content: bytes) -> None:
    rows = list(csv.DictReader(io.StringIO(content.decode("utf-8-sig"))))
    for number, row in enumerate(rows, start=2):  # row 1 is the heading, as in Excel
        tax_number, category = parse_tax_number(row["tax_number"]), row["category"] or None
        vendor_id = _resolve_vendor(db, row["vendor_name"], tax_number, category)
        created = parse_date(row["created_date"]).isoformat() if row["created_date"] else None
        db.execute("INSERT INTO vendor_aliases (document_id, row, vendor_id, alias, created_date, net_days, tax_number, category) "
                   "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                   (document_id, number, vendor_id, row["vendor_name"].strip(), created,
                    parse_net_days(row["payment_terms"]), tax_number, category))


def _save_invoice(db: sqlite3.Connection, document_id: int, invoice: ParsedInvoice) -> None:
    vendor_id = _resolve_vendor(db, invoice.vendor_name, invoice.tax_number, invoice.category)
    issues = list(invoice.issues)
    exists = db.execute("SELECT 1 FROM invoices WHERE vendor_id = ? AND invoice_number = ?",
                        (vendor_id, invoice.number)).fetchone()
    if exists:
        # Same number but different content, e.g. a re-scan. Keep the file, do not count the money twice.
        issues.append(f"invoice number {invoice.number} was already billed in another file")
    else:
        invoice_id = db.execute(
            "INSERT INTO invoices (document_id, vendor_id, invoice_number, vendor_as_printed, issued, due, "
            "net_days, subtotal_fils, vat_fils, total_fils, total_page) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (document_id, vendor_id, invoice.number, invoice.vendor_name, invoice.issued.isoformat(),
             invoice.due.isoformat(), invoice.net_days, invoice.subtotal_fils, invoice.vat_fils,
             invoice.total_fils, invoice.total_page)).lastrowid
        db.executemany(
            "INSERT INTO line_items VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [(invoice_id, l.line_no, l.sku, l.description, l.site, l.quantity, l.unit_price_fils,
              l.amount_fils, l.page) for l in invoice.lines])
    db.executemany("INSERT INTO document_issues VALUES (?, ?)", [(document_id, issue) for issue in issues])


def _read_invoice(document: Document, known_skus: set[str]) -> ParsedInvoice:
    """Parse an invoice. If a scan does not add up, read it again at other resolutions.

    The sums printed on the invoice are the judge: a new reading replaces the old
    one only when it has fewer problems. What is left over is stored as an issue.
    """
    best = parse_invoice(document.pages, known_skus)
    if not any(page.used_ocr for page in document.pages):
        return best
    for dpi in RETRY_DPI:
        if not best.issues:
            break
        try:
            pages = read_pdf(document.full_path, ocr_dpi=dpi)
            retry = parse_invoice(pages, known_skus)
        except ValueError:
            continue  # this reading was worse
        if len(retry.issues) < len(best.issues):
            best, document.pages = retry, pages
    return best


def _save(db: sqlite3.Connection, document: Document) -> None:
    invoice = None
    if document.kind == "invoice":
        known_skus = {row["sku"] for row in db.execute("SELECT DISTINCT sku FROM contract_prices")}
        invoice = _read_invoice(document, known_skus)  # may replace document.pages
    ocr_pages = [page for page in document.pages if page.used_ocr]
    document_id = db.execute(
        "INSERT INTO documents (sha256, kind, page_count, used_ocr, ocr_confidence, parser_version) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (document.sha256, document.kind, max(len(document.pages), 1), bool(ocr_pages),
         min((page.confidence for page in ocr_pages), default=1.0), PARSER_VERSION)).lastrowid
    db.executemany("INSERT INTO pages VALUES (?, ?, ?)",
                   [(document_id, page.number, page.text) for page in document.pages])
    if document.kind == "contract":
        _save_contract(db, document_id, parse_contract(document.pages))
    elif document.kind == "vendor_list":
        _save_vendor_list(db, document_id, document.content)
    else:
        _save_invoice(db, document_id, invoice)


def ingest(raw_dir: Path = RAW_DIR, db_path: Path = DB_PATH) -> Summary:
    paths = sorted(p for p in raw_dir.rglob("*") if p.suffix.lower() in (".pdf", ".csv"))
    if not paths:
        raise FileNotFoundError(f"no PDF or CSV files in {raw_dir}")  # never empty the database by mistake
    summary = Summary()
    contents = {p.relative_to(raw_dir).as_posix(): p.read_bytes() for p in paths}
    hashes = {path: hashlib.sha256(content).hexdigest() for path, content in contents.items()}

    db = connect(db_path)
    try:
        # Forget documents that are gone, changed, or were read by an older parser.
        with db:
            stored = db.execute("SELECT id, sha256, parser_version FROM documents").fetchall()
            current = set(hashes.values())
            stale = [(r["id"],) for r in stored
                     if r["sha256"] not in current or r["parser_version"] != PARSER_VERSION]
            db.executemany("DELETE FROM documents WHERE id = ?", stale)
            summary.removed_documents = len(stale)
        known = {r["sha256"] for r in db.execute("SELECT sha256 FROM documents")}

        new: dict[str, Document] = {}
        for path, sha256 in hashes.items():
            if sha256 in known or sha256 in new:
                continue
            try:
                full_path = raw_dir / path
                pages = read_pdf(full_path) if full_path.suffix.lower() == ".pdf" else []
                new[sha256] = Document(path, sha256, _classify(full_path, pages), pages, contents[path], full_path)
            except Exception as error:  # one bad file must not stop the rest
                summary.failed[path] = str(error)

        for document in sorted(new.values(), key=lambda d: (ORDER[d.kind], d.path)):
            try:
                with db:
                    _save(db, document)
                known.add(document.sha256)
                summary.added += 1
                summary.scanned += any(page.used_ocr for page in document.pages)
            except Exception as error:
                summary.failed[document.path] = str(error)
        summary.unchanged = len({h for h in hashes.values() if h in known}) - summary.added

        with db:
            db.execute("DELETE FROM files")
            db.executemany(
                "INSERT INTO files SELECT ?, id FROM documents WHERE sha256 = ?",
                [(path, sha256) for path, sha256 in hashes.items()])
            db.execute("DELETE FROM vendors WHERE id NOT IN (SELECT vendor_id FROM invoices UNION "
                       "SELECT vendor_id FROM contracts UNION SELECT vendor_id FROM vendor_aliases)")
        summary.chunks_added = build_index(db)
        summary.duplicate_files = db.execute("SELECT COUNT(*) FROM v_files WHERE is_duplicate").fetchone()[0]
    finally:
        db.close()
    return summary


def main() -> None:
    start = time.perf_counter()
    summary = ingest()
    print(f"Added {summary.added} documents ({summary.scanned} read by OCR), {summary.unchanged} unchanged, "
          f"{summary.removed_documents} removed, {summary.duplicate_files} duplicate files, "
          f"{summary.chunks_added} search chunks added, {len(summary.failed)} failed, in {time.perf_counter() - start:.1f}s")
    for path, reason in summary.failed.items():
        print(f"  FAILED {path}: {reason}")


if __name__ == "__main__":
    main()
