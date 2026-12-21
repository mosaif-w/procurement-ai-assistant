"""Finding unusual prices, repeated billing and unusual order patterns.

The detectors work on plain records, so they can be tested without any files.
They never see the contracts' prices or the answer key: "normal" is learned from
each item's and each supplier's own history.
"""

import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from statistics import median

ROBUST_Z_LIMIT = 3.5      # usual cut-off for the modified z-score
MIN_RISE_PCT = 10.0       # smaller rises are not worth a person's time, even if unusual
MIN_HISTORY = 3           # earlier prices needed before judging a new one
HISTORY = 10              # compare with the last 10 prices
MIN_SPREAD = 0.01         # assume prices vary at least 1%, so a constant price is not "infinitely" unusual
DUPLICATE_WINDOW_DAYS = 45


@dataclass(frozen=True)
class Price:
    sku: str
    vendor: str
    invoice: str
    issued: date
    unit_price: float
    quantity: int
    file: str
    places: tuple[tuple[int, int], ...]  # (page, row) of every line


@dataclass(frozen=True)
class Bill:
    invoice: str
    vendor: str
    issued: date
    total: float
    file: str
    page: int
    content: tuple = ()  # (sku, quantity, price) of every line


@dataclass(frozen=True)
class Anomaly:
    kind: str              # "price spike", "duplicate billing" or "order burst"
    severity: int          # 0 to 100
    vendor: str
    invoices: tuple[str, ...]
    detail: str
    amount_aed: float      # money at stake: overcharge before VAT for a spike, otherwise invoice totals
    citations: tuple[str, ...]
    sku: str | None = None
    change_pct: float | None = None


def cite(file: str, page: int, rows: list[int] | None = None) -> str:
    """[file | Page 1, Row 4]"""
    where = f"Page {page}"
    if rows:
        where += f", Row{'s' if len(rows) > 1 else ''} {', '.join(map(str, rows))}"
    return f"[{file.rsplit('/', 1)[-1]} | {where}]"


def _cite_places(price: Price) -> tuple[str, ...]:
    by_page: dict[int, list[int]] = defaultdict(list)
    for page, row in price.places:
        by_page[page].append(row)
    return tuple(cite(price.file, page, rows) for page, rows in sorted(by_page.items()))


def find_price_spikes(prices: list[Price]) -> list[Anomaly]:
    """Compare each price with the same item's previous prices.

    The median and MAD are used instead of mean and standard deviation, because one
    earlier spike would distort the mean and could hide the next spike.
    """
    by_sku: dict[str, list[Price]] = defaultdict(list)
    for price in sorted(prices, key=lambda p: (p.issued, p.invoice)):
        by_sku[price.sku].append(price)
    found = []
    for history in by_sku.values():
        for position in range(MIN_HISTORY, len(history)):
            current = history[position]
            earlier = [p.unit_price for p in history[max(0, position - HISTORY):position]]
            usual = median(earlier)
            spread = max(1.4826 * median(abs(p - usual) for p in earlier), MIN_SPREAD * usual)
            score = (current.unit_price - usual) / spread
            rise = (current.unit_price / usual - 1) * 100
            if score > ROBUST_Z_LIMIT and rise >= MIN_RISE_PCT:
                extra = (current.unit_price - usual) * current.quantity
                found.append(Anomaly(
                    "price spike", min(100, round(40 + rise)), current.vendor, (current.invoice,),
                    f"{current.sku} billed at AED {current.unit_price:,.2f}, usually about AED {usual:,.2f} "
                    f"(+{rise:.1f}%)", round(extra, 2), _cite_places(current), current.sku, round(rise, 1)))
    return found


def find_order_bursts(bills: list[Bill]) -> list[Anomaly]:
    """Flag invoices arriving much closer together than the supplier's usual rhythm."""
    by_vendor: dict[str, list[Bill]] = defaultdict(list)
    for bill in sorted(bills, key=lambda b: (b.issued, b.invoice)):
        by_vendor[bill.vendor].append(bill)
    found = []
    for vendor, history in by_vendor.items():
        if len(history) < 6:
            continue  # no rhythm to compare with
        gaps = [(b.issued - a.issued).days for a, b in zip(history, history[1:])]
        usual_gap, usual_total = median(gaps), median(b.total for b in history)
        groups = [[history[0]]]
        for bill, gap in zip(history[1:], gaps):
            if gap < usual_gap / 3:
                groups[-1].append(bill)
            else:
                groups.append([bill])
        for group in groups:
            if len(group) < 3:
                continue
            # The invoice closest to the usual size is the regular one. The others are extra.
            regular = min(group, key=lambda b: abs(b.total - usual_total))
            extra = [b for b in group if b is not regular]
            days = (group[-1].issued - group[0].issued).days + 1
            found.append(Anomaly(
                "order burst", min(100, 30 + 10 * len(extra)), vendor, tuple(b.invoice for b in extra),
                f"{len(group)} invoices within {days} days; usually one every {usual_gap:g} days",
                round(sum(b.total for b in extra), 2), tuple(cite(b.file, b.page) for b in extra)))
    return found


def find_repeated_content(bills: list[Bill]) -> list[Anomaly]:
    """The same goods at the same prices billed again soon under a different invoice number."""
    seen: dict[tuple, Bill] = {}
    found = []
    for bill in sorted(bills, key=lambda b: (b.issued, b.invoice)):
        key = (bill.vendor, bill.content)
        earlier = seen.get(key)
        if bill.content and earlier and (bill.issued - earlier.issued).days <= DUPLICATE_WINDOW_DAYS:
            found.append(Anomaly(
                "duplicate billing", 85, bill.vendor, (bill.invoice, earlier.invoice),
                f"{bill.invoice} bills the same goods as {earlier.invoice}", bill.total,
                (cite(bill.file, bill.page), cite(earlier.file, earlier.page))))
        seen[key] = bill
    return found


def find_duplicate_files(db: sqlite3.Connection) -> list[Anomaly]:
    """The same invoice received again: an exact copy, or the same number in a different file."""
    found = []
    for row in db.execute("""SELECT f.path, i.* FROM v_files f JOIN invoices x ON x.document_id = f.document_id
                             JOIN v_invoices i ON i.invoice_id = x.id WHERE f.is_duplicate ORDER BY f.path"""):
        name = row["path"].rsplit("/", 1)[-1]
        found.append(Anomaly(
            "duplicate billing", 95, row["vendor"], (row["invoice_number"],),
            f"'{name}' is an exact copy of {row['invoice_number']}", row["total_aed"],
            (cite(row["path"], row["page"]), cite(row["file"], row["page"]))))
    for row in db.execute("""SELECT f.path, n.message FROM document_issues n JOIN v_files f USING (document_id)
                             WHERE n.message LIKE '%already billed%' AND NOT f.is_duplicate"""):
        found.append(Anomaly("duplicate billing", 90, "", (), row["message"], 0.0, (cite(row["path"], 1),)))
    return found


def load_records(db: sqlite3.Connection) -> tuple[list[Price], list[Bill]]:
    grouped: dict[tuple[str, str], list[sqlite3.Row]] = defaultdict(list)
    content: dict[str, list[tuple]] = defaultdict(list)
    for row in db.execute("SELECT * FROM v_line_items ORDER BY invoice_id, line_no"):
        # Lines of one invoice share a price per SKU; a different price is a separate record.
        grouped[row["invoice_number"], row["sku"], row["unit_price_aed"]].append(row)
        content[row["invoice_number"]].append((row["sku"], row["quantity"], row["unit_price_aed"]))
    prices = [Price(r[0]["sku"], r[0]["vendor"], r[0]["invoice_number"], date.fromisoformat(r[0]["invoice_date"]),
                    r[0]["unit_price_aed"], sum(x["quantity"] for x in r), r[0]["file"],
                    tuple((x["page"], x["row"]) for x in r)) for r in grouped.values()]
    bills = [Bill(r["invoice_number"], r["vendor"], date.fromisoformat(r["invoice_date"]), r["total_aed"],
                  r["file"], r["page"], tuple(sorted(content[r["invoice_number"]])))
             for r in db.execute("SELECT * FROM v_invoices")]
    return prices, bills


def find_anomalies(db: sqlite3.Connection) -> list[Anomaly]:
    """Every anomaly, most severe first."""
    prices, bills = load_records(db)
    found = [*find_price_spikes(prices), *find_duplicate_files(db), *find_repeated_content(bills),
             *find_order_bursts(bills)]
    return sorted(found, key=lambda a: (-a.severity, -a.amount_aed))
