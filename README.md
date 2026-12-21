# Procurement assistant

Ask questions about invoices, contracts, prices and future spending in your own words. Typos, slang, follow-up questions and other languages are fine; replies are in English. Every answer names the file and page it came from, and the assistant says so when it cannot answer.

The AI model, the search and the database all run on one laptop. No paid service is used. The internet is used only to look up public prices, and only product names and general questions are sent.

The invoices, contracts and suppliers in `data/raw` are made-up training data with problems planted on purpose.

## Try it

```powershell
.venv\Scripts\python.exe -m streamlit run app.py
```

Then open http://localhost:8502. The first start takes up to a minute while the model loads.

Three questions to start with:

1. Audit all Q3 invoices against their signed vendor contracts, list every billing discrepancy with exact page citations, and export the findings to Excel.
2. Compare our average unit price paid for the HP 26A toner over the last 90 days against current live online market prices, and tell me if we are overpaying.
3. Forecast our total procurement spend for the next 30 days with confidence bounds, highlight the primary cost driver, and generate a PDF executive report.

Short messages work too: `whos the biggest suplier`, then `n in q3?`, then `put that in excel`. When a message had to be reworded, the screen shows what was understood.

It also answers `how much will we pay in 2026 whole year?` (what was invoiced so far plus a forecast for the rest), `how should i improve things` (cited actions: refunds, duplicates, prices to renegotiate, contracts to renew) and `what if these problems continue` (their cost carried forward at the same rate).

Ask for a PDF with your question, such as `make a pdf of how much we spent with acme in q3`, and you get a full analysis report of what the question is about (that supplier, item, category or period, or everything): key figures, your answer, a summary, monthly spend, spend by supplier and item, price history, prices against online shops, billing problems, the forecast, the contracts involved and recommended actions, each with charts or tables and its file and page. Every figure and chart is calculated by code; the language model writes none of them. `put that in a pdf` saves the last answer. A plain `make a pdf report`, or one that says executive, gives the full executive report.

"What if" savings questions compare two futures: `forecast if we keep buying from them but at market price, without overpaying`, `how much could we save next quarter`, `best case spend next month`. The answer gives spend as now, spend if no item cost more than the middle online price, the saving item by item with invoice pages and shop links, and what duplicates and overcharges cost on top.

**It remembers and learns.** Conversations are saved on this computer and listed in the sidebar to open again. Teach it your words (`when I say stationery I mean office supplies`; `forget what stationery means`; `what have you learned?`). A thumbs up makes it read that question the same way next time, even with a typo, and faster. A thumbs down asks what you meant, answers that, and remembers it.

## Results

Measured on 21 December 2026 on an Intel Core Ultra 7 155H laptop with built-in Intel graphics and 15.5 GB of memory, running Windows 11. There is no separate graphics card.

| Measure | Target | Result |
|---|---|---|
| Right page in the first 5 search results (Recall@5) | at least 85% | 100% |
| Citations pointing to the right file and page | at least 90% | 100% |
| Trick questions answered instead of refused | 0% | 0% |
| Planted problems found / false alarms | 100% / none | 100% / none |
| Correct answers, 30-question exam | - | 30 of 30 |
| Time per question, typical (P50) | - | 8.4 s |
| Time per question, 95% are faster (P95) | document it | 20.0 s |
| Correct answers, 74-question coverage exam (28 kinds of question) | - | 74 of 74 |

The P95 time changes from run to run, partly because the web is live: the last eight full runs gave between 16.8 and 29.9 seconds. The newer savings and report questions are among the slowest.

Full tables: [30-question exam](docs/benchmark.md), [15 extra questions](docs/benchmark_fresh.md) , [30 messy messages](docs/benchmark_messy.md) and [74 questions of every kind](docs/benchmark_coverage.md): totals, counts, shares, differences, rankings, single invoices, contract terms, problems, forecasts, savings, files, follow-ups and questions it must refuse.

### How to read these scores

A perfect score on questions that were also used to find faults says little by itself. This is the full history:

| Run | Score | Were the questions new to the system? |
|---|---|---|
| 30 questions, [first run](docs/benchmark_first_run.md) | 25 of 30, P95 43.6 s | Yes |
| 15 extra questions, [first run](docs/benchmark_fresh_first_run.md) | 13 of 15, and 1 of 4 tricks was answered | Yes |
| 10 extra trick questions, run just before the last small wording fix | 10 of 10 refused | Yes |
| 30 messy messages, [first run](docs/benchmark_messy_first_run.md) | 28 of 30 | Yes |
| 30 questions, final version | 30 of 30 | No, faults found here were fixed |
| 15 extra questions, final version | 15 of 15 | No, faults found here were fixed |
| 30 messy messages, after the savings, memory and report changes | 27 of 30: three spend questions were reworded as invoice lists | No |
| 30 messy messages, final version | 30 of 30 | No, faults found here were fixed |
| 74-question coverage exam, first run | 61 of 74: counts, shares, differences and some contract terms were refused | Yes |
| 30 questions, after the coverage changes | 27 of 30, and 2 trick questions were answered | No |
| 74-question coverage exam, final version | 74 of 74 | No, faults found here were fixed |
| 30 questions, final version after the coverage changes | 30 of 30, no trick answered | No |

For a new question, expect results nearer the first runs than 100%. After the first run, the marking list was widened for questions 8, 9 and 20, because the assistant began to quote the contract price too and cited the correct contract pages for it.

Expected answers come from the data generator's answer key and the PDF text, never from the assistant's own database. Forecast questions are the exception: they check that the assistant repeats the forecasting code's numbers correctly. Code does the marking, not a language model.

## How it works

```mermaid
flowchart TD
    A[PDFs, scans and supplier list] --> B[Read text, or OCR for scans]
    B --> C[Check sums and dates, match supplier names, skip copies]
    C --> D[(SQLite database: invoices, contracts, search index)]

    Q[Message, in any wording] --> U[Reworded as one clear question]
    U --> M[Local model chooses a tool]
    M --> T{Tools}
    T --> T1[Search documents]
    T --> T2[Look up invoices, totals, SQL]
    T --> T3[Check contracts, find anomalies]
    T --> T4[Forecast and what-if]
    T --> T5[Live web prices]
    T --> T6[Create Excel or PDF]
    D --> T1 & T2 & T3 & T4 & T6

    T1 & T2 & T3 & T4 & T5 & T6 --> F[Facts with sources]
    F --> V[Checks: relevant? right numbers? really stated?]
    V -->|yes| R[Answer with file and page]
    V -->|no| N[I can't answer this]
```

**Messy messages become clear questions first.** The local model rewords them, and code checks the result: no number may be added or lost, and no supplier may be added. Dates such as "last month" are worked out by code. Clear questions skip this step.

**The model never calculates.** It chooses tools and puts text into words. Totals, percentages, checks and forecasts come from code, as finished sentences.

**Four checks guard every written answer.** It must quote the evidence, name its sources, contain no number missing from those sources, and pass a yes/no question: does the evidence really say this?

**It cannot run forever.** Each question gets at most 5 rounds of tool use and 150 seconds of tool time, and each tool at most 90 seconds.

| Folder | Contents |
|---|---|
| `procurement_ai/ingestion` | Reading PDFs, scans and the supplier list |
| `procurement_ai/retrieval` | Splitting, indexing and searching text |
| `procurement_ai/analytics` | Contract checks, anomalies, forecasts |
| `procurement_ai/agent` | The assistant, its tools and web lookups |
| `procurement_ai/reporting` | Excel and PDF reports |
| `tests`, `scripts` | Automatic tests, data generator, measurements |

## Design choices

**Splitting text: by contract clause, never across a page.** Long clauses are cut into 130-word pieces that overlap by 30 words. Each piece starts with the contract or invoice it belongs to, because the six contracts read almost alike. Fixed-size pieces would be simpler, but could mix two pages and make page citations unreliable.

**Database: SQLite.** Invoices, text pieces and their vectors share one file that needs no server. With 381 pieces, comparing a question with all of them is instant. Millions of pieces would need a vector database such as Qdrant.

**Search: meaning and keywords together, then a reranker.** Meaning search handles different wording; keyword search handles codes such as `INV-ACM-0016`. The reranker reads the best candidates again and puts them in order. On 12 questions not used for tuning:

| Method | Right page in top 5 | Right page first |
|---|---|---|
| Meaning only | 91.7% | 75.0% |
| Keywords only | 91.7% | 75.0% |
| Both combined | 100% | 66.7% |
| Both, plus reranker | 100% | 83.3% |

The reranker adds most of the search time of about 0.6 seconds. It is worth it, because it also shows when nothing fits.

**Forecast: several simple methods compete.** For each category, the method with the smallest error on past periods is used. With under a year of data, a large neural network would mostly learn noise. On 18 past periods the total was off by 3.4% on average.

Other periods, such as next quarter or the rest of the year, are forecast the same way: every method is tested on past periods of the same length and distance ahead. That needs enough history, so with invoices from January to mid-December a forecast can reach about six months ahead, until mid-June 2027. A question about 2027 as a whole gets that explanation and the longest forecast possible. A period that has partly happened adds what was already invoiced to the forecast of the rest.

**What problems would cost if they continue: a same-rate estimate.** Duplicates and overcharges found so far, per day, carried forward. Six problems are too few to test a real forecast, and the answer says so.

**Savings: each item capped at the middle online price.** An item's part of its category forecast is its share of the last 90 days' spend. It counts as overpaid only with 3 or more shops and a price more than 5% above their middle price; other items keep our price. Shop prices are kept for a week and a search that found no shop is not repeated within a day, so a repeat question takes seconds instead of a minute.

**Learning: how to read a question, never its answer.** Lessons are stored in `data/processed/memory.json`: taught words, and questions you liked or corrected with the clear question they mean. The answer is always worked out again from the documents, so a remembered question gets today's figures and citations, and nothing learned can make it repeat an old number. Short follow-ups such as `and in q3?` are never learned, because they depend on the conversation. The exams run without memory, so they always test the same assistant.

**Anomalies: median-based statistics.** One extreme price shifts an average but hardly moves a median, so spikes stand out. Copies are found by comparing file contents, whatever the file name.

**Language model: `qwen3:4b-instruct`.** It fits in the laptop's memory. Writing is slow, at about 11 word pieces a second, so the system has the model write as little as possible. That cut the typical time from 17.9 to 9.0 seconds.

## Known limits

- **The 95% forecast range is too narrow.** On past periods it held the true total 72% of the time, not 95%. All the misses involve a sudden burst of orders in November. The reports say this too.
- **Web prices are uncertain.** They change daily, may be for another pack size, and are assumed to include VAT. With fewer than 3 shops, the assistant gives no verdict.
- **Forecasts reach about six months ahead.** Further than that cannot be tested on this much history, so it is not given.
- **It can still misunderstand a question.** Open "How I got this" under an answer to see the tools it used.
- **Follow-ups use the last two questions** of the open conversation. Saved conversations can be reopened, and their follow-ups still work.
- **Only 4 of 24 items can be compared with online prices.** The others have too few shops online, so the savings forecast leaves them at our price and says so.
- **Vague wording can be misread.** Check the "I understood" line. If an invoice number fits several suppliers, it asks which one you mean.
- **It expects documents laid out like these.** A supplier with a very different invoice design may need a change to the parser.

## Install

You need Windows, [Python 3.12](https://www.python.org/downloads/), [Git](https://git-scm.com/downloads) and [Ollama](https://ollama.com/download). The models take about 2.7 GB. Download the project, then run the rest inside its folder:

```powershell
git clone https://github.com/mosaif-w/procurement-ai-assistant.git
```
```powershell
cd procurement-ai-assistant
```
```powershell
py -3.12 -m venv .venv
```
```powershell
.venv\Scripts\python.exe -m pip install -r requirements.txt
```
```powershell
ollama pull qwen3:4b-instruct
```
```powershell
.venv\Scripts\python.exe -m procurement_ai.retrieval.models
```
```powershell
.venv\Scripts\python.exe -m procurement_ai.ingestion.pipeline
```

The last command reads the documents. Run it again after adding files to `data/raw`: unchanged files are skipped and nothing is counted twice.

## Check it yourself

| Command, after `.venv\Scripts\python.exe` | What it does |
|---|---|
| `-m pytest` | 370 automatic tests, about 4 minutes |
| `evaluate.py` | The 30-question exam, about 6 minutes |
| `evaluate.py --fresh` | The 15 extra questions |
| `scripts\evaluate_traps.py` | The 10 extra trick questions |
| `scripts\evaluate_messy.py` | The 30 messy messages |
| `scripts\evaluate_coverage.py` | 74 questions of every kind, about 12 minutes |
| `scripts\evaluate_retrieval.py` | Search quality, method by method |
| `scripts\evaluate_analytics.py` | Forecast and anomaly figures |
| `scripts\record_demo.py --linkedin` | A 2-minute full-HD MP4 for social media, with a title card and a results card, saved as `reports\linkedin_demo.mp4` |
| `scripts\record_demo.py` | Films the running screen and opens the reports it makes (needs Microsoft Edge and Excel). Waiting for answers is shown 4 times faster; the caption says so |
