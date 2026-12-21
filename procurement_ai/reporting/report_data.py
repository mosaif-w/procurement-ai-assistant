"""Collects everything the Excel workbook and the PDF report show, so both always agree."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from ..agent import web
from ..analytics.anomalies import Anomaly, cite, find_anomalies
from ..analytics.compliance import Finding, audit
from ..analytics.forecast import ForecastReport

PRICE_AGE_HOURS = 24   # web prices checked within a day are reused, so reports are quick
MARKET_DAYS = 90


@dataclass(frozen=True)
class MarketPrice:
    sku: str
    description: str
    paid_aed: float        # our average per unit, before VAT
    units: int
    offers: list[web.Offer]
    checked: datetime


@dataclass(frozen=True)
class Expiry:
    vendor: str
    reference: str
    ends: date
    citation: str


@dataclass(frozen=True)
class ReportData:
    start: date
    end: date
    invoices_checked: int
    findings: list[Finding]
    anomalies: list[Anomaly]
    market: list[MarketPrice]
    market_period: tuple[date, date]
    forecast: ForecastReport
    expiring: list[Expiry]


def average_paid(db: sqlite3.Connection, sku: str, start: date, end: date) -> tuple[float, list[sqlite3.Row]]:
    """Average price per unit before VAT, weighted by quantity, and the lines it came from."""
    rows = db.execute("SELECT invoice_number, file, page, quantity, amount_aed, description FROM v_line_items "
                      "WHERE sku = ? AND invoice_date BETWEEN ? AND ?",
                      (sku, start.isoformat(), end.isoformat())).fetchall()
    units = sum(r["quantity"] for r in rows)
    return (sum(r["amount_aed"] for r in rows) / units if units else 0.0), rows


def _market_prices(db: sqlite3.Connection, flagged: set[str], start: date, end: date) -> list[MarketPrice]:
    """Items with unusual prices are checked online; other items appear if they were checked recently."""
    names = {r["sku"]: r["description"] for r in db.execute("SELECT DISTINCT sku, description FROM v_line_items")}
    recent = web.saved_products(PRICE_AGE_HOURS)
    chosen = sorted(sku for sku, name in names.items() if sku in flagged or name in recent)

    def look_up(sku: str) -> tuple[list[web.Offer], datetime]:
        try:
            return web.find_offers(names[sku], reuse_hours=PRICE_AGE_HOURS)
        except ConnectionError:
            return [], datetime.now()  # no internet: the report is still made, without this item

    with ThreadPoolExecutor(4) as pool:
        found = dict(zip(chosen, pool.map(look_up, chosen)))
    result = []
    for sku, (offers, checked) in found.items():
        paid, rows = average_paid(db, sku, start, end)
        if offers and rows:
            result.append(MarketPrice(sku, names[sku], paid, sum(r["quantity"] for r in rows), offers, checked))
    return result


def collect(db: sqlite3.Connection, forecast: ForecastReport, start: date, end: date) -> ReportData:
    checked, findings = audit(db, start, end)
    dates = {r[0]: r[1] for r in db.execute("SELECT invoice_number, invoice_date FROM v_invoices")}
    anomalies = [a for a in find_anomalies(db)
                 if not a.invoices or start.isoformat() <= dates[a.invoices[0]] <= end.isoformat()]
    market_start = forecast.data_until - timedelta(days=MARKET_DAYS - 1)
    flagged = {a.sku for a in anomalies if a.sku}
    expiring = [Expiry(r["vendor"], r["reference"], date.fromisoformat(r["end_date"]), cite(r["file"], r["page"]))
                for r in db.execute("SELECT * FROM v_contracts WHERE end_date BETWEEN ? AND ? ORDER BY end_date, vendor",
                                    (forecast.data_until.isoformat(), forecast.last_day.isoformat()))]
    return ReportData(start, end, checked, findings, anomalies,
                      _market_prices(db, flagged, market_start, forecast.data_until),
                      (market_start, forecast.data_until), forecast, expiring)
