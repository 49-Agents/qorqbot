from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from .contract import EXACT
from .coverage import collection_coverage


@dataclass(frozen=True)
class ContextCharges:
    """``daily`` maps each UTC call-start date to its known USD charges; a call without one is counted, never priced."""

    daily: dict
    unknown_calls: int
    unfinished_calls: int
    coverage: dict


def context_charges(connection, today: date) -> ContextCharges:
    source = "FROM context_usage_calls WHERE substr(started_at, 1, 10) <= ?"
    last = (today.isoformat(),)
    daily: dict = {}
    for started, cost in connection.execute(
            f"SELECT started_at, cost_usd {source} AND cost_usd IS NOT NULL ORDER BY started_at, call_id", last):
        day = date.fromisoformat(started[:10])
        daily[day] = EXACT.add(daily.get(day, Decimal(0)), Decimal(cost))
    unknown, unfinished = connection.execute(
        f"SELECT COALESCE(SUM(cost_usd IS NULL), 0), COALESCE(SUM(state = 'started'), 0) {source}", last).fetchone()
    return ContextCharges(daily, unknown, unfinished, collection_coverage(connection))
