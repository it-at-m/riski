"""Calendar buckets for paper statistics (no database dependencies)."""

from datetime import date
from typing import Literal

Aggregation = Literal["month", "quarter", "year"]
MAX_BUCKETS = 600


def period_start(value: date, aggregation: Aggregation) -> date:
    if aggregation == "month":
        return value.replace(day=1)
    if aggregation == "quarter":
        return value.replace(month=((value.month - 1) // 3) * 3 + 1, day=1)
    if aggregation == "year":
        return value.replace(month=1, day=1)
    raise ValueError(f"Unsupported aggregation: {aggregation}")


def calendar_periods(start: date, end: date, aggregation: Aggregation) -> list[date]:
    """Return inclusive calendar bucket starts, including partial boundary periods."""
    if start > end:
        raise ValueError("start_date must be on or before end_date")
    first = period_start(start, aggregation)
    last = period_start(end, aggregation)
    months_per_period = {"month": 1, "quarter": 3, "year": 12}[aggregation]
    first_month = first.year * 12 + first.month - 1
    last_month = last.year * 12 + last.month - 1
    count = (last_month - first_month) // months_per_period + 1
    if count > MAX_BUCKETS:
        raise ValueError(f"Date range exceeds {MAX_BUCKETS} periods; use a coarser aggregation or shorter range")
    result = []
    for index in range(count):
        year, month = divmod(first_month + index * months_per_period, 12)
        result.append(date(year, month + 1, 1))
    return result
