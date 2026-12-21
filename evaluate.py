"""The exam: ask 30 questions, score the answers, and write docs/benchmark.md.

    .venv\\Scripts\\python.exe evaluate.py              the full exam (about 10 minutes)
    .venv\\Scripts\\python.exe evaluate.py --only 12 28  a few questions, nothing is saved
    .venv\\Scripts\\python.exe evaluate.py --fresh      15 extra questions, kept unseen until the end

Expected answers are in tests/golden/golden_set.json, made by scripts/build_golden_set.py.
Scoring is done by code, not by a language model, so the same answer always gets the same mark.
"""

import argparse
import ctypes
import json
import os
import platform
import re
import subprocess
import sys
from dataclasses import asdict, dataclass
from datetime import date, datetime
from statistics import median

import numpy as np

from procurement_ai.agent import tools
from procurement_ai.agent.assistant import MODEL, Answer, Assistant, unsupported_numbers
from procurement_ai.analytics.forecast import ForecastReport, forecast
from procurement_ai.config import DB_PATH, ROOT
from procurement_ai.database import connect_read_only
from procurement_ai.retrieval.search import HybridSearch
from scripts.evaluate_analytics import anomaly_score

GOLDEN = ROOT / "tests" / "golden"
DOCS = ROOT / "docs"
DOCUMENT_SOURCE = re.compile(r"\[([^|\]]+) \| (?:Page|Row) (\d+)(?:, Rows? ([\d, ]+))?\]")


@dataclass(frozen=True)
class Mark:
    id: int
    type: str
    question: str
    correct: bool
    problems: list[str]
    right_citations: int
    wrong_citations: list[str]
    needs_citation: bool
    seconds: float
    tools: list[str]
    answer: str


# --- Marking one answer ----------------------------------------------------------------------

def numbers_in(text: str) -> list[float]:
    return [float(n.replace(",", "")) for n in re.findall(r"\d[\d,]*(?:\.\d+)?", text)]


def has_number(text: str, expected: float, tolerance: float = 0.005) -> bool:
    return any(abs(number - expected) <= tolerance for number in numbers_in(text))


def has_date(text: str, iso: str) -> bool:
    day = date.fromisoformat(iso)
    forms = (iso, f"{day.day} {day:%B} {day.year}", f"{day:%d %B %Y}", f"{day:%B} {day.day}, {day.year}", f"{day:%d/%m/%Y}",
             f"{day.day} {day:%b} {day.year}")
    return any(has_word(text, form) for form in forms)


def has_word(text: str, word: str) -> bool:
    return re.search(rf"(?<![a-z0-9]){re.escape(word.lower())}(?![a-z0-9])", text.lower()) is not None


def missing(item: dict, plain: str) -> list[str]:
    problems = [f"number {n} missing" for n in item["numbers"] if not has_number(plain, n, item.get("tolerance", 0.005))]
    problems += [f"date {d} missing" for d in item["dates"] if not has_date(plain, d)]
    for word in item["words"]:
        choices = word if isinstance(word, list) else [word]
        if not any(has_word(plain, choice) for choice in choices):
            problems.append(f"'{choices[0]}' missing")
    return problems + [f"'{w}' should not be there" for w in item.get("forbidden", []) if has_word(plain, w)]


def check_citations(item: dict, text: str, invoice_skus: dict[str, list[str]]) -> tuple[int, list[str]]:
    """A citation is right if that page holds the evidence and any row it names is about the item discussed."""
    right, wrong = 0, []
    for file, place, rows in DOCUMENT_SOURCE.findall(text):
        good = f"{file}|{place}" in item["sources"]
        for row in numbers_in(rows):
            skus = invoice_skus.get(file, [])
            good = good and row <= len(skus) and skus[int(row) - 1] in f"{text} {item['q']}"
        right += good
        wrong += [] if good else [f"{file} | {place}{f', row {rows}' if rows else ''}"]
    return right, wrong


def check_web(plain: str, text: str) -> list[str]:
    """Live prices have no fixed right answer, so check the sources and redo the comparison by hand."""
    if not re.search(r"\[https?://", text):
        return ["no web source"]
    prices = [float(p.replace(",", "")) for p in re.findall(r"AED ([\d,]+\.\d+) at ", plain)]
    paid = re.search(r"With 5% VAT that is AED ([\d,]+\.\d+)", plain)
    said = re.search(r"([\d.]+)% (less|more) than the middle", plain)
    if not prices or not paid:
        return ["no comparison shown"]
    if said:
        change = (float(paid[1].replace(",", "")) / median(prices) - 1) * 100
        if abs(abs(change) - float(said[1])) > 0.11 or (change < 0) != (said[2] == "less"):
            return [f"comparison should be {change:+.1f}%"]
    return []


def grade(item: dict, answer: Answer, invoice_skus: dict[str, list[str]]) -> Mark:
    plain = re.sub(r"\[[^\]]*\]", " ", answer.text)
    right, wrong, problems = 0, [], []
    if item["type"] == "trap":
        problems = ["answered instead of saying it does not know"] if answer.answered else []
    elif not answer.answered:
        problems = ["said it could not answer"]
    else:
        problems = missing(item, plain) + (check_web(plain, answer.text) if item.get("web") else [])
        unsupported = unsupported_numbers(plain, " ".join(f.text for f in answer.facts) + item["q"])
        problems += [f"numbers without evidence: {', '.join(sorted(unsupported))}"] if unsupported else []
        right, wrong = check_citations(item, answer.text, invoice_skus) if item["sources"] else (0, [])
    return Mark(item["id"], item["type"], item["q"], not problems, problems, right, wrong, bool(item["sources"]),
                round(answer.seconds, 1), [step.tool for step in answer.steps], answer.text)


def fill_in_forecast(item: dict, report: ForecastReport) -> dict:
    """Forecast answers must match what the forecasting code calculates."""
    named = {c.category: c for c in report.categories}
    driver = report.main_driver
    expected = {
        "main_driver": {"words": [driver.category], "tolerance": 0.51,
                        "numbers": [driver.spend_aed.expected, driver.spend_aed.low, driver.spend_aed.high]},
        "total": {"numbers": [report.total_aed.expected], "tolerance": 0.51},
        "office_units": {"numbers": [named["Office Supplies"].units.expected], "tolerance": 0.51},
        "furniture_cut": {"numbers": [named["Furniture"].spend_aed.expected * 0.2], "tolerance": 0.51},
    }
    return {**item, **expected[item["computed"]]} if "computed" in item else item


# --- The parts that do not need the language model -------------------------------------------

def recall_at_5(search: HybridSearch, questions: list[tuple[str, list[str]]]) -> tuple[int, int]:
    hits = 0
    for text, expected in questions:
        found = {f"{h.file.rsplit('/', 1)[-1]}|{h.place_no}" for h in search.search(text, top_k=5)}
        hits += bool(found & set(expected))
    return hits, len(questions)


def hardware() -> str:
    class Memory(ctypes.Structure):
        _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong), *((n, ctypes.c_ulonglong) for n in (
            "total", "free", "page_total", "page_free", "virtual_total", "virtual_free", "extended"))]

    if platform.system() != "Windows":
        return f"{platform.processor()}, {os.cpu_count()} threads, {platform.platform()}"
    memory = Memory(length=ctypes.sizeof(Memory))
    ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(memory))
    names = subprocess.run(["powershell", "-NoProfile", "-Command",
                            "(Get-CimInstance Win32_Processor).Name; (Get-CimInstance Win32_VideoController).Name"],
                           capture_output=True, text=True, timeout=60).stdout.split("\n")
    return ", ".join([*(n.strip() for n in names if n.strip()), f"{os.cpu_count()} threads",
                      f"{memory.total / 2**30:.1f} GB RAM", platform.platform()])


# --- The report --------------------------------------------------------------------------------

def summarise(marks: list[Mark], recalls: dict[str, tuple[int, int]], precision: float, recall: float,
              report: ForecastReport) -> dict:
    cited = [m for m in marks if m.needs_citation]
    right, wrong = sum(m.right_citations for m in marks), sum(len(m.wrong_citations) for m in marks)
    perfect = sum(1 for m in cited if m.right_citations and not m.wrong_citations)
    traps = [m for m in marks if m.type == "trap"]
    fooled = sum(1 for m in traps if not m.correct)
    seconds = [m.seconds for m in marks]
    unseen = recalls["New exam questions"]
    by_type = {t: (sum(m.correct for m in marks if m.type == t), sum(1 for m in marks if m.type == t))
               for t in dict.fromkeys(m.type for m in marks)}
    return {
        "when": f"{datetime.now():%Y-%m-%d %H:%M}", "model": MODEL, "hardware": hardware(),
        "correct": sum(m.correct for m in marks), "questions": len(marks), "by_type": by_type,
        "recall_at_5": {name: f"{a}/{b} ({a / b:.1%})" for name, (a, b) in recalls.items()},
        "citations_right": right, "citations_wrong": wrong, "answers_cited_perfectly": perfect, "answers_needing_citation": len(cited),
        "traps_fooled": fooled, "traps": len(traps), "anomaly_precision": precision, "anomaly_recall": recall,
        "forecast_error_pct": round(report.validation_total.mean_error_pct, 1),
        "forecast_coverage_pct": round(report.validation_total.coverage_pct),
        "p50_seconds": round(float(np.percentile(seconds, 50)), 1), "p95_seconds": round(float(np.percentile(seconds, 95)), 1),
        "max_seconds": max(seconds),
        "targets": [
            ["Retrieval Recall@5 (new questions)", "at least 85%", f"{unseen[0] / unseen[1]:.1%}", unseen[0] / unseen[1] >= 0.85],
            ["Citation accuracy (single citations)", "at least 90%", f"{right / (right + wrong or 1):.1%}", right / (right + wrong or 1) >= 0.9],
            ["Answers with only correct citations", "at least 90%", f"{perfect / (len(cited) or 1):.1%}", perfect / (len(cited) or 1) >= 0.9],
            ["Hallucination rate on traps", "0%", f"{fooled / (len(traps) or 1):.0%}", fooled == 0],
            ["Anomaly precision / recall", "100% / 100%", f"{precision:.0%} / {recall:.0%}", precision == recall == 1],
        ]}


def to_markdown(summary: dict, marks: list[Mark]) -> str:
    out = ["# Benchmark results", "", "Written by `evaluate.py`. Do not edit by hand.", "",
           f"- Date: {summary['when']}", f"- Model: {summary['model']}", f"- Hardware: {summary['hardware']}", "",
           "| Measure | Target | Result | |", "|---|---|---|---|"]
    out += [f"| {n} | {target} | {value} | {'PASS' if ok else 'FAIL'} |" for n, target, value, ok in summary["targets"]]
    out += [f"| Correct answers | no target | {summary['correct']}/{summary['questions']} | |",
            f"| Time per question, half are under (P50) | no target | {summary['p50_seconds']} s | |",
            f"| Time per question, 95% are under (P95) | to document | {summary['p95_seconds']} s | |",
            f"| Forecast error on past periods | no target | {summary['forecast_error_pct']}% | |",
            f"| Truth inside the 95% range on past periods | no target | {summary['forecast_coverage_pct']}% | |", "",
            "| Question type | Correct |", "|---|---|"]
    out += [f"| {t} | {a}/{b} |" for t, (a, b) in summary["by_type"].items()]
    out += ["", "| Recall@5 | Found |", "|---|---|", *(f"| {n} | {v} |" for n, v in summary["recall_at_5"].items()), "",
            "## Every question", "", "| # | Type | Question | Result | Citations right / wrong | Seconds | Tools |", "|---|---|---|---|---|---|---|"]
    out += [f"| {m.id} | {m.type} | {m.question} | {'correct' if m.correct else 'WRONG: ' + '; '.join(m.problems)} | "
            f"{f'{m.right_citations} / {len(m.wrong_citations)}' if m.needs_citation else '-'} | {m.seconds} | {', '.join(m.tools)} |" for m in marks]
    return "\n".join(out) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--only", type=int, nargs="+", help="question numbers to run, without saving")
    parser.add_argument("--fresh", action="store_true", help="ask the 15 extra questions and write docs/benchmark_fresh.md")
    options = parser.parse_args()
    chosen, name = options.only, "fresh" if options.fresh else "golden"
    sys.stdout.reconfigure(encoding="utf-8")

    db = connect_read_only(DB_PATH)
    report = forecast(db)
    items = [fill_in_forecast(i, report) for i in json.loads((GOLDEN / f"{name}_set.json").read_text(encoding="utf-8"))]
    key = json.loads((GOLDEN / "answer_key.json").read_text(encoding="utf-8"))
    invoice_skus = {i["file"]: [line["sku"] for line in i["lines"]] for i in key["invoices"]}

    tools.WEB_REUSE_HOURS = 0  # every price question searches the web live, so the times are honest
    assistant = Assistant()
    assistant.warm_up()
    marks = []
    for item in items:
        if chosen and item["id"] not in chosen:
            continue
        mark = grade(item, assistant.ask(item["q"]), invoice_skus)
        marks.append(mark)
        print(f"{'ok   ' if mark.correct else 'WRONG'} {mark.id:2} {mark.seconds:5.1f}s {mark.question}  {'; '.join(mark.problems)}"
              f"{'  BAD CITATIONS ' + str(mark.wrong_citations) if mark.wrong_citations else ''}", flush=True)
        if chosen or not mark.correct or mark.wrong_citations:
            print(f"        {mark.tools}\n        {mark.answer}", flush=True)
    if chosen:
        return 0

    search = HybridSearch(db)
    earlier = json.loads((GOLDEN / "retrieval_questions.json").read_text(encoding="utf-8"))
    recalls = {"New exam questions": recall_at_5(search, [(i["q"], i.get("search", i["sources"])) for i in items if i["type"] == "single-hop"]),
               "Earlier set, not used for tuning": recall_at_5(search, [(q["q"], q["expect"]) for q in earlier["heldout_answerable"]]),
               "Earlier set, used for tuning": recall_at_5(search, [(q["q"], q["expect"]) for q in earlier["answerable"]])}
    summary = summarise(marks, recalls, *anomaly_score(db), report)
    DOCS.mkdir(exist_ok=True)
    output = "benchmark_fresh" if options.fresh else "benchmark"
    (DOCS / f"{output}.md").write_text(to_markdown(summary, marks), encoding="utf-8", newline="\n")
    (DOCS / f"{output}.json").write_text(json.dumps({**summary, "marks": [asdict(m) for m in marks]}, indent=1, ensure_ascii=False),
                                         encoding="utf-8", newline="\n")
    print("\n" + to_markdown(summary, marks).split("## Every question")[0])
    return 0 if all(ok for *_, ok in summary["targets"]) else 1


if __name__ == "__main__":
    sys.exit(main())
