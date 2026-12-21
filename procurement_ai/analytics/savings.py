"""Forecast spend if we keep buying as now, and if we never paid more than the middle online price.

Each item's part of its category's forecast is its share of the category's spend in the last 90 days,
the same split the what-if tool uses. An item counts as overpaid only with at least 3 shops and a price
more than 5% above their middle price. Shop prices are assumed to include VAT.
"""

from dataclasses import dataclass
from statistics import median

from .forecast import ForecastReport, Range

VAT_FACTOR = 1.05
MIN_SHOPS = 3
SIMILAR_PCT = 5.0


@dataclass(frozen=True)
class ItemPrice:
    sku: str
    description: str
    category: str
    paid_aed: float              # our average per unit in the last 90 days, before VAT
    spend_aed: float             # what we spent on it in the last 90 days, before VAT
    shop_prices: tuple[float, ...]  # online prices, with VAT
    citations: tuple[str, ...]   # invoice pages, then shop pages


@dataclass(frozen=True)
class ItemSaving:
    item: ItemPrice
    market_aed: float            # middle online price, with VAT
    forecast_aed: float          # this item's part of the forecast, before VAT
    saving_aed: float

    @property
    def market_before_vat(self) -> float:
        return self.market_aed / VAT_FACTOR


@dataclass(frozen=True)
class Scenario:
    as_now: Range
    at_market: Range
    savings: list[ItemSaving]    # items we overpay for, largest saving first
    fair: list[ItemPrice]        # at or below the online price
    unknown: list[ItemPrice]     # too few shops to judge

    @property
    def saving_aed(self) -> float:
        return sum(s.saving_aed for s in self.savings)


def scenario(report: ForecastReport, items: list[ItemPrice]) -> Scenario:
    by_category = {c.category: c.spend_aed.expected for c in report.categories}
    category_spend: dict[str, float] = {}
    for item in items:
        category_spend[item.category] = category_spend.get(item.category, 0.0) + item.spend_aed
    savings, fair, unknown = [], [], []
    for item in items:
        if len(item.shop_prices) < MIN_SHOPS or item.paid_aed <= 0:
            unknown.append(item)
            continue
        market = median(item.shop_prices)
        if item.paid_aed * VAT_FACTOR <= market * (1 + SIMILAR_PCT / 100):
            fair.append(item)
            continue
        share = item.spend_aed / category_spend[item.category] if category_spend.get(item.category) else 0.0
        forecast = by_category.get(item.category, 0.0) * share
        savings.append(ItemSaving(item, market, forecast, forecast * (1 - market / VAT_FACTOR / item.paid_aed)))
    total = report.total_aed
    saved = sum(s.saving_aed for s in savings)
    at_market = total.scaled((total.expected - saved) / total.expected) if total.expected else total
    return Scenario(total, at_market, sorted(savings, key=lambda s: -s.saving_aed), fair, unknown)
