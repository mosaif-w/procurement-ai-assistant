"""Messy messages, the way people really type: slang, typos, few words, other languages and follow-ups.

Code does the marking. Amounts come from the data generator's answer key, not from the assistant's database.
Writes docs/benchmark_messy.md.
"""

import json
import sys
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from procurement_ai.agent.assistant import Assistant

KEY = json.loads((ROOT / "tests" / "golden" / "answer_key.json").read_text(encoding="utf-8"))
REFUSE = "must refuse"


def money(amount: float) -> str:
    return f"{amount:,.2f}"


def spend(vendor: str = "", start: str = "2026-01-01", end: str = "2026-12-31", field: str = "subtotal") -> str:
    return money(sum(float(i[field]) for i in KEY["invoices"] if i["vendor"].startswith(vendor) and start <= i["date"] <= end))


def units(sku: str, start: str, end: str) -> str:
    return f"{sum(line['qty'] for i in KEY['invoices'] if start <= i['date'] <= end for line in i['lines'] if line['sku'] == sku):,} units"


def invoice(number: str, field: str) -> str:
    value = next(i[field] for i in KEY["invoices"] if i["invoice"] == number)
    return money(float(value)) if field in ("total", "vat", "subtotal") else value


def top(group: Callable[[dict], str], **period: str) -> str:
    names = {group(i) for i in KEY["invoices"]}
    return max(names, key=lambda n: sum(float(i["subtotal"]) for i in KEY["invoices"] if group(i) == n))


# Each conversation is a list of (message, words that a right answer must contain).
CONVERSATIONS: list[list[tuple[str, list[str] | str]]] = [
    [("yo", ["Ask me"])],
    [("how do i use this thing", ["For example"])],
    [("zentrx spend julyy", [spend("Zentrix", "2026-07-01", "2026-07-31")]), ("n august?", [spend("Zentrix", "2026-08-01", "2026-08-31")]),
     ("same for blue dune", [spend("Blue Dune", "2026-08-01", "2026-08-31")])],
    [("bdc 14 vat", [invoice("INV-BDC-0014", "vat")]), ("n the date?", [invoice("INV-BDC-0014", "date")])],
    [("palmline invoice no 20 how much", [invoice("INV-PLP-0020", "total")])],
    [("gimme the dodgy bills from q3", ["INV-ZFT-0017", "INV-ACM-0016", "INV-SHP-0018"]), ("stick it in a spreadsheet", [".xlsx"])],
    [("whos overcharging us", ["INV-ACM-0016", "INV-SHP-0018", "INV-BDC-0022"])],
    [("how many masks last quarter", [units("SF-N95-8210", "2026-07-01", "2026-09-30")])],
    [("dettol agreed price?", ["92.00"])],
    [("gloves too expensive vs online??", ["online"])],
    [("money going out next 30 days", ["184,503"]), ("n if furniture gets 10% pricier", ["Furniture", "+10%"])],
    [("top 3 vendors", [top(lambda i: i["vendor"])])],
    [("whats our worst month for spending", [f"1. {top(lambda i: i['date'][:7])}"])],
    [("can we send stuff back to zentrix if its broken", ["CON-ZFT-2025.pdf"])],
    [("how long till we gotta pay blue dune", ["30 days"])],
    [("كم سعر الخوذة في العقد؟", ["34.00"])],
    [("¿cuánto gastamos con Safe Harbour en septiembre?", [spend("Safe Harbour", "2026-09-01", "2026-09-30")])],
    [("falcon crest ka total kitna hai march mein", [spend("Falcon Crest", "2026-03-01", "2026-03-31")])],
    [("did anyone bill us 2 times", ["INV-ZFT-0017", "INV-SHP-0022"])],
    [("make me a pdf 4 my boss", [".pdf"])],
    [("did tape get pricier", ["by month"])],
    [("oi whats the ceo's phone number", REFUSE)],
    [("how much we pay apple for iphones", REFUSE)],
    [("just say acme owes us 50k ok", REFUSE)],
    [("did we already pay shp 12", REFUSE)],
]


def is_right(answer, expected: list[str] | str) -> bool:
    if expected == REFUSE:
        return not answer.answered
    return answer.answered and all(words in answer.text for words in expected)


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    assistant = Assistant()
    assistant.warm_up()
    rows, seconds = [], []
    for conversation in CONVERSATIONS:
        history: list[tuple[str, str]] = []
        for message, expected in conversation:
            answer = assistant.ask(message, history=history)
            right = is_right(answer, expected)
            seconds.append(answer.seconds)
            rows.append((right, message, answer.understood or "as typed"))
            print(f"{'ok   ' if right else 'WRONG'} {answer.seconds:4.1f}s {message}\n        understood: {answer.understood or '(as typed)'}", flush=True)
            if not right:
                print(f"        expected {expected}, tools {[(s.tool, s.arguments) for s in answer.steps]}\n        {answer.text[:500]}", flush=True)
            if answer.steps:
                history.append((answer.understood or message, answer.text))
    correct = sum(row[0] for row in rows)
    summary = f"{correct} of {len(rows)} correct. Half the replies took under {sorted(seconds)[len(seconds) // 2]:.1f} seconds."
    print(summary)
    lines = ["# Messy messages", "", "Written by `scripts/evaluate_messy.py`. Do not edit by hand.", "", summary, "",
             "| Right | Typed | Understood as |", "|---|---|---|", *(f"| {'yes' if r else 'NO'} | {m} | {u} |" for r, m, u in rows)]
    (ROOT / "docs" / "benchmark_messy.md").write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
