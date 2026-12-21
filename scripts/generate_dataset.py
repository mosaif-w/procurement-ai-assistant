"""Step 2: create a made-up company's procurement paperwork, with planted mistakes.

Documents go to data/raw. The answer key goes to tests/golden, which the
ingestion pipeline never reads; only the tests and evaluate.py use it.

The same --as-of date and seed always produce the same files.
"""

import argparse
import csv
import io
import json
import random
import shutil
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

import numpy as np
import pymupdf
from PIL import Image, ImageFilter
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import (
    PageBreak,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

ROOT = Path(__file__).resolve().parents[1]
RAW = ROOT / "data" / "raw"
GOLDEN = ROOT / "tests" / "golden"

BUYER = "Example Retail Group LLC"
VAT_RATE = Decimal("0.05")
CENT = Decimal("0.01")
ORDER_INTERVAL_DAYS = 14
ORDERS_PER_VENDOR = 25
SITES = ["Central Warehouse", "Branch A", "Branch B", "Branch C", "Head Office"]
STYLES = getSampleStyleSheet()


@dataclass(frozen=True)
class Item:
    sku: str
    name: str
    contract_price: Decimal
    base_qty: int


@dataclass(frozen=True)
class Vendor:
    code: str
    name: str
    aliases: tuple[str, ...]  # other spellings, used in the CSV and on invoices
    category: str
    tax_number: str
    net_days: int
    price_cap_pct: int
    delivery_days: int
    late_credit_pct: Decimal
    date_format: str
    monthly_growth: float
    items: tuple[Item, ...]


@dataclass
class Line:
    item: Item
    site: str
    qty: int
    unit_price: Decimal

    @property
    def amount(self) -> Decimal:
        return (self.unit_price * self.qty).quantize(CENT, ROUND_HALF_UP)


@dataclass
class Invoice:
    number: str
    vendor: Vendor
    vendor_name: str
    issued: date
    net_days: int
    consolidated: bool
    lines: list[Line] = field(default_factory=list)
    scanned: bool = False

    @property
    def filename(self) -> str:
        return f"{self.number}.pdf"

    @property
    def subtotal(self) -> Decimal:
        return sum((line.amount for line in self.lines), Decimal("0"))

    @property
    def vat(self) -> Decimal:
        return (self.subtotal * VAT_RATE).quantize(CENT, ROUND_HALF_UP)

    @property
    def total(self) -> Decimal:
        return self.subtotal + self.vat


def _item(sku: str, name: str, price: str, qty: int) -> Item:
    return Item(sku, name, Decimal(price), qty)


# Suppliers, quantities and prices are invented. Products are real, everyday
# items so that their prices can be compared with live web prices later.
VENDORS = (
    Vendor("ACM", "Acme Corporation Ltd", ("Acme Corp.", "ACME Corporation Ltd", "Acme Corp Limited"),
           "IT Equipment", "100000000000011", 30, 5, 7, Decimal("2.0"), "%Y-%m-%d", 0.015, (
               _item("IT-MOU-185", "Logitech M185 Wireless Mouse", "45.00", 40),
               _item("IT-KEY-120", "Logitech K120 USB Keyboard", "48.00", 35),
               _item("IT-MON-P24", "Dell P2425H 24-inch Monitor", "720.00", 10),
               _item("IT-TON-26A", "HP 26A Black Toner Cartridge CF226A", "465.00", 12))),
    Vendor("FCO", "Falcon Crest Office Supplies LLC", ("Falcon Crest Office Supplies", "FALCON CREST OFFICE SUPPLIES L.L.C.", "Falcon Crest Off. Supp."),
           "Office Supplies", "100000000000022", 45, 4, 5, Decimal("1.5"), "%d/%m/%Y", 0.01, (
               _item("OF-PAP-A4", "Double A A4 Copy Paper 80gsm (500 sheets)", "17.50", 320),
               _item("OF-PEN-BIC", "BIC Cristal Ballpoint Pen Blue (box of 50)", "38.00", 45),
               _item("OF-STP-B8", "Post-it Notes 76x76mm Yellow (12 pads)", "42.00", 40),
               _item("OF-FIL-LAF", "Lever Arch File A4 75mm", "9.50", 150))),
    Vendor("BDC", "Blue Dune Cleaning Products LLC", ("Blue Dune Cleaning", "BLUE DUNE CLEANING PRODUCTS", "Blue-Dune Cleaning Products L.L.C"),
           "Cleaning", "100000000000033", 30, 6, 4, Decimal("1.0"), "%d %b %Y", 0.005, (
               _item("CL-DET-4L", "Dettol Antiseptic Disinfectant 4L", "92.00", 60),
               _item("CL-TIS-FAC", "Kleenex Facial Tissue (box of 100)", "6.25", 400),
               _item("CL-BAG-120", "Heavy Duty Bin Bags 120L (pack of 20)", "14.00", 220),
               _item("CL-FLO-5L", "Multi-Surface Floor Cleaner 5L", "31.00", 90))),
    Vendor("ZFT", "Zentrix Furniture Trading LLC", ("Zentrix Furniture", "ZENTRIX FURNITURE TRADING", "Zentrix Furn. Trdg LLC"),
           "Furniture", "100000000000044", 60, 5, 21, Decimal("3.0"), "%d-%b-%Y", 0.0, (
               _item("FU-CHR-MSH", "Ergonomic Mesh Office Chair", "385.00", 14),
               _item("FU-DSK-140", "Office Desk 140x70cm", "540.00", 8),
               _item("FU-CAB-3DR", "Steel Filing Cabinet 3-Drawer", "430.00", 7),
               _item("FU-SHF-5T", "Steel Storage Shelf 5-Tier", "265.00", 12))),
    Vendor("PLP", "Palmline Packaging Industries", ("Palmline Packaging", "PALMLINE PACKAGING IND.", "Palm Line Packaging Industries"),
           "Packaging", "100000000000055", 30, 8, 6, Decimal("2.5"), "%Y-%m-%d", 0.02, (
               _item("PK-BOX-M", "Corrugated Carton Box 40x30x30cm", "3.40", 1500),
               _item("PK-TAP-48", "Clear Packing Tape 48mm x 100m", "4.20", 700),
               _item("PK-WRP-500", "Pallet Stretch Film 500mm", "24.00", 160),
               _item("PK-BUB-100", "Bubble Wrap Roll 1m x 100m", "78.00", 45))),
    Vendor("SHP", "Safe Harbour PPE Trading LLC", ("Safe Harbour PPE", "SAFEHARBOUR PPE TRADING LLC", "Safe Harbor PPE Trading"),
           "Safety Equipment", "100000000000066", 45, 5, 10, Decimal("1.5"), "%d/%m/%Y", 0.008, (
               _item("SF-N95-8210", "3M 8210 N95 Respirator (box of 20)", "88.00", 50),
               _item("SF-GLV-NIT", "Nitrile Disposable Gloves (box of 100)", "19.50", 260),
               _item("SF-VST-HV", "High Visibility Safety Vest Class 2", "16.00", 120),
               _item("SF-HLM-01", "Industrial Safety Helmet", "34.00", 60))),
)


# --------------------------------------------------------------------------
# Deciding what was ordered
# --------------------------------------------------------------------------

def build_lines(vendor: Vendor, order_no: int, scale: float, consolidated: bool,
                rng: random.Random) -> list[Line]:
    """One order: quantities grow slowly, prices stay close to the contract."""
    growth = (1 + vendor.monthly_growth) ** (order_no * ORDER_INTERVAL_DAYS / 30)
    sites = SITES if consolidated else [SITES[0]]
    quantities = {
        item.sku: max(len(sites), round(item.base_qty * growth * scale * rng.uniform(0.88, 1.12)))
        for item in vendor.items
    }
    prices = {
        item.sku: (item.contract_price * Decimal(str(round(rng.uniform(0.985, 1.015), 4)))).quantize(CENT)
        for item in vendor.items
    }
    lines = []
    for position, site in enumerate(sites):
        for item in vendor.items:
            share, extra = divmod(quantities[item.sku], len(sites))
            lines.append(Line(item, site, share + (position < extra), prices[item.sku]))
    return lines


def build_invoices(as_of: date, rng: random.Random) -> list[Invoice]:
    """Each supplier invoices every 14 days, on its own staggered day."""
    invoices = []
    for position, vendor in enumerate(VENDORS):
        last = as_of - timedelta(days=2 + position * 2)
        for n in range(ORDERS_PER_VENDOR):
            issued = last - timedelta(days=ORDER_INTERVAL_DAYS * (ORDERS_PER_VENDOR - 1 - n))
            consolidated = n % 4 == 3
            invoices.append(Invoice(
                number=f"INV-{vendor.code}-{n + 1:04d}",
                vendor=vendor,
                vendor_name=vendor.name if rng.random() < 0.6 else rng.choice(vendor.aliases),
                issued=issued,
                net_days=vendor.net_days,
                consolidated=consolidated,
                lines=build_lines(vendor, n, 1.0, consolidated, rng),
            ))
    return invoices


# --------------------------------------------------------------------------
# Planting the mistakes
# --------------------------------------------------------------------------

def find_invoice(invoices: list[Invoice], code: str, start: date, end: date,
                 nth: int) -> Invoice:
    matches = [i for i in invoices if i.vendor.code == code and start <= i.issued <= end]
    return matches[nth]


def plant_defects(invoices: list[Invoice], as_of: date, rng: random.Random) -> dict:
    """Change chosen invoices and return the answer key."""
    q3_year = as_of.year if as_of.month >= 10 else as_of.year - 1
    q3 = (date(q3_year, 7, 1), date(q3_year, 9, 30))
    recent = (as_of - timedelta(days=75), as_of - timedelta(days=15))

    # 1. Three sudden price jumps of 22% or more.
    spikes = []
    for code, sku, factor, window, nth in (
        ("ACM", "IT-TON-26A", "1.32", q3, 2),
        ("SHP", "SF-N95-8210", "1.27", q3, 4),
        ("BDC", "CL-DET-4L", "1.38", recent, 1),
    ):
        invoice = find_invoice(invoices, code, *window, nth)
        item = next(i for i in invoice.vendor.items if i.sku == sku)
        new_price = (item.contract_price * Decimal(factor)).quantize(CENT)
        for line in invoice.lines:
            if line.item.sku == sku:
                line.unit_price = new_price
        spikes.append({
            "file": invoice.filename, "invoice": invoice.number, "sku": sku,
            "contract_price": str(item.contract_price), "billed_price": str(new_price),
            "above_contract_pct": str((Decimal(factor) - 1) * 100),
        })

    # 2. One invoice demanding payment sooner than its contract allows.
    breach = find_invoice(invoices, "FCO", *q3, 3)
    breach.net_days = 15

    # 3. A burst of orders: three extra invoices within four days.
    burst_start = as_of - timedelta(days=38)
    palmline = next(v for v in VENDORS if v.code == "PLP")
    burst = []
    for n in range(3):
        invoice = Invoice(
            number=f"INV-PLP-{ORDERS_PER_VENDOR + n + 1:04d}", vendor=palmline,
            vendor_name=palmline.name, issued=burst_start + timedelta(days=n + (n == 2)),
            net_days=palmline.net_days, consolidated=False,
            lines=build_lines(palmline, 22, 0.3, False, rng),
        )
        burst.append(invoice)
    invoices.extend(burst)

    # 4. Four invoices that exist only as scanned pictures (one has several pages).
    scans = [
        find_invoice(invoices, "ZFT", *q3, 1),
        find_invoice(invoices, "PLP", *q3, 4),
        find_invoice(invoices, "ACM", *recent, 0),
        next(i for i in invoices if i.vendor.code == "BDC" and i.consolidated and i.issued >= q3[0]),
    ]
    for invoice in scans:
        invoice.scanned = True

    # 5. Two exact copies of invoices under different file names.
    duplicates = [
        {"file": "August billing - resent.pdf",
         "copy_of": find_invoice(invoices, "ZFT", *q3, 3).filename},
        {"file": "scan_final_v2 (1).pdf",
         "copy_of": find_invoice(invoices, "SHP", *recent, 1).filename},
    ]

    return {
        "as_of": as_of.isoformat(),
        "q3": [d.isoformat() for d in q3],
        "price_spikes": spikes,
        "payment_term_violations": [{
            "file": breach.filename, "invoice": breach.number,
            "invoice_net_days": 15, "contract_net_days": breach.vendor.net_days,
        }],
        "duplicate_files": duplicates,
        "order_bursts": [{"vendor": palmline.name, "invoices": [i.number for i in burst]}],
        "scanned_files": sorted(i.filename for i in scans),
    }


# --------------------------------------------------------------------------
# Drawing the PDFs
# --------------------------------------------------------------------------

def money(value: Decimal) -> str:
    return f"{value:,.2f}"


def render_pdf(story: list, title: str) -> bytes:
    """Build a PDF in memory. invariant=1 keeps the bytes identical between runs."""
    def footer(canvas, doc) -> None:
        canvas.setFont("Helvetica", 7)
        canvas.drawString(18 * mm, 9 * mm, f"{title} - synthetic training document")
        canvas.drawRightString(192 * mm, 9 * mm, f"Page {doc.page}")

    buffer = io.BytesIO()
    SimpleDocTemplate(buffer, pagesize=A4, title=title, invariant=1, topMargin=16 * mm,
                      bottomMargin=18 * mm, leftMargin=18 * mm, rightMargin=18 * mm,
                      ).build(story, onFirstPage=footer, onLaterPages=footer)
    return buffer.getvalue()


def invoice_pdf(invoice: Invoice) -> bytes:
    fmt = invoice.vendor.date_format
    due = invoice.issued + timedelta(days=invoice.net_days)
    story = [
        Paragraph(invoice.vendor_name, STYLES["Title"]),
        Paragraph("TAX INVOICE", STYLES["Heading2"]),
        Table([
            ["Invoice No:", invoice.number, "Invoice Date:", invoice.issued.strftime(fmt)],
            ["Bill To:", BUYER, "Due Date:", due.strftime(fmt)],
            ["Supplier TRN:", invoice.vendor.tax_number, "Payment Terms:", f"Net {invoice.net_days} days"],
            ["Category:", invoice.vendor.category, "Currency:", "AED"],
        ], colWidths=[26 * mm, 66 * mm, 30 * mm, 48 * mm], hAlign="LEFT"),
        Spacer(1, 6 * mm),
    ]

    # Consolidated invoices nest items under each delivery site, with batch
    # details under each item and a subtotal per site.
    rows = [["#", "SKU", "Description", "Qty", "Unit Price", "Amount"]]
    style = [
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1f3a5f")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 9),
        ("ALIGN", (3, 0), (-1, -1), "RIGHT"),
        ("GRID", (0, 0), (-1, -1), 0.4, colors.grey),
    ]
    number = 0
    for site in dict.fromkeys(line.site for line in invoice.lines):
        site_lines = [line for line in invoice.lines if line.site == site]
        if invoice.consolidated:
            style += [("SPAN", (0, len(rows)), (-1, len(rows))),
                      ("BACKGROUND", (0, len(rows)), (-1, len(rows)), colors.HexColor("#dfe7f1"))]
            rows.append([f"Delivery site: {site}", "", "", "", "", ""])
        for line in site_lines:
            number += 1
            rows.append([str(number), line.item.sku, line.item.name, f"{line.qty:,}",
                         money(line.unit_price), money(line.amount)])
            if invoice.consolidated:
                rows.append(["", "", f"   Batch {invoice.number[-4:]}-{number:02d}, {line.qty} units", "", "", ""])
        if invoice.consolidated:
            subtotal = sum((line.amount for line in site_lines), Decimal("0"))
            rows.append(["", "", f"Site subtotal: {site}", "", "", money(subtotal)])
    table = Table(rows, colWidths=[9 * mm, 28 * mm, 74 * mm, 16 * mm, 22 * mm, 25 * mm], repeatRows=1)
    table.setStyle(TableStyle(style))

    totals = Table([
        ["Subtotal (AED)", money(invoice.subtotal)],
        ["VAT 5% (AED)", money(invoice.vat)],
        ["Total Due (AED)", money(invoice.total)],
    ], colWidths=[45 * mm, 30 * mm], hAlign="RIGHT")
    totals.setStyle(TableStyle([("ALIGN", (1, 0), (1, -1), "RIGHT"),
                                ("FONTNAME", (0, 2), (-1, 2), "Helvetica-Bold"),
                                ("LINEABOVE", (0, 2), (-1, 2), 0.8, colors.black)]))
    story += [table, Spacer(1, 5 * mm), totals]
    return render_pdf(story, f"Invoice {invoice.number}")


def contract_pdf(vendor: Vendor, start: date) -> bytes:
    end = start.replace(year=start.year + 2) - timedelta(days=1)
    body, heading = STYLES["BodyText"], STYLES["Heading3"]

    def clause(title: str, *paragraphs: str) -> list:
        return [Paragraph(title, heading), *(Paragraph(p, body) for p in paragraphs), Spacer(1, 2 * mm)]

    reference = f"CON-{vendor.code}-{start.year}"
    story = [
        Paragraph("MASTER SUPPLY AGREEMENT", STYLES["Title"]),
        Paragraph(f"Contract reference: {reference}", body),
        Paragraph(f"Category: {vendor.category}", body), Spacer(1, 4 * mm),
        *clause("1. Parties and Term",
                f"This agreement is made between {BUYER} (the Buyer) and {vendor.name} (the Supplier), "
                f"Tax Registration Number {vendor.tax_number}.",
                f"It takes effect on {start:%d %B %Y} and expires on {end:%d %B %Y}."),
        *clause("2. Orders",
                "The Supplier shall supply only against a purchase order issued by the Buyer. Quantities are "
                "estimates and do not commit the Buyer to a minimum volume."),
        *clause("3. Payment Terms",
                f"The Buyer shall pay each valid invoice within {vendor.net_days} days of the invoice date "
                f"(Net {vendor.net_days}).",
                "An invoice stating a shorter payment period than this clause is non-compliant, and the period "
                "in this clause prevails."),
        *clause("4. Invoicing",
                "Each invoice must state the invoice number, date, SKU, quantity, unit price and VAT at 5%.",
                "The same supply may be invoiced only once. A repeated invoice is not payable, whatever file "
                "name or reference it is sent under."),
        PageBreak(),
        *clause("5. Prices and Price Adjustment",
                "Unit prices are set out in Annex A and exclude VAT.",
                f"A billed unit price may not exceed the Annex A price by more than {vendor.price_cap_pct}% "
                "unless the Buyer has agreed in writing at least 30 days beforehand. Any excess is refundable."),
        *clause("6. Delivery Service Level",
                f"The Supplier shall deliver within {vendor.delivery_days} calendar days of the purchase order date.",
                f"For each full week of delay the Buyer may claim a credit of {vendor.late_credit_pct}% of the "
                "value of the delayed goods, up to a maximum of 10%."),
        *clause("7. Quality and Returns",
                "The Buyer may reject defective goods within 14 days of delivery. The Supplier shall replace or "
                "credit rejected goods within 10 days."),
        *clause("8. Termination",
                "Either party may terminate by giving 60 days' written notice. The Buyer may terminate at once "
                "after three uncorrected billing breaches in any 12-month period."),
        *clause("9. Confidentiality",
                "Prices and terms are confidential to the parties during the term and for two years afterwards."),
        PageBreak(),
        Paragraph("ANNEX A: PRICE SCHEDULE", STYLES["Heading2"]),
    ]
    schedule = Table([["SKU", "Description", "Unit Price (AED)"],
                      *([i.sku, i.name, money(i.contract_price)] for i in vendor.items)],
                     colWidths=[32 * mm, 95 * mm, 35 * mm])
    schedule.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.4, colors.grey),
                                  ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                                  ("ALIGN", (2, 0), (2, -1), "RIGHT")]))
    story += [schedule, Spacer(1, 12 * mm),
              Paragraph(f"Signed for the Buyer: /s/ Authorised Signatory, {start - timedelta(days=12):%d %B %Y}", body),
              Paragraph(f"Signed for the Supplier: /s/ Authorised Signatory, {start - timedelta(days=10):%d %B %Y}", body)]
    return render_pdf(story, f"Contract {reference}")


def make_scan(pdf: bytes, seed: int) -> bytes:
    """Turn a PDF into slightly crooked, noisy pictures with no readable text layer."""
    rng = np.random.default_rng(seed)
    output = pymupdf.open()
    with pymupdf.open(stream=pdf, filetype="pdf") as source:
        for page in source:
            pixmap = page.get_pixmap(dpi=200)
            image = Image.frombytes("RGB", (pixmap.width, pixmap.height), pixmap.samples).convert("L")
            image = image.rotate(float(rng.uniform(-0.9, 0.9)), fillcolor=255, resample=Image.Resampling.BICUBIC)
            image = image.filter(ImageFilter.GaussianBlur(0.6))
            pixels = np.asarray(image, dtype=float) * 0.94 + rng.normal(0, 7, (image.height, image.width))
            buffer = io.BytesIO()
            Image.fromarray(pixels.clip(0, 255).astype("uint8")).save(buffer, "JPEG", quality=72)
            new_page = output.new_page(width=page.rect.width, height=page.rect.height)
            new_page.insert_image(new_page.rect, stream=buffer.getvalue())
    return output.tobytes(no_new_id=True)


# --------------------------------------------------------------------------
# Messy supplier list
# --------------------------------------------------------------------------

def write_vendor_master(path: Path, rng: random.Random) -> dict[str, str]:
    """Several spellings per supplier, gaps in tax numbers and mixed dates (day first)."""
    formats = ["%Y-%m-%d", "%d/%m/%Y", "%d-%b-%y", "%B %d, %Y"]
    rows, alias_map = [], {}
    for vendor in VENDORS:
        for position, name in enumerate((vendor.name, *vendor.aliases)):
            alias_map[name] = vendor.name
            created = date(2023, 1, 1) + timedelta(days=rng.randrange(700))
            rows.append({
                "vendor_id": f"V{len(rows) + 1:03d}",
                "vendor_name": name + (" " if position == 2 else ""),
                "category": vendor.category if position != 3 else "",
                "tax_number": vendor.tax_number if position in (0, 2) else rng.choice(["", "N/A"]),
                "created_date": created.strftime(formats[len(rows) % len(formats)]),
                "payment_terms": rng.choice([f"Net {vendor.net_days}", f"{vendor.net_days} days", f"NET{vendor.net_days}"]),
            })
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    return alias_map


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--as-of", type=date.fromisoformat, default=date(2026, 12, 17))
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()
    rng = random.Random(args.seed)

    invoices = build_invoices(args.as_of, rng)
    key = plant_defects(invoices, args.as_of, rng)

    # Only these generated folders are cleared, so old files never linger.
    for folder in ("invoices", "contracts", "vendors"):
        shutil.rmtree(RAW / folder, ignore_errors=True)
        (RAW / folder).mkdir(parents=True)
    GOLDEN.mkdir(parents=True, exist_ok=True)

    for position, invoice in enumerate(invoices):
        pdf = invoice_pdf(invoice)
        if invoice.scanned:
            pdf = make_scan(pdf, args.seed + position)
        (RAW / "invoices" / invoice.filename).write_bytes(pdf)
    for duplicate in key["duplicate_files"]:
        shutil.copyfile(RAW / "invoices" / duplicate["copy_of"], RAW / "invoices" / duplicate["file"])

    contract_start = date(args.as_of.year - 1, 1, 1)
    for vendor in VENDORS:
        name = f"CON-{vendor.code}-{contract_start.year}.pdf"
        (RAW / "contracts" / name).write_bytes(contract_pdf(vendor, contract_start))

    key["vendor_aliases"] = write_vendor_master(RAW / "vendors" / "vendor_master.csv", rng)
    key["invoices"] = [{
        "file": i.filename, "invoice": i.number, "vendor": i.vendor.name, "printed_vendor": i.vendor_name,
        "date": i.issued.isoformat(), "net_days": i.net_days, "subtotal": str(i.subtotal),
        "vat": str(i.vat), "total": str(i.total),
        "lines": [{"sku": l.item.sku, "site": l.site if i.consolidated else None, "qty": l.qty,
                   "unit_price": str(l.unit_price), "amount": str(l.amount)} for l in i.lines],
    } for i in invoices]
    (GOLDEN / "answer_key.json").write_text(json.dumps(key, indent=2), encoding="utf-8")
    print(f"{len(invoices)} invoices + {len(key['duplicate_files'])} copies, {len(VENDORS)} contracts, 1 vendor list")


if __name__ == "__main__":
    main()
