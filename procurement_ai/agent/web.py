"""Live web search and prices. Only product names and general questions ever leave this machine."""

import json
import re
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from functools import lru_cache
from statistics import median
from threading import Lock
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import httpx
from bs4 import BeautifulSoup

from ..config import DB_PATH

USER_AGENT = "Mozilla/5.0 (compatible; price-research/0.1)"
TIMEOUT = 8.0
MAX_PAGES = 24
PAGES_SECONDS = 10  # shops that have not answered by then are left out
USD_TO_AED = 3.6725  # the dirham is pegged to the US dollar at this rate
# Sites whose terms do not allow automated collection.
BLOCKED_SITES = ("spinneys.com", "carrefouruae.com", "amazon.ae", "amazon.com")
SEARCH_ENGINES = ("google", "bing", "yahoo", "brave")  # free engines fail often, so several are asked
BACKUP_FILE = DB_PATH.with_name("web_prices.json")
BACKUP_DAYS = 7
MISSES_FILE = DB_PATH.with_name("web_misses.json")  # products a search found no shop for, and when
_backup_lock = Lock()  # reports look up several products at once


@dataclass(frozen=True)
class WebResult:
    title: str
    url: str
    snippet: str


@dataclass(frozen=True)
class Offer:
    title: str
    url: str
    price_aed: float

    @property
    def site(self) -> str:
        return (urlsplit(self.url).hostname or "").removeprefix("www.")


def _blocked(url: str) -> bool:
    host = urlsplit(url).hostname or ""
    return any(host == site or host.endswith("." + site) for site in BLOCKED_SITES)


def _ask_engine(engine: str, query: str, limit: int) -> list[dict] | None:
    """None means the engine failed, which is different from finding nothing."""
    from ddgs import DDGS
    from ddgs.exceptions import DDGSException

    try:
        return DDGS(timeout=int(TIMEOUT)).text(query, region="ae-en", max_results=limit, backend=engine)
    except DDGSException as error:
        return [] if "no results" in str(error).lower() else None


def search_web(query: str, limit: int = 8) -> list[WebResult]:
    """Ask all engines at once and merge the answers, best-placed results first."""
    with ThreadPoolExecutor(len(SEARCH_ENGINES)) as pool:
        answers = list(pool.map(lambda engine: _ask_engine(engine, query, limit), SEARCH_ENGINES))
    if all(answer is None for answer in answers):
        raise ConnectionError("no search engine could be reached")
    results: dict[str, WebResult] = {}
    for position in range(limit):
        for answer in answers:
            if answer and position < len(answer):
                item = answer[position]
                if item["href"].startswith("http") and not _blocked(item["href"]):
                    results.setdefault(item["href"], WebResult(item["title"], item["href"], item["body"]))
    return list(results.values())


@lru_cache(maxsize=256)
def _robots(origin: str) -> RobotFileParser:
    rules = RobotFileParser()
    try:
        reply = httpx.get(f"{origin}/robots.txt", headers={"User-Agent": USER_AGENT}, timeout=TIMEOUT,
                          follow_redirects=True)
        rules.parse(reply.text.splitlines() if reply.status_code == 200 else [])
    except httpx.HTTPError:
        rules.disallow_all = True  # cannot check the rules, so stay away
    return rules


def fetch(url: str) -> str | None:
    """Download a page if the site's robots.txt allows it. None means it was not available."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or _blocked(url):
        return None
    if not _robots(f"{parts.scheme}://{parts.netloc}").can_fetch(USER_AGENT, url):
        return None
    try:
        reply = httpx.get(url, headers={"User-Agent": USER_AGENT}, timeout=TIMEOUT, follow_redirects=True)
    except httpx.HTTPError:
        return None
    return reply.text if reply.status_code == 200 and "html" in reply.headers.get("content-type", "") else None


def _walk(node: object) -> Iterator[dict]:
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _walk(value)
    elif isinstance(node, list):
        for value in node:
            yield from _walk(value)


def _to_aed(price: object, currency: str) -> float | None:
    try:
        value = float(str(price).replace(",", ""))
    except ValueError:
        return None
    rate = {"AED": 1.0, "USD": USD_TO_AED}.get(currency.upper())
    return round(value * rate, 2) if rate and value > 0 else None


def extract_product(html: str) -> tuple[str, float] | None:
    """Read (title, price) from the data shops publish for search engines, not from loose text."""
    soup = BeautifulSoup(html, "html.parser")
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.string or "")
        except json.JSONDecodeError:
            continue
        for node in _walk(data):
            kinds = node.get("@type")
            if "Product" not in (kinds if isinstance(kinds, list) else [kinds]):
                continue
            for offer in _walk(node.get("offers")):
                price = _to_aed(offer.get("price") or offer.get("lowPrice"), str(offer.get("priceCurrency", "")))
                if price:
                    return str(node.get("name", "")), price
    amount = soup.find("meta", property=re.compile(r"^(og|product):price:amount$"))
    currency = soup.find("meta", property=re.compile(r"^(og|product):price:currency$"))
    if amount and currency:
        price = _to_aed(amount.get("content"), str(currency.get("content", "")))
        if price:
            title = soup.find("meta", property="og:title")
            return str(title.get("content", "")) if title else "", price
    return None


def same_product(product: str, title: str) -> bool:
    """The brand and at least one model code must match, so an M185 is not compared with an M720.

    Products without a model code need most of their words to match instead.
    """
    words = re.findall(r"[a-z0-9]+", re.sub(r"\(.*?\)", "", product.lower()))
    found = set(re.findall(r"[a-z0-9]+", title.lower()))
    codes = [w for w in words if re.fullmatch(r"\d{4,}", w) or (
        re.search(r"\d", w) and re.search(r"[a-z]", w) and not re.fullmatch(r"a4|(\d+x?)+(gsm|mm|cm|m|l|kg|g)", w))]
    if codes:
        return words[0] in found and any(code in found for code in codes)
    return sum(w in found for w in words) / len(words) >= 0.7


def _offer_from(result: WebResult, product: str) -> Offer | None:
    html = fetch(result.url)
    found = extract_product(html) if html else None
    if found and same_product(product, found[0] or result.title):
        return Offer(found[0] or result.title, result.url, found[1])
    return None


def _live_offers(product: str) -> list[Offer]:
    name = re.sub(r"\s*\(.*?\)", "", product)
    with ThreadPoolExecutor(2) as pool:
        answers = pool.map(search_web, (f"{name} price UAE", f"buy {name} Dubai AED"))
        results = list({r.url: r for answer in answers for r in answer}.values())[:MAX_PAGES]
    pool = ThreadPoolExecutor(MAX_PAGES)
    pages = [pool.submit(_offer_from, result, product) for result in results]
    wait(pages, timeout=PAGES_SECONDS)
    pool.shutdown(wait=False, cancel_futures=True)
    found = [p.result() for p in pages if p.done() and not p.cancelled() and not p.exception() and p.result()]
    by_site: dict[str, Offer] = {}
    for offer in found:  # one offer per website, so one shop cannot dominate
        by_site.setdefault(offer.site, offer)
    if not by_site:
        return []
    middle = median(o.price_aed for o in by_site.values())
    return sorted((o for o in by_site.values() if middle / 2.5 <= o.price_aed <= middle * 2.5),
                  key=lambda o: o.price_aed)


def _read_backup() -> dict[str, dict]:
    with _backup_lock:
        return json.loads(BACKUP_FILE.read_text(encoding="utf-8")) if BACKUP_FILE.exists() else {}


def _save_backup(product: str, offers: list[Offer], checked: datetime) -> None:
    with _backup_lock:
        saved = json.loads(BACKUP_FILE.read_text(encoding="utf-8")) if BACKUP_FILE.exists() else {}
        saved[product] = {"checked": checked.isoformat(), "offers": [asdict(o) for o in offers]}
        BACKUP_FILE.write_text(json.dumps(saved, indent=1), encoding="utf-8")


def _note_miss(product: str, when: datetime) -> None:
    with _backup_lock:
        misses = json.loads(MISSES_FILE.read_text(encoding="utf-8")) if MISSES_FILE.exists() else {}
        misses[product] = when.isoformat()
        MISSES_FILE.write_text(json.dumps(misses, indent=1), encoding="utf-8")


def recent_misses(hours: float) -> set[str]:
    """Products a live search found no shop for within the last `hours`, so searching again now is pointless."""
    with _backup_lock:
        misses = json.loads(MISSES_FILE.read_text(encoding="utf-8")) if MISSES_FILE.exists() else {}
    oldest = datetime.now() - timedelta(hours=hours)
    return {name for name, when in misses.items() if datetime.fromisoformat(when) >= oldest}


def saved_products(hours: float) -> set[str]:
    """Products whose web prices were checked within the last `hours`."""
    oldest = datetime.now() - timedelta(hours=hours)
    return {name for name, entry in _read_backup().items() if datetime.fromisoformat(entry["checked"]) >= oldest}


def find_offers(product: str, reuse_hours: float = 0) -> tuple[list[Offer], datetime]:
    """Current online offers and when they were checked.

    If the live search finds nothing, the last good result is used for up to a
    week. Its real date is returned, so the answer can say how old it is. Reports
    set reuse_hours to accept recent prices without searching again.
    """
    saved = _read_backup()
    if product in saved_products(reuse_hours):
        return [Offer(**o) for o in saved[product]["offers"]], datetime.fromisoformat(saved[product]["checked"])
    problem: ConnectionError | None = None
    try:
        offers = _live_offers(product)
    except ConnectionError as error:
        offers, problem = [], error
    now = datetime.now().replace(microsecond=0)
    if offers:
        _save_backup(product, offers, now)
        return offers, now
    if problem is None:
        _note_miss(product, now)
    if product in saved:
        checked = datetime.fromisoformat(saved[product]["checked"])
        if now - checked <= timedelta(days=BACKUP_DAYS):
            return [Offer(**o) for o in saved[product]["offers"]], checked
    if problem:
        raise problem
    return [], now
