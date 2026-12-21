"""The Excel audit workbook. Totals, checks and differences are live formulas, not pasted numbers."""

import sqlite3
from collections.abc import Iterable
from datetime import date
from pathlib import Path

from openpyxl import Workbook
from openpyxl.cell import Cell
from openpyxl.formatting.rule import CellIsRule, DataBarRule
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

from .report_data import ReportData

MONEY, PERCENT, WHOLE, DAY = "#,##0.00", "0.0%", "#,##0", "yyyy-mm-dd"
HEADER_FILL = PatternFill("solid", fgColor="1F3A5F")
INPUT_FILL = PatternFill("solid", fgColor="FFF6D6")
RED = PatternFill("solid", bgColor="F9D5D5")
HEADER_ROW = 4   # rows 1 and 2 hold the title and a note
FIRST = HEADER_ROW + 1
MAX_OFFERS = 6


class Formula(str):
    """Marks text that really is a formula. Any other text is stored as plain text."""


def _write(cell: Cell, value: object, number_format: str | None = None) -> None:
    cell.value = str(value) if isinstance(value, Formula) else value
    if isinstance(value, str) and not isinstance(value, Formula):
        cell.data_type = "s"  # a document containing "=..." must never become a running formula
    if number_format:
        cell.number_format = number_format


def _table(sheet: Worksheet, title: str, note: str, columns: list[tuple[str, int, str | None]],
           rows: Iterable[list[object]]) -> int:
    """Write a titled table with filters and a fixed heading. Returns the last row number."""
    sheet["A1"], sheet["A2"] = title, note
    sheet["A1"].font, sheet["A2"].font = Font(size=14, bold=True), Font(italic=True, color="666666")
    for number, (name, width, _) in enumerate(columns, start=1):
        cell = sheet.cell(HEADER_ROW, number, name)
        cell.font, cell.fill = Font(bold=True, color="FFFFFF"), HEADER_FILL
        cell.alignment = Alignment(wrap_text=True, vertical="center")
        sheet.column_dimensions[get_column_letter(number)].width = width
    last = HEADER_ROW
    for last, row in enumerate(rows, start=FIRST):
        for number, value in enumerate(row, start=1):
            cell = sheet.cell(last, number)
            _write(cell, value, columns[number - 1][2])
            cell.alignment = Alignment(wrap_text=columns[number - 1][1] >= 45, vertical="top")
    sheet.freeze_panes = sheet.cell(FIRST, 2)
    sheet.auto_filter.ref = f"A{HEADER_ROW}:{get_column_letter(len(columns))}{max(last, FIRST)}"
    sheet.sheet_view.showGridLines = False
    return max(last, FIRST)


def _line_items(sheet: Worksheet, db: sqlite3.Connection, start: date, end: date) -> int:
    rows = db.execute("""SELECT l.*, p.contract_price_aed, c.price_cap_pct FROM v_line_items l
                         LEFT JOIN v_contracts c ON c.vendor = l.vendor AND l.invoice_date BETWEEN c.start_date AND c.end_date
                         LEFT JOIN v_contract_prices p ON p.reference = c.reference AND p.sku = l.sku
                         WHERE l.invoice_date BETWEEN ? AND ? ORDER BY l.invoice_date, l.invoice_number, l.line_no""",
                      (start.isoformat(), end.isoformat())).fetchall()
    return _table(sheet, "Line items", "Every invoice line, checked against the contract price.", [
        ("Invoice", 15, None), ("Date", 12, DAY), ("Supplier", 34, None), ("SKU", 14, None), ("Description", 40, None),
        ("Site", 18, None), ("Quantity", 10, WHOLE), ("Unit price (AED)", 12, MONEY), ("Amount (AED)", 13, MONEY),
        ("Quantity x price", 13, MONEY), ("Sum check", 10, None), ("Contract price (AED)", 13, MONEY),
        ("Above contract", 11, PERCENT), ("Allowed", 9, PERCENT), ("Price check", 12, None),
        ("File", 24, None), ("Page", 7, None), ("Row", 7, None)],
        ([r["invoice_number"], date.fromisoformat(r["invoice_date"]), r["vendor"], r["sku"], r["description"], r["site"],
          r["quantity"], r["unit_price_aed"], r["amount_aed"], Formula(f"=G{n}*H{n}"),
          Formula(f'=IF(ABS(I{n}-J{n})<0.005,"OK","CHECK")'), r["contract_price_aed"],
          Formula(f'=IF(L{n}="","",H{n}/L{n}-1)'), (r["price_cap_pct"] or 0) / 100,
          Formula(f'=IF(L{n}="","NO PRICE",IF(M{n}>N{n},"TOO HIGH","OK"))'),
          r["file"].rsplit("/", 1)[-1], r["page"], r["row"]] for n, r in enumerate(rows, start=FIRST)))


def _invoices(sheet: Worksheet, db: sqlite3.Connection, start: date, end: date, last_line: int) -> int:
    rows = db.execute("""SELECT i.*, c.net_days AS agreed FROM v_invoices i LEFT JOIN v_contracts c
                         ON c.vendor = i.vendor AND i.invoice_date BETWEEN c.start_date AND c.end_date
                         WHERE i.invoice_date BETWEEN ? AND ? ORDER BY i.invoice_date, i.invoice_number""",
                      (start.isoformat(), end.isoformat())).fetchall()
    lines = f"'Line items'!$I${FIRST}:$I${last_line},'Line items'!$A${FIRST}:$A${last_line}"
    return _table(sheet, "Invoices", "Each total is rebuilt from its lines and compared with the printed one.", [
        ("Invoice", 15, None), ("Supplier", 34, None), ("Category", 18, None), ("Date", 12, DAY),
        ("Payment days on invoice", 12, None), ("Payment days in contract", 12, None), ("Terms check", 12, None),
        ("Subtotal (AED)", 14, MONEY), ("VAT (AED)", 12, MONEY), ("Total (AED)", 14, MONEY),
        ("Sum of lines (AED)", 14, MONEY), ("Difference (AED)", 12, MONEY), ("Total check", 11, None),
        ("File", 24, None), ("Page of total", 9, None)],
        ([r["invoice_number"], r["vendor"], r["category"], date.fromisoformat(r["invoice_date"]), r["net_days"],
          r["agreed"], Formula(f'=IF(F{n}="","NO CONTRACT",IF(E{n}<F{n},"TOO SHORT","OK"))'), r["subtotal_aed"],
          r["vat_aed"], r["total_aed"], Formula(f"=SUMIFS({lines},A{n})"), Formula(f"=ROUND(H{n}-K{n},2)"),
          Formula(f'=IF(AND(L{n}=0,ABS(I{n}-ROUND(H{n}*0.05,2))<0.015,ABS(H{n}+I{n}-J{n})<0.005),"OK","CHECK")'),
          r["file"].rsplit("/", 1)[-1], r["page"]] for n, r in enumerate(rows, start=FIRST)))


def _issues(sheet: Worksheet, title: str, note: str, rows: list[list[object]]) -> int:
    last = _table(sheet, title, note, [
        ("Severity (0-100)", 11, "0"), ("Type", 22, None), ("Supplier", 34, None), ("Invoices", 30, None),
        ("What was found", 70, None), ("Money involved (AED)", 14, MONEY), ("Evidence", 70, None)], rows)
    sheet.conditional_formatting.add(f"A{FIRST}:A{last}", DataBarRule("num", 0, "num", 100, color="EC4647"))
    return last


def _market(sheet: Worksheet, data: ReportData) -> int:
    start, end = data.market_period
    first_offer, last_offer = get_column_letter(6), get_column_letter(5 + MAX_OFFERS)
    c = {name: get_column_letter(6 + MAX_OFFERS + k) for k, name in enumerate(("middle", "gap", "pct", "verdict"))}
    columns = [("SKU", 14, None), ("Description", 40, None), ("Units bought", 9, WHOLE),
               ("We pay, before VAT (AED)", 13, MONEY), ("We pay, with 5% VAT (AED)", 13, MONEY),
               *((f"Shop {k} (AED)", 11, MONEY) for k in range(1, MAX_OFFERS + 1)), ("Middle web price (AED)", 13, MONEY),
               ("Difference per unit (AED)", 13, MONEY), ("Difference", 11, PERCENT), ("Result", 16, None),
               ("Checked on", 17, "yyyy-mm-dd hh:mm"), ("Web pages, in shop order", 90, None)]
    rows = []
    for n, m in enumerate(data.market, start=FIRST):
        offers = m.offers[:MAX_OFFERS]
        prices = [o.price_aed for o in offers] + [None] * (MAX_OFFERS - len(offers))
        rows.append([m.sku, m.description, m.units, round(m.paid_aed, 4), Formula(f"=D{n}*1.05"), *prices,
                     Formula(f"=MEDIAN({first_offer}{n}:{last_offer}{n})"), Formula(f"=E{n}-{c['middle']}{n}"),
                     Formula(f"=E{n}/{c['middle']}{n}-1"),
                     Formula(f'=IF(COUNT({first_offer}{n}:{last_offer}{n})<3,"TOO FEW SHOPS",IF({c["pct"]}{n}>0.05,"PAYING MORE",IF({c["pct"]}{n}<-0.05,"PAYING LESS","IN LINE")))'),
                     m.checked, "\n".join(o.url for o in offers)])
    return _table(sheet, "Market prices", f"Our average from {start} to {end} against online shops. Assumes shop prices "
                  "include VAT. Fewer than 3 shops is not enough to judge: the pack size or the shop may be unusual.", columns, rows)


def _forecast(sheet: Worksheet, data: ReportData) -> int:
    f = data.forecast
    count = len(f.categories)
    total = FIRST + count
    last = _table(sheet, "Forecast", f"{f.first_day} to {f.last_day}, before VAT. Type a price change in a yellow cell to "
                  "see its effect.", [
        ("Category", 22, None), ("Expected spend (AED)", 14, MONEY), ("95% low (AED)", 13, MONEY),
        ("95% high (AED)", 13, MONEY), ("Share of total", 9, PERCENT), ("Last 30 days (AED)", 13, MONEY),
        ("Change", 10, PERCENT), ("Expected units", 10, WHOLE), ("Units low", 9, WHOLE), ("Units high", 9, WHOLE),
        ("What if: price change", 11, PERCENT), ("What-if spend (AED)", 14, MONEY), ("Method used", 20, None)],
        [[c.category, round(c.spend_aed.expected, 2), round(c.spend_aed.low, 2), round(c.spend_aed.high, 2),
          Formula(f"=B{n}/B${total}"), round(c.spend_last_30_days_aed, 2), Formula(f"=B{n}/F{n}-1"),
          round(c.units.expected), round(c.units.low), round(c.units.high), 0, Formula(f"=B{n}*(1+K{n})"), c.spend_model]
         for n, c in enumerate(f.categories, start=FIRST)])
    sums = {letter: Formula(f"=SUM({letter}{FIRST}:{letter}{last})") for letter in "BFL"}
    values = {"A": "Total", **sums, "C": round(f.total_aed.low, 2), "D": round(f.total_aed.high, 2),
              "E": Formula(f"=SUM(E{FIRST}:E{last})"), "G": Formula(f"=B{total}/F{total}-1")}
    for letter, value in values.items():
        cell = sheet[f"{letter}{total}"]
        _write(cell, value, sheet[f"{letter}{FIRST}"].number_format)
        cell.font = Font(bold=True)
    for n in range(FIRST, last + 1):
        sheet[f"K{n}"].fill = INPUT_FILL
    v = f.validation_total
    sheet[f"A{total + 2}"] = ("The total's range is calculated from past errors of the total itself, so it is narrower "
                              "than the category ranges added together.")
    sheet[f"A{total + 3}"] = (f"Tested on {v.predictions} past periods: off by {v.mean_error_pct:.1f}% on average; the true "
                              f"total was inside the 95% range {v.coverage_pct:.0f}% of the time.")
    return total


def create_workbook(db: sqlite3.Connection, data: ReportData, path: Path) -> Path:
    book = Workbook()
    summary = book.active
    summary.title = "Summary"
    sheets = {name: book.create_sheet(name) for name in
              ("Contract findings", "Anomalies", "Invoices", "Line items", "Market prices", "Forecast")}

    last_line = _line_items(sheets["Line items"], db, data.start, data.end)
    last_invoice = _invoices(sheets["Invoices"], db, data.start, data.end, last_line)
    last_finding = _issues(sheets["Contract findings"], "Contract findings", "Invoices that break the signed contract.",
                           [[f.severity, f.rule, f.vendor, f.invoice, f.detail, f.amount_aed, " ".join(f.citations)]
                            for f in data.findings])
    last_anomaly = _issues(sheets["Anomalies"], "Anomalies", "Unusual patterns found by statistics, without using the "
                           "contracts. The same problem can appear on both sheets.",
                           [[a.severity, a.kind, a.vendor, ", ".join(a.invoices), a.detail, a.amount_aed,
                             " ".join(a.citations)] for a in data.anomalies])
    _market(sheets["Market prices"], data)
    forecast_total = _forecast(sheets["Forecast"], data)

    checks = {"Line items": ("K", "O"), "Invoices": ("G", "M")}
    for name, letters in checks.items():
        for letter in letters:
            end = last_line if name == "Line items" else last_invoice
            sheets[name].conditional_formatting.add(
                f"{letter}{FIRST}:{letter}{end}", CellIsRule(operator="notEqual", formula=['"OK"'], fill=RED))

    inv, lines = f"Invoices!{{0}}{FIRST}:{{0}}{last_invoice}", f"'Line items'!{{0}}{FIRST}:{{0}}{last_line}"
    rows: list[tuple[str, object, str | None]] = [
        ("Invoices checked", Formula(f"=COUNTA({inv.format('A')})"), WHOLE),
        ("Total billed, with VAT (AED)", Formula(f"=SUM({inv.format('J')})"), MONEY),
        ("Invoices whose sums do not add up", Formula(f'=COUNTIF({inv.format("M")},"CHECK")'), WHOLE),
        ("Invoices with payment terms that are too short", Formula(f'=COUNTIF({inv.format("G")},"TOO SHORT")'), WHOLE),
        ("Invoice lines priced above the contract limit", Formula(f'=COUNTIF({lines.format("O")},"TOO HIGH")'), WHOLE),
        ("Contract findings", Formula(f"=COUNT('Contract findings'!A{FIRST}:A{last_finding})"), WHOLE),
        ("Anomalies", Formula(f"=COUNT(Anomalies!A{FIRST}:A{last_anomaly})"), WHOLE),
        ("Highest severity", Formula(f"=MAX('Contract findings'!A{FIRST}:A{last_finding},Anomalies!A{FIRST}:A{last_anomaly})"), WHOLE),
        ("Duplicate invoices: do not pay twice (AED)",
         Formula(f"=SUMIFS('Contract findings'!F{FIRST}:F{last_finding},'Contract findings'!B{FIRST}:B{last_finding},\"duplicate invoice\")"), MONEY),
        ("Overcharges to claim back (AED)",
         Formula(f"=SUMIFS('Contract findings'!F{FIRST}:F{last_finding},'Contract findings'!B{FIRST}:B{last_finding},\"price above contract\")"), MONEY),
        ("Forecast for the next 30 days, before VAT (AED)", Formula(f"=Forecast!B{forecast_total}"), MONEY),
    ]
    summary["A1"], summary["A2"] = "Procurement audit", f"Invoices dated {data.start} to {data.end}"
    summary["A1"].font, summary["A2"].font = Font(size=16, bold=True), Font(italic=True, color="666666")
    for n, (label, value, number_format) in enumerate(rows, start=FIRST - 1):
        summary.cell(n, 1, label)
        _write(summary.cell(n, 2), value, number_format)
        summary.cell(n, 2).font = Font(bold=True)
    summary.cell(FIRST + len(rows), 1, "Every number above is a formula that reads the other sheets.").font = Font(
        italic=True, color="666666")
    summary.column_dimensions["A"].width, summary.column_dimensions["B"].width = 52, 18
    summary.sheet_view.showGridLines = False
    for sheet in book.worksheets:
        sheet.page_setup.orientation, sheet.page_setup.fitToHeight = "landscape", 0
        sheet.sheet_properties.pageSetUpPr.fitToPage = True
    path.parent.mkdir(parents=True, exist_ok=True)
    book.save(path)
    return path
