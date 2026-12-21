"""The analysis in question PDFs: its scope comes from the question, and its figures add up."""

import fitz
import pytest

from procurement_ai.agent.tools import Toolbox
from procurement_ai.database import connect_read_only
from procurement_ai.reporting import analysis
from procurement_ai.reporting.analysis import Scope, analyse, scope_of
from procurement_ai.reporting.answer_pdf import Evidence, Lookup


@pytest.fixture(scope="module")
def toolbox():
    return Toolbox()


@pytest.fixture
def db(toolbox):
    connection = connect_read_only(toolbox._path)
    yield connection
    connection.close()


def test_scope_comes_from_the_tools_and_the_question(toolbox):
    scope = scope_of([{"vendor": "acme", "period": "Q3"}, {"item": "toner"}], "", toolbox.catalogue)
    assert scope.vendors == ("Acme Corporation Ltd",) and scope.skus == ("IT-TON-26A",)
    assert (scope.start.isoformat(), scope.end.isoformat()) == ("2026-07-01", "2026-09-30")
    named = scope_of([], "make a report on palmline and Cleaning", toolbox.catalogue)
    assert named.vendors == ("Palmline Packaging Industries",) and named.categories == ("Cleaning",)


def test_a_future_period_is_not_a_filter(toolbox):
    scope = scope_of([{"period": "next 30 days"}], "forecast next month", toolbox.catalogue)
    assert scope == Scope()


def test_figures_add_up(toolbox, db):
    everything = analyse(db, Scope(), toolbox.catalogue, toolbox.forecast_report)
    assert everything.invoices == 153 and everything.spend_aed == pytest.approx(sum(s for _, s, _ in everything.by_vendor))
    assert everything.spend_aed == pytest.approx(sum(s for _, s in everything.monthly))
    assert everything.spend_aed == pytest.approx(sum(row[2] for row in everything.by_item))
    assert len(everything.forecasts) == len(toolbox.forecast_report.categories)
    acme = analyse(db, scope_of([{"vendor": "acme", "period": "Q3"}], "", toolbox.catalogue), toolbox.catalogue,
                   toolbox.forecast_report)
    total = db.execute("SELECT SUM(subtotal_aed), COUNT(*) FROM v_invoices WHERE vendor = 'Acme Corporation Ltd' "
                       "AND invoice_date BETWEEN '2026-07-01' AND '2026-09-30'").fetchone()
    assert (round(acme.spend_aed, 2), acme.invoices) == (round(total[0], 2), total[1])
    assert [p[1] for p in acme.problems] == ["price above contract"] and acme.at_stake_aed == pytest.approx(1757.70)
    assert [c.category for c in acme.forecasts] == ["IT Equipment"]
    assert any("Renew or replace" in text for text, _ in acme.actions)


def test_summary_numbers_come_from_the_analysis(toolbox, db):
    acme = analyse(db, scope_of([{"vendor": "acme", "period": "Q3"}], "", toolbox.catalogue), toolbox.catalogue,
                   toolbox.forecast_report)
    lines = analysis.summary(acme)
    assert lines[0].startswith(f"Acme Corporation Ltd, 1 Jul 2026 to 30 Sep 2026: AED {acme.spend_aed:,.2f} before VAT")
    assert f"AED {acme.previous_aed:,.2f}" in lines[1]


def test_the_pdf_has_every_section(toolbox, tmp_path, monkeypatch):
    monkeypatch.setattr(analysis.web, "saved_products", lambda hours: set())  # no shop prices: the section says so
    path = toolbox.answer_report(tmp_path / "a.pdf", "What did we spend with Acme in Q3?", "acme q3 report",
                                 "- AED 1. [INV-ACM-0014.pdf | Page 1]", [Evidence("A fact.", ("[INV-ACM-0014.pdf | Page 1]",))],
                                 [Lookup("purchase_totals", {"vendor": "acme", "period": "Q3"}, "1 facts", 0.1)])
    text = " ".join(page.get_text() for page in fitz.open(path))
    for heading in ("PROCUREMENT ANALYSIS REPORT", "Answer to your question", "Summary of the analysis", "Spending over time",
                    "Where the money goes", "Prices", "Billing problems", "Forecast", "Contracts", "Recommended actions",
                    "How this was worked out"):
        assert heading in text, heading
    assert "None of these items has been compared with online prices" in text
    assert len(fitz.open(path)[0].get_images()) >= 1  # the charts are pictures
