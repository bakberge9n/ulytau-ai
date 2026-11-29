from __future__ import annotations
import math
from dataclasses import dataclass

@dataclass
class FeeResult:
    total_seconds: float
    paid_seconds: float
    paid_minutes: float
    billable_hours: int
    amount: int

def calc_fee(total_seconds: float, free_min: int = 15, tariff: int = 100) -> FeeResult:
    total_seconds = max(0.0, float(total_seconds))
    free_seconds = free_min * 60
    if total_seconds <= free_seconds:
        return FeeResult(total_seconds, 0.0, 0.0, 0, 0)
    paid_seconds = total_seconds - free_seconds
    billable_hours = math.ceil(paid_seconds / 3600.0)
    amount = billable_hours * tariff
    return FeeResult(total_seconds, paid_seconds, paid_seconds / 60.0, billable_hours, amount)

def fmt_duration(seconds: float) -> str:
    seconds = int(seconds)
    h, m, s = seconds // 3600, (seconds % 3600) // 60, seconds % 60
    if h:
        return f"{h} ч {m:02d} мин"
    if m:
        return f"{m} мин {s:02d} сек"
    return f"{s} сек"
