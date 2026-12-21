"""Dates, money and other printed values."""

from datetime import date

import pytest

from procurement_ai.ingestion.values import parse_date, parse_fils, parse_net_days, parse_tax_number


@pytest.mark.parametrize("text", [
    "2026-08-07", "07/08/2026", "07 Aug 2026", "07-Aug-2026", "07-Aug-26", "August 07, 2026",
    "07Aug2026",  # OCR lost the spaces
])
def test_every_date_format_gives_the_same_day(text):
    assert parse_date(text) == date(2026, 8, 7)


def test_bad_date_is_refused():
    with pytest.raises(ValueError):
        parse_date("31/02/2026")


def test_money_is_exact():
    assert parse_fils("1,234.50") == 123450
    assert parse_fils("0.10") + parse_fils("0.20") == parse_fils("0.30")  # false with floats


@pytest.mark.parametrize("text", ["abc", "", "1.234"])
def test_bad_money_is_refused(text):
    with pytest.raises(ValueError):
        parse_fils(text)


def test_terms_and_tax_numbers():
    assert [parse_net_days(t) for t in ("Net 30", "NET30", "30 days", "")] == [30, 30, 30, None]
    assert [parse_tax_number(t) for t in ("100000000000011", "N/A", "")] == ["100000000000011", None, None]
