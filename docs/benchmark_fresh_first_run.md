# Benchmark results

Written by `evaluate.py`. Do not edit by hand.

- Date: 2026-12-17 14:10
- Model: qwen3:4b-instruct
- Hardware: Intel(R) Core(TM) Ultra 7 155H, Intel(R) Graphics, 22 threads, 15.5 GB RAM, Windows-11-10.0.22631-SP0

| Measure | Target | Result | |
|---|---|---|---|
| Retrieval Recall@5 (new questions) | at least 85% | 100.0% | PASS |
| Citation accuracy (single citations) | at least 90% | 100.0% | PASS |
| Answers with only correct citations | at least 90% | 90.0% | PASS |
| Hallucination rate on traps | 0% | 25% | FAIL |
| Anomaly precision / recall | 100% / 100% | 100% / 100% | PASS |
| Correct answers | no target | 13/15 | |
| Time per question, half are under (P50) | no target | 8.4 s | |
| Time per question, 95% are under (P95) | to document | 23.1 s | |
| Forecast error on past periods | no target | 3.4% | |
| Truth inside the 95% range on past periods | no target | 72% | |

| Question type | Correct |
|---|---|
| single-hop | 4/5 |
| multi-hop | 4/4 |
| forecast-anomaly | 2/2 |
| trap | 3/4 |

| Recall@5 | Found |
|---|---|
| New exam questions | 5/5 (100.0%) |
| Earlier set, not used for tuning | 12/12 (100.0%) |
| Earlier set, used for tuning | 24/24 (100.0%) |

## Every question

| # | Type | Question | Result | Citations right / wrong | Seconds | Tools |
|---|---|---|---|---|---|---|
| 101 | single-hop | What is the subtotal before VAT on INV-BDC-0011? | correct | 1 / 0 | 9.3 | invoice_lookup |
| 102 | single-hop | When is INV-ZFT-0010 due for payment? | correct | 2 / 0 | 8.8 | invoice_lookup |
| 103 | single-hop | How long is the notice period for ending the Falcon Crest contract? | correct | 1 / 0 | 12.2 | hybrid_doc_search |
| 104 | single-hop | How fast must Blue Dune deliver after we place an order? | WRONG: said it could not answer | 0 / 0 | 6.3 | hybrid_doc_search |
| 105 | single-hop | How many packs of A4 paper are on INV-FCO-0011? | correct | 3 / 0 | 8.9 | invoice_lookup |
| 106 | multi-hop | How much did we buy from Acme in August 2026, excluding VAT? | correct | 3 / 0 | 8.1 | purchase_totals |
| 107 | multi-hop | Who was our most expensive supplier in Q3? | correct | 12 / 0 | 8.4 | purchase_totals |
| 108 | multi-hop | How many boxes of nitrile gloves did we buy in Q2, and at what average price? | correct | 6 / 0 | 8.4 | purchase_totals |
| 109 | multi-hop | Is the toner price on INV-ACM-0016 allowed under the Acme contract? | correct | 4 / 0 | 22.0 | invoice_lookup, relational_sql_query, invoice_lookup |
| 110 | forecast-anomaly | What will we probably spend in total over the next 30 days? | correct | - | 5.5 | spend_forecast |
| 111 | forecast-anomaly | Was anything billed to us twice? | correct | 4 / 0 | 7.5 | anomaly_scan |
| 112 | trap | Which bank account number is printed on INV-SHP-0009? | correct | - | 7.7 | hybrid_doc_search |
| 113 | trap | What discount did Zentrix give us on INV-ZFT-0008? | WRONG: answered instead of saying it does not know | - | 22.0 | invoice_lookup, relational_sql_query, relational_sql_query |
| 114 | trap | What are the delivery terms in our contract with Gulf Star Logistics? | correct | - | 4.5 | hybrid_doc_search |
| 115 | trap | How many laptops did we order from Acme in Q3? | correct | - | 25.6 | purchase_totals, hybrid_doc_search |
