"""Checking invoices against the signed contracts, rule by rule."""

import sqlite3
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from .anomalies import cite

VAT_RATE = Decimal("0.05")


@dataclass(frozen=True)
class Finding:
    rule: str
    severity: int
    vendor: str
    invoice: str
    issued: date
    detail: str
    amount_aed: float           # money at stake
    citations: tuple[str, ...]  # the invoice first, then the contract clause


def audit(db: sqlite3.Connection, start: date, end: date, vendor: str | None = None) -> tuple[int, list[Finding]]:
    """Return (number of invoices checked, findings) for invoices issued from start to end."""
    invoices = db.execute("""
        SELECT i.*, v.name AS vendor, f.path, c.id AS contract_id, c.reference, c.net_days AS agreed_days,
               c.net_days_page, c.price_cap_pct, c.price_cap_page, cf.path AS contract_path, c.document_id AS contract_doc
        FROM invoices i
        JOIN vendors v ON v.id = i.vendor_id
        JOIN v_files f ON f.document_id = i.document_id AND NOT f.is_duplicate
        LEFT JOIN contracts c ON c.vendor_id = i.vendor_id AND i.issued BETWEEN c.starts AND c.ends
        LEFT JOIN v_files cf ON cf.document_id = c.document_id AND NOT cf.is_duplicate
        WHERE i.issued BETWEEN ? AND ? AND (? IS NULL OR v.name = ?)
        ORDER BY i.issued""", (start.isoformat(), end.isoformat(), vendor, vendor)).fetchall()
    findings: list[Finding] = []
    for invoice in invoices:
        def report(rule: str, severity: int, detail: str, fils: float, *citations: str) -> None:
            findings.append(Finding(rule, severity, invoice["vendor"], invoice["invoice_number"],
                                    date.fromisoformat(invoice["issued"]), detail, round(fils / 100, 2), citations))

        if invoice["contract_id"] is None:
            report("no contract", 70, "no signed contract covers the invoice date", invoice["total_fils"],
                   cite(invoice["path"], 1))
        else:
            _check_terms(invoice, report)
            _check_prices(db, invoice, report)
        _check_vat(invoice, report)
        _check_copies(db, invoice, report)
    return len(invoices), sorted(findings, key=lambda f: (-f.severity, f.issued))


def _check_terms(invoice: sqlite3.Row, report) -> None:
    if invoice["net_days"] < invoice["agreed_days"]:
        report("payment terms", 75,
               f"invoice demands payment in {invoice['net_days']} days; the contract allows {invoice['agreed_days']} days",
               invoice["total_fils"], cite(invoice["path"], 1), cite(invoice["contract_path"], invoice["net_days_page"]))


def _check_prices(db: sqlite3.Connection, invoice: sqlite3.Row, report) -> None:
    lines = db.execute("""
        SELECT l.sku, l.description, l.unit_price_fils, SUM(l.quantity) AS quantity, l.page,
               GROUP_CONCAT(l.line_no) AS rows, p.unit_price_fils AS agreed, p.page AS price_page
        FROM line_items l LEFT JOIN contract_prices p ON p.sku = l.sku AND p.contract_id = ?
        WHERE l.invoice_id = ? GROUP BY l.sku, l.unit_price_fils, l.page ORDER BY l.page""",
        (invoice["contract_id"], invoice["id"])).fetchall()
    for sku in dict.fromkeys(line["sku"] for line in lines):
        same = [line for line in lines if line["sku"] == sku]
        places = [cite(invoice["path"], line["page"], sorted(map(int, line["rows"].split(",")))) for line in same]
        first, quantity = same[0], sum(line["quantity"] for line in same)
        if first["agreed"] is None:
            report("item not in contract", 50, f"{sku} ({first['description']}) has no agreed price",
                   first["unit_price_fils"] * quantity, *places)
            continue
        highest = max(line["unit_price_fils"] for line in same)
        allowed = first["agreed"] * (1 + invoice["price_cap_pct"] / 100)
        if highest > allowed:
            rise = (highest / first["agreed"] - 1) * 100
            extra = sum(max(0, line["unit_price_fils"] - allowed) * line["quantity"] for line in same)
            report("price above contract", min(100, round(50 + rise)),
                   f"{sku} billed at AED {highest / 100:,.2f}; contract price is AED {first['agreed'] / 100:,.2f} "
                   f"(+{rise:.1f}%, limit +{invoice['price_cap_pct']:g}%). Amount above the limit: "
                   f"AED {extra / 100:,.2f} for {quantity} units", extra, *places,
                   cite(invoice["contract_path"], first["price_page"]),
                   cite(invoice["contract_path"], invoice["price_cap_page"]))


def _check_vat(invoice: sqlite3.Row, report) -> None:
    expected = int((Decimal(invoice["subtotal_fils"]) * VAT_RATE).quantize(Decimal(1), ROUND_HALF_UP))
    if abs(invoice["vat_fils"] - expected) > 1:
        report("VAT", 60, f"VAT is AED {invoice['vat_fils'] / 100:,.2f}; 5% would be AED {expected / 100:,.2f}",
               abs(invoice["vat_fils"] - expected), cite(invoice["path"], invoice["total_page"]))


def _check_copies(db: sqlite3.Connection, invoice: sqlite3.Row, report) -> None:
    copies = db.execute("SELECT path FROM v_files WHERE document_id = ? AND is_duplicate", (invoice["document_id"],))
    clause = db.execute("SELECT page FROM pages WHERE document_id = ? AND text LIKE '%invoiced only once%'",
                        (invoice["contract_doc"],)).fetchone()
    for copy in copies:
        name = copy["path"].rsplit("/", 1)[-1]
        citations = [cite(copy["path"], invoice["total_page"]), cite(invoice["path"], invoice["total_page"])]
        if clause:
            citations.append(cite(invoice["contract_path"], clause["page"]))
        report("duplicate invoice", 95, f"'{name}' repeats {invoice['invoice_number']}, total AED "
               f"{invoice['total_fils'] / 100:,.2f}; it is payable only once", invoice["total_fils"], *citations)
