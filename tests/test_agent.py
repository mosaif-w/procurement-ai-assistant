"""The assistant's safety rules. A scripted stand-in plays the language model, so these are fast and exact."""

import json
import time
from datetime import date, datetime
from types import SimpleNamespace

import pymupdf
import pytest

from procurement_ai.agent import assistant as agent
from procurement_ai.agent import web
from procurement_ai.agent.assistant import Assistant, find_problem, unsupported_numbers
from procurement_ai.agent.lookup import NotFound
from procurement_ai.agent.safe_sql import UnsafeSql, run_query
from procurement_ai.agent.tools import Fact, Toolbox, ToolResult
from procurement_ai.config import DB_PATH, MODELS_DIR, RAW_DIR, ROOT

if not (DB_PATH.exists() and MODELS_DIR.exists()):
    pytest.skip("run the ingestion first", allow_module_level=True)


class ScriptedModel:
    """Returns prepared replies: a list of (tool, arguments) calls, or a dict as the written answer."""

    def __init__(self, *replies, repeat_last=False):
        self.replies, self.repeat_last, self.count = list(replies), repeat_last, 0
        self.meaning, self.conversation = "OK", ""
        self.picks, self.verdict = "1, 2, 3, 4, 5, 6, 7, 8, 9, 10", '"yes"'

    def chat(self, stream=False, **options):
        if options["messages"][0]["content"].startswith("You read a message"):  # "what does the person mean?"
            self.conversation = options["messages"][1]["content"]
            return SimpleNamespace(message=SimpleNamespace(content=self.meaning, tool_calls=None))
        if options["messages"][0]["content"] == agent.PICKING_RULES:  # "which facts answer the question?"
            return SimpleNamespace(message=SimpleNamespace(content=self.picks, tool_calls=None))
        if options["messages"][0]["content"] in (agent.STATEMENT_RULES, agent.QUESTION_RULES):
            return SimpleNamespace(message=SimpleNamespace(content=self.verdict, tool_calls=None))
        reply = self._next()
        return (part for part in [reply]) if stream else reply

    def _next(self):
        self.count += 1
        reply = self.replies[0] if self.repeat_last and len(self.replies) == 1 else self.replies.pop(0)
        if isinstance(reply, dict):
            return SimpleNamespace(message=SimpleNamespace(content=json.dumps(reply), tool_calls=None))
        calls = [SimpleNamespace(function=SimpleNamespace(name=n, arguments=a)) for n, a in reply]
        return SimpleNamespace(message=SimpleNamespace(content="", tool_calls=calls))


@pytest.fixture(scope="module")
def tools():
    return Toolbox()


def ask(tools, question, *replies, **options):
    model = ScriptedModel(*replies, **options)
    return Assistant(tools, model).ask(question), model


# --- Loops, failures and timeouts --------------------------------------------------------

def test_same_call_again_stops_the_loop(tools):
    answer, model = ask(tools, "Q3 audit, then stop", [("compliance_auditor", {"period": "Q3"})], repeat_last=True)
    assert (answer.stopped_by, len(answer.steps), model.count) == ("repeated calls", 1, 2)


def test_endless_new_calls_hit_the_step_limit(tools):
    calls = [[("compliance_auditor", {"period": f"last {n} days"})] for n in range(1, 50)]
    answer, model = ask(tools, "audit, then audit again", *calls)
    assert (answer.stopped_by, model.count) == ("step limit", agent.MAX_STEPS)


def test_broken_unknown_and_slow_tools_do_not_crash(tools, monkeypatch):
    def broken():
        raise RuntimeError("disk on fire")

    monkeypatch.setattr(agent, "TOOL_TIMEOUT", 0.2)
    monkeypatch.setitem(tools.functions, "broken", broken)
    monkeypatch.setitem(tools.functions, "slow", lambda: time.sleep(1))
    answer, _ = ask(tools, "anything", [("broken", {}), ("slow", {}), ("no_such_tool", {})], [])
    assert [s.outcome for s in answer.steps] == [
        "broken failed: disk on fire", "slow took too long and was stopped.", "There is no tool called no_such_tool."]
    assert not answer.answered


def test_model_not_running_is_reported(tools):
    class Offline:
        def chat(self, **_):
            raise ConnectionError("refused")

    answer = Assistant(tools, Offline()).ask("anything")
    assert (answer.answered, answer.stopped_by) == (False, "model unavailable")


def test_answering_from_memory_is_not_allowed(tools):
    """With no tool call, the assistant searches the documents by itself."""
    answer, _ = ask(tools, "What is the parental leave policy?", [], [])
    assert [s.tool for s in answer.steps] == ["hybrid_doc_search"]
    assert not answer.answered


# --- Checking the written answer ---------------------------------------------------------

FACTS = [Fact("The Buyer shall pay within 45 days (Net 45).", ("[A.pdf | Page 1]",)),
         Fact("Total due 1,234.50 on 2026-08-07.", ("[B.pdf | Page 2]",))]


def draft(**changes):
    return {"quote": "pay within 45 days", "found": True, "answer": "Within 45 days.", "sources": [1], **changes}


@pytest.mark.parametrize("change, problem", [
    ({}, ""),
    ({"answer": "Within 60 days."}, "60"),
    ({"answer": "Total 1,234.50."}, "1234.5"),        # true, but not in the source it names
    ({"quote": "pay within ninety days"}, "quote"),
    ({"quote": ""}, "quote"),
    ({"sources": []}, "source"),
    ({"sources": [9]}, "source"),
])
def test_bad_drafts_are_rejected(change, problem):
    found = find_problem(draft(**change), "When do we pay?", FACTS)
    assert (found == "") if not problem else (problem in found)


def test_number_formats_and_rounding():
    evidence = "AED 1,234.56 on 2026-08-07"
    assert unsupported_numbers("1234.56, about 1,235, on 7 August 2026", evidence) == set()
    assert unsupported_numbers("1,236", evidence) == {"1236"}


def test_made_up_number_is_never_shown(tools):
    lie = draft(quote="Payment Terms", answer="The fee is 987654.")
    answer, _ = ask(tools, "When must we pay Falcon Crest?",
                    [("hybrid_doc_search", {"query": "payment terms", "vendor": "Falcon Crest"})], [], lie, lie)
    assert not answer.answered and "987654" not in answer.text


def test_unknown_supplier_is_refused_before_the_model_writes(tools):
    answer, model = ask(tools, "What are the payment terms in our contract with Orion Trading?",
                        [("hybrid_doc_search", {"query": "contract payment terms"})], [])
    assert not answer.answered and "Orion" in answer.text and model.count == 2


# --- Names, items and periods ------------------------------------------------------------

def test_suppliers(tools):
    for name in ("Acme", "acme corp", "ACME Corporation Ltd"):
        assert tools.catalogue.vendor(name)[1] == "Acme Corporation Ltd"
    for name in ("Orion Trading", "Trading", ""):
        with pytest.raises(NotFound):
            tools.catalogue.vendor(name)


def test_items(tools):
    for text, sku in (("HP 26A toner", "IT-TON-26A"), ("it-mou-185", "IT-MOU-185"), ("Dell monitors", "IT-MON-P24")):
        assert tools.catalogue.item(text).sku == sku
    for text in ("iPhone 17", "Logitech"):  # unknown, and ambiguous
        with pytest.raises(NotFound):
            tools.catalogue.item(text)


@pytest.mark.parametrize("text, expected", [
    ("Q3", (date(2026, 7, 1), date(2026, 9, 30))),
    ("August 2026", (date(2026, 8, 1), date(2026, 8, 31))),
    ("last 90 days", (date(2026, 9, 17), date(2026, 12, 15))),
    ("2026-07-01 to 2026-07-31", (date(2026, 7, 1), date(2026, 7, 31))),
])
def test_periods(tools, text, expected):
    assert tools.catalogue.period(text) == expected


def test_unknown_names_are_spotted(tools):
    assert tools.catalogue.unknown_names("What does our contract with Microsoft say?") == ["Microsoft"]
    assert tools.catalogue.unknown_names("Export Acme and Palmline invoices for Q3 to Excel.") == []


# --- SQL and the web ---------------------------------------------------------------------

@pytest.mark.parametrize("sql", [
    "DELETE FROM invoices", "SELECT 1; DROP TABLE invoices", "SELECT * FROM sqlite_master", "SELECT name FROM vendors",
    "SELECT load_extension('x')", "PRAGMA query_only = OFF", "ATTACH DATABASE 'x.db' AS x",
    "WITH x AS (SELECT 1) INSERT INTO vendors (name) SELECT 'x'",
])
def test_dangerous_sql_is_refused(sql):
    with pytest.raises((UnsafeSql, ValueError)):
        run_query(DB_PATH, sql)


def test_endless_sql_is_stopped(monkeypatch):
    monkeypatch.setattr("procurement_ai.agent.safe_sql.MAX_SECONDS", 0.2)
    with pytest.raises(TimeoutError):
        run_query(DB_PATH, "SELECT COUNT(*) FROM v_line_items a, v_line_items b, v_line_items c, v_line_items d")


def test_totals_list_the_pages_they_came_from():
    result = run_query(DB_PATH, "SELECT SUM(total_aed) FROM v_invoices WHERE invoice_number = 'INV-BDC-0016'")
    assert (result.rows, result.sources) == ([(14778.37,)], [("invoices/INV-BDC-0016.pdf", 2)])


def test_internal_names_never_reach_the_web(tools, monkeypatch):
    monkeypatch.setattr(web, "search_web", lambda *_: pytest.fail("something was sent to the web"))
    for query in ("Palmline Packaging news", "price on INV-ACM-0016"):
        assert "internal" in tools.live_web_research(query).note


def test_market_comparison_is_calculated_by_code(tools, monkeypatch):
    offers = [web.Offer("x", f"https://shop{n}.ae/p", price) for n, price in enumerate((100.0, 200.0, 300.0))]
    monkeypatch.setattr(web, "find_offers", lambda *_, **__: (offers, datetime(2026, 12, 17, 12, 0)))
    texts = [f.text for f in tools.compare_market_price("IT-TON-26A").facts]
    assert "middle price is AED 200.00" in texts[1] and "overpaying" in texts[2]


def test_no_internet_still_gives_our_own_price(tools, monkeypatch):
    def offline(*_, **__):
        raise ConnectionError("no search engine could be reached")

    monkeypatch.setattr(web, "find_offers", offline)
    result = tools.compare_market_price("IT-TON-26A")
    assert "we paid" in result.facts[0].text and "not available" in result.facts[1].text


def test_only_the_same_product_is_compared():
    assert web.same_product("HP 26A Black Toner Cartridge CF226A", "HP 26A LaserJet Toner")
    assert not web.same_product("HP 26A Black Toner Cartridge CF226A", "HP 59A LaserJet Toner")
    assert not web.same_product("Logitech M185 Wireless Mouse", "Logitech M720 Wireless Mouse")


def test_price_is_read_from_shop_data():
    html = ('<script type="application/ld+json">{"@type": "Product", "name": "HP 26A", '
            '"offers": {"price": "1,485.00", "priceCurrency": "AED"}}</script>')
    assert web.extract_product(html) == ("HP 26A", 1485.0)
    assert web.extract_product("<p>AED 5</p>") is None


def test_facts_shown_word_for_word(tools, monkeypatch):
    fact = Fact("Exactly 3 problems.", ("[A.pdf | Page 1]",), complete=True)
    monkeypatch.setitem(tools.functions, "compliance_auditor", lambda: ToolResult([fact]))
    answer, _ = ask(tools, "audit", [("compliance_auditor", {})], [])
    assert answer.text == "- Exactly 3 problems. [A.pdf | Page 1]"


@pytest.mark.parametrize("where, ok", [
    ("sku = 'A' AND invoice_date LIKE '2026-07-%' OR invoice_date LIKE '2026-08-%'", False),
    ("sku = 'A' AND (invoice_date LIKE '2026-07-%' OR invoice_date LIKE '2026-08-%')", True),
    ("sku = 'A' OR sku = 'B'", True),
    ("sku = 'A' AND invoice_date BETWEEN '2026-07-01' AND '2026-09-30'", True),
    ("(sku = 'A' AND line_no = 1 OR sku = 'B')", False),
    ("description = 'this AND that' OR sku = 'A'", True),
])
def test_and_or_trap_is_refused(where, ok):
    sql = f"SELECT SUM(quantity) FROM v_line_items WHERE {where}"
    if ok:
        run_query(DB_PATH, sql)
    else:
        with pytest.raises(ValueError, match="brackets"):
            run_query(DB_PATH, sql)


def test_double_counting_join_is_refused():
    with pytest.raises(ValueError, match="several times"):
        run_query(DB_PATH, "SELECT SUM(i.total_aed) FROM v_invoices i JOIN v_line_items l USING (invoice_number)")


def test_contract_citation_follows_the_clause():
    def pages(column):
        return [p for _, p in run_query(DB_PATH, f"SELECT {column} FROM v_contracts WHERE reference = 'CON-PLP-2025'").sources]

    assert (pages("net_days"), pages("delivery_days"), pages("end_date, delivery_days")) == ([1], [2], [1, 2])


def test_purchase_totals_match_the_answer_key(tools):
    key = json.loads((ROOT / "tests" / "golden" / "answer_key.json").read_text(encoding="utf-8"))
    q3 = [i for i in key["invoices"] if "2026-07-01" <= i["date"] <= "2026-09-30"]
    units = sum(l["qty"] for i in q3 for l in i["lines"] if l["sku"] == "CL-DET-4L")
    assert f": {units:,} units" in tools.purchase_totals(item="Dettol", period="Q3").facts[0].text
    acme = sum(float(i["total"]) for i in q3 if i["vendor"].startswith("Acme"))
    assert f"AED {acme:,.2f} including VAT" in tools.purchase_totals(vendor="Acme", period="Q3").facts[0].text
    assert tools.purchase_totals(vendor="Acme", period="2024").facts == []
    ranking = tools.purchase_totals(rank_by="supplier").facts[0].text
    assert "1. Palmline Packaging Industries" in ranking


def test_a_single_invoice_is_cited_alone():
    result = run_query(DB_PATH, "SELECT invoice_number, total_aed FROM v_invoices WHERE vendor LIKE 'Falcon%' "
                                "ORDER BY total_aed DESC LIMIT 1")
    [(file, page)] = result.sources
    with pymupdf.open(RAW_DIR / file) as document:  # the total must really be printed on the cited page
        assert f"{result.rows[0][1]:,.2f}" in document[page - 1].get_text()


def test_anomalies_can_be_limited_to_one_kind(tools):
    facts = tools.anomaly_scan(kind="duplicates").facts
    assert len(facts) == 3 and all("Duplicate billing" in f.text for f in facts[1:])


# --- Speed and choosing the right facts --------------------------------------------------------

def test_model_is_cut_off_when_it_starts_chatting(tools):
    """Its sentence would never be shown, and every word costs time."""
    read = []

    def words():
        for word in ("The", " total", " is", " 5"):
            read.append(word)
            yield SimpleNamespace(message=SimpleNamespace(content=word, tool_calls=None))

    assistant = Assistant(tools, SimpleNamespace(chat=lambda **_: words()))
    assert assistant._plan([]) == [] and read == ["The"]


def test_facts_that_miss_the_question_are_replaced_by_a_search(tools):
    model = ScriptedModel([("compliance_auditor", {"vendor": "Palmline"})], [],
                          {"a_quote": "reject defective goods within 14 days", "b_found": True, "c_answer": "Within 14 days.", "d_sources": [1]})
    model.picks = "0"
    answer = Assistant(tools, model).ask("Within how many days can we reject defective goods from Palmline?")
    assert "discrepancies" not in answer.text
    assert not answer.answered or "14 days" in answer.text


def test_supplier_nobody_mentioned_is_ignored(tools):
    call = [("purchase_totals", {"vendor": "Falcon Crest Office Supplies LLC", "item": "ergonomic mesh chair"})]
    answer, _ = ask(tools, "What average price did we pay for the mesh chair?", call, [])
    assert answer.answered and "Falcon" not in answer.text and "contract price" in answer.text
    for text, named in (("spend with Falcon Crest", True), ("spend with Falcn Crest", True), ("spend on chairs", False)):
        assert tools.catalogue.names_vendor(text, "Falcon Crest Office Supplies LLC") is named


@pytest.mark.parametrize("number", ["INV-BDC-0022", "INV-FCO-0017", "INV-ZFT-0017", "INV-PLP-0012"])
def test_invoice_lookup_matches_the_answer_key(tools, number):
    key = json.loads((ROOT / "tests" / "golden" / "answer_key.json").read_text(encoding="utf-8"))
    invoice = next(i for i in key["invoices"] if i["invoice"] == number)
    text = " ".join(fact.text for fact in tools.invoice_lookup(number).facts)
    for expected in (invoice["date"], f"{float(invoice['total']):,.2f}", f"{float(invoice['vat']):,.2f}",
                     f"within {invoice['net_days']} days"):
        assert expected in text
    assert ("breaks the contract" in text) == (number == "INV-FCO-0017")
    assert ("payable only once" in text) == (number == "INV-ZFT-0017")


def test_invoice_lookup_compares_one_item_and_admits_gaps(tools):
    text = " ".join(f.text for f in tools.invoice_lookup("inv-bdc-0022", "Dettol").facts)
    assert "126.96" in text and "38.0% above" in text and "up to 6% above, so this price is not allowed" in text
    assert "price is allowed" in " ".join(f.text for f in tools.invoice_lookup("INV-ZFT-0012", "Office Desk").facts)
    assert "does not exist" in tools.invoice_lookup("INV-ACM-0999").note
    assert "is not on" in tools.invoice_lookup("INV-BDC-0022", "HP 26A toner").note


@pytest.mark.parametrize("question, rank_by", [
    ("In October, which item did we buy the most units of?", "item"), ("Who are our top 3 suppliers?", "supplier"),
    ("Spend by category in Q2", "category"), ("How much did we spend?", "month"),
])
def test_ranking_follows_the_question(tools, question, rank_by):
    """The model once ranked by month when an item was asked for."""
    assert Assistant(tools, ScriptedModel())._repair("purchase_totals", {"rank_by": "month"}, question, [])[1]["rank_by"] == rank_by


def test_only_useful_facts_are_shown(tools):
    model = ScriptedModel([("invoice_lookup", {"invoice": "INV-SHP-0009"})], [])
    model.picks = "3"
    answer = Assistant(tools, model).ask("What is the total of INV-SHP-0009?")
    assert answer.text.startswith("- INV-SHP-0009 total") and answer.text.count("\n") == 0


def test_overlooked_fact_is_added(tools):
    """The model once picked the invoice date when asked how many boxes of tissue were billed."""
    model = ScriptedModel([("invoice_lookup", {"invoice": "INV-BDC-0009"})], [])
    model.picks = "1"
    assert "Kleenex" in Assistant(tools, model).ask("How many boxes of Kleenex facial tissue were billed on INV-BDC-0009?").text


def test_source_without_the_quoted_number_is_not_cited():
    facts = [Fact("Blue Dune, tax number 123456", ("[a | Row 1]",)), Fact("Blue Dune Cleaning, tax number missing", ("[a | Row 2]",))]
    assert agent._supporting("The tax number is 123456.", "What is the tax number?", facts) == facts[:1]
    assert agent._supporting("It is confidential.", "Is it secret?", facts) == facts


def test_true_number_in_a_false_sentence_is_refused(tools):
    """Every number in this sentence is real, but no document says that anything was paid."""
    claim = {"a_quote": "19,151.38", "b_found": True, "c_answer": "AED 19,151.38 has already been paid.", "d_sources": [1]}
    model = ScriptedModel([("hybrid_doc_search", {"query": "INV-PLP-0014 total"})], [], claim)
    model.verdict = '"no"'
    answer = Assistant(tools, model).ask("How much of INV-PLP-0014 has already been paid?")
    assert not answer.answered and "19,151.38" not in answer.text


def test_simple_question_needs_only_one_choice_of_tools(tools):
    for question, rounds in (("How much did we spend in Q2?", 1), ("How much did we spend in Q2, and on what?", 2)):
        _, model = ask(tools, question, [("purchase_totals", {"period": "Q2"})], [])
        assert model.count == rounds


def test_ranking_by_units_differs_from_ranking_by_money(tools):
    by_units = tools.purchase_totals(period="October 2026", rank_by="item", rank_measure="units").facts[0].text
    by_money = tools.purchase_totals(period="October 2026", rank_by="item").facts[0].text
    assert "1. Corrugated Carton Box" in by_units and "1. Dettol" in by_money
