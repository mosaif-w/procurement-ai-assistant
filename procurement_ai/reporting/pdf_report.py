"""The executive PDF report: headline numbers, charts, top risks and cited recommendations.

Every sentence is filled in from calculated values. The language model writes nothing here.
"""

import io
import sqlite3
from collections import defaultdict
from datetime import timedelta
from pathlib import Path
from statistics import median
from textwrap import fill
from xml.sax.saxutils import escape

import matplotlib

matplotlib.use("Agg")  # draw to memory, without opening a window
import matplotlib.pyplot as plt
from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Image, KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from ..analytics.forecast import HORIZON, load_daily
from ..analytics.problem_trend import problem_trend
from .report_data import ReportData

BLUE, LIGHT_BLUE, CRITICAL = "#257de0", "#9dc8f7", "#dc3c3d"
INK, MUTED, GRID = "#191919", "#666666", "#e6e6e6"
WIDTH = 174 * mm

_base = getSampleStyleSheet()
BODY = ParagraphStyle("body", parent=_base["BodyText"], fontSize=9.5, leading=13.5, textColor=INK)
SMALL = ParagraphStyle("small", parent=BODY, fontSize=8, leading=10.5)
SOURCE = ParagraphStyle("source", parent=SMALL, fontSize=7, leading=9, textColor=MUTED)
RIGHT = ParagraphStyle("right", parent=SMALL, alignment=TA_RIGHT)
TITLE = ParagraphStyle("title", parent=_base["Title"], alignment=0, fontSize=20, leading=24, spaceAfter=2)
HEADING = ParagraphStyle("heading", parent=_base["Heading2"], fontSize=13, spaceBefore=10, spaceAfter=4, textColor="#1f3a5f")
TILE_LABEL = ParagraphStyle("tile label", parent=SMALL, textColor=MUTED)
TILE_VALUE = ParagraphStyle("tile value", parent=BODY, fontName="Helvetica-Bold", fontSize=15, leading=19)

plt.rcParams.update({"font.family": "sans-serif", "font.size": 8, "axes.edgecolor": GRID, "text.color": INK,
                     "axes.labelcolor": MUTED, "xtick.color": MUTED, "ytick.color": MUTED, "axes.titlesize": 9,
                     "axes.titleweight": "bold", "axes.titlelocation": "left"})


def _day(value) -> str:
    return f"{value.day} {value:%b %Y}"


def _picture(figure, height: float) -> Image:
    buffer = io.BytesIO()
    figure.savefig(buffer, dpi=200, facecolor="white")
    plt.close(figure)
    buffer.seek(0)
    return Image(buffer, WIDTH, height)


def _tidy(axis, grid: str) -> None:
    axis.spines[["top", "right", "left"]].set_visible(False)
    axis.set_axisbelow(True)
    axis.grid(axis=grid, color=GRID, linewidth=0.8)
    axis.tick_params(length=0)


def trend_chart(db: sqlite3.Connection, data: ReportData) -> Image:
    """Past spend in 30-day blocks, then the forecast with its 95% range."""
    last, series = load_daily(db)
    daily = sum(spend for spend, _ in series.values())
    blocks = len(daily) // HORIZON
    past = daily[-blocks * HORIZON:].reshape(blocks, HORIZON).sum(axis=1) / 1000
    total = data.forecast.total_aed
    ends = [last - timedelta(days=HORIZON * n) for n in range(blocks - 1, -1, -1)] + [data.forecast.last_day]
    figure, axis = plt.subplots(figsize=(7.25, 2.6), layout="constrained")
    axis.bar(range(blocks), past, width=0.55, color=BLUE)
    axis.bar(blocks, total.expected / 1000, width=0.55, color=LIGHT_BLUE)
    axis.errorbar(blocks, total.expected / 1000, color=INK, capsize=4, linewidth=1.4,
                  yerr=[[(total.expected - total.low) / 1000], [(total.high - total.expected) / 1000]])
    axis.annotate(f"Forecast\n{total.expected / 1000:,.0f}K", (blocks, total.high / 1000), xytext=(0, 4),
                  textcoords="offset points", ha="center", va="bottom", fontweight="bold")
    axis.set_ylim(0, max(past.max(), total.high / 1000) * 1.25)
    axis.set_xticks(range(blocks + 1), [f"{d.day} {d:%b}" for d in ends])
    axis.yaxis.set_major_formatter(lambda value, _: f"{value:,.0f}K" if value else "0")
    axis.set_xlabel("30 days ending on")
    axis.set_title("Spend per 30 days, AED before VAT. The line on the forecast is its 95% range")
    _tidy(axis, "y")
    return _picture(figure, WIDTH * 2.6 / 7.25)


def category_chart(data: ReportData) -> Image:
    categories = data.forecast.categories[::-1]
    figure, axis = plt.subplots(figsize=(7.25, 2.2), layout="constrained")
    values = [c.spend_aed.expected / 1000 for c in categories]
    axis.barh(range(len(values)), values, height=0.5, color=BLUE)
    axis.errorbar(values, range(len(values)), fmt="none", ecolor=INK, capsize=3, linewidth=1.1, xerr=[
        [(c.spend_aed.expected - c.spend_aed.low) / 1000 for c in categories],
        [(c.spend_aed.high - c.spend_aed.expected) / 1000 for c in categories]])
    for n, c in enumerate(categories):
        axis.annotate(f"{c.spend_aed.expected / 1000:,.1f}K", (c.spend_aed.high / 1000, n), xytext=(6, 0),
                      textcoords="offset points", va="center")
    axis.set_yticks(range(len(values)), [c.category for c in categories], color=INK)
    axis.set_xlim(0, max(c.spend_aed.high for c in categories) / 1000 * 1.12)
    axis.xaxis.set_major_formatter(lambda value, _: f"{value:,.0f}K" if value else "0")
    axis.set_title("Forecast by category for the next 30 days, AED before VAT, with 95% ranges")
    _tidy(axis, "x")
    return _picture(figure, WIDTH * 2.2 / 7.25)


def spike_chart(db: sqlite3.Connection, data: ReportData) -> Image | None:
    """Price history of the items with the largest spikes, one small chart each."""
    spikes = [a for a in data.anomalies if a.kind == "price spike"][:3]
    if not spikes:
        return None
    figure, axes = plt.subplots(1, len(spikes), figsize=(7.25, 2.05), layout="constrained", squeeze=False)
    for axis, spike in zip(axes[0], spikes):
        history = db.execute("SELECT invoice_number, invoice_date, MAX(unit_price_aed) AS price, description "
                             "FROM v_line_items WHERE sku = ? GROUP BY invoice_number ORDER BY invoice_date", (spike.sku,)).fetchall()
        prices = [r["price"] for r in history]
        at = next(n for n, r in enumerate(history) if r["invoice_number"] == spike.invoices[0])
        axis.plot(prices, color=BLUE, linewidth=2, solid_capstyle="round")
        axis.plot(at, prices[at], "o", color=CRITICAL, markersize=8, markeredgecolor="white", markeredgewidth=1.5)
        axis.annotate(f"{prices[at]:,.2f}", (at, prices[at]), xytext=(0, 7), textcoords="offset points", ha="center",
                      fontweight="bold")
        axis.set_ylim(0, max(prices) * 1.3)
        ticks = [0, len(history) - 1]
        axis.set_xticks(ticks, [f"{history[n]['invoice_date'][:7]}" for n in ticks])
        axis.set_title(fill(history[0]["description"], 28), fontsize=8)
        _tidy(axis, "y")
    return _picture(figure, WIDTH * 2.05 / 7.25)


def recommendations(data: ReportData) -> list[tuple[str, tuple[str, ...]]]:
    """One action per problem, each with its evidence."""
    actions = []
    for f in data.findings:
        if f.rule == "duplicate invoice":
            actions.append((f"Do not pay {f.invoice} from {f.vendor} twice. {f.detail[0].upper()}{f.detail[1:]}. "
                            "If both were paid, ask for the money back.", f.citations))
        elif f.rule == "price above contract":
            actions.append((f"Ask {f.vendor} to refund AED {f.amount_aed:,.2f} before VAT on {f.invoice}: {f.detail.split('. Amount')[0]}.",
                            f.citations))
        elif f.rule == "payment terms":
            actions.append((f"Pay {f.invoice} from {f.vendor} on the contract's terms, and ask for a corrected invoice: "
                            f"{f.detail}.", f.citations))
        else:
            actions.append((f"Review {f.invoice} from {f.vendor}: {f.detail}.", f.citations))
    for a in data.anomalies:
        if a.kind == "order burst":
            actions.append((f"Ask who approved the extra orders from {a.vendor}: {a.detail} "
                            f"({', '.join(a.invoices)}, AED {a.amount_aed:,.2f} with VAT).", a.citations))
    for m in data.market:
        middle = median(o.price_aed for o in m.offers)
        gap = (m.paid_aed * 1.05 / middle - 1) * 100
        if gap > 5 and len(m.offers) >= 3:
            actions.append((f"Renegotiate {m.description}: with VAT we pay {gap:.0f}% more than the middle online price of "
                            f"AED {middle:,.2f} from {len(m.offers)} shops.", tuple(f"[{o.url}]" for o in m.offers)))
    by_date = defaultdict(list)
    for expiry in data.expiring:
        by_date[expiry.ends].append(expiry)
    for ends, group in by_date.items():
        names = ", ".join(e.vendor for e in group)
        actions.insert(0, (f"Renew or replace {len(group)} contract{'s that end' if len(group) > 1 else ' that ends'} on "
                           f"{_day(ends)}, inside the forecast period: {names}.", tuple(e.citation for e in group)))
    return actions


def _cell(text: str, style: ParagraphStyle = SMALL) -> Paragraph:
    return Paragraph(escape(text), style)


def _tiles(data: ReportData) -> Table:
    total = data.forecast.total_aed
    stake = sum(f.amount_aed for f in data.findings if f.rule in ("duplicate invoice", "price above contract"))
    tiles = [("Next 30 days, before VAT", f"AED {total.expected:,.0f}", f"95% range {total.low:,.0f} to {total.high:,.0f}"),
             ("Biggest cost driver", data.forecast.main_driver.category,
              f"AED {data.forecast.main_driver.spend_aed.expected:,.0f} expected"),
             ("Contract findings", str(len(data.findings)), f"in {data.invoices_checked} invoices"),
             ("Not to pay, or to claim back", f"AED {stake:,.0f}", "duplicates and overcharges")]
    table = Table([[[_cell(label, TILE_LABEL), _cell(value, TILE_VALUE), _cell(note, TILE_LABEL)]
                    for label, value, note in tiles]], colWidths=[WIDTH / 4] * 4)
    table.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("BACKGROUND", (0, 0), (-1, -1), "#f4f7fb"),
                               ("LINEAFTER", (0, 0), (-2, -1), 3, colors.white), ("TOPPADDING", (0, 0), (-1, -1), 7),
                               ("BOTTOMPADDING", (0, 0), (-1, -1), 7)]))
    return table


def _risk_table(data: ReportData) -> Table:
    """Contract findings first, then anomalies that the contract check did not already cover."""
    known = {f.invoice for f in data.findings}
    risks = [(f.severity, f.rule, f.vendor, f"{f.invoice}: {f.detail}", f.amount_aed, f.citations) for f in data.findings]
    risks += [(a.severity, a.kind, a.vendor, f"{', '.join(a.invoices)}: {a.detail}", a.amount_aed, a.citations)
              for a in data.anomalies if not set(a.invoices) & known]
    risks.sort(key=lambda r: (-r[0], -r[4]))
    rows = [[_cell(h, ParagraphStyle("head", parent=SMALL, textColor=colors.white, fontName="Helvetica-Bold"))
             for h in ("Severity", "Risk", "What was found, and where", "AED involved")]]
    for severity, kind, vendor, detail, amount, citations in risks:
        rows.append([_cell(f"{severity}/100"), _cell(kind.capitalize()),
                     [_cell(f"{vendor}. {detail}"), _cell(" ".join(citations), SOURCE)], _cell(f"{amount:,.2f}", RIGHT)])
    table = Table(rows, colWidths=[16 * mm, 27 * mm, 109 * mm, 22 * mm], repeatRows=1)
    table.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), "#1f3a5f"), ("VALIGN", (0, 0), (-1, -1), "TOP"),
                               ("LINEBELOW", (0, 1), (-1, -1), 0.5, GRID)]))
    return table


def create_pdf(db: sqlite3.Connection, data: ReportData, path: Path) -> Path:
    f = data.forecast
    change = (f.total_aed.expected / f.total_last_30_days_aed - 1) * 100
    v = f.validation_total
    spikes = spike_chart(db, data)
    story = [
        Paragraph("Procurement intelligence brief", TITLE),
        _cell(f"Invoices dated {_day(data.start)} to {_day(data.end)}. Forecast for {_day(f.first_day)} to {_day(f.last_day)}.", BODY),
        Spacer(1, 4 * mm), _tiles(data),
        Paragraph("Where spending is going", HEADING),
        _cell(f"We expect to spend about AED {f.total_aed.expected:,.0f} before VAT in the next 30 days, {abs(change):.0f}% "
              f"{'less' if change < 0 else 'more'} than in the last 30 days (AED {f.total_last_30_days_aed:,.0f}). "
              f"{f.main_driver.category} is the biggest cost driver, with "
              f"{f.main_driver.spend_aed.expected / f.total_aed.expected * 100:.0f}% of the total. The number of invoices "
              "that fall inside each 30 days differs, so part of the change can be timing.", BODY),
        Spacer(1, 2 * mm), trend_chart(db, data), Spacer(1, 2 * mm), category_chart(data),
        Paragraph("All problems found", HEADING), _risk_table(data),
    ]
    trend = problem_trend(data.findings, data.start, data.end)
    if trend.costly:
        story.append(KeepTogether([Paragraph("If these problems continue", HEADING), _cell(
            f"From {_day(data.start)} to {_day(data.end)}, duplicates and overcharges cost AED {trend.cost_aed:,.2f} "
            f"({trend.costly} problems in {trend.days} days), about AED {trend.cost_for(30):,.0f} every 30 days. If they keep "
            f"happening at the same rate, they would cost about AED {trend.cost_for(30):,.0f} in the next 30 days and "
            f"AED {trend.cost_for(365):,.0f} over the next 12 months. This is a same-rate estimate, not a tested forecast: "
            "there are too few problems to test one. Fixing the causes below stops it.", BODY),
            _cell(" ".join(trend.citations), SOURCE)]))
    if spikes:
        story.append(KeepTogether([Paragraph("Price jumps", HEADING), _cell(
            "Unit price in AED on every invoice this year. The red dot marks the flagged price.", BODY), spikes]))
    story.append(Paragraph("Recommendations", HEADING))
    for number, (action, citations) in enumerate(recommendations(data), start=1):
        story.append(KeepTogether([_cell(f"{number}. {action}", BODY), _cell(" ".join(citations), SOURCE), Spacer(1, 2 * mm)]))
    story.append(KeepTogether([Paragraph("How far to trust this", HEADING), _cell(
        f"The forecast was tested on {v.predictions} past periods. It was off by {v.mean_error_pct:.1f}% on average, and the "
        f"true total was inside the 95% range {v.coverage_pct:.0f}% of the time. It cannot foresee sudden extra orders. "
        "Severity is a 0 to 100 score used for ranking. Web prices change daily and are assumed to include VAT. All figures "
        "are calculated by code and checked against the source documents; the language model does no arithmetic.", BODY)]))

    def footer(canvas, document) -> None:
        canvas.setFont("Helvetica", 7)
        canvas.setFillColor(MUTED)
        canvas.drawString(18 * mm, 9 * mm, "Generated locally from company documents")
        canvas.drawRightString(192 * mm, 9 * mm, f"Page {document.page}")

    path.parent.mkdir(parents=True, exist_ok=True)
    SimpleDocTemplate(str(path), pagesize=A4, title="Procurement intelligence brief", topMargin=15 * mm,
                      bottomMargin=16 * mm, leftMargin=18 * mm, rightMargin=18 * mm,
                      ).build(story, onFirstPage=footer, onLaterPages=footer)
    return path
