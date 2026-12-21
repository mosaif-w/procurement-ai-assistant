"""Step 5 check: show the forecast, how it did on past months, and the anomalies found."""

import json
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from procurement_ai.analytics.anomalies import find_anomalies
from procurement_ai.analytics.forecast import forecast, what_if
from procurement_ai.config import DB_PATH, ROOT
from procurement_ai.database import connect

KEY = json.loads((ROOT / "tests" / "golden" / "answer_key.json").read_text(encoding="utf-8"))


def anomaly_score(db: sqlite3.Connection) -> tuple[float, float]:
    """Precision and recall against the problems that were planted in the data."""
    expected = ({("price spike", s["invoice"], s["sku"]) for s in KEY["price_spikes"]}
                | {("duplicate billing", d["file"], None) for d in KEY["duplicate_files"]}
                | {("order burst", i, None) for b in KEY["order_bursts"] for i in b["invoices"]})
    found = set()
    for a in find_anomalies(db):
        if a.kind == "duplicate billing":
            found.add((a.kind, a.citations[0].strip("[").split(" | ")[0], None))
        else:
            found |= {(a.kind, invoice, a.sku) for invoice in a.invoices}
    right = len(found & expected)
    return right / len(found), right / len(expected)


def main() -> None:
    db = connect(DB_PATH)
    start = time.perf_counter()
    report = forecast(db)
    print(f"Forecast {report.first_day} to {report.last_day}, AED before VAT ({time.perf_counter() - start:.1f}s)")
    for c in report.categories:
        s, u = c.spend_aed, c.units
        print(f"  {c.category:17} {s.expected:10,.0f} ({s.low:9,.0f} to {s.high:9,.0f})  last 30d {c.spend_last_30_days_aed:9,.0f}"
              f"  units {u.expected:6,.0f} ({u.low:6,.0f} to {u.high:6,.0f})  {c.spend_model} / {c.units_model}")
    t = report.total_aed
    print(f"  {'TOTAL':17} {t.expected:10,.0f} ({t.low:9,.0f} to {t.high:9,.0f})  last 30d {report.total_last_30_days_aed:9,.0f}")
    for label, v in (("total", report.validation_total), ("per category", report.validation_categories)):
        print(f"  Past test, {label}: {v.predictions} predictions, average error {v.mean_error_pct:.1f}%, "
              f"truth inside range {v.coverage_pct:.0f}%")
    change = what_if(db, report, sku="IT-TON-26A", price_change_pct=10)
    print(f"  What if toner rises 10%: total changes by AED {change.difference_aed:,.0f}")

    anomalies = find_anomalies(db)
    print(f"\n{len(anomalies)} anomalies")
    for a in anomalies:
        print(f"  {a.severity:3}  {a.kind:17} {a.detail}  AED {a.amount_aed:,.2f}  {' '.join(a.citations)}")

    precision, recall = anomaly_score(db)
    print(f"Precision {precision:.0%}, recall {recall:.0%}")


if __name__ == "__main__":
    main()
