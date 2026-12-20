"""Risk levels and action-priority bands, computed from executor output only
— no LLM judgement call here."""

from __future__ import annotations

from datetime import date, timedelta

HIGH_RISK_COUNT_THRESHOLD = 10
HIGH_PRIORITY_WINDOW_DAYS = 14


def category_risk(items: list[dict], derivable: bool = True) -> str:
    if not derivable or not items:
        return "–"
    if any(item.get("is_overdue") for item in items):
        return "High"
    if len(items) >= HIGH_RISK_COUNT_THRESHOLD:
        return "High"
    return "Medium"


def action_priority(items: list[dict], today: date) -> str:
    if any(item.get("is_overdue") for item in items):
        return "Critical"
    due_dates = [item.get("due_date") for item in items if item.get("due_date")]
    if due_dates and min(due_dates) <= today + timedelta(days=HIGH_PRIORITY_WINDOW_DAYS):
        return "High"
    return "Medium"
