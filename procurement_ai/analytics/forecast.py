"""Spend and unit demand for a future period (30 days unless asked otherwise), with 95% ranges.

Several simple models compete for each category. Each is tested on the past: stand
on an old date, predict the same future period using only earlier data, and compare
with what really happened. The model with the smallest average error is used, and
its past errors set the width of the range. A period that is too far ahead to be
tested this way is not forecast at all.
"""

import math
import sqlite3
import warnings
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta

import numpy as np
from scipy import stats

HORIZON = 30          # days to predict, unless another period is asked for
MIN_HISTORY = 112     # days needed before the first test prediction
TEST_STEP = 7         # days between test predictions
MIN_PAST_ERRORS = 8   # needed before a validation prediction can choose a model
BUCKET = 14


def longest_reach(history_days: int) -> int:
    """How many days ahead a forecast can end and still be tested on enough past periods."""
    return history_days - MIN_HISTORY - TEST_STEP * MIN_PAST_ERRORS


# --- Models: each takes daily values up to today and returns the total of a future window ------
# The window starts `skip` days after today and lasts `days` days. Day 1 is tomorrow.

def _upcoming_orders(daily: np.ndarray, skip: int = 0, days: int = HORIZON) -> int:
    """How many orders fall in the window if the usual rhythm continues."""
    found = np.flatnonzero(daily)
    if len(found) < 3:
        return 0
    gap = max(1.0, float(np.median(np.diff(found[-9:]))))
    next_day = found[-1] - (len(daily) - 1) + gap
    while next_day < 1 + skip:
        next_day += gap
    return max(0, math.floor((skip + days - next_day) / gap) + 1)


def recent_average(daily: np.ndarray, skip: int = 0, days: int = HORIZON) -> float:
    """The average day of the last 12 weeks, times the number of days."""
    return float(daily[-84:].mean() * days)


def scheduled_average(daily: np.ndarray, skip: int = 0, days: int = HORIZON) -> float:
    """Expected number of orders, times the average of the last six orders."""
    orders = daily[daily > 0]
    return float(_upcoming_orders(daily, skip, days) * orders[-6:].mean()) if len(orders) else 0.0


def scheduled_trend(daily: np.ndarray, skip: int = 0, days: int = HORIZON) -> float:
    """Expected number of orders, with order size following a straight-line trend."""
    orders = daily[daily > 0]
    count = _upcoming_orders(daily, skip, days)
    if len(orders) < 4:
        return scheduled_average(daily, skip, days)
    before = _upcoming_orders(daily, 0, skip) if skip else 0  # orders between today and the window
    slope, intercept = np.polyfit(np.arange(len(orders)), orders, 1)
    future = intercept + slope * np.arange(len(orders) + before, len(orders) + before + count)
    return float(np.maximum(future, 0).sum())


def holt(daily: np.ndarray, skip: int = 0, days: int = HORIZON) -> float:
    """Holt's smoothing with a fading trend, on two-week totals."""
    from statsmodels.tsa.holtwinters import Holt

    usable = len(daily) // BUCKET * BUCKET
    buckets = daily[-usable:].reshape(-1, BUCKET).sum(axis=1)
    steps = math.ceil((skip + days) / BUCKET)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        predicted = Holt(buckets, damped_trend=True, initialization_method="estimated").fit().forecast(steps)
    starts = np.arange(steps) * BUCKET
    # The part of each two-week block that lies inside the window.
    weights = np.clip(np.minimum(starts + BUCKET, skip + days) - np.maximum(starts, skip), 0, None) / BUCKET
    return float(np.maximum(predicted, 0) @ weights)


MODELS: dict[str, Callable[[np.ndarray, int, int], float]] = {
    "recent average": recent_average,
    "scheduled average": scheduled_average,
    "scheduled trend": scheduled_trend,
    "Holt smoothing": holt,
}


# --- Testing on the past -------------------------------------------------------------------

def test_dates(length: int, reach: int = HORIZON) -> list[int]:
    return list(range(length - reach, MIN_HISTORY - 1, -TEST_STEP))[::-1]


test_dates.__test__ = False  # not a pytest test


def past_errors(daily: np.ndarray, origins: list[int], skip: int = 0, days: int = HORIZON) -> dict[str, np.ndarray]:
    """For each model: what really happened minus what it predicted, at each test date."""
    actual = np.array([daily[t + skip:t + skip + days].sum() for t in origins])
    return {name: actual - np.array([model(daily[:t], skip, days) for t in origins]) for name, model in MODELS.items()}


def choose_model(errors: dict[str, np.ndarray], use: slice = slice(None)) -> str:
    return min(errors, key=lambda name: float(np.abs(errors[name][use]).mean()))


def half_width(errors: np.ndarray, days: int = HORIZON) -> float:
    """Half of the 95% range. Test windows overlap, so they count as fewer independent tests."""
    independent = max(3.0, len(errors) * TEST_STEP / days)
    spread = math.sqrt(float(np.mean(errors ** 2)))
    return float(stats.t.ppf(0.975, independent - 1) * spread * math.sqrt(1 + 1 / independent))


# --- Results -------------------------------------------------------------------------------

@dataclass(frozen=True)
class Range:
    expected: float
    low: float
    high: float

    @classmethod
    def around(cls, expected: float, half: float) -> "Range":
        return cls(expected, max(0.0, expected - half), expected + half)

    def scaled(self, factor: float) -> "Range":
        return Range(self.expected * factor, self.low * factor, self.high * factor)


@dataclass(frozen=True)
class CategoryForecast:
    category: str
    spend_aed: Range
    units: Range
    spend_last_30_days_aed: float  # the same number of days as the forecast, just before it starts
    spend_model: str
    units_model: str


@dataclass(frozen=True)
class Validation:
    """Accuracy on past periods where the model was also chosen using only earlier data."""

    predictions: int
    mean_error_pct: float
    coverage_pct: float  # how often the truth was inside the 95% range


@dataclass(frozen=True)
class ForecastReport:
    data_until: date
    first_day: date
    last_day: date
    categories: list[CategoryForecast]  # largest spend first
    total_aed: Range
    total_last_30_days_aed: float  # the same number of days as the forecast, just before the data ends
    validation_total: Validation
    validation_categories: Validation
    past_tests: int = 0  # past periods each model was tested on

    @property
    def main_driver(self) -> CategoryForecast:
        return self.categories[0]

    @property
    def days(self) -> int:
        return (self.last_day - self.first_day).days + 1


def load_daily(db: sqlite3.Connection, reach: int = HORIZON) -> tuple[date, dict[str, tuple[np.ndarray, np.ndarray]]]:
    """Per category: spend per day (AED, before VAT) and units per day, up to the last invoice date."""
    rows = db.execute("SELECT category, invoice_date, SUM(amount_aed) AS spend, SUM(quantity) AS units "
                      "FROM v_line_items GROUP BY category, invoice_date").fetchall()
    if not rows:
        raise ValueError("there are no invoices to forecast from")
    days = [date.fromisoformat(r["invoice_date"]) for r in rows]
    first, last = min(days), max(days)
    length = (last - first).days + 1
    if reach > longest_reach(length):
        raise ValueError(f"only {length} days of invoices; a forecast {reach} days ahead cannot be tested on the past")
    series = {r["category"]: (np.zeros(length), np.zeros(length)) for r in rows}
    for row, day in zip(rows, days):
        spend, units = series[row["category"]]
        spend[(day - first).days] = row["spend"]
        units[(day - first).days] = row["units"]
    return last, series


def _validate(actuals: np.ndarray, errors: list[dict[str, np.ndarray]], origins: list[int], reach: int,
              days: int) -> tuple[Validation, Validation]:
    """Repeat the whole method at past dates. Only errors already known on that date are used."""
    total_hits, total_pct, hits, pct = [], [], [], []
    for position, today in enumerate(origins):
        known = slice(0, sum(t + reach <= today for t in origins))
        if known.stop < MIN_PAST_ERRORS:
            continue
        chosen = [e[choose_model(e, known)] for e in errors]
        for category, error in enumerate(chosen):
            hits.append(abs(error[position]) <= half_width(error[known], days))
            pct.append(abs(error[position]) / actuals[category, position])
        combined = np.sum(chosen, axis=0)
        total_hits.append(abs(combined[position]) <= half_width(combined[known], days))
        total_pct.append(abs(combined[position]) / actuals[:, position].sum())
    if not total_hits:  # a long forecast leaves too few past periods for this second check
        return Validation(0, math.nan, math.nan), Validation(0, math.nan, math.nan)
    return (Validation(len(total_hits), float(np.mean(total_pct) * 100), float(np.mean(total_hits) * 100)),
            Validation(len(hits), float(np.mean(pct) * 100), float(np.mean(hits) * 100)))


def forecast(db: sqlite3.Connection, skip: int = 0, days: int = HORIZON) -> ForecastReport:
    """Forecast the `days` days that start `skip` days after the newest invoice."""
    reach = skip + days
    last, series = load_daily(db, reach)
    categories, spend_errors, chosen_errors, actuals = [], [], [], []
    for category, (spend, units) in series.items():
        origins = test_dates(len(spend), reach)
        errors = past_errors(spend, origins, skip, days)
        unit_errors = past_errors(units, origins, skip, days)
        model, unit_model = choose_model(errors), choose_model(unit_errors)
        categories.append(CategoryForecast(
            category,
            Range.around(MODELS[model](spend, skip, days), half_width(errors[model], days)),
            Range.around(MODELS[unit_model](units, skip, days), half_width(unit_errors[unit_model], days)),
            float(spend[-days:].sum()), model, unit_model))
        spend_errors.append(errors)
        chosen_errors.append(errors[model])
        actuals.append([spend[t + skip:t + reach].sum() for t in origins])

    # The total has its own range, from errors of the total. Adding up the category
    # ranges would be too wide, because categories are rarely all wrong the same way.
    total = Range.around(sum(c.spend_aed.expected for c in categories), half_width(np.sum(chosen_errors, axis=0), days))
    validation_total, validation_categories = _validate(np.array(actuals), spend_errors, origins, reach, days)
    return ForecastReport(
        last, last + timedelta(days=skip + 1), last + timedelta(days=reach),
        sorted(categories, key=lambda c: -c.spend_aed.expected), total,
        sum(c.spend_last_30_days_aed for c in categories), validation_total, validation_categories, len(origins))


@dataclass(frozen=True)
class WhatIf:
    scope: str
    affected_aed: float       # forecast spend the change applies to
    before_aed: Range
    after_aed: Range

    @property
    def difference_aed(self) -> float:
        return self.after_aed.expected - self.before_aed.expected


def what_if(db: sqlite3.Connection, report: ForecastReport, *, category: str | None = None,
            sku: str | None = None, price_change_pct: float = 0, quantity_change_pct: float = 0) -> WhatIf:
    """Effect on total forecast spend of a price or quantity change for a SKU, a category or everything."""
    if min(price_change_pct, quantity_change_pct) < -100:
        raise ValueError("a change cannot be below -100%")
    if sku:
        # A SKU's part of its category's forecast is its share of the last 90 days.
        since = (report.data_until - timedelta(days=90)).isoformat()
        row = db.execute("SELECT category, SUM(amount_aed) AS spend FROM v_line_items "
                         "WHERE sku = ? AND invoice_date > ? GROUP BY category", (sku, since)).fetchone()
        if row is None:
            raise ValueError(f"no purchases of {sku} in the last 90 days")
        whole = db.execute("SELECT SUM(amount_aed) FROM v_line_items WHERE category = ? AND invoice_date > ?",
                           (row["category"], since)).fetchone()[0]
        category, share, scope = row["category"], row["spend"] / whole, sku
    else:
        share, scope = 1.0, category or "all categories"
    selected = [c for c in report.categories if category is None or c.category.lower() == category.lower()]
    if not selected:
        raise ValueError(f"unknown category {category}")
    affected = share * sum(c.spend_aed.expected for c in selected)
    factor = (1 + price_change_pct / 100) * (1 + quantity_change_pct / 100)
    before = report.total_aed
    ratio = (before.expected + affected * (factor - 1)) / before.expected
    return WhatIf(scope, affected, before, before.scaled(ratio))
