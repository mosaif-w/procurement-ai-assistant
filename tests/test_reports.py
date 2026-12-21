"""The Excel workbook and PDF report, without using the internet."""

from datetime import date, datetime

import pymupdf
import pytest
from openpyxl import Workbook, load_workbook

from procurement_ai.agent import tools as tools_module
from procurement_ai.agent import web
from procurement_ai.agent.assistant import Assistant
from procurement_ai.agent.tools import Toolbox
from procurement_ai.config import DB_PATH, MODELS_DIR
from procurement_ai.reporting.excel_report import Formula, _write

if not (DB_PATH.exists() and MODELS_DIR.exists()):
    pytest.skip("run the ingestion first", allow_module_level=True)


@pytest.fixture(scope="module")
def toolbox():
    return Toolbox()


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    offers = [web.Offer("x", f"https://shop{n}.ae/p", price) for n, price in enumerate((50.0, 60.0, 70.0))]
    monkeypatch.setattr(web, "find_offers", lambda name, reuse_hours=0: (offers, datetime(2026, 12, 17, 12, 0)))
    monkeypatch.setattr(web, "saved_products", lambda hours: set())
    monkeypatch.setattr(web, "recent_misses", lambda hours: set())
    monkeypatch.setattr(tools_module, "REPORTS_DIR", tmp_path)


def test_workbook_has_every_sheet_and_live_formulas(toolbox):
    [path] = toolbox.create_report("excel", "Q3").files
    book = load_workbook(path)
    assert book.sheetnames == ["Summary", "Contract findings", "Anomalies", "Invoices", "Line items", "Market prices", "Forecast"]
    for name in ("Summary", "Invoices", "Line items", "Market prices", "Forecast"):
        assert any(c.data_type == "f" for row in book[name].iter_rows() for c in row), name
    findings = [r for r in book["Contract findings"].iter_rows(min_row=5, values_only=True) if r[0] is not None]
    assert len(findings) == 4 and all("| Page" in r[6] for r in findings)
    assert sum(1 for r in book["Invoices"].iter_rows(min_row=5, values_only=True) if r[0]) == 39


def test_text_from_a_document_cannot_become_a_formula():
    cell = Workbook().active["A1"]
    _write(cell, '=HYPERLINK("http://bad.example")')
    assert cell.data_type == "s"
    _write(cell, Formula("=1+1"))
    assert cell.data_type == "f"


def test_pdf_has_charts_risks_and_sources(toolbox):
    [path] = toolbox.create_report("pdf", "next 30 days").files  # the words describe the forecast, not the audit
    with pymupdf.open(path) as document:
        text = " ".join(" ".join(page.get_text() for page in document).split())
        images = sum(len(page.get_images()) for page in document)
    assert images == 3
    for expected in ("All problems found", "If these problems continue", "Recommendations", "INV-ACM-0016.pdf | Page 1", "August billing - resent.pdf",
                     "INV-PLP-0026", "95% range", "IT Equipment"):
        assert expected in text, expected


def test_no_internet_still_gives_a_report(toolbox, monkeypatch):
    def broken(*_, **__):
        raise ConnectionError("offline")

    monkeypatch.setattr(web, "find_offers", broken)
    assert toolbox.create_report("excel", "Q3").files[0].exists()


@pytest.mark.parametrize("question, suffixes", [
    ("Audit Q3 and export the findings to Excel", [".xlsx"]),
    ("Forecast spend and generate a PDF executive report", [".pdf"]),
    ("Which PDF has the Acme contract?", []),
])
def test_forgotten_report_is_created(toolbox, question, suffixes):
    from tests.test_agent import ScriptedModel

    model = ScriptedModel([("compliance_auditor", {"period": "Q3"})], [])
    assert [p.suffix for p in Assistant(toolbox, model).ask(question).files] == suffixes


def test_report_dates_follow_the_request(toolbox):
    assert toolbox.catalogue.period("Q3") == (date(2026, 7, 1), date(2026, 9, 30))
    assert "2026-07-01_to_2026-09-30" in toolbox.create_report("excel", "Q3").files[0].name


def test_forecast_for_all_categories_gives_the_total_first_and_the_file_last(toolbox):
    """The model once asked for category "all", was refused, and then reported one random category."""
    from tests.test_agent import ScriptedModel

    model = ScriptedModel([("create_report", {"format": "pdf"})], [("spend_forecast", {"category": "all"})], [])
    lines = Assistant(toolbox, model).ask("Forecast total spend and generate a PDF report").text.split("\n")
    assert "Total spend forecast" in lines[0] and "biggest cost driver" in lines[1] and "saved as" in lines[-1]


def test_forecast_for_one_category_still_shows_the_total(toolbox):
    texts = [fact.text for fact in toolbox.spend_forecast("Packaging").facts]
    assert texts[0].startswith("Packaging") and any("Total spend forecast" in text for text in texts)


def test_pdf_of_one_answer_holds_the_question_answer_and_sources(tmp_path):
    from procurement_ai.reporting.answer_pdf import Evidence, Lookup, create_answer_pdf

    path = create_answer_pdf(
        tmp_path / "answer.pdf", "How much did we spend with Acme in Q3?", "acme q3 pdf pls",
        "- Acme Corporation Ltd, 2026-07-01 to 2026-09-30: AED 111,405.55 before VAT. [INV-ACM-0014.pdf | Page 1]",
        [Evidence("Acme Corporation Ltd, 2026-07-01 to 2026-09-30: AED 111,405.55 before VAT.", ("[INV-ACM-0014.pdf | Page 1]",)),
         Evidence("Acme had 6 invoices in Q3.", ("[INV-ACM-0015.pdf | Page 1]",))],
        [Lookup("purchase_totals", {"vendor": "Acme", "period": "Q3"}, "2 facts", 0.4)], (date(2026, 1, 3), date(2026, 12, 15)))
    with pymupdf.open(path) as document:
        text = " ".join(" ".join(page.get_text() for page in document).split())
    for expected in ("How much did we spend with Acme in Q3?", "acme q3 pdf pls", "AED 111,405.55", "INV-ACM-0014.pdf | Page 1",
                     "Supporting details", "Acme had 6 invoices in Q3.", "Purchase totals (vendor: Acme, period: Q3)"):
        assert expected in text, expected
    assert text.count("AED 111,405.55") == 1  # a fact already in the answer is not repeated below it


def test_savings_forecast_adds_up(toolbox, monkeypatch):
    """Shops sell the toner cheaper than we pay; every other item has too few shops to judge."""
    toner = "HP 26A Black Toner Cartridge CF226A"
    shops = [web.Offer("x", f"https://shop{n}.ae/p", price) for n, price in enumerate((380.0, 400.0, 420.0))]
    monkeypatch.setattr(web, "find_offers", lambda name, reuse_hours=0: (shops if name == toner else [], datetime(2026, 12, 18)))
    facts = [fact.text for fact in toolbox.savings_forecast().facts]
    now = toolbox.forecast_report.total_aed.expected
    assert facts[0].startswith(f"Keep buying as now: spend for 2026-12-16 to 2027-01-14 is forecast at AED {now:,.0f}")
    assert "Paying no more than the middle online price" in facts[1] and "from 1 item we pay more for" in facts[1]
    assert facts[2].startswith(toner) and "The middle price at 3 shops is AED 400.00 with VAT" in facts[2]
    assert any("had too few shops online to judge" in text for text in facts)
