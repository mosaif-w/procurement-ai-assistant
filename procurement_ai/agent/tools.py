"""The assistant's tools. Each returns facts: finished sentences with their sources.

All calculating happens here or deeper down, never in the language model.
"""

import re
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from functools import cached_property
from pathlib import Path
from statistics import median

from ..analytics.anomalies import cite, find_anomalies
from ..analytics.compliance import audit
from ..analytics.problem_trend import problem_trend
from ..analytics.savings import ItemPrice, scenario
from ..reporting.analysis import analyse, scope_of
from ..reporting.answer_pdf import create_answer_pdf
from ..analytics.forecast import HORIZON, ForecastReport, Range, forecast, longest_reach, what_if
from ..config import DB_PATH, REPORTS_DIR
from ..database import connect_read_only
from ..reporting.excel_report import create_workbook
from ..reporting.pdf_report import create_pdf
from ..reporting.pdf_report import recommendations as recommended_actions
from ..reporting.report_data import average_paid, collect
from ..retrieval.search import HybridSearch, find_identifiers
from . import web
from .lookup import Catalogue, NotFound
from .safe_sql import run_query

VAT_FACTOR = 1.05
SIMILAR_PCT = 5.0  # within this of the market price counts as "in line"
SCORE_GAP = 2.0  # search results this far below the best one are not read; in tests the right page was always closer
SHOP_PRICE_DAYS = 7  # a savings forecast reuses shop prices up to a week old
SHOP_PRICE_SECONDS = 40  # items not looked up by then are treated as having no online price
SHOP_MISS_HOURS = 24  # an item no shop was found for is not searched again within this time
WEB_REUSE_HOURS = 1.0  # a price checked this recently is shown again, with its time, instead of searching again


@dataclass(frozen=True)
class Fact:
    text: str
    sources: tuple[str, ...] = ()
    complete: bool = False  # True: shown word for word. False: material for the model to read
    about_file: bool = False  # announces a created report
    optional: bool = False  # may be left out when it does not help to answer the question
    shown: str = ""  # what the person sees, if that should differ from `text`


@dataclass(frozen=True)
class ToolResult:
    facts: list[Fact] = field(default_factory=list)
    note: str = ""  # why there are no facts, or what went wrong
    files: tuple[Path, ...] = ()  # reports that were created


def _short(places: list[tuple[str, int]], limit: int = 6) -> tuple[str, ...]:
    citations = [cite(file, page) for file, page in places]
    extra = len(citations) - limit
    return tuple(citations) if extra <= 0 else (*citations[:limit], f"[and {extra} more invoice pages]")


class Toolbox:
    def __init__(self, db_path: Path = DB_PATH) -> None:
        self._path = db_path
        db = connect_read_only(db_path)
        try:
            self._search = HybridSearch(db)
            self.catalogue = Catalogue(db, self._search.vocabulary)
        finally:
            db.close()
        self._other_forecasts: dict[tuple[int, int], ForecastReport] = {}
        self.functions: dict[str, Callable[..., ToolResult]] = {
            spec["function"]["name"]: getattr(self, spec["function"]["name"]) for spec in TOOL_SPECS}

    # --- Documents and database -----------------------------------------------------------

    def hybrid_doc_search(self, query: str, vendor: str | None = None) -> ToolResult:
        vendor_id = self.catalogue.vendor(vendor)[0] if vendor else None
        hits = self._search.search(query, top_k=4, vendor_id=vendor_id)
        if not hits:
            missing = [c for c in find_identifiers(query) if c.lower() not in self._search.vocabulary]
            return ToolResult(note=f"{', '.join(missing)} does not exist in our documents." if missing
                              else "Nothing in our documents answers this.")
        return ToolResult([Fact(hit.text, (hit.citation,)) for hit in hits if hit.score >= hits[0].score - SCORE_GAP])

    def purchase_totals(self, vendor: str | None = None, item: str | None = None, category: str | None = None,
                        period: str | None = None, rank_by: str | None = None, rank_measure: str | None = None,
                        lowest_first: bool = False, limit: int = 12) -> ToolResult:
        """Units and spend for any mix of filters. The SQL is fixed here, so the model cannot get it wrong."""
        start, end = self.catalogue.period(period)
        conditions, values, scope = ["invoice_date BETWEEN ? AND ?"], [start.isoformat(), end.isoformat()], []
        if item:
            found = self.catalogue.item(item)
            conditions, values, scope = [*conditions, "sku = ?"], [*values, found.sku], [f"{found.description} ({found.sku})"]
        if vendor:
            name = self.catalogue.vendor(vendor)[1]
            conditions, values, scope = [*conditions, "vendor = ?"], [*values, name], [*scope, name]
        if category:
            match = next((c for c in self.catalogue.categories if c.lower() == category.lower()), None)
            if match is None:
                raise NotFound(f"no category called '{category}'. Categories: {', '.join(self.catalogue.categories)}")
            conditions, values, scope = [*conditions, "category = ?"], [*values, match], [*scope, match]
        where, label = " AND ".join(conditions), ", ".join(scope) or "all purchases"
        group = {"supplier": "vendor", "vendor": "vendor", "category": "category", "item": "description",
                 "invoice": "invoice_number", "month": "substr(invoice_date, 1, 7)"}.get((rank_by or "").lower())
        db = connect_read_only(self._path)
        try:
            units, spend, count = db.execute("SELECT SUM(quantity), SUM(amount_aed), COUNT(DISTINCT invoice_number) "
                                             f"FROM v_line_items WHERE {where}", values).fetchone()
            if not count:
                return ToolResult(note=f"There are no purchases of {label} from {start} to {end}.")
            places = [tuple(r) for r in db.execute(
                f"SELECT DISTINCT file, page FROM v_line_items WHERE {where} ORDER BY 1, 2", values)]
            measure = next((m for m in ("unit", "price") if m in (rank_measure or "").lower() and group), "spend")
            order = {"unit": "SUM(quantity)", "price": "SUM(amount_aed) / SUM(quantity)", "spend": "SUM(amount_aed)"}[measure]
            ranking = db.execute(f"SELECT {group}, SUM(amount_aed), SUM(quantity), MIN(sku), MIN(vendor), MIN(invoice_date) "
                                 f"FROM v_line_items WHERE {where} GROUP BY 1 ORDER BY {order} {'ASC' if lowest_first else 'DESC'}",
                                 values).fetchall() if group else []
            sellers = [r[0] for r in db.execute(f"SELECT DISTINCT vendor FROM v_line_items WHERE {where}", values)]
            monthly = db.execute(f"SELECT substr(invoice_date, 1, 7), SUM(amount_aed) / SUM(quantity) FROM v_line_items WHERE {where} "
                                 "GROUP BY 1 ORDER BY 1", values).fetchall() if item else []
            if group == "invoice_number":
                shown = [row[0] for row in ranking[:limit]]
                listed_places = [tuple(r) for r in db.execute("SELECT DISTINCT file, page FROM v_line_items WHERE invoice_number IN "
                                                              f"({', '.join('?' * len(shown))}) ORDER BY 1, 2", shown)]
            else:
                listed_places = places
            agreed = db.execute("SELECT p.*, c.price_cap_pct, c.price_cap_page FROM v_contract_prices p JOIN v_contracts c "
                                "USING (reference) WHERE p.sku = ?", (found.sku,)).fetchone() if item else None
            vat = 0 if item else db.execute(f"SELECT SUM(vat_aed) FROM v_invoices WHERE {where}", values).fetchone()[0]
            everything = db.execute("SELECT SUM(amount_aed) FROM v_line_items WHERE invoice_date BETWEEN ? AND ?",
                                    values[:2]).fetchone()[0] if scope else None
        finally:
            db.close()
        unit_text = (f"{units:,} units, AED {spend / units:,.2f} per unit on average, "
                     f"{'' if vendor else f'bought from ' + ' and '.join(sellers) + ', '}") if item else ""
        each_text = f", AED {spend / count:,.2f} each on average before VAT" if count > 1 and not item else ""
        vat_text = f" (AED {spend + vat:,.2f} including VAT, of which VAT is AED {vat:,.2f})" if vat else ""
        share_text = f" That is {spend / everything * 100:.1f}% of all spend in the same period." if everything else ""
        facts = [Fact(f"{label[0].upper()}{label[1:]}, {start} to {end}: {unit_text}AED {spend:,.2f} before VAT{vat_text}, on {count} "
                      f"invoice{'' if count == 1 else 's'}{each_text}.{share_text}", _short(places), complete=True,
                      optional=bool(ranking))]
        if ranking:
            def detail(row) -> str:
                extra = (f" ({row[3]})" if group == "description" else f" ({row[4]}, {row[5]})" if group == "invoice_number" else "")
                value = {"unit": f"{row[2]:,} units", "price": f"AED {row[1] / row[2]:,.2f} per unit", "spend": f"AED {row[1]:,.2f}"}
                return f"{row[0]}{extra} {value[measure]}"

            what = {"unit": "units bought", "price": "average price", "spend": "spend"}[measure]
            noun = {"vendor": "suppliers", "category": "categories", "description": "items", "invoice_number": "invoices"}.get(
                group, "months")
            shown = f" (first {limit} of {len(ranking)} {noun})" if len(ranking) > limit else f" ({len(ranking)} {noun})"
            title = (f"{'Lowest to highest' if lowest_first else 'Highest to lowest'} {what} by {rank_by.lower()}"
                     f"{'' if measure == 'unit' else ', before VAT'}, {label}, {start} to {end}{shown}:")
            numbered = [f"{n}. {detail(row)}" for n, row in enumerate(ranking[:limit], 1)]
            facts.insert(0, Fact(f"{title} {'; '.join(numbered)}.", _short(listed_places), complete=True,
                                 shown=title + "".join(f"\n    {line}" for line in numbered) + "\n\n   "))
        if len(monthly) > 1:
            change = (monthly[-1][1] / monthly[0][1] - 1) * 100
            facts.append(Fact(
                f"Average price of {found.description} by month, before VAT: {'; '.join(f'{m} AED {p:,.2f}' for m, p in monthly)}. "
                f"From the first to the last month the price {'rose' if change >= 0 else 'fell'} by {abs(change):.1f}%.",
                _short(places), complete=True, optional=True))
        if agreed:
            over = (spend / units / agreed["contract_price_aed"] - 1) * 100
            facts += [
                Fact(f"The contract price of {found.description} is AED {agreed['contract_price_aed']:,.2f} before VAT.",
                     (cite(agreed["file"], agreed["page"]),), complete=True, optional=True),
                Fact(f"Price limit for {found.description}: {agreed['vendor']} may charge at most {agreed['price_cap_pct']:g}% more than "
                     f"the contract price. On average we paid {abs(over):.1f}% {'more' if over >= 0 else 'less'} than the contract price.",
                     (cite(agreed["file"], agreed["price_cap_page"]),), complete=True, optional=True)]
        return ToolResult(facts)

    def difference(self, first: dict, second: dict) -> Fact | None:
        """Two purchase totals side by side, with the difference and the change in percent."""
        totals = []
        for arguments in (first, second):
            facts = self.purchase_totals(**{k: v for k, v in arguments.items() if k in ("vendor", "item", "category", "period")}).facts
            if not facts:
                return None
            label, amount = re.match(r"(.+?): .*?AED ([\d,]+\.\d\d) before VAT", facts[0].text).groups()
            totals.append((label, float(amount.replace(",", "")), facts[0].sources))
        (a, x, sources_a), (b, y, sources_b) = totals
        if not y:
            return None
        change = x - y
        return Fact(f"{a}: AED {x:,.2f}. {b}: AED {y:,.2f}. The first is AED {abs(change):,.2f} "
                    f"{'more' if change >= 0 else 'less'} than the second, a change of {change / y * 100:+.1f}%.",
                    (*sources_a[:3], *sources_b[:3]), complete=True)

    def invoice_lookup(self, invoice: str, item: str | None = None) -> ToolResult:
        """Everything about one invoice, already compared with its contract."""
        code = next(iter(re.findall(r"INV-[A-Z]+-\d+", invoice.upper())), invoice.strip().upper())
        if code.strip("#").isdigit():
            choices = [f"INV-{letters}-{int(code.strip('#')):04d}" for letters in self.catalogue.invoice_codes]
            return ToolResult(note=f"Which invoice do you mean: {', '.join(choices[:-1])} or {choices[-1]}?")
        sku = self.catalogue.item(item).sku if item else None
        db = connect_read_only(self._path)
        try:
            row = db.execute("SELECT * FROM v_invoices WHERE invoice_number = ?", (code,)).fetchone()
            if row is None:
                return ToolResult(note=f"{code} does not exist in our documents.")
            contract = db.execute("SELECT * FROM v_contracts WHERE vendor = ? AND ? BETWEEN start_date AND end_date",
                                  (row["vendor"], row["invoice_date"])).fetchone()
            prices = {p["sku"]: p for p in db.execute("SELECT * FROM v_contract_prices WHERE reference = ?",
                                                      (contract["reference"],))} if contract else {}
            lines = db.execute("SELECT * FROM v_line_items WHERE invoice_number = ? ORDER BY line_no", (code,)).fetchall()
            day = date.fromisoformat(row["invoice_date"])
            copies = [f for f in audit(db, day, day, row["vendor"])[1] if f.invoice == code and f.rule == "duplicate invoice"]
        finally:
            db.close()

        facts = [self._billed_item(code, [l for l in lines if l["sku"] == s], prices.get(s), contract)
                 for s in dict.fromkeys(l["sku"] for l in lines) if sku in (None, s)]
        if not facts:
            return ToolResult(note=f"{self.catalogue.item(item).description} is not on {code}.")
        days, agreed = row["net_days"], contract["net_days"] if contract else None
        compared = ("" if agreed is None else f" The contract says {agreed} days, so the invoice "
                    + ("matches the contract" if days == agreed else "is too short and breaks the contract" if days < agreed
                       else "is more generous than the contract") + ".")
        first_page = cite(row["file"], 1)
        facts = [
            Fact(f"{code} was issued by {row['vendor']} on {row['invoice_date']}.", (first_page,)),
            Fact(f"{code} must be paid within {days} days, by {row['due_date']}.{compared}",
                 (first_page, cite(contract["file"], contract["page"])) if contract else (first_page,)),
            Fact(f"{code} total: AED {row['total_aed']:,.2f} including VAT (AED {row['subtotal_aed']:,.2f} before VAT, plus "
                 f"AED {row['vat_aed']:,.2f} VAT).", (cite(row["file"], row["page"]),)),
            *facts, *(Fact(f"Warning: {f.detail}.", f.citations) for f in copies)]
        return ToolResult([replace(fact, complete=True, optional=True) for fact in facts])

    @staticmethod
    def _billed_item(code: str, lines: list, price, contract) -> Fact:
        units, highest = sum(l["quantity"] for l in lines), max(l["unit_price_aed"] for l in lines)
        pages = dict.fromkeys(l["page"] for l in lines)
        sources = [cite(lines[0]["file"], page, [l["line_no"] for l in lines if l["page"] == page]) for page in pages]
        compared = ""
        if price:
            rise = (highest / price["contract_price_aed"] - 1) * 100
            compared = (f" The contract price is AED {price['contract_price_aed']:,.2f}, so this is {abs(rise):.1f}% "
                        f"{'above' if rise >= 0 else 'below'} it. The contract allows up to {contract['price_cap_pct']:g}% above, so this "
                        f"price is {'not allowed' if rise > contract['price_cap_pct'] else 'allowed'}.")
            sources += [cite(price["file"], price["page"]), cite(price["file"], contract["price_cap_page"])]
        return Fact(f"{code} bills {units:,} units of {lines[0]['description']} ({lines[0]['sku']}) at AED {highest:,.2f} each, "
                    f"AED {sum(l['amount_aed'] for l in lines):,.2f} before VAT.{compared}", tuple(sources))

    def relational_sql_query(self, sql: str) -> ToolResult:
        result = run_query(self._path, sql)
        if all(value is None for row in result.rows for value in row):
            return ToolResult(note="No matching records in the database.")
        places = result.sources
        if not places and {"file", "page"} <= set(result.columns):
            file, page = result.columns.index("file"), result.columns.index("page")
            places = sorted({(row[file], row[page]) for row in result.rows})
        rows = "; ".join(", ".join(
            f"{name} = {f'{value:,.2f}' if isinstance(value, float) else value}"
            for name, value in zip(result.columns, row) if name not in ("file", "page")) for row in result.rows)
        more = " (only the first rows)" if result.truncated else ""
        text, sources = f"Database result{more} for {sql}\n{rows}", _short(places) or ("[Invoice database]",)
        if len(result.rows) == 1:
            def plain(name: str) -> str:
                name = re.sub(r"(?i)^count\(.*\)$", "number of records", name)
                return re.sub(r"(?i)\b(sum|min|max|avg)\((.+)\)", r"\1 of \2", name).replace("_aed", "").replace("_", " ")

            def value(name: str, item) -> str:
                money_column = re.search(r"(?i)aed|vat|total|spend|spent|amount|price|cost", name)
                return (f"AED {item:,.2f}" if money_column and isinstance(item, (int, float)) else
                        f"{item:,.2f}" if isinstance(item, float) else f"{item:,}" if isinstance(item, int) else str(item))
            pairs = [f"{plain(name)}: {value(name, item)}" for name, item in zip(result.columns, result.rows[0])
                     if name not in ("file", "page")]
            return ToolResult([Fact(text, sources, complete=True, shown=f"From the invoice database: {'; '.join(pairs)}.")])
        # A list is shown exactly as the database gave it. Copying it out again would be slow and could go wrong.
        lines = ["; ".join(f"{'AED ' if name.endswith('_aed') else ''}{f'{value:,.2f}' if isinstance(value, float) else value}"
                           for name, value in zip(result.columns, row) if name not in ("file", "page")) for row in result.rows]
        shown = f"Found {len(lines)} records{more}:" + "".join(f"\n    - {line}" for line in dict.fromkeys(lines)) + "\n\n   "
        return ToolResult([Fact(text, sources, complete=True, shown=shown)])

    # --- The web --------------------------------------------------------------------------

    def live_web_research(self, query: str) -> ToolResult:
        """Refuses to send anything internal: supplier names, invoice numbers or our item codes."""
        private = find_identifiers(query) + [names[0] for names in self.catalogue.vendors.values()
                                             if any(n.lower() in query.lower() for n in names)]
        if private:
            return ToolResult(note=f"Not searched on the web, because {', '.join(private)} is internal information.")
        results = web.search_web(query)[:5]
        if not results:
            return ToolResult(note="The web search found nothing.")
        return ToolResult([Fact(f"Web page '{r.title}': {r.snippet}", (f"[{r.url}]",)) for r in results])

    def compare_market_price(self, item: str, period: str | None = None) -> ToolResult:
        found = self.catalogue.item(item)
        start, end = self.catalogue.period(period or "last 90 days")
        db = connect_read_only(self._path)
        try:
            paid, rows = average_paid(db, found.sku, start, end)
        finally:
            db.close()
        if not rows:
            return ToolResult(note=f"We did not buy {found.description} between {start} and {end}.")
        units = sum(r["quantity"] for r in rows)
        with_vat = paid * VAT_FACTOR
        facts = [Fact(
            f"From {start} to {end} we paid AED {paid:,.2f} per unit on average for {found.description} "
            f"({found.sku}): {units:,} units on {len({r['invoice_number'] for r in rows})} invoices. "
            f"With 5% VAT that is AED {with_vat:,.2f}.",
            _short(sorted({(r["file"], r["page"]) for r in rows})), complete=True)]
        try:
            offers, checked = web.find_offers(found.description, reuse_hours=WEB_REUSE_HOURS)
            reason = "No reliable online price was found for this exact product"
        except ConnectionError as error:
            offers, reason = [], f"Live web prices are not available right now ({error})"
        if not offers:
            return ToolResult([*facts, Fact(f"{reason}, so I cannot say whether we are overpaying.", complete=True)])

        market = median(o.price_aed for o in offers)
        listed = "; ".join(f"AED {o.price_aed:,.2f} at {o.site}" for o in offers)
        gap = (with_vat / market - 1) * 100
        verdict = ("too few shops to judge" if len(offers) < 3 else
                   "in line with the market" if abs(gap) <= SIMILAR_PCT else
                   "we appear to be overpaying" if gap > 0 else "we are not overpaying")
        caution = " Fewer than 3 shops were found, and the pack size may differ." if len(offers) < 3 else ""
        return ToolResult([*facts, Fact(
            f"Online prices checked on {checked:%Y-%m-%d at %H:%M}: {listed}. The middle price is AED {market:,.2f}.",
            tuple(f"[{o.url}]" for o in offers), complete=True), Fact(
            f"Including VAT, we pay {abs(gap):.1f}% {'more' if gap > 0 else 'less'} than the middle online price: "
            f"{verdict}. This assumes the shop prices include VAT.{caution}", complete=True)])

    # --- Audits and forecasts ----------------------------------------------------------------

    def compliance_auditor(self, period: str | None = None, vendor: str | None = None) -> ToolResult:
        start, end = self.catalogue.period(period)
        name = self.catalogue.vendor(vendor)[1] if vendor else None
        db = connect_read_only(self._path)
        try:
            checked, findings = audit(db, start, end, name)
        finally:
            db.close()
        if not checked:
            return ToolResult(note=f"There are no invoices from {start} to {end}.")
        over = [f for f in findings if f.rule == "price above contract"]
        copies = [f for f in findings if f.rule == "duplicate invoice"]
        money = "".join([
            f" Overcharges above the contract price limits: AED {sum(f.amount_aed for f in over):,.2f} before VAT on "
            f"{len(over)} invoice{'' if len(over) == 1 else 's'}." if over else "",
            f" Duplicate invoices: AED {sum(f.amount_aed for f in copies):,.2f} that must not be paid twice." if copies else ""])
        return ToolResult([
            Fact(f"Checked {checked} invoices{f' from {name}' if name else ''} dated {start} to {end} against the signed "
                 f"contracts: {len(findings)} discrepanc{'y' if len(findings) == 1 else 'ies'} found.{money}", complete=True),
            *(Fact(f"{f.invoice} ({f.vendor}, {f.issued}), {f.rule}: {f.detail}.", f.citations, complete=True)
              for f in findings)])

    def contract_terms(self, vendor: str | None = None) -> ToolResult:
        """The signed terms of one supplier's contract, or of all: dates, payment, price limit, delivery and late credit."""
        name = self.catalogue.vendor(vendor)[1] if vendor else None
        db = connect_read_only(self._path)
        try:
            rows = db.execute("SELECT * FROM v_contracts WHERE vendor = COALESCE(?, vendor) ORDER BY end_date, vendor",
                              (name,)).fetchall()
        finally:
            db.close()
        if not rows:
            return ToolResult(note=f"There is no contract with {name} in our documents.")
        facts = []
        for c in rows:
            who = f"{c['reference']} with {c['vendor']} ({c['category']})"
            facts += [
                Fact(f"Contract {who} runs from {c['start_date']} to {c['end_date']}.", (cite(c["file"], c["page"]),),
                     complete=True, optional=True),
                Fact(f"Payment terms in {c['reference']} ({c['vendor']}): each invoice is paid within {c['net_days']} days of "
                     f"the invoice date (Net {c['net_days']}).", (cite(c["file"], c["page"]),), complete=True, optional=True),
                Fact(f"Price limit in {c['reference']} ({c['vendor']}): a billed unit price may be at most {c['price_cap_pct']:g}% "
                     f"above the contract price, unless the buyer agreed in writing; any excess is refundable.",
                     (cite(c["file"], c["price_cap_page"]),), complete=True, optional=True),
                Fact(f"Delivery in {c['reference']} ({c['vendor']}): within {c['delivery_days']} calendar days of the order. For "
                     f"each full week of delay the buyer may claim a credit of {c['late_credit_pct']:g}% of the value of the "
                     f"delayed goods.", (cite(c["file"], c["delivery_page"]),), complete=True, optional=True)]
        return ToolResult(facts)

    def problem_forecast(self, period: str | None = None) -> ToolResult:
        """What duplicates and overcharges cost so far, and would cost if they kept happening at the same rate."""
        start, end = self.catalogue.period(period)
        db = connect_read_only(self._path)
        try:
            checked, findings = audit(db, start, end)
        finally:
            db.close()
        if not checked:
            return ToolResult(note=f"There are no invoices from {start} to {end}.")
        trend = problem_trend(findings, start, end)
        names = {"duplicate invoice": ("duplicate invoice", "duplicate invoices"),
                 "price above contract": ("price above the contract", "prices above the contract"),
                 "payment terms": ("payment period shorter than the contract", "payment periods shorter than the contract")}
        kinds = ", ".join(f"{count} {names.get(rule, (rule, rule + 's'))[count != 1]}" for rule, count in sorted(trend.counts.items()))
        facts = [Fact(f"From {start} to {end} ({trend.days} days, {checked} invoices), {len(findings)} contract problem"
                      f"{'' if len(findings) == 1 else 's'} were found: {kinds or 'none'}.", complete=True)]
        if trend.costly:
            facts += [
                Fact(f"The {trend.costly} duplicates and overcharges among them came to AED {trend.cost_aed:,.2f}, about "
                     f"AED {trend.cost_for(30):,.0f} per 30 days.", trend.citations[:6], complete=True),
                Fact(f"If these problems keep happening at the same rate, they would cost about AED {trend.cost_for(30):,.0f} "
                     f"in the next 30 days and AED {trend.cost_for(365):,.0f} over the next 12 months, with about "
                     f"{trend.problems_for(30):.1f} new problems every 30 days. This is a same-rate estimate from "
                     f"{len(findings)} past problems, not a tested forecast.", complete=True)]
        if trend.counts.get("payment terms"):
            facts.append(Fact("Payment periods shorter than the contract cost no money by themselves, so they are counted "
                              "but not priced.", complete=True))
        return ToolResult(facts)

    def anomaly_scan(self, vendor: str | None = None, period: str | None = None, kind: str | None = None) -> ToolResult:
        name = self.catalogue.vendor(vendor)[1] if vendor else None
        start, end = self.catalogue.period(period)
        db = connect_read_only(self._path)
        try:
            dates = {r[0]: r[1] for r in db.execute("SELECT invoice_number, invoice_date FROM v_invoices")}
            word = next((w for w in ("spike", "duplicate", "burst") if w in (kind or "").lower()), "")
            found = [a for a in find_anomalies(db) if name in (None, a.vendor) and word in a.kind
                     and (not a.invoices or start.isoformat() <= dates[a.invoices[0]] <= end.isoformat())]
        finally:
            db.close()
        return ToolResult([
            Fact(f"{len(found)} unusual pattern{'' if len(found) == 1 else 's'} found{f' for {name}' if name else ''} "
                 f"from {start} to {end}.", complete=True),
            *(Fact(f"{a.kind.capitalize()} (severity {a.severity}/100), {a.vendor}, {', '.join(a.invoices)}: {a.detail}. "
                   f"Money involved: AED {a.amount_aed:,.2f}.", a.citations, complete=True) for a in found)])

    @cached_property
    def _forecast(self) -> ForecastReport:
        db = connect_read_only(self._path)
        try:
            return forecast(db)
        finally:
            db.close()

    @property
    def forecast_report(self) -> ForecastReport:
        return self._forecast

    @property
    def _history(self) -> tuple[str, ...]:
        return (f"[Forecast from all invoices dated {self.catalogue.first_day} to {self.catalogue.last_day}]",)

    def _forecast_for(self, skip: int, days: int) -> ForecastReport:
        """The forecast of the `days` days that start `skip` days after the newest invoice."""
        if (skip, days) == (0, HORIZON):
            return self._forecast
        if (skip, days) not in self._other_forecasts:
            db = connect_read_only(self._path)
            try:
                self._other_forecasts[(skip, days)] = forecast(db, skip, days)
            finally:
                db.close()
        return self._other_forecasts[(skip, days)]

    def _invoiced(self, start: date, end: date) -> dict[str, float]:
        """Spend before VAT per category, from the invoices themselves."""
        db = connect_read_only(self._path)
        try:
            return {r[0]: r[1] for r in db.execute("SELECT category, SUM(amount_aed) FROM v_line_items WHERE invoice_date "
                                                   "BETWEEN ? AND ? GROUP BY category", (start.isoformat(), end.isoformat()))}
        finally:
            db.close()

    def spend_forecast(self, category: str | None = None, period: str | None = None) -> ToolResult:
        catalogue, last = self.catalogue, self.catalogue.last_day
        start, end = catalogue.future_period(period) if period else (last + timedelta(days=1), last + timedelta(days=HORIZON))
        if end <= last:
            return ToolResult([Fact(f"{start} to {end} is already over (the newest invoice is dated {last}), so these are "
                                    f"actual figures, not a forecast.", complete=True),
                               *self.purchase_totals(category=category, period=f"{start} to {end}").facts])
        longest = longest_reach((last - catalogue.first_day).days + 1)
        if (end - last).days > longest:
            limit = last + timedelta(days=longest)
            return ToolResult([Fact(
                f"A forecast until {end} is not possible. Every forecast is first tested on past invoices, and invoices from "
                f"{catalogue.first_day} to {last} allow forecasts until {limit} at most. Here is the longest forecast possible.",
                complete=True), *self.spend_forecast(category, f"{last + timedelta(days=1)} to {limit}").facts])
        skip = max(0, (start - last).days - 1)
        report = self._forecast_for(skip, (end - last).days - skip)
        chosen = [c for c in report.categories if not category or c.category.lower() == category.lower()]
        if not chosen:
            raise NotFound(f"no category called '{category}'. Categories: {', '.join(self.catalogue.categories)}")
        # Part of the period may be over already: that part is what was invoiced, the rest is forecast.
        already = start <= last
        invoiced = self._invoiced(start, last) if already else {}

        def amount(forecast_part: Range, spent: float) -> str:
            if not already:
                return (f"AED {forecast_part.expected:,.0f} before VAT, 95% range AED {forecast_part.low:,.0f} to "
                        f"AED {forecast_part.high:,.0f}")
            return (f"about AED {spent + forecast_part.expected:,.0f} before VAT, 95% range AED {spent + forecast_part.low:,.0f} "
                    f"to AED {spent + forecast_part.high:,.0f}. That is AED {spent:,.2f} already invoiced from {start} to {last}, "
                    f"plus a forecast of AED {forecast_part.expected:,.0f} for {report.first_day} to {end}")

        t, v, d = report.total_aed, report.validation_total, report.main_driver
        if already:
            overall = [f"Total spend for {start} to {end}: {amount(t, sum(invoiced.values()))}.",
                       f"In the forecast part, the biggest cost driver is {d.category}: AED {d.spend_aed.expected:,.0f}, "
                       f"{d.spend_aed.expected / t.expected * 100:.0f}% of it."]
        else:
            overall = [f"Total spend forecast for {report.first_day} to {report.last_day}: {amount(t, 0)}. The last "
                       f"{report.days} days were AED {report.total_last_30_days_aed:,.0f}.",
                       f"The biggest cost driver is {d.category}: AED {d.spend_aed.expected:,.0f}, "
                       f"{d.spend_aed.expected / t.expected * 100:.0f}% of the total."]
        if v.predictions:
            overall.append(f"Reliability{' of the forecast part' if already else ''}: over {v.predictions} past periods the "
                           f"total was off by {v.mean_error_pct:.1f}% on average, and the true value was inside the 95% range "
                           f"{v.coverage_pct:.0f}% of the time.")
        else:
            overall.append(f"Reliability: the models were tested on {report.past_tests} past periods of this length. That is "
                           f"too few to also check the 95% range, so treat this long forecast as rough.")
        if already:
            each = [f"{c.category}, {start} to {end}: {amount(c.spend_aed, invoiced.get(c.category, 0.0))}." for c in chosen]
        else:
            each = [
                f"{c.category}, {report.first_day} to {report.last_day}: AED {c.spend_aed.expected:,.0f} "
                f"(95% range {c.spend_aed.low:,.0f} to {c.spend_aed.high:,.0f}), {c.units.expected:,.0f} units "
                f"(95% range {c.units.low:,.0f} to {c.units.high:,.0f})." for c in chosen]
        # One category is always shown next to the total, so it cannot be mistaken for the whole forecast.
        facts = each + overall if category else overall + each
        return ToolResult([Fact(text, self._history, complete=True) for text in facts])

    def answer_report(self, path: Path, question: str, typed: str, answer: str, evidence: list, lookups: list) -> Path:
        """A PDF with the answer and a full analysis of what the question was about."""
        db = connect_read_only(self._path)
        try:
            scope = scope_of([lookup.arguments for lookup in lookups], f"{typed} {question}", self.catalogue)
            found = analyse(db, scope, self.catalogue, self._forecast)
            return create_answer_pdf(path, question, typed, answer, evidence, lookups,
                                     (self.catalogue.first_day, self.catalogue.last_day), found, db)
        finally:
            db.close()

    @staticmethod
    def _shop_prices(names: list[str]) -> dict[str, list[web.Offer]]:
        """Online offers per product name. Only product names are searched. Slow lookups are left out."""
        pool = ThreadPoolExecutor(6)
        skip = web.recent_misses(SHOP_MISS_HOURS) - web.saved_products(SHOP_PRICE_DAYS * 24)
        futures = {pool.submit(web.find_offers, name, SHOP_PRICE_DAYS * 24): name for name in names if name not in skip}
        done, _ = wait(futures, timeout=SHOP_PRICE_SECONDS)
        pool.shutdown(wait=False, cancel_futures=True)
        found = {}
        for future in done:
            try:
                found[futures[future]] = future.result()[0]
            except ConnectionError:
                pass
        return found

    def savings_forecast(self, period: str | None = None, item: str | None = None) -> ToolResult:
        """Spend if we keep buying as now, and if we never paid more than the middle online price."""
        catalogue, last = self.catalogue, self.catalogue.last_day
        start, end = catalogue.future_period(period) if period else (last + timedelta(days=1), last + timedelta(days=HORIZON))
        if end <= last:
            return ToolResult(note=f"{start} to {end} is already over, and a saving can only be forecast for the future.")
        facts: list[Fact] = []
        start = max(start, last + timedelta(days=1))
        longest = longest_reach((last - catalogue.first_day).days + 1)
        limit = last + timedelta(days=longest)
        if start > limit:
            facts.append(Fact(f"A forecast for {start} to {end} is not possible. Every forecast is first tested on past "
                              f"invoices, and invoices from {catalogue.first_day} to {last} allow forecasts until {limit} at "
                              f"most. Here is the longest forecast possible.", complete=True))
            start, end = last + timedelta(days=1), limit
        elif end > limit:
            end = limit
            facts.append(Fact(f"A forecast can reach at most until {end}, so this covers {start} to {end}.", complete=True))
        skip = (start - last).days - 1
        report = self._forecast_for(skip, (end - last).days - skip)
        since = last - timedelta(days=89)
        db = connect_read_only(self._path)
        try:
            bought = db.execute("SELECT sku, description, category, SUM(amount_aed) AS spend FROM v_line_items "
                                "WHERE invoice_date BETWEEN ? AND ? GROUP BY sku", (since.isoformat(), last.isoformat())).fetchall()
            paid = {r["sku"]: average_paid(db, r["sku"], since, last) for r in bought}
            _, findings = audit(db, catalogue.first_day, last)
        finally:
            db.close()
        offers = self._shop_prices([r["description"] for r in bought])
        items = [ItemPrice(r["sku"], r["description"], r["category"], paid[r["sku"]][0], r["spend"],
                           tuple(o.price_aed for o in offers.get(r["description"], [])),
                           _short(sorted({(x["file"], x["page"]) for x in paid[r["sku"]][1]}), 3)
                           + tuple(f"[{o.url}]" for o in offers.get(r["description"], [])))
                 for r in bought]
        result = scenario(report, items)
        now, market, saved = result.as_now, result.at_market, result.saving_aed
        facts.append(Fact(f"Keep buying as now: spend for {report.first_day} to {report.last_day} is forecast at AED "
                          f"{now.expected:,.0f} before VAT, 95% range AED {now.low:,.0f} to AED {now.high:,.0f}.",
                          self._history, complete=True))
        checked = len(items) - len(result.unknown)
        if result.savings:
            facts.append(Fact(
                f"Paying no more than the middle online price: about AED {market.expected:,.0f} before VAT, 95% range AED "
                f"{market.low:,.0f} to AED {market.high:,.0f}. That is about AED {saved:,.0f} less "
                f"({saved / now.expected * 100:.1f}%), from {len(result.savings)} item{'' if len(result.savings) == 1 else 's'} "
                f"we pay more for than online. {checked} of {len(items)} items could be compared with online prices.",
                self._history, complete=True))
        else:
            facts.append(Fact(f"None of the {checked} items that could be compared with online prices costs us more than 5% "
                              f"above the middle online price, so buying at market prices would not lower this forecast.",
                              complete=True))
        wanted = catalogue.item(item).sku if item else None  # a named item comes first; every overpaid item is shown
        for s in sorted(result.savings, key=lambda s: s.item.sku != wanted):
            facts.append(Fact(
                f"{s.item.description}: we paid AED {s.item.paid_aed:,.2f} per unit before VAT on average in the last 90 "
                f"days (AED {s.item.paid_aed * 1.05:,.2f} with VAT). The middle price at {len(s.item.shop_prices)} shops is "
                f"AED {s.market_aed:,.2f} with VAT. Its part of the forecast is about AED {s.forecast_aed:,.0f}; at the "
                f"online price that is about AED {s.saving_aed:,.0f} less.", s.item.citations, complete=True))
        if result.fair:
            facts.append(Fact("Already at or below the online price: " + ", ".join(i.description for i in result.fair) + ".",
                              tuple(c for i in result.fair for c in i.citations if c.startswith("[http")), complete=True))
        if result.unknown:
            facts.append(Fact(f"{len(result.unknown)} items had too few shops online to judge and stay at our price: "
                              + ", ".join(i.description for i in result.unknown) + ".", complete=True))
        problems = problem_trend(findings, catalogue.first_day, last)
        if problems.costly:
            facts.append(Fact(f"Separately, duplicates and overcharges have cost about AED {problems.cost_for(report.days):,.0f} "
                              f"per {report.days} days so far. Stopping them avoids that money at risk.",
                              problems.citations[:6], complete=True))
        facts.append(Fact("Shop prices are assumed to include VAT, change daily and may be for another pack size. The saving "
                          "assumes suppliers match these prices or we buy elsewhere; the contracts may not allow that at once.",
                          complete=True))
        return ToolResult(facts)

    def what_if(self, price_change_pct: float = 0, quantity_change_pct: float = 0, item: str | None = None,
                category: str | None = None, vendor: str | None = None) -> ToolResult:
        price, quantity = float(price_change_pct), float(quantity_change_pct)
        found = self.catalogue.item(item) if item else None
        facts: list[Fact] = []
        db = connect_read_only(self._path)
        try:
            if vendor and not found and not category:
                name = self.catalogue.vendor(vendor)[1]
                sold = [r[0] for r in db.execute("SELECT DISTINCT category FROM v_invoices WHERE vendor = ?", (name,))]
                if len(sold) != 1:
                    return ToolResult(note=f"{name} sells us {len(sold)} categories, so the forecast cannot be split by supplier.")
                category = sold[0]
                facts.append(Fact(f"{name} sells us only {category}, and forecasts are made per category, so this applies "
                                  f"to the whole {category} forecast.", complete=True))
            result = what_if(db, self._forecast, category=category, sku=found.sku if found else None,
                             price_change_pct=price, quantity_change_pct=quantity)
        finally:
            db.close()
        after = result.after_aed
        return ToolResult([*facts, Fact(
            f"If {found.description if found else result.scope} changes by {price:+g}% in price and {quantity:+g}% in "
            f"quantity, total spend for the next 30 days goes from AED {result.before_aed.expected:,.0f} to "
            f"AED {after.expected:,.0f}, a change of AED {result.difference_aed:+,.0f} "
            f"(95% range AED {after.low:,.0f} to AED {after.high:,.0f}).", self._history, complete=True)])

    def recommendations(self, period: str | None = None) -> ToolResult:
        """What to do: the same cited actions as the PDF report, worked out from the audit, anomalies, forecast and web prices."""
        start, end = self.catalogue.period(period)
        if start > self.catalogue.last_day:
            start, end = self.catalogue.period("all")
        db = connect_read_only(self._path)
        try:
            actions = recommended_actions(collect(db, self._forecast, start, end))
        finally:
            db.close()
        if not actions:
            return ToolResult([Fact(f"Checking invoices dated {start} to {end} against the contracts, the forecast and online "
                                    f"prices found nothing that needs action.", complete=True)])
        return ToolResult([
            Fact(f"{len(actions)} recommended action{'' if len(actions) == 1 else 's'}, from checking invoices dated {start} to "
                 f"{end} against the contracts, the forecast and online prices:", complete=True),
            *(Fact(f"{number}. {text}", citations, complete=True) for number, (text, citations) in enumerate(actions, 1))])

    # --- Reports -----------------------------------------------------------------------------

    def create_report(self, format: str = "excel", period: str | None = None) -> ToolResult:
        """Excel audit workbook or PDF brief. Both show the same calculated facts."""
        is_pdf = "pdf" in format.lower()
        # "next 30 days" describes the forecast, which every report contains, not the invoices to audit.
        start, end = self.catalogue.period("all" if period and "next" in period.lower() else period)
        if start > self.catalogue.last_day:
            start, end = self.catalogue.period("all")
        name = f"{'procurement_brief' if is_pdf else 'procurement_audit'}_{start}_to_{end}_{datetime.now():%Y%m%d_%H%M%S}"
        path = REPORTS_DIR / f"{name}.{'pdf' if is_pdf else 'xlsx'}"
        db = connect_read_only(self._path)
        try:
            data = collect(db, self._forecast, start, end)
            (create_pdf if is_pdf else create_workbook)(db, data, path)
        finally:
            db.close()
        kind = "PDF report" if is_pdf else "Excel workbook"
        return ToolResult([Fact(f"{kind} saved as {path.name}, covering invoices from {start} to {end}.", complete=True,
                                about_file=True)],
                          files=(path,))


def _tool(name: str, description: str, required: tuple[str, ...] = (), **parameters: str) -> dict:
    return {"type": "function", "function": {
        "name": name, "description": description, "parameters": {
            "type": "object", "required": list(required),
            "properties": {key: {"type": "number" if key.endswith("_pct") else "string", "description": text}
                           for key, text in parameters.items()}}}}


TOOL_SPECS = [
    _tool("hybrid_doc_search", "Search the text of contracts, invoices and the vendor list. Use for what a contract says: "
          "delivery, late credits, returns, rejecting goods, notice periods, penalties, signatures, tax numbers.", ("query",),
          query="what to look for", vendor="supplier name, if the question names one"),
    _tool("invoice_lookup", "Everything about one invoice: date, due date, supplier, total, VAT, items, prices and how they "
          "compare with the contract. Use whenever the question gives an invoice number.", ("invoice",),
          invoice="e.g. INV-ABC-0001", item="item name or SKU, optional"),
    _tool("purchase_totals", "Total spend, units, average price paid, contract price and price changes over time for a "
          "supplier, item, category or period. Also who sells an item, and ranked lists of suppliers, items, categories, months "
          "or invoices. Prefer this over SQL.", vendor="supplier, only if the question names one",
          item="item name or SKU, optional", category="optional", period="e.g. Q3, August 2026, 2024, all",
          rank_by="supplier, category, item, month or invoice, optional", rank_measure="spend, units or price, optional"),
    _tool("relational_sql_query", "Run one SQLite SELECT on the views. Use for contract dates and for lists or counts that the "
          "other tools cannot do.", ("sql",), sql="the SELECT statement"),
    _tool("live_web_research", "Search the public web for news, tax or currency rates. Never include supplier names.",
          ("query",), query="web search words"),
    _tool("compare_market_price", "Compare what we paid for an item with live online prices. Use for market price and "
          "overpaying questions.", ("item",), item="item name or SKU", period="e.g. last 90 days"),
    _tool("compliance_auditor", "List the invoices that break their contract: payment terms, price limits, VAT and duplicates. "
          "Use for audits and discrepancies. Not for questions about what a contract says.", period="e.g. Q3, August, all",
          vendor="supplier name, optional"),
    _tool("anomaly_scan", "Find price spikes, duplicate billing and unusual order patterns.",
          vendor="supplier name, optional", period="e.g. Q3, all",
          kind="price spike, duplicate or order burst; leave out for all"),
    _tool("spend_forecast", "Forecast spend and units with 95% ranges and the main cost driver, for the next 30 days or another "
          "future period. For a period that has partly happened, such as this year, it adds what was already invoiced.",
          category="one category, optional",
          period="future period, e.g. next 90 days, rest of the year, Q1 2027, 2026; leave out for the next 30 days"),
    _tool("problem_forecast", "What contract problems (duplicates, overcharges, payment terms) cost so far, and what they would "
          "cost in the coming months if they continue. Use for 'if the problems continue' questions.",
          period="invoices to learn from, e.g. Q3, all"),
    _tool("contract_terms", "The signed terms of supplier contracts: start and end dates, payment days, price limit, "
          "delivery days and late-delivery credit. Use for questions about these terms or when contracts end.",
          vendor="supplier, optional; leave out for all contracts"),
    _tool("savings_forecast", "Forecast spend if we keep buying as now, and if we never paid more than online market prices: "
          "the possible saving, item by item. Use for 'what if we buy at market price', 'without overpaying', 'how much could "
          "we save', 'best case' questions.", period="future period, e.g. next 30 days, next quarter; leave out for 30 days",
          item="one item, optional"),
    _tool("recommendations", "What we should do to save money and fix problems: refunds to claim, invoices not to pay twice, "
          "prices to renegotiate, contracts to renew. Use for advice, improvement and saving questions.",
          period="invoices to check, e.g. Q3, all"),
    _tool("create_report", "Create a file: an Excel audit workbook or a PDF executive report. Use when the question asks to "
          "export, generate or download one.", ("format",), format="excel or pdf", period="invoices to audit, e.g. Q3, all"),
    _tool("what_if", "What happens to the next 30 days' spend if prices rise or fall, or if we order more or less. Use for "
          "every question with such an 'if'.", item="item name or SKU, optional",
          category="category, optional", vendor="supplier, optional: the change applies to what it sells us",
          price_change_pct="e.g. 10 or -5", quantity_change_pct="e.g. 10 or -5"),
]
