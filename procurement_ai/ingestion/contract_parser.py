"""Reading a supply contract: its rules, its price list and the page each one is on."""

import re
from dataclasses import dataclass
from datetime import date

from .invoice_parser import SKU
from .pdf_reader import Page
from .values import parse_date, parse_fils, parse_tax_number


@dataclass(frozen=True)
class ParsedPrice:
    sku: str
    description: str
    unit_price_fils: int
    page: int


@dataclass(frozen=True)
class ParsedContract:
    reference: str
    vendor_name: str
    tax_number: str | None
    category: str | None
    starts: date
    ends: date
    net_days: int
    net_days_page: int
    price_cap_pct: float
    price_cap_page: int
    delivery_days: int
    late_credit_pct: float
    delivery_page: int
    prices: list[ParsedPrice]


def parse_contract(pages: list[Page]) -> ParsedContract:
    flat = {page.number: " ".join(page.text.split()) for page in pages}

    def find(pattern: str, what: str) -> tuple[str, int]:
        for number, text in flat.items():
            match = re.search(pattern, text)
            if match:
                return match.group(1).strip(), number
        raise ValueError(f"{what} not found in contract")

    prices = []
    for page in pages:
        for row in page.rows:
            match = re.fullmatch(rf"({SKU.pattern}) (.+) ([\d,]+\.\d\d)", row.text)
            if match:
                prices.append(ParsedPrice(match[1], match[2], parse_fils(match[3]), page.number))
    if not prices:
        raise ValueError("price schedule not found in contract")

    net_days, net_page = find(r"\(Net (\d+)\)", "payment terms")
    cap, cap_page = find(r"by more than ([\d.]+)%", "price cap")
    delivery, delivery_page = find(r"within (\d+) calendar days", "delivery time")
    category = re.search(r"^Category: (.+)$", pages[0].text, re.MULTILINE)
    return ParsedContract(
        reference=find(r"(CON-[A-Z]+-\d{4})", "reference")[0],
        vendor_name=find(r"\(the Buyer\) and (.+?) \(the Supplier\)", "supplier")[0],
        tax_number=parse_tax_number(find(r"Tax Registration Number (\d+)", "tax number")[0]),
        category=category.group(1) if category else None,
        starts=parse_date(find(r"takes effect on (\d+ \w+ \d{4})", "start date")[0]),
        ends=parse_date(find(r"expires on (\d+ \w+ \d{4})", "end date")[0]),
        net_days=int(net_days), net_days_page=net_page,
        price_cap_pct=float(cap), price_cap_page=cap_page,
        delivery_days=int(delivery), delivery_page=delivery_page,
        late_credit_pct=float(find(r"credit of ([\d.]+)%", "late credit")[0]),
        prices=prices,
    )
