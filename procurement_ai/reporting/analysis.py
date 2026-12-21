"""A full analysis of whatever a question was about: a supplier, an item, a category, a period, or everything.

Every figure is calculated here from the invoices, contracts and saved shop prices. The language model writes none of
it. The question only decides the scope: the suppliers, items, categories and dates the tools were asked about.
"""

import re
import sqlite3
from dataclasses import dataclass
from datetime import date, timedelta
from statistics import median
from textwrap import fill

from reportlab.platypus import Image

from ..agent import web
from ..agent.lookup import Catalogue, NotFound
from ..analytics.anomalies import Anomaly, cite, find_anomalies
from ..analytics.compliance import Finding, audit
from ..analytics.forecast import HORIZON, CategoryForecast, ForecastReport, load_daily
from .pdf_report import BLUE, CRITICAL, GRID, INK, LIGHT_BLUE, MUTED, WIDTH, _picture, _tidy, plt, recommendations
from .report_data import MARKET_DAYS, Expiry, MarketPrice, ReportData, average_paid

SAVED_PRICE_HOURS = 7 * 24  # shop prices already looked up this week; the report never searches the web itself
EXPIRY_DAYS = 90            # contracts ending this soon are flagged
FADED = "#c9d6e3"


@dataclass(frozen=True)
class Scope:
    vendors: tuple[str, ...] = ()     # official names; empty means every supplier
    skus: tuple[str, ...] = ()
    categories: tuple[str, ...] = ()
    start: date | None = None
    end: date | None = None

    def where(self, start: date, end: date) -> tuple[str, list]:
        conditions, values = ["invoice_date BETWEEN ? AND ?"], [start.isoformat(), end.isoformat()]
        for column, chosen in (("vendor", self.vendors), ("sku", self.skus), ("category", self.categories)):
            if chosen:
                conditions.append(f"{column} IN ({','.join('?' * len(chosen))})")
                values += chosen
        return " AND ".join(conditions), values


def scope_of(arguments: list[dict], text: str, catalogue: Catalogue) -> Scope:
    """The suppliers, items, categories and period that the tools were asked about, or the question names."""
    vendors, skus, categories, periods = [], [], [], []
    for args in arguments:
        for key, value in args.items():
            if not isinstance(value, str) or not value.strip():
                continue
            try:
                if key == "vendor":
                    vendors.append(catalogue.vendor(value)[1])
                elif key == "item":
                    skus.append(catalogue.item(value).sku)
                elif key == "category":
                    categories += [c for c in catalogue.categories if c.lower() == value.lower()]
                elif key == "period":
                    periods.append(value)
            except NotFound:
                pass
    for names in catalogue.vendors.values():
        if re.search(rf"\b{re.escape(names[0].split()[0])}\b", text, re.IGNORECASE):
            vendors.append(names[0])
    categories += [c for c in catalogue.categories if re.search(rf"\b{re.escape(c)}\b", text, re.IGNORECASE)]
    if found := Catalogue.period_in(text):
        periods.append(found)
    start = end = None
    for period in periods:
        try:
            first, last = catalogue.period(period)
        except (NotFound, ValueError):
            continue
        if first <= catalogue.last_day and last >= catalogue.first_day:  # a future period is a forecast, not a filter
            start, end = max(first, catalogue.first_day), min(last, catalogue.last_day)
            break
    return Scope(tuple(dict.fromkeys(vendors)), tuple(dict.fromkeys(skus)), tuple(dict.fromkeys(categories)), start, end)


@dataclass(frozen=True)
class Analysis:
    title: str                       # what the analysis covers, in words
    start: date
    end: date
    spend_aed: float
    vat_aed: float
    invoices: int
    units: int
    previous_aed: float | None       # the same number of days just before, if there are invoices for it
    monthly: list[tuple[str, float]]  # every month of the history, for this scope
    by_vendor: list[tuple[str, float, int]]
    by_item: list[tuple[str, int, float, float]]  # description, units, spend, average unit price
    price_history: dict[str, list[tuple[str, float]]]
    problems: list[tuple[int, str, str, str, float, tuple[str, ...]]]
    market: list[tuple[str, float, float, int, tuple[str, ...]]]  # item, we pay with VAT, middle online, shops, links
    forecasts: list[CategoryForecast]
    forecast: ForecastReport
    contracts: list[sqlite3.Row]
    actions: list[tuple[str, tuple[str, ...]]]
    sources: tuple[str, ...]          # invoice pages behind the totals
    categories: tuple[str, ...]
    breaches: int = 0                 # problems that break a contract; the rest are unusual patterns

    @property
    def warnings(self) -> int:
        return len(self.problems) - self.breaches

    @property
    def change_pct(self) -> float | None:
        return (self.spend_aed / self.previous_aed - 1) * 100 if self.previous_aed else None

    @property
    def at_stake_aed(self) -> float:
        return sum(p[4] for p in self.problems if p[1] in ("duplicate invoice", "price above contract"))


def _title(scope: Scope, catalogue: Catalogue, start: date, end: date) -> str:
    names = {i.sku: i.description for i in catalogue.items}
    parts = [", ".join(names.get(s, s) for s in scope.skus), ", ".join(scope.categories), ", ".join(scope.vendors)]
    subject = " | ".join(p for p in parts if p) or "All purchases"
    return f"{subject}, {start.day} {start:%b %Y} to {end.day} {end:%b %Y}"


def analyse(db: sqlite3.Connection, scope: Scope, catalogue: Catalogue, forecast: ForecastReport) -> Analysis:
    start, end = scope.start or catalogue.first_day, scope.end or catalogue.last_day
    where, values = scope.where(start, end)
    lines = db.execute(f"SELECT * FROM v_line_items WHERE {where}", values).fetchall()
    invoices = {r["invoice_number"] for r in lines}
    if invoices and not (scope.skus or scope.categories):  # whole invoices: the VAT they state
        vat = sum(r[0] for r in db.execute(
            f"SELECT vat_aed FROM v_invoices WHERE invoice_number IN ({','.join('?' * len(invoices))})", tuple(invoices)))
    else:  # part of an invoice: 5% of its lines
        vat = sum(r["amount_aed"] for r in lines) * 0.05

    days = (end - start).days + 1
    before_start, before_end = start - timedelta(days=days), start - timedelta(days=1)
    previous = None
    if before_start >= catalogue.first_day:
        where_before, values_before = scope.where(before_start, before_end)
        previous = db.execute(f"SELECT SUM(amount_aed) FROM v_line_items WHERE {where_before}", values_before).fetchone()[0]

    every, every_values = scope.where(catalogue.first_day, catalogue.last_day)
    monthly = [(r[0], r[1]) for r in db.execute(
        f"SELECT substr(invoice_date, 1, 7), SUM(amount_aed) FROM v_line_items WHERE {every} GROUP BY 1 ORDER BY 1",
        every_values)]

    vendor_totals: dict[str, list] = {}
    item_totals: dict[str, list] = {}
    for r in lines:
        v = vendor_totals.setdefault(r["vendor"], [0.0, set()])
        v[0] += r["amount_aed"]
        v[1].add(r["invoice_number"])
        i = item_totals.setdefault(r["sku"], [r["description"], 0, 0.0])
        i[1] += r["quantity"]
        i[2] += r["amount_aed"]
    by_vendor = sorted(((name, total, len(numbers)) for name, (total, numbers) in vendor_totals.items()), key=lambda x: -x[1])
    by_item = sorted(((d, u, s, s / u if u else 0.0) for d, u, s in item_totals.values()), key=lambda x: -x[2])
    top = sorted(item_totals, key=lambda sku: -item_totals[sku][2])[:3]
    price_history = {item_totals[sku][0]: [(r[0], r[1]) for r in db.execute(
        f"SELECT invoice_date, SUM(amount_aed) / SUM(quantity) FROM v_line_items WHERE {every} AND sku = ? "
        "GROUP BY invoice_number ORDER BY invoice_date", (*every_values, sku))] for sku in top}

    _, findings = audit(db, start, end)
    findings = [f for f in findings if f.invoice in invoices]
    anomalies = [a for a in find_anomalies(db) if set(a.invoices) & invoices and (not scope.skus or not a.sku or a.sku in scope.skus)]
    problems = _problems(findings, anomalies)

    recent = web.saved_products(SAVED_PRICE_HOURS)
    market_start = catalogue.last_day - timedelta(days=MARKET_DAYS - 1)
    market, market_rows = [], []
    for sku in sorted(item_totals, key=lambda s: -item_totals[s][2]):
        name = item_totals[sku][0]
        if name not in recent:
            continue
        offers, checked = web.find_offers(name, reuse_hours=SAVED_PRICE_HOURS)
        paid, rows = average_paid(db, sku, market_start, catalogue.last_day)
        if offers and rows:
            market.append(MarketPrice(sku, name, paid, sum(r["quantity"] for r in rows), offers, checked))
            market_rows.append((name, paid * 1.05, median(o.price_aed for o in offers), len(offers),
                                tuple(f"[{o.url}]" for o in offers)))

    vendor_names = tuple(vendor_totals) or scope.vendors
    contracts = db.execute(f"SELECT * FROM v_contracts WHERE vendor IN ({','.join('?' * len(vendor_names))}) ORDER BY end_date",
                           vendor_names).fetchall() if vendor_names else []
    soon = catalogue.last_day + timedelta(days=EXPIRY_DAYS)
    expiring = [Expiry(c["vendor"], c["reference"], date.fromisoformat(c["end_date"]), cite(c["file"], c["page"]))
                for c in contracts if catalogue.last_day <= date.fromisoformat(c["end_date"]) <= soon]
    actions = recommendations(ReportData(start, end, len(invoices), findings, anomalies, market,
                                         (market_start, catalogue.last_day), forecast, expiring))

    categories = tuple(sorted({r["category"] for r in lines})) or scope.categories
    forecasts = [c for c in forecast.categories if c.category in categories]
    pages = sorted({(r["file"], r["page"]) for r in lines})
    sources = tuple(cite(f, p) for f, p in pages[:4]) + ((f"[and {len(pages) - 4} more invoice pages]",) if len(pages) > 4 else ())
    return Analysis(_title(scope, catalogue, start, end), start, end, sum(r["amount_aed"] for r in lines), vat, len(invoices),
                    sum(r["quantity"] for r in lines), previous, monthly, by_vendor, by_item, price_history, problems,
                    market_rows, forecasts, forecast, contracts, actions, sources, categories, len(findings))


def _problems(findings: list[Finding], anomalies: list[Anomaly]) -> list[tuple[int, str, str, str, float, tuple[str, ...]]]:
    """Contract findings, then anomalies the contract check did not already cover. Most serious first."""
    known = {f.invoice for f in findings}
    rows = [(f.severity, f.rule, f.vendor, f"{f.invoice}: {f.detail}", f.amount_aed, f.citations) for f in findings]
    rows += [(a.severity, a.kind, a.vendor, f"{', '.join(a.invoices)}: {a.detail}", a.amount_aed, a.citations)
             for a in anomalies if not set(a.invoices) & known]
    return sorted(rows, key=lambda r: (-r[0], -r[4]))


def summary(a: Analysis) -> list[str]:
    """The main findings in plain sentences. Every number comes from the analysis."""
    lines = [f"{a.title}: AED {a.spend_aed:,.2f} before VAT (about AED {a.spend_aed + a.vat_aed:,.2f} with VAT) on "
             f"{a.invoices} invoice{'s' if a.invoices != 1 else ''}, {a.units:,} units."]
    if a.change_pct is not None:
        lines.append(f"That is {abs(a.change_pct):.1f}% {'more' if a.change_pct > 0 else 'less'} than the {(a.end - a.start).days + 1} "
                     f"days before (AED {a.previous_aed:,.2f}).")
    if len(a.by_vendor) > 1:
        name, total, _ = a.by_vendor[0]
        lines.append(f"The largest supplier was {name}, with {total / a.spend_aed * 100:.1f}% of this spend.")
    if len(a.by_item) > 1:
        name, _, total, _ = a.by_item[0]
        lines.append(f"The largest item was {name}, with {total / a.spend_aed * 100:.1f}% of this spend.")
    lines.append(f"{a.breaches} invoice{'s break' if a.breaches != 1 else ' breaks'} its contract"
                 + (f", with AED {a.at_stake_aed:,.2f} not to pay or to claim back" if a.at_stake_aed else "")
                 + (f", and {a.warnings} more unusual pattern{'s were' if a.warnings != 1 else ' was'} found." if a.warnings else "."))
    over = [m for m in a.market if m[3] >= 3 and m[1] > m[2] * 1.05]
    if over:
        lines.append(f"{len(over)} item{'s cost' if len(over) > 1 else ' costs'} us more than 5% above the middle online price: "
                     + ", ".join(m[0] for m in over) + ".")
    if a.forecasts:
        total = sum(c.spend_aed.expected for c in a.forecasts)
        lines.append(f"The next {HORIZON} days are forecast at about AED {total:,.0f} for "
                     f"{', '.join(c.category for c in a.forecasts)}.")
    return lines


# --- Charts --------------------------------------------------------------------------------------

def monthly_chart(a: Analysis) -> Image | None:
    if not a.monthly:
        return None
    months = [m for m, _ in a.monthly]
    inside = [a.start.isoformat()[:7] <= m <= a.end.isoformat()[:7] for m in months]
    values = [v / 1000 for _, v in a.monthly]
    figure, axis = plt.subplots(figsize=(7.25, 2.4), layout="constrained")
    axis.bar(range(len(values)), values, width=0.6, color=[BLUE if i else FADED for i in inside])
    peak = max(range(len(values)), key=values.__getitem__)
    axis.annotate(f"{values[peak]:,.1f}K", (peak, values[peak]), xytext=(0, 3), textcoords="offset points", ha="center",
                  fontweight="bold")
    axis.set_xticks(range(len(months)), [f"{date.fromisoformat(m + '-01'):%b}" for m in months])
    axis.yaxis.set_major_formatter(lambda value, _: f"{value:,.0f}K" if value else "0")
    axis.set_ylim(0, max(values) * 1.2)
    shaded = " Dark bars are the period asked about." if not all(inside) else ""
    axis.set_title(f"Spend per month, AED before VAT.{shaded}")
    _tidy(axis, "y")
    return _picture(figure, WIDTH * 2.4 / 7.25)


def _bars(rows: list[tuple[str, float]], title: str, total: float) -> Image | None:
    """The 8 largest, each with its share of ALL the spend analysed, as in the tables."""
    if not rows:
        return None
    rows = rows[:8][::-1]
    height = 0.6 + 0.28 * len(rows)
    figure, axis = plt.subplots(figsize=(7.25, height), layout="constrained")
    values = [v / 1000 for _, v in rows]
    axis.barh(range(len(rows)), values, height=0.55, color=BLUE)
    for n, (_, value) in enumerate(rows):
        axis.annotate(f"{value / 1000:,.1f}K  ({value / total * 100:.0f}%)" if total else "", (value / 1000, n), xytext=(5, 0),
                      textcoords="offset points", va="center")
    axis.set_yticks(range(len(rows)), [fill(name, 38) for name, _ in rows], color=INK)
    axis.set_xlim(0, max(values) * 1.3)
    axis.xaxis.set_major_formatter(lambda value, _: f"{value:,.0f}K" if value else "0")
    axis.set_title(title)
    _tidy(axis, "x")
    return _picture(figure, WIDTH * height / 7.25)


def supplier_chart(a: Analysis) -> Image | None:
    return _bars([(n, s) for n, s, _ in a.by_vendor], "Spend by supplier, AED before VAT, with share of all spend",
                 a.spend_aed) if len(a.by_vendor) > 1 else None


def item_chart(a: Analysis) -> Image | None:
    return _bars([(d, s) for d, _, s, _ in a.by_item], "Largest items, AED before VAT, with share of all spend",
                 a.spend_aed) if len(a.by_item) > 1 else None


def price_chart(a: Analysis) -> Image | None:
    series = {name: points for name, points in a.price_history.items() if len(points) > 1}
    if not series:
        return None
    figure, axes = plt.subplots(1, len(series), figsize=(7.25, 2.1), layout="constrained", squeeze=False)
    for axis, (name, points) in zip(axes[0], series.items()):
        prices = [p for _, p in points]
        axis.plot(prices, color=BLUE, linewidth=2, solid_capstyle="round")
        high = max(range(len(prices)), key=prices.__getitem__)
        if prices[high] > median(prices) * 1.1:
            axis.plot(high, prices[high], "o", color=CRITICAL, markersize=7, markeredgecolor="white", markeredgewidth=1.5)
        axis.annotate(f"{prices[-1]:,.2f}", (len(prices) - 1, prices[-1]), xytext=(0, 6), textcoords="offset points",
                      ha="center", fontweight="bold")
        axis.set_ylim(0, max(prices) * 1.3)
        axis.set_xticks([0, len(points) - 1], [points[0][0][:7], points[-1][0][:7]])
        axis.set_title(fill(name, 30), fontsize=8)
        _tidy(axis, "y")
    figure.suptitle("Price per unit on each invoice, AED before VAT. A red dot is more than 10% above the usual price",
                    fontsize=8, color=MUTED, x=0.01, ha="left")
    return _picture(figure, WIDTH * 2.1 / 7.25)


def forecast_chart(db: sqlite3.Connection, a: Analysis) -> Image | None:
    """Past 30-day blocks for the categories involved, then the forecast. The range is shown for one category or all."""
    if not a.forecasts:
        return None
    last, series = load_daily(db)
    daily = sum(series[c.category][0] for c in a.forecasts if c.category in series)
    blocks = min(len(daily) // HORIZON, 8)
    past = daily[-blocks * HORIZON:].reshape(blocks, HORIZON).sum(axis=1) / 1000
    every = len(a.forecasts) == len(a.forecast.categories)
    total = a.forecast.total_aed if every else a.forecasts[0].spend_aed if len(a.forecasts) == 1 else None
    expected = sum(c.spend_aed.expected for c in a.forecasts) / 1000
    figure, axis = plt.subplots(figsize=(7.25, 2.4), layout="constrained")
    axis.bar(range(blocks), past, width=0.55, color=BLUE)
    axis.bar(blocks, expected, width=0.55, color=LIGHT_BLUE)
    top = expected
    if total:
        axis.errorbar(blocks, expected, color=INK, capsize=4, linewidth=1.4,
                      yerr=[[expected - total.low / 1000], [total.high / 1000 - expected]])
        top = total.high / 1000
    axis.annotate(f"Forecast\n{expected:,.0f}K", (blocks, top), xytext=(0, 4), textcoords="offset points", ha="center",
                  va="bottom", fontweight="bold")
    ends = [last - timedelta(days=HORIZON * n) for n in range(blocks - 1, -1, -1)] + [a.forecast.last_day]
    axis.set_xticks(range(blocks + 1), [f"{d.day} {d:%b}" for d in ends])
    axis.set_ylim(0, max(past.max(), top) * 1.3)
    axis.yaxis.set_major_formatter(lambda value, _: f"{value:,.0f}K" if value else "0")
    axis.set_xlabel("30 days ending on")
    which = "all categories" if every else ", ".join(c.category for c in a.forecasts)
    axis.set_title(fill(f"Spend per 30 days for {which}, then the forecast" + (" with its 95% range" if total else ""), 95))
    _tidy(axis, "y")
    return _picture(figure, WIDTH * 2.4 / 7.25)


def market_chart(a: Analysis) -> Image | None:
    judged = [m for m in a.market if m[3] >= 3]
    if not judged:
        return None
    gaps = [(name, (paid / middle - 1) * 100) for name, paid, middle, _, _ in judged][::-1]
    height = 0.6 + 0.3 * len(gaps)
    figure, axis = plt.subplots(figsize=(7.25, height), layout="constrained")
    values = [g for _, g in gaps]
    axis.barh(range(len(gaps)), values, height=0.5, color=[CRITICAL if g > 5 else BLUE for g in values])
    axis.axvline(0, color=MUTED, linewidth=0.8)
    for n, g in enumerate(values):
        axis.annotate(f"{g:+.0f}%", (g, n), xytext=(5 if g >= 0 else -5, 0), textcoords="offset points", va="center",
                      ha="left" if g >= 0 else "right")
    axis.set_yticks(range(len(gaps)), [fill(n, 38) for n, _ in gaps], color=INK)
    reach = max(abs(v) for v in values) * 1.35 or 10
    axis.set_xlim(-reach, reach)
    axis.set_title("We pay vs the middle online price, with VAT. Red: over 5% more")
    _tidy(axis, "x")
    return _picture(figure, WIDTH * height / 7.25)


__all__ = ["Analysis", "Scope", "analyse", "scope_of", "summary", "monthly_chart", "supplier_chart", "item_chart",
           "price_chart", "forecast_chart", "market_chart", "GRID"]
