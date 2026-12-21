"""A PDF made from the answer to one question: a full analysis of what it was about, with charts, the answer itself,
every fact behind it with its source, and how it was found.

The language model writes nothing here that is not already in the checked answer or the calculated facts.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from . import analysis as charts
from .analysis import Analysis
from .pdf_report import BODY, GRID, HEADING, MUTED, RIGHT, SMALL, SOURCE, TILE_LABEL, TILE_VALUE, TITLE, WIDTH, _day

CITATION = re.compile(r"\[[^\]]+\]")
QUESTION = ParagraphStyle("question", parent=TITLE, fontSize=16, leading=20, spaceAfter=4)
LABEL = ParagraphStyle("label", parent=SMALL, textColor=MUTED, fontName="Helvetica-Bold")


@dataclass(frozen=True)
class Evidence:
    text: str
    sources: tuple[str, ...]


@dataclass(frozen=True)
class Lookup:
    """One tool the assistant used: its name, what it was asked and what came back."""

    tool: str
    arguments: dict
    outcome: str
    seconds: float


def _split(line: str) -> tuple[str, str]:
    """A line of the answer without its citations, and the citations."""
    return CITATION.sub("", line).replace("**", "").strip(" -"), " ".join(CITATION.findall(line))


def _what_was_asked(arguments: dict) -> str:
    shown = {key: value for key, value in arguments.items() if value not in (None, "", [], {})}
    return ", ".join(f"{key.replace('_', ' ')}: {value}" for key, value in shown.items()) or "no filters"


def _cell(text: str, style: ParagraphStyle = SMALL) -> Paragraph:
    return Paragraph(escape(text), style)


def _sources(citations: Sequence[str]) -> Paragraph:
    """Document citations as written; web pages as the shop's name, clickable."""
    parts = []
    for citation in citations:
        citation = f"[{citation.strip().strip('[]')}]"  # also accepts pieces of "[a] [b]" split at "] ["
        url = re.fullmatch(r"\[(https?://[^\]]+)\]", citation)
        if url:
            shop = re.sub(r"^https?://(www[.])?|/.*$", "", url[1])
            parts.append(f'<link href="{escape(url[1], {chr(34): "&quot;"})}" color="#257de0">{escape(shop)}</link>')
        else:
            parts.append(escape(citation))
    return Paragraph(" ".join(parts), SOURCE)


HEAD = ParagraphStyle("table head", parent=SMALL, textColor=colors.white, fontName="Helvetica-Bold")


def _table(head: list[str], rows: list[list], widths: list[float]) -> Table:
    table = Table([[_cell(h, HEAD) for h in head], *rows], colWidths=[w * mm for w in widths], repeatRows=1)
    table.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), "#1f3a5f"), ("VALIGN", (0, 0), (-1, -1), "TOP"),
                               ("LINEBELOW", (0, 1), (-1, -1), 0.5, GRID), ("TOPPADDING", (0, 0), (-1, -1), 3),
                               ("BOTTOMPADDING", (0, 0), (-1, -1), 3)]))
    return table


def _tiles(a: Analysis) -> Table:
    change = a.change_pct
    tiles = [("Spend before VAT", f"AED {a.spend_aed:,.0f}", f"{_day(a.start)} to {_day(a.end)}"),
             ("Invoices", f"{a.invoices:,}", f"{a.units:,} units bought"),
             ("Compared with the period before", "n/a" if change is None else f"{change:+.1f}%",
              "no invoices before this period" if change is None else f"AED {a.previous_aed:,.0f} then"),
             ("Contract breaches", str(a.breaches),
              (f"AED {a.at_stake_aed:,.0f} not to pay or to claim back" if a.at_stake_aed else "no money to claim back")
              + (f"; {a.warnings} more warning{'s' if a.warnings != 1 else ''}" if a.warnings else ""))]
    table = Table([[[_cell(label, TILE_LABEL), _cell(value, TILE_VALUE), _cell(note, TILE_LABEL)]
                    for label, value, note in tiles]], colWidths=[WIDTH / 4] * 4)
    table.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("BACKGROUND", (0, 0), (-1, -1), "#f4f7fb"),
                               ("LINEAFTER", (0, 0), (-2, -1), 3, colors.white), ("TOPPADDING", (0, 0), (-1, -1), 7),
                               ("BOTTOMPADDING", (0, 0), (-1, -1), 7)]))
    return table


def _section(title: str, note: str, *parts) -> list:
    """A heading, one line saying what it shows, then the charts and tables that exist. The heading never ends a page."""
    shown = [p for p in parts if p is not None and not isinstance(p, Spacer)]
    rest = [p for p in parts if p is not None]
    first = rest.index(shown[0]) + 1 if shown else 0
    return [KeepTogether([Paragraph(title, HEADING), Paragraph(escape(note), SMALL), Spacer(1, 2 * mm), *rest[:first]]),
            *rest[first:]]


def analysis_story(db, a: Analysis) -> list:
    story = [Paragraph("Summary of the analysis", HEADING)]
    for line in charts.summary(a):
        story.append(Paragraph(escape(f"• {line}"), BODY))
    story.append(Paragraph(escape("Totals from: " + " ".join(a.sources)), SOURCE))

    story += _section("Spending over time", "Every month of the invoices for these purchases.", charts.monthly_chart(a))

    items = [[_cell(name), _cell(f"{units:,}", RIGHT), _cell(f"{spend:,.2f}", RIGHT), _cell(f"{price:,.2f}", RIGHT),
              _cell(f"{spend / a.spend_aed * 100:.1f}%" if a.spend_aed else "", RIGHT)] for name, units, spend, price in a.by_item[:12]]
    story += _section("Where the money goes", "By supplier and by item, in the period analysed.",
                      charts.supplier_chart(a), Spacer(1, 2 * mm), charts.item_chart(a), Spacer(1, 2 * mm),
                      _table(["Item", "Units", "AED before VAT", "Average price", "Share"], items, [86, 16, 28, 26, 18])
                      if items else None)

    judged = [m for m in a.market if m[3] >= 3]  # with fewer shops the match may be another product or pack size
    market = [[_cell(name), _cell(f"{paid:,.2f}", RIGHT), _cell(f"{middle:,.2f}", RIGHT), _cell(str(shops), RIGHT),
               _cell(f"{(paid / middle - 1) * 100:+.1f}%", RIGHT), _sources(links)] for name, paid, middle, shops, links in judged]
    few = [m[0] for m in a.market if m[3] < 3]
    too_few = Paragraph(escape(f"{len(few)} more item{'s were' if len(few) != 1 else ' was'} found in fewer than 3 shops, too "
                               f"few to judge: {', '.join(few)}."), SMALL) if few else None
    story += _section("Prices", "How the price per unit moved on each invoice, and how it compares with shops online. "
                      "Online prices are the ones already checked this week; shop prices are assumed to include VAT.",
                      charts.price_chart(a), Spacer(1, 2 * mm), charts.market_chart(a), Spacer(1, 2 * mm),
                      _table(["Item", "We pay, with VAT", "Middle online", "Shops", "Difference", "Shops checked"],
                             market, [50, 22, 22, 14, 22, 44]) if market else
                      None if few else Paragraph("None of these items has been compared with online prices this week. Ask "
                                                 "“are we overpaying for …” to check one.", SMALL), Spacer(1, 2 * mm), too_few)

    problems = [[_cell(f"{severity}/100"), _cell(kind.capitalize()), [_cell(f"{vendor}. {detail}"), _sources(cites)],
                 _cell(f"{amount:,.2f}", RIGHT)] for severity, kind, vendor, detail, amount, cites in a.problems]
    story += _section("Billing problems", "Invoices checked against their contracts, and unusual prices, copies and bursts "
                      "of orders.", _table(["Severity", "Problem", "What was found, and where", "AED involved"], problems,
                                           [16, 27, 109, 22]) if problems else
                      Paragraph("No billing problems were found for these purchases.", SMALL))

    forecast = [[_cell(c.category), _cell(f"{c.spend_aed.expected:,.0f}", RIGHT),
                 _cell(f"{c.spend_aed.low:,.0f} to {c.spend_aed.high:,.0f}", RIGHT), _cell(c.spend_model)] for c in a.forecasts]
    v = a.forecast.validation_total
    story += _section("Forecast", f"The next {a.forecast.days} days, {_day(a.forecast.first_day)} to {_day(a.forecast.last_day)}. "
                      "Forecasts are made per category, so this covers the categories these purchases belong to. "
                      f"On {v.predictions} past periods the total forecast was off by {v.mean_error_pct:.1f}% on average.",
                      charts.forecast_chart(db, a), Spacer(1, 2 * mm),
                      _table(["Category", "Expected, AED", "95% range, AED", "Method"], forecast, [50, 32, 50, 42])
                      if forecast else None)

    contracts = [[_cell(c["reference"]), _cell(c["vendor"]), _cell(_day(datetime.fromisoformat(c["end_date"]))),
                  _cell(f"{c['net_days']} days"), _cell(f"{c['price_cap_pct']:g}%"), _cell(f"{c['delivery_days']} days"),
                  _cell(f"{c['late_credit_pct']:g}%"), _sources([f"[{c['file']} | Page {c['page']}]"])] for c in a.contracts]
    story += _section("Contracts", "The signed terms of the suppliers involved.",
                      _table(["Contract", "Supplier", "Ends", "Pay within", "Price cap", "Delivery", "Late credit", "Source"],
                             contracts, [26, 36, 20, 16, 14, 17, 15, 30]) if contracts else
                      Paragraph("No contract was found for these suppliers.", SMALL))

    story.append(Paragraph("Recommended actions", HEADING))
    if not a.actions:
        story.append(Paragraph("Nothing needs action: no problems, overpaid items or contracts ending soon were found.", SMALL))
    for number, (text, cites) in enumerate(a.actions, 1):
        story.append(KeepTogether([Paragraph(escape(f"{number}. {text}"), BODY),
                                   *([_sources(cites)] if cites else []), Spacer(1, 1.5 * mm)]))
    return story


def file_name(question: str) -> str:
    words = re.findall(r"[a-z0-9]+", question.lower())
    return f"answer_{'_'.join(words)[:50].strip('_') or 'question'}_{datetime.now():%Y%m%d_%H%M%S}.pdf"


def create_answer_pdf(path: Path, question: str, typed: str, answer: str, evidence: Sequence[Evidence],
                      lookups: Sequence[Lookup], documents: tuple[date, date], analysis: Analysis | None = None,
                      db=None) -> Path:
    story = [
        Paragraph("PROCUREMENT ANALYSIS REPORT" if analysis else "PROCUREMENT ANSWER", LABEL), Spacer(1, 1 * mm),
        Paragraph(escape(question), QUESTION),
        Paragraph(escape(f"Prepared on {_day(datetime.now())} from the company's invoices and contracts dated "
                         f"{_day(documents[0])} to {_day(documents[1])}. Everything was worked out on this computer."), SMALL),
    ]
    if typed and typed.strip() != question.strip():
        story.append(Paragraph(escape(f"You typed: “{typed.strip()}”"), SOURCE))
    if analysis:
        story += [Spacer(1, 3 * mm), Paragraph(escape(f"This analysis covers: {analysis.title}."), SMALL), Spacer(1, 2 * mm),
                  _tiles(analysis)]

    story.append(Paragraph("Answer to your question" if analysis else "Answer", HEADING))
    shown = set()
    for line in filter(None, (line.strip() for line in answer.split("\n"))):
        text, citations = _split(line)
        shown.add(text)
        story.append(KeepTogether([Paragraph(escape(text), BODY), *([_sources(citations.split("] ["))] if citations else []),
                                   Spacer(1, 2 * mm)]))

    if analysis:
        story += analysis_story(db, analysis)

    details = [e for e in dict.fromkeys(evidence) if CITATION.sub("", e.text).strip() not in shown]
    if details:
        story.append(Paragraph("Supporting details", HEADING))
        story.append(Paragraph("Every fact found while answering, with the file and page it comes from.", SMALL))
        story.append(Spacer(1, 2 * mm))
        rows = [[Paragraph(escape(e.text), SMALL), _sources(e.sources)] for e in details]
        table = Table(rows, colWidths=[118 * mm, 56 * mm])
        table.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LINEBELOW", (0, 0), (-1, -1), 0.5, GRID),
                                   ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4)]))
        story.append(table)

    story.append(Paragraph("How this was worked out", HEADING))
    for number, lookup in enumerate(lookups, 1):
        story.append(Paragraph(escape(f"{number}. {lookup.tool.replace('_', ' ').capitalize()} ({_what_was_asked(lookup.arguments)}): "
                                      f"{lookup.outcome}, {lookup.seconds:.1f} seconds."), SMALL))
    story.append(Spacer(1, 2 * mm))
    story.append(Paragraph("All numbers and charts were calculated by code from the documents and checked against them. "
                           "The language model chose where to look and wrote no figures of its own. Each line names the "
                           "file and page it came from.", SMALL))

    def footer(canvas, document) -> None:
        canvas.setFont("Helvetica", 7)
        canvas.setFillColor(colors.HexColor(MUTED))
        canvas.drawString(18 * mm, 9 * mm, "Generated locally from company documents")
        canvas.drawRightString(192 * mm, 9 * mm, f"Page {document.page}")

    path.parent.mkdir(parents=True, exist_ok=True)
    SimpleDocTemplate(str(path), pagesize=A4, title=question[:120], topMargin=15 * mm, bottomMargin=16 * mm,
                      leftMargin=18 * mm, rightMargin=18 * mm).build(story, onFirstPage=footer, onLaterPages=footer)
    return path
