"""Forecast and anomaly checks, mostly on data the code has never seen."""

import random
from collections import defaultdict
from datetime import date, timedelta

import numpy as np
import pytest

from procurement_ai.analytics.anomalies import (Bill, Price, find_order_bursts, find_price_spikes,
                                                find_repeated_content)
from procurement_ai.analytics.forecast import (MODELS, Range, choose_model, half_width, past_errors,
                                               scheduled_average, test_dates)
from scripts.generate_dataset import build_invoices, plant_defects

AS_OF = date(2026, 12, 17)


def records(invoices):
    prices, bills = [], []
    for i in invoices:
        quantities = defaultdict(int)
        for line in i.lines:
            quantities[line.item.sku, float(line.unit_price)] += line.qty
        prices += [Price(sku, i.vendor.name, i.number, i.issued, price, qty, i.filename, ((1, 1),))
                   for (sku, price), qty in quantities.items()]
        bills.append(Bill(i.number, i.vendor.name, i.issued, float(i.total), i.filename, 1,
                          tuple((l.item.sku, l.qty, float(l.unit_price)) for l in i.lines)))
    return prices, bills


@pytest.mark.parametrize("seed", range(100, 140))
def test_planted_problems_are_found_without_false_alarms(seed):
    """40 new random companies, each checked before and after planting mistakes."""
    rng = random.Random(seed)
    invoices = build_invoices(AS_OF, rng)
    prices, bills = records(invoices)
    assert find_price_spikes(prices) + find_order_bursts(bills) + find_repeated_content(bills) == []

    key = plant_defects(invoices, AS_OF, rng)
    prices, bills = records(invoices)
    assert {(a.invoices[0], a.sku) for a in find_price_spikes(prices)} == {
        (s["invoice"], s["sku"]) for s in key["price_spikes"]}
    assert [set(a.invoices) for a in find_order_bursts(bills)] == [set(b["invoices"]) for b in key["order_bursts"]]


def make_prices(values):
    return [Price("X", "V", f"I{n}", AS_OF + timedelta(days=n), value, 10, "f.pdf", ((1, 1),))
            for n, value in enumerate(values)]


def test_spike_size_money_and_limits():
    spike = find_price_spikes(make_prices([100, 100, 100, 122]))[0]
    assert (spike.change_pct, spike.amount_aed) == (22.0, 220.0)
    assert find_price_spikes(make_prices([100, 100, 100, 105])) == []      # small rise
    assert find_price_spikes(make_prices([100, 100, 100, 60])) == []       # price cut
    assert len(find_price_spikes(make_prices([100] * 5 + [130, 100, 130]))) == 2  # one spike does not hide the next


def test_same_goods_under_a_new_number():
    content = (("X", 5, 10.0),)
    bills = [Bill(f"I{n}", "V", AS_OF + timedelta(days=d), 50.0, f"{n}.pdf", 1, content) for n, d in enumerate((0, 10, 90))]
    assert [a.invoices for a in find_repeated_content(bills)] == [("I1", "I0")]


def orders(length, gap, value):
    daily = np.zeros(length)
    daily[::-gap] = value
    return daily


def test_schedule_counts_the_orders_that_will_really_arrive():
    daily = orders(300, 14, 100.0)
    assert scheduled_average(daily) == 200       # last order today: next on days 14 and 28
    assert scheduled_average(daily[:-2]) == 300  # last order 12 days ago: next on days 2, 16 and 30


def test_models_never_see_the_future():
    rng = np.random.default_rng(1)
    daily = orders(300, 14, 1.0) * rng.uniform(80, 120, 300)
    origins = test_dates(300)
    changed = daily.copy()
    changed[origins[0]:] *= 5
    for name, model in MODELS.items():
        assert model(daily[:origins[0]]) == model(changed[:origins[0]]), name


def test_steady_orders_are_predicted_well():
    daily = orders(340, 14, 100.0)
    errors = past_errors(daily, test_dates(340))
    assert np.abs(errors[choose_model(errors)]).max() < 1e-6


def test_range_grows_with_errors_and_never_goes_below_zero():
    assert half_width(np.full(20, 10.0)) > half_width(np.full(20, 5.0)) > 5
    assert Range.around(10, 50).low == 0
