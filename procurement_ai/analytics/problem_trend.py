"""What the contract problems cost, and what they would cost if they kept happening at the same rate.

This is a straight-line estimate, not a tested forecast: there are too few problems to test one.
"""

from collections import Counter
from dataclasses import dataclass
from datetime import date

from .compliance import Finding

# Problems that cost money: a second payment, or a price above the contract. A payment period
# that is too short costs no money by itself, so it is counted but not priced.
COSTLY = ("duplicate invoice", "price above contract")


@dataclass(frozen=True)
class ProblemTrend:
    start: date
    end: date
    counts: dict[str, int]       # problems per rule
    costly: int                  # how many of them cost money
    cost_aed: float              # duplicates plus overcharges
    citations: tuple[str, ...]   # the invoice of each costly problem

    @property
    def days(self) -> int:
        return (self.end - self.start).days + 1

    def cost_for(self, days: int) -> float:
        """The cost over this many days if problems keep happening at the same rate."""
        return self.cost_aed / self.days * days

    def problems_for(self, days: int) -> float:
        return sum(self.counts.values()) / self.days * days


def problem_trend(findings: list[Finding], start: date, end: date) -> ProblemTrend:
    costly = [f for f in findings if f.rule in COSTLY]
    return ProblemTrend(start, end, dict(Counter(f.rule for f in findings)), len(costly),
                        sum(f.amount_aed for f in costly), tuple(dict.fromkeys(f.citations[0] for f in costly)))
