"""Step 4 check: how often is the right page in the top 5, and what does each part add?

The first question set was used to tune the search. The held-out set was written
afterwards and not used for tuning, so it is the fairer score.
"""

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from procurement_ai.config import DB_PATH, ROOT
from procurement_ai.database import connect
from procurement_ai.retrieval.search import MIN_SCORE, HybridSearch

QUESTIONS = json.loads((ROOT / "tests" / "golden" / "retrieval_questions.json").read_text(encoding="utf-8"))


def place(hit) -> str:
    return f"{hit.file.rsplit('/', 1)[-1]}|{hit.place_no}"


def measure(engine: HybridSearch, title: str, questions: list[dict]) -> None:
    print(f"\n{title}: {len(questions)} questions")
    for mode in ("dense", "lexical", "fused", "full"):
        ranks, seconds, problems = [], [], []
        for item in questions:
            start = time.perf_counter()
            hits = engine.search(item["q"], mode=mode)  # "full" also applies the cut-off
            seconds.append(time.perf_counter() - start)
            rank = next((n for n, hit in enumerate(hits, 1) if place(hit) in item["expect"]), 0)
            ranks.append(rank)
            if rank != 1:
                top = f"{hits[0].score:.2f} {place(hits[0])}" if hits else "nothing"
                problems.append(f"    rank {rank or '-'}: {item['q']}  (top: {top})")
        total = len(ranks)
        print(f"  {mode:8} Recall@5 {sum(r > 0 for r in ranks) / total:6.1%}   Recall@1 "
              f"{sum(r == 1 for r in ranks) / total:6.1%}   MRR {sum(1 / r for r in ranks if r) / total:.3f}"
              f"   average {sum(seconds) / total * 1000:.0f} ms")
    print("\n".join(problems))


def abstentions(engine: HybridSearch, title: str, questions: list[str]) -> None:
    print(f"\n{title}: should find nothing (cut-off {MIN_SCORE})")
    for question in questions:
        hits = engine.search(question, min_score=-99)
        score = hits[0].score if hits else None
        ok = score is None or score < MIN_SCORE
        print(f"  {'PASS' if ok else 'FAIL'}  {'no match' if score is None else f'{score:8.2f}'}  {question}")


def main() -> None:
    engine = HybridSearch(connect(DB_PATH))
    engine.search("warm up")
    measure(engine, "Tuning set", QUESTIONS["answerable"])
    measure(engine, "Held-out set", QUESTIONS["heldout_answerable"])
    abstentions(engine, "Tuning set", QUESTIONS["unanswerable"])
    abstentions(engine, "Held-out set", QUESTIONS["heldout_unanswerable"])


if __name__ == "__main__":
    main()
