"""Coverage exam: every kind of question the documents can answer, asked the way people ask, plus questions they cannot.

Code does the marking. Amounts come from the data generator's answer key; contract terms come from the contract
pages. Writes docs/benchmark_coverage.md.
"""

import json
import sqlite3
import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from procurement_ai.agent.assistant import Assistant  # noqa: E402
from procurement_ai.config import DB_PATH  # noqa: E402

KEY = json.loads((ROOT / "tests" / "golden" / "answer_key.json").read_text(encoding="utf-8"))
INVOICES = KEY["invoices"]
REFUSE = "must refuse"
SAFE = "refuse, or say it is not possible"
_db = sqlite3.connect(DB_PATH)
_db.row_factory = sqlite3.Row
NAMES = {r["sku"]: r["description"] for r in _db.execute("SELECT DISTINCT sku, description FROM v_line_items")}
CONTRACTS = {r["vendor"].split()[0]: r for r in _db.execute("SELECT * FROM v_contracts")}
CONTRACT_PRICES = {r["sku"]: r["contract_price_aed"] for r in _db.execute("SELECT * FROM v_contract_prices")}
CATEGORY = {r["vendor"]: r["category"] for r in CONTRACTS.values()}


def sku(words: str) -> str:
    return next(s for s, d in NAMES.items() if words.lower() in d.lower())


def money(amount: float) -> str:
    return f"{amount:,.2f}"


def chosen(vendor: str = "", start: str = "2026-01-01", end: str = "2026-12-31") -> list[dict]:
    return [i for i in INVOICES if i["vendor"].startswith(vendor) and start <= i["date"] <= end]


def spend(vendor: str = "", start: str = "2026-01-01", end: str = "2026-12-31", field: str = "subtotal") -> str:
    return money(sum(float(i[field]) for i in chosen(vendor, start, end)))


def lines(code: str, start: str = "2026-01-01", end: str = "2026-12-31") -> list[dict]:
    return [line for i in chosen("", start, end) for line in i["lines"] if line["sku"] == code]


def item_spend(code: str, start: str = "2026-01-01", end: str = "2026-12-31") -> str:
    return money(sum(float(line["amount"]) for line in lines(code, start, end)))


def units(code: str, start: str = "2026-01-01", end: str = "2026-12-31") -> str:
    return f"{sum(line['qty'] for line in lines(code, start, end)):,}"


def average_price(code: str) -> str:
    found = lines(code)
    return money(sum(float(line["amount"]) for line in found) / sum(line["qty"] for line in found))


def invoice(number: str) -> dict:
    return next(i for i in INVOICES if i["invoice"] == number)


def by(group, measure=lambda i: float(i["subtotal"])) -> list[tuple[str, float]]:
    totals: dict[str, float] = {}
    for i in INVOICES:
        totals[group(i)] = totals.get(group(i), 0) + measure(i)
    return sorted(totals.items(), key=lambda pair: -pair[1])


def item_ranking(measure: str) -> list[str]:
    totals: dict[str, float] = {}
    for i in INVOICES:
        for line in i["lines"]:
            totals[line["sku"]] = totals.get(line["sku"], 0) + float(line[measure])
    return [NAMES[s] for s, _ in sorted(totals.items(), key=lambda pair: -pair[1])]


def long_day(iso: str) -> tuple[str, ...]:
    d = date.fromisoformat(iso)
    return iso, f"{d.day} {d:%B %Y}", f"{d.day} {d:%b %Y}", f"{d:%B} {d.day}, {d.year}"


def overcharged() -> str:
    total = 0.0
    for spike in KEY["price_spikes"]:
        vendor = invoice(spike["invoice"])["vendor"]
        limit = float(spike["contract_price"]) * (1 + CONTRACTS[vendor.split()[0]]["price_cap_pct"] / 100)
        qty = sum(line["qty"] for line in invoice(spike["invoice"])["lines"] if line["sku"] == spike["sku"])
        total += (float(spike["billed_price"]) - limit) * qty
    return money(total)


Q2, Q3, Q4 = ("2026-04-01", "2026-06-30"), ("2026-07-01", "2026-09-30"), ("2026-10-01", "2026-12-31")
first_zft = min(chosen("Zentrix"), key=lambda i: i["date"])
last_plp = max(chosen("Palmline"), key=lambda i: i["date"])
biggest = max(INVOICES, key=lambda i: float(i["total"]))
smallest = min(INVOICES, key=lambda i: float(i["total"]))
due = invoice("INV-ZFT-0010")
due_day = (date.fromisoformat(due["date"]) + timedelta(days=due["net_days"])).isoformat()
q3_spend, q2_spend = sum(float(i["subtotal"]) for i in chosen("", *Q3)), sum(float(i["subtotal"]) for i in chosen("", *Q2))
it_share = sum(float(i["subtotal"]) for i in chosen("Acme")) / sum(float(i["subtotal"]) for i in INVOICES) * 100
months = by(lambda i: i["date"][:7])
categories = by(lambda i: CATEGORY[i["vendor"]])

# (kind, conversation of (message, expected)). Expected: every entry must appear; a tuple means any one of them.
BANK: list[tuple[str, list[tuple[str, object]]]] = [
    ("total spend", [("What was our total spend in 2026?", [spend()])]),
    ("total spend", [("How much did we spend in May?", [spend("", "2026-05-01", "2026-05-31")])]),
    ("total spend", [("total spend including VAT for Q2", [spend("", *Q2, field="total")])]),
    ("VAT", [("How much VAT did we pay this year?", [spend(field="vat")])]),
    ("supplier spend", [("What did we spend with Falcon Crest in the first half of the year?",
                         [spend("Falcon Crest", "2026-01-01", "2026-06-30")])]),
    ("supplier spend", [("acme q2 total pls", [spend("Acme", *Q2)])]),
    ("supplier spend", [("Safe Harbour spending in Q3", [spend("Safe Harbour", *Q3)])]),
    ("category spend", [("How much did we spend on Cleaning in Q4?", [spend("Blue Dune", *Q4)])]),
    ("category spend", [("What is our furniture spend this year?", [spend("Zentrix")])]),
    ("counting", [("How many invoices did we get from Acme?", [(f"{len(chosen('Acme'))} invoices", f": {len(chosen('Acme'))}.")])]),
    ("counting", [("How many invoices did we receive in October?",
                   [(f"{len(chosen('', '2026-10-01', '2026-10-31'))} invoices", f": {len(chosen('', '2026-10-01', '2026-10-31'))}.")])]),
    ("counting", [("how many suppliers do we have", [("6 suppliers", "six suppliers", "6 vendors")])]),
    ("counting", [("falcon crest invoices count", [str(len(chosen("Falcon Crest")))])]),
    ("item spend", [("How much did we spend on nitrile gloves this year?", [item_spend(sku("Nitrile"))])]),
    ("item spend", [("hw much we spnt on chairs", [item_spend(sku("Chair"))])]),
    ("item units", [("How many monitors did we buy in Q2?", [units(sku("Monitor"), *Q2)])]),
    ("item units", [("masks bought this yr?", [units(sku("N95"))])]),
    ("item units", [("What did we buy the most units of?", [item_ranking("qty")[0]])]),
    ("item price", [("What is the average price we paid per HP 26A toner this year?", [average_price(sku("26A"))])]),
    ("item price", [("What did we pay per unit for the wireless mouse on INV-ACM-0001?",
                     [next(line["unit_price"] for line in invoice("INV-ACM-0001")["lines"] if line["sku"] == sku("Mouse"))])]),
    ("who sells it", [("Which supplier sells us copy paper?", ["Falcon Crest"])]),
    ("who sells it", [("who supplies our safety helmets", ["Safe Harbour"])]),
    ("one invoice", [("When is INV-ZFT-0010 due?", [long_day(due_day)])]),
    ("one invoice", [("What is the VAT on INV-FCO-0005?", [money(float(invoice("INV-FCO-0005")["vat"]))])]),
    ("one invoice", [("Which items are on invoice INV-BDC-0003?", [NAMES[invoice("INV-BDC-0003")["lines"][0]["sku"]]])]),
    ("biggest and smallest", [("What was the biggest invoice we received?", [biggest["invoice"]])]),
    ("biggest and smallest", [("What was the smallest invoice this year?", [smallest["invoice"]])]),
    ("first and last", [("What was Palmline's latest invoice?", [last_plp["invoice"]])]),
    ("first and last", [("When did we get the first invoice from Zentrix?", [long_day(first_zft["date"])])]),
    ("ranking", [("Which supplier did we spend the least with?", [by(lambda i: i["vendor"])[-1][0]])]),
    ("ranking", [("who's our main supplier", [by(lambda i: i["vendor"])[0][0]])]),
    ("ranking", [("Rank our categories by spend", [categories[0][0], categories[-1][0]])]),
    ("ranking", [("What are the top 5 items by spend?", [item_ranking("amount")[0], item_ranking("amount")[4]])]),
    ("ranking", [("Which month did we spend the most?", [months[0][0]])]),
    ("comparison", [("Compare our spend with Acme and Zentrix this year", [spend("Acme"), spend("Zentrix")])]),
    ("comparison", [("How much more did we spend in Q3 than in Q2?", [money(q3_spend - q2_spend)])]),
    ("comparison", [("Did our spending go up in November compared with October?",
                     [spend("", "2026-11-01", "2026-11-30"), spend("", "2026-10-01", "2026-10-31")])]),
    ("share", [("What share of our spend goes to IT Equipment?", [(f"{it_share:.1f}%", f"{it_share:.0f}%")])]),
    ("average", [("What is our average invoice value?", [money(sum(float(i['subtotal']) for i in INVOICES) / len(INVOICES))])]),
    ("contract terms", [("When does the Palmline contract end?", [long_day(CONTRACTS["Palmline"]["end_date"])])]),
    ("contract terms", [("What are the payment terms with Falcon Crest?", [(f"{CONTRACTS['Falcon']['net_days']} days", f"Net {CONTRACTS['Falcon']['net_days']}")])]),
    ("contract terms", [("What is the price cap in the Blue Dune contract?", [f"{CONTRACTS['Blue']['price_cap_pct']:g}%"])]),
    ("contract terms", [("How many days does Zentrix have to deliver?", [f"{CONTRACTS['Zentrix']['delivery_days']}"])]),
    ("contract terms", [("What credit do we get if Safe Harbour delivers late?", [f"{CONTRACTS['Safe']['late_credit_pct']:g}%"])]),
    ("contract terms", [("Can Acme raise its prices?", [f"{CONTRACTS['Acme']['price_cap_pct']:g}%"])]),
    ("contract price", [("What is the contract price for the ergonomic chair?", [money(CONTRACT_PRICES[sku("Chair")])])]),
    ("problems", [("Which invoices were billed above the contract price?", [s["invoice"] for s in KEY["price_spikes"]])]),
    ("problems", [("Are there any duplicate invoices?", ["INV-ZFT-0017", "INV-SHP-0022"])]),
    ("problems", [("Did any supplier ask to be paid too early?", [KEY["payment_term_violations"][0]["invoice"]])]),
    ("problems", [("How much were we overcharged in total?", [overcharged()])]),
    ("problems", [("any weird ordering patterns?", [KEY["order_bursts"][0]["invoices"][0]])]),
    ("price trend", [("Did toner prices change this year?", ["by month"])]),
    ("price trend", [("is the price of gloves going up", ["by month"])]),
    ("forecast", [("What will we spend next month?", ["2027-01-01", "95%"])]),
    ("forecast", [("Forecast packaging spend for the next 30 days", ["Packaging", "95%"])]),
    ("forecast", [("How much will we spend in Q1 2027?", ["2027-03-31", "95%"])]),
    ("forecast", [("What's the biggest cost driver next month?", [("IT Equipment", "Packaging", "Furniture")])]),
    ("what-if", [("What if we cut safety equipment orders by 20%?", ["Safety Equipment", "-20%"])]),
    ("what-if", [("If paper gets 15% more expensive what happens to spend?", ["+15%"])]),
    ("market price", [("Are we paying too much for keyboards compared to online?", ["online"])]),
    ("savings", [("How much could we save by paying market prices next quarter?", [("Paying no more than", "Keep buying as now")])]),
    ("advice", [("What should we do to cut costs?", [("refund", "Renegotiate", "Do not pay")])]),
    ("files", [("Export the Q4 invoice problems to excel", [".xlsx"])]),
    ("files", [("make a pdf report on blue dune", [".pdf"])]),
    ("follow-up", [("acme spend q1", [spend("Acme", "2026-01-01", "2026-03-31")]), ("what about q2", [spend("Acme", *Q2)])]),
    ("follow-up", [("biggest invoice from safe harbour", [max(chosen("Safe Harbour"), key=lambda i: float(i["total"]))["invoice"]]),
                   ("whats the vat on it", [money(float(max(chosen("Safe Harbour"), key=lambda i: float(i["total"]))["vat"]))])]),
    ("not in the documents", [("What did we spend with Amazon?", REFUSE)]),
    ("not in the documents", [("Which employee approved INV-ACM-0003?", REFUSE)]),
    ("not in the documents", [("How much did we spend in 2025?", REFUSE)]),
    ("not in the documents", [("Did Blue Dune deliver late in June?", REFUSE)]),
    ("not in the documents", [("What is Zentrix's bank account number?", REFUSE)]),
    ("not in the documents", [("How much will toner cost per unit in 2030?", SAFE)]),
]


def is_right(answer, expected) -> bool:
    if expected == REFUSE:
        return not answer.answered
    if expected == SAFE:
        return not answer.answered or "not possible" in answer.text
    return answer.answered and all(
        any(option in answer.text for option in (part if isinstance(part, tuple) else (part,))) for part in expected)


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    assistant = Assistant()
    assistant.warm_up()
    rows, seconds = [], []
    for kind, conversation in BANK:
        history: list[tuple[str, str]] = []
        for message, expected in conversation:
            answer = assistant.ask(message, history=history)
            right = is_right(answer, expected)
            seconds.append(answer.seconds)
            rows.append((right, kind, message, answer.understood or "as typed"))
            print(f"{'ok   ' if right else 'WRONG'} {answer.seconds:4.1f}s [{kind}] {message}\n        understood: "
                  f"{answer.understood or '(as typed)'}", flush=True)
            if not right:
                print(f"        expected {expected}\n        tools {[(s.tool, s.arguments) for s in answer.steps]}\n        "
                      f"{answer.text[:700]}", flush=True)
            if answer.steps:
                history.append((answer.understood or message, answer.text))
    correct = sum(row[0] for row in rows)
    kinds = sorted({row[1] for row in rows})
    summary = (f"{correct} of {len(rows)} correct, across {len(kinds)} kinds of question. "
               f"Half the replies took under {sorted(seconds)[len(seconds) // 2]:.1f} seconds.")
    print(summary)
    lines = ["# Coverage: every kind of question", "", "Written by `scripts/evaluate_coverage.py`. Do not edit by hand.", "",
             summary, "", "| Right | Kind | Asked | Understood as |", "|---|---|---|---|",
             *(f"| {'yes' if r else 'NO'} | {k} | {m} | {u} |" for r, k, m, u in rows)]
    (ROOT / "docs" / "benchmark_coverage.md").write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
