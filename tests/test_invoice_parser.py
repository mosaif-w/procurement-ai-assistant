"""Invoice reading, on small hand-made pages."""

from procurement_ai.ingestion.invoice_parser import parse_invoice
from procurement_ai.ingestion.pdf_reader import Page, Word, group_rows

HEADER = [(10, "#"), (30, "SKU"), (100, "Description"), (300, "Qty"), (350, "Unit Price"), (430, "Amount")]


def make_page(number, rows):
    """rows: list of rows; each row is a list of (x, text). One character is 5 units wide."""
    words = [Word(text, x, x + 5 * len(text), 20.0 * y, 10) for y, row in enumerate(rows) for x, text in row]
    return Page(number, group_rows(words), False, 1.0)


def table_row(no, sku, name, qty, price, amount):
    """Numbers are right-aligned under their headings, as on a real invoice."""
    return [(10, no), (30, sku), (100, name),
            *((edge - 5 * len(t), t) for edge, t in ((315, qty), (400, price), (460, amount)))]


def make_invoice(amount="20.00"):
    first = make_page(1, [
        [(10, "Orion Trading LLC")],
        [(10, "Invoice No: INV-ORI-0001"), (300, "Invoice Date: 2026-01-01")],
        [(10, "Supplier TRN: 100000000000099"), (300, "Due Date: 2026-01-31")],
        [(10, "Category: Tools"), (300, "Currency: AED")],
        [(300, "Payment Terms: Net 30 days")],
        HEADER, [(10, "Delivery site: Depot")],
        table_row("1", "TL-HAM-01", "Hammer 500 mm", "2", "10.00", amount),
        [(10, "Delivery site: Shop")],
    ])
    second = make_page(2, [
        HEADER, table_row("2", "TL-SAW-01", "Saw", "1,000", "3.00", "3,000.00"),
        [(300, "Subtotal (AED)"), (430, "3,020.00")],
        [(300, "VAT 5% (AED)"), (430, "151.00")],
        [(300, "Total Due (AED)"), (430, "3,171.00")],
    ])
    return [first, second]


def test_nested_lines_across_pages():
    invoice = parse_invoice(make_invoice())
    assert [(l.sku, l.site, l.quantity, l.amount_fils, l.page) for l in invoice.lines] == [
        ("TL-HAM-01", "Depot", 2, 2000, 1),
        ("TL-SAW-01", "Shop", 1000, 300000, 2),  # the site heading was on the page before
    ]
    assert invoice.lines[0].description == "Hammer 500 mm"
    assert (invoice.total_fils, invoice.total_page, invoice.issues) == (317100, 2, [])


def test_wrong_sum_is_reported():
    assert len(parse_invoice(make_invoice(amount="21.00")).issues) == 2


def test_small_ocr_slip_in_sku_is_repaired():
    invoice = parse_invoice(make_invoice(), known_skus={"TL-HAM-O1", "TL-SAW-01"})
    assert invoice.lines[0].sku == "TL-HAM-O1"
