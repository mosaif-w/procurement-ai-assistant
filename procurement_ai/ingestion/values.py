"""Turning printed text into exact values. Money is whole fils (1 AED = 100), never floats."""

import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

# Day-first is used for 03/04/2026 because these are UAE documents.
DATE_FORMATS = ("%Y-%m-%d", "%d/%m/%Y", "%d %b %Y", "%d-%b-%Y", "%d-%b-%y", "%d %B %Y", "%B %d, %Y")


def parse_date(text: str) -> date:
    """Read a date in any supported format. Scans sometimes lose the spaces, so add them back."""
    cleaned = " ".join(text.split())
    spaced = re.sub(r"(?<=\d)(?=[A-Za-z])|(?<=[A-Za-z])(?=\d)", " ", cleaned)
    for candidate in (cleaned, spaced):
        for fmt in DATE_FORMATS:
            try:
                return datetime.strptime(candidate, fmt).date()
            except ValueError:
                continue
    raise ValueError(f"unrecognised date: {text!r}")


def parse_fils(text: str) -> int:
    """'1,234.50' -> 123450."""
    try:
        fils = Decimal(text.replace(",", "").replace(" ", "")) * 100
    except InvalidOperation as error:
        raise ValueError(f"unrecognised amount: {text!r}") from error
    if fils != fils.to_integral_value():
        raise ValueError(f"amount has more than 2 decimals: {text!r}")
    return int(fils)


def parse_net_days(text: str) -> int | None:
    """'Net 30', 'NET30' and '30 days' all mean 30."""
    match = re.search(r"\d+", text)
    return int(match.group()) if match else None


def parse_tax_number(text: str) -> str | None:
    digits = re.sub(r"\D", "", text)
    return digits if len(digits) == 15 else None
