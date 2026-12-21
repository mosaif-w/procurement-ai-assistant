"""Turning what people type (a supplier, an item, a period) into exact database values."""

import re
import sqlite3
from calendar import monthrange
from dataclasses import dataclass
from datetime import date, timedelta
from difflib import get_close_matches

from ..ingestion.vendor_matching import best_match, normalise

MONTHS = ("january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
          "november", "december")
_MONTH = "|".join([*MONTHS, "sept", *(m[:3] for m in MONTHS)])
_SPAN = rf"(?:(?:{_MONTH}|q[1-4]|h[12]|(?:the )?(?:first|second) half|(?:last |the |this )?summer)(?:,? (?:of )?20\d\d)?|\d{{4}}-\d\d-\d\d|20\d\d)"
_COUNTS = {"a": 1, "one": 1, "two": 2, "three": 3, "four": 4, "six": 6, "nine": 9, "twelve": 12}
_FUTURE = (rf"(?:next|coming|following|upcoming) (?:(?:\d+|{'|'.join(_COUNTS)}) )?(?:day|week|month|quarter|year)s?"
           r"|(?:rest|remainder|end) of (?:the |this )?(?:year|month|quarter)")
# Every way of naming a period that we understand, longest first.
PERIOD_WORDS = re.compile(
    rf"\b(?:{_FUTURE}|(?:last|past|previous) \d+ (?:day|week|month)s?|(?:last|past|previous|this|current) (?:week|month|quarter|year)"
    rf"|between {_SPAN} and {_SPAN}|(?:from )?{_SPAN} ?(?:to|until|till|through|-) ?{_SPAN}|since {_SPAN}|{_SPAN})\b", re.IGNORECASE)
# 'What may Acme charge' is not about the month of May.
NOT_THE_MONTH = re.compile(r"(?<!\bin )(?<!\bfor )(?<!\bof )(?<!\bto )(?<!\band )(?<!\bsince )(?<!\bfrom )(?<!\blast )(?<!\bbetween )(?<!\buntil )\bmay\b(?! 20\d\d)", re.IGNORECASE)
# Capitalised words that are not names of suppliers or products.
COMMON_WORDS = {"i", "aed", "usd", "uae", "dubai", "vat", "q1", "q2", "q3", "q4", "excel", "pdf", "sql", "sku", "csv",
                "net", "a4", "ai", "ok", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
                *MONTHS, *(m[:3] for m in MONTHS)}


class NotFound(ValueError):
    """The name does not exist in our records. The message is shown to the user."""


@dataclass(frozen=True)
class Item:
    sku: str
    description: str


def words_in(text: str) -> set[str]:
    """Lower-case words without a plural s, so 'monitors' finds 'Monitor'."""
    return {w if len(w) < 4 else w.removesuffix("s") for w in re.findall(r"[a-z0-9]+", text.lower())}


def numbers_in(text: str) -> set[str]:
    """Every number, written one way: '1,234.50' -> '1234.5', '07' -> '7'."""
    found = set()
    for raw in re.findall(r"\d[\d,]*(?:\.\d+)?", text):
        whole, _, decimals = raw.replace(",", "").partition(".")
        decimals = decimals.rstrip("0")
        found.add((whole.lstrip("0") or "0") + (f".{decimals}" if decimals else ""))
    return found


class Catalogue:
    """The suppliers, items and dates that really exist."""

    def __init__(self, db: sqlite3.Connection, vocabulary: set[str]) -> None:
        self.vendors: dict[int, list[str]] = {r["id"]: [r["name"]] for r in db.execute("SELECT id, name FROM vendors")}
        for row in db.execute("SELECT vendor_id, alias FROM vendor_aliases"):
            self.vendors[row["vendor_id"]].append(row["alias"])
        items = db.execute("SELECT sku, description FROM v_line_items GROUP BY sku "
                           "UNION ALL SELECT sku, description FROM v_contract_prices").fetchall()
        self.items = list({row["sku"]: Item(row["sku"], row["description"]) for row in items}.values())
        self.categories = [r[0] for r in db.execute(
            "SELECT DISTINCT category FROM vendors WHERE category IS NOT NULL ORDER BY 1")]
        first, last = db.execute("SELECT MIN(issued), MAX(issued) FROM invoices").fetchone()
        self.first_day, self.last_day = date.fromisoformat(first), date.fromisoformat(last)
        self.invoice_codes = {r[0].split("-")[1]: r[1] for r in db.execute("SELECT MIN(invoice_number), vendor FROM v_invoices GROUP BY vendor")}
        self._vocabulary = vocabulary

    def is_known_word(self, word: str) -> bool:
        return bool({word.lower(), word.lower().removesuffix("s")} & self._vocabulary)

    def vendor(self, name: str) -> tuple[int, str]:
        """'Acme', 'acme corp' and 'ACME Corporation Ltd' all give the official name."""
        wanted = normalise(name)
        starts_with = [i for i, names in self.vendors.items()
                       if wanted and any(wanted == normalise(n)[:len(wanted)] for n in names)]
        found = starts_with[0] if len(starts_with) == 1 else best_match(name, self.vendors)
        if found is None:
            raise NotFound(f"no supplier called '{name}' in our records")
        return found, self.vendors[found][0]

    def names_vendor(self, text: str, vendor: str) -> bool:
        """Does the text really name this supplier? Small spelling mistakes are fine."""
        try:
            names = self.vendors[self.vendor(vendor)[0]]
        except NotFound:
            return True  # let the tool report the unknown name
        words = re.findall(r"[a-z0-9]+", text.lower())
        first_words = {re.findall(r"[a-z0-9]+", n.lower())[0] for n in names}
        return any(get_close_matches(word, words, n=1, cutoff=0.85) for word in first_words)  # 'safety' is not 'Safe'

    def item(self, text: str) -> Item:
        for item in self.items:
            if item.sku.lower() in text.lower():
                return item
        wanted = words_in(text) - {"the", "a", "of", "for", "box", "pack"}
        scored = sorted(((len(wanted & words_in(f"{i.sku} {i.description}")) / max(len(wanted), 1), i)
                         for i in self.items), key=lambda pair: -pair[0])
        best = scored[0][0]
        if best < 0.5:
            raise NotFound(f"no item called '{text}' in our records")
        tied = [i for score, i in scored if score == best]
        if len(tied) > 1:
            raise NotFound(f"Which item do you mean: {' or '.join(i.description for i in tied)}?")
        return tied[0]

    def period(self, text: str | None) -> tuple[date, date]:
        """'Q3', 'August 2026', 'last 90 days', 'last month', 'since June', '2026' or 'all'. Relative to the newest invoice."""
        text = (text or "all").lower().strip()
        if re.search(_FUTURE, text):
            return self.future_period(text)
        if match := re.fullmatch(rf"since ({_SPAN})", text):
            return self.period(match[1])[0], self.last_day
        if match := re.fullmatch(rf"(?:from |between )?({_SPAN}) ?(?:to|until|till|through|and|-) ?({_SPAN})", text):
            return self.period(match[1])[0], self.period(match[2])[1]
        if match := re.search(r"\b(last|past|previous|this|current) (week|month|quarter|year)\b", text):
            return self._calendar_period(match[2], back=0 if match[1] in ("this", "current") else 1)
        days = re.findall(r"\d{4}-\d\d-\d\d", text)
        if days:
            return date.fromisoformat(days[0]), date.fromisoformat(days[-1])
        if match := re.search(r"(\d+)\s*(day|week|month)", text):
            length = int(match[1]) * {"day": 1, "week": 7, "month": 30}[match[2]]
            return self.last_day - timedelta(days=length - 1), self.last_day
        year_match = re.search(r"\b(20\d\d)\b", text)
        months: tuple[int, int] | None = None
        if match := re.search(r"\bq([1-4])\b", text):
            months = int(match[1]) * 3 - 2, int(match[1]) * 3
        elif "summer" in text:
            months = 6, 8
        elif match := re.search(r"\bh([12])\b|\b(first|second) half\b", text):
            months = (1, 6) if "1" in match[0] or "first" in match[0] else (7, 12)
        else:
            for number, name in enumerate(MONTHS, start=1):
                if re.search(rf"\b({name}|{name[:3]}|{name[:4]})\b", text):
                    months = number, number
                    break
        if months:
            year = int(year_match[1]) if year_match else self.last_day.year
            if not year_match and date(year, months[0], 1) > self.last_day:
                year -= 1
            return date(year, months[0], 1), date(year, months[1], monthrange(year, months[1])[1])
        if year_match:
            return date(int(year_match[1]), 1, 1), date(int(year_match[1]), 12, 31)
        if text in ("all", "all time", "everything"):
            return self.first_day, self.last_day
        raise NotFound(f"the period '{text}' was not understood")

    def future_period(self, text: str | None) -> tuple[date, date]:
        """Like period(), but looking ahead: 'next 90 days', 'next quarter', 'rest of the year'.
        A month or quarter without a year that is already over means the coming one."""
        text = (text or "").lower().strip()
        tomorrow = self.last_day + timedelta(days=1)
        if match := re.search(r"\b(?:rest|remainder|end) of (?:the |this )?(year|month|quarter)\b", text):
            return tomorrow, self._calendar_period(match[1], back=0)[1]
        if match := re.search(rf"\b(?:next|coming|following|upcoming) (?:(\d+|{'|'.join(_COUNTS)}) )?(day|week|month|quarter|year)s?\b", text):
            count = int(match[1]) if match[1] and match[1].isdigit() else _COUNTS.get(match[1] or "", 0)
            if count or match[2] == "day":
                length = max(count, 1) * {"day": 1, "week": 7, "month": 30, "quarter": 91, "year": 365}[match[2]]
                return tomorrow, self.last_day + timedelta(days=length)
            return self._calendar_period(match[2], back=-1)
        if re.search(r"\b(whole|full|entire|total) year\b", text) and not re.search(r"\b20\d\d\b", text):
            return self._calendar_period("year", back=0)
        start, end = self.period(text)
        if end < tomorrow and not re.search(r"\b20\d\d\b|\d{4}-|\b(last|past|previous|this|current|since|all)\b", text):
            start, end = self.period(f"{text} {self.last_day.year + 1}")
        return start, end

    def _calendar_period(self, unit: str, back: int) -> tuple[date, date]:
        """This or the previous week, calendar month, quarter or year."""
        today = self.last_day
        if unit == "week":
            end = today - timedelta(days=7 * back)
            return end - timedelta(days=6), end
        length = {"month": 1, "quarter": 3, "year": 12}[unit]
        first = today.year * 12 + (today.month - 1) // length * length - back * length  # months since year 0
        last = first + length - 1
        return date(first // 12, first % 12 + 1, 1), date(last // 12, last % 12 + 1, monthrange(last // 12, last % 12 + 1)[1])

    @staticmethod
    def period_in(question: str) -> str | None:
        """The period a question names, if it names exactly one."""
        found = {m[0].lower() for m in PERIOD_WORDS.finditer(NOT_THE_MONTH.sub(" ", question))}
        return found.pop() if len(found) == 1 else None

    def unknown_names(self, question: str) -> list[str]:
        """Capitalised words or codes in the question that appear nowhere in our documents."""
        unknown = []
        for sentence in re.split(r"[.?!]\s+", question):
            for position, word in enumerate(re.findall(r"[A-Za-z0-9][\w-]*", sentence)):
                is_name = re.search(r"[A-Z]", word) and (position > 0 or re.search(r"\d|[a-z][A-Z]", word))
                forms = {word.lower(), word.lower().removesuffix("s")}
                if is_name and not forms & COMMON_WORDS and not forms & self._vocabulary:
                    unknown.append(word)
        return unknown
