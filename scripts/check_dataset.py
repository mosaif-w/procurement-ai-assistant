"""Step 2 check: open the generated files and confirm each planted mistake is really there.

Facts are read back from the PDFs themselves, not from the generator's variables.
"""

import csv
import hashlib
import json
import re
from collections import defaultdict
from decimal import Decimal
from pathlib import Path

import pymupdf

ROOT = Path(__file__).resolve().parents[1]
RAW = ROOT / "data" / "raw"
KEY = json.loads((ROOT / "tests" / "golden" / "answer_key.json").read_text(encoding="utf-8"))

failures = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"{'PASS' if ok else 'FAIL'}  {label}  {detail}")


def number(text: str) -> Decimal:
    return Decimal(text.replace(",", ""))


def main() -> None:
    pdfs = sorted((RAW / "invoices").glob("*.pdf"))
    contracts = sorted((RAW / "contracts").glob("*.pdf"))
    text, pages, hashes = {}, {}, defaultdict(list)
    for path in pdfs + contracts:
        with pymupdf.open(path) as doc:
            text[path.name] = "\n".join(page.get_text() for page in doc)
            pages[path.name] = len(doc)
        hashes[hashlib.sha256(path.read_bytes()).hexdigest()].append(path.name)

    check("at least 30 files", len(pdfs) + len(contracts) + 1 >= 30, len(pdfs) + len(contracts) + 1)
    check("multi-page invoices", sum(pages[p.name] > 1 for p in pdfs) > 0,
          sum(pages[p.name] > 1 for p in pdfs))

    scans = sorted(p.name for p in pdfs if not text[p.name].strip())
    check("scans have no text layer", scans == KEY["scanned_files"] and len(scans) >= 3, scans)

    groups = sorted(sorted(g) for g in hashes.values() if len(g) > 1)
    expected = sorted(sorted([d["file"], d["copy_of"]]) for d in KEY["duplicate_files"])
    check("exactly 2 duplicate pairs", groups == expected and len(groups) == 2, groups)

    # Contract rules, read from the contract PDFs.
    net_days, prices = {}, {}
    for path in contracts:
        code = path.name.split("-")[1]
        net_days[code] = int(re.search(r"\(Net\s+(\d+)\)", text[path.name]).group(1))
        for sku, price in re.findall(r"^([A-Z]{2}-[A-Z0-9]+-[A-Z0-9]+)\n.+\n([\d,.]+)$", text[path.name], re.M):
            prices[sku] = number(price)
    check("24 contract prices found", len(prices) == 24, len(prices))

    copies = {d["file"] for d in KEY["duplicate_files"]}
    breaches, spikes, bad_sums = [], set(), []
    largest_normal = Decimal(0)
    for path in pdfs:
        if path.name in copies or path.name in scans:
            continue
        body, code = text[path.name], path.name.split("-")[1]
        if int(re.search(r"Net (\d+) days", body).group(1)) != net_days[code]:
            breaches.append(path.name)
        amounts = Decimal(0)
        for sku, qty, price, amount in re.findall(
                r"^([A-Z]{2}-[A-Z0-9]+-[A-Z0-9]+)\n.+\n([\d,]+)\n([\d,.]+)\n([\d,.]+)$", body, re.M):
            amounts += number(amount)
            rise = (number(price) / prices[sku] - 1) * 100
            if rise >= 22:
                spikes.add((path.name, sku))
            else:
                largest_normal = max(largest_normal, rise)
        subtotal = number(re.search(r"Subtotal \(AED\)\n([\d,.]+)", body).group(1))
        total = number(re.search(r"Total Due \(AED\)\n([\d,.]+)", body).group(1))
        vat = number(re.search(r"VAT 5% \(AED\)\n([\d,.]+)", body).group(1))
        if amounts != subtotal or subtotal + vat != total:
            bad_sums.append(path.name)

    check("1 payment-term breach", breaches == [v["file"] for v in KEY["payment_term_violations"]], breaches)
    check("3 price spikes >= 22%", spikes == {(s["file"], s["sku"]) for s in KEY["price_spikes"]}, sorted(spikes))
    check("all other prices near contract", largest_normal < 2, f"largest normal rise {largest_normal:.2f}%")
    check("invoice sums add up", not bad_sums, bad_sums)

    dates = sorted(i["date"] for i in KEY["invoices"])
    check("over 6 months of history", dates[0][:7] < "2026-06" and dates[-1] <= KEY["as_of"], f"{dates[0]} to {dates[-1]}")

    with (RAW / "vendors" / "vendor_master.csv").open(encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    missing = sum(r["tax_number"] in ("", "N/A") for r in rows)
    check("messy vendor list", len(rows) == 24 and missing > 0, f"{len(rows)} rows, {missing} without tax number")
    print("\nALL CHECKS PASSED" if not failures else f"\n{failures} CHECK(S) FAILED")
    raise SystemExit(bool(failures))


if __name__ == "__main__":
    main()
