"""Reading an invoice: header fields, nested line items and totals."""

import re
from dataclasses import dataclass, field
from datetime import date
from difflib import get_close_matches

from .pdf_reader import Page, Row
from .values import parse_date, parse_fils, parse_tax_number

SKU = re.compile(r"[A-Z]{2}-[A-Z0-9]+-[A-Z0-9]+")


@dataclass
class ParsedLine:
    line_no: int
    sku: str
    description: str
    site: str | None
    quantity: int
    unit_price_fils: int
    amount_fils: int
    page: int


@dataclass
class ParsedInvoice:
    number: str
    vendor_name: str
    tax_number: str | None
    category: str | None
    issued: date
    due: date
    net_days: int
    subtotal_fils: int
    vat_fils: int
    total_fils: int
    total_page: int
    lines: list[ParsedLine]
    issues: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Columns:
    """Column positions, taken from the table's own header row."""

    sku_left: float
    description_left: float
    right_edges: tuple[float, float, float]  # quantity, unit price, amount

    @classmethod
    def from_header(cls, row: Row) -> "Columns | None":
        found = {}
        for word in row.words:
            for name in ("SKU", "Description", "Qty", "Price", "Amount"):
                if word.text.endswith(name):
                    found[name] = word
        if len(found) < 5:
            return None
        return cls(found["SKU"].x0, found["Description"].x0,
                   (found["Qty"].x1, found["Price"].x1, found["Amount"].x1))

    def split(self, row: Row) -> tuple[str, str, list[str]]:
        """Return (number and SKU, description, [quantity, price, amount])."""
        left, description, numbers = [], [], ["", "", ""]
        for word in row.words:
            nearest = min(range(3), key=lambda i: abs(word.x1 - self.right_edges[i]))
            if word.x0 < self.description_left - 5:
                left.append(word.text)
            elif abs(word.x1 - self.right_edges[nearest]) < 8 and re.fullmatch(r"[\d,. ]+", word.text):
                numbers[nearest] += word.text
            else:
                description.append(word.text)
        return " ".join(left), " ".join(description), numbers


def _find(pattern: str, text: str, what: str) -> str:
    match = re.search(pattern, text, re.IGNORECASE)
    if not match:
        raise ValueError(f"{what} not found")
    return match.group(1).strip()


def _clean_sku(sku: str, known_skus: set[str], issues: list[str]) -> str:
    """OCR can confuse letters such as O and 0, so compare with SKUs already known from contracts."""
    if not known_skus or sku in known_skus:
        return sku
    close = get_close_matches(sku, known_skus, n=2, cutoff=0.85)
    if len(close) == 1:
        return close[0]
    issues.append(f"unknown SKU {sku}")
    return sku


def _parse_lines(pages: list[Page], known_skus: set[str], issues: list[str]) -> list[ParsedLine]:
    lines, columns, site = [], None, None
    for page in pages:
        for row in page.rows:
            columns = Columns.from_header(row) or columns
            site_match = re.match(r"Delivery\s*site:\s*(.+)", row.text)
            if site_match:
                site = site_match.group(1).strip()  # carries over to the next page
                continue
            if columns is None:
                continue
            left, description, (quantity, price, amount) = columns.split(row)
            sku = SKU.search(left.replace(" ", "") if "-" in left else "")
            if not (sku and quantity and price and amount):
                continue
            line_no = len(lines) + 1
            lines.append(ParsedLine(
                line_no, _clean_sku(sku.group(), known_skus, issues), description, site,
                int(re.sub(r"\D", "", quantity)), parse_fils(price), parse_fils(amount), page.number,
            ))
    return lines


def _check_sums(invoice: ParsedInvoice) -> None:
    """An invoice that does not add up was misread or is wrong. Either way a person should look."""
    for line in invoice.lines:
        if line.quantity * line.unit_price_fils != line.amount_fils:
            invoice.issues.append(f"line {line.line_no}: quantity x price does not equal amount")
    if sum(line.amount_fils for line in invoice.lines) != invoice.subtotal_fils:
        invoice.issues.append("line amounts do not add up to the subtotal")
    if invoice.subtotal_fils + invoice.vat_fils != invoice.total_fils:
        invoice.issues.append("subtotal plus VAT does not equal the total")
    if (invoice.due - invoice.issued).days != invoice.net_days:
        invoice.issues.append("due date does not match the payment terms")


def parse_invoice(pages: list[Page], known_skus: set[str] = frozenset()) -> ParsedInvoice:
    header = pages[0].text
    text = "\n".join(page.text for page in pages)
    issues: list[str] = []
    total = r"Total\s*Due\s*\(AED\)\s*([\d,. ]+)"
    category = re.search(r"Category:\s*(.+?)\s*Currency:", header)
    invoice = ParsedInvoice(
        number=_find(r"Invoice\s*No:\s*(INV-[A-Z]+-\d+)", header, "invoice number"),
        vendor_name=pages[0].rows[0].text,
        tax_number=parse_tax_number(_find(r"TRN:\s*(\d+)", header, "tax number")),
        category=category.group(1) if category else None,
        issued=parse_date(_find(r"Invoice\s*Date:\s*(.+)", header, "invoice date")),
        due=parse_date(_find(r"Due\s*Date:\s*(.+)", header, "due date")),
        net_days=int(_find(r"Terms:\s*Net\s*(\d+)", header, "payment terms")),
        subtotal_fils=parse_fils(_find(r"Subtotal\s*\(AED\)\s*([\d,. ]+)", text, "subtotal")),
        vat_fils=parse_fils(_find(r"VAT\s*5%\s*\(AED\)\s*([\d,. ]+)", text, "VAT")),
        total_fils=parse_fils(_find(total, text, "total")),
        total_page=next(p.number for p in pages if re.search(total, p.text, re.IGNORECASE)),
        lines=_parse_lines(pages, known_skus, issues),
        issues=issues,
    )
    _check_sums(invoice)
    return invoice
