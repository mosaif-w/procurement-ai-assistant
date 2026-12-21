"""The four key figures at the top of the question screen. All calculated by the same code as the answers."""

from dataclasses import dataclass

from ..agent.tools import Toolbox
from ..analytics.compliance import audit
from ..config import DB_PATH
from ..database import connect_read_only


@dataclass(frozen=True)
class Overview:
    invoices: int
    spend_aed: float           # before VAT
    problems: int              # invoices that break their contract
    money_at_risk_text: str    # which kinds of problems
    forecast_aed: float
    forecast_change_pct: float  # compared with the last 30 days


def overview(tools: Toolbox) -> Overview:
    catalogue = tools.catalogue
    db = connect_read_only(DB_PATH)
    try:
        invoices, spend = db.execute("SELECT COUNT(*), SUM(subtotal_aed) FROM v_invoices").fetchone()
        findings = audit(db, catalogue.first_day, catalogue.last_day)[1]
    finally:
        db.close()
    kinds: dict[str, int] = {}
    for finding in findings:
        kinds[finding.rule] = kinds.get(finding.rule, 0) + 1
    report = tools.forecast_report
    expected, last = report.total_aed.expected, report.total_last_30_days_aed
    return Overview(invoices, spend, len(findings), ", ".join(f"{count} {kind}" for kind, count in kinds.items()), expected,
                    (expected / last - 1) * 100)
