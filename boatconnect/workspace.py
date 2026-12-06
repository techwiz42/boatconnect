"""The boat's working records: due dates for maintenance, engine hours, and how shared costs are split.

Pure functions over plain values, so the rules are tested without a database. The store and the server call these; the
rules themselves are here and nowhere else.

Costs are split among the owners in proportion to their shares (an owner with 50 of 100 shares carries half the cost). Crew
do not share costs. Amounts are whole cents, and each split adds back to the amount exactly.
"""
from __future__ import annotations

from datetime import date, timedelta
from typing import Dict, List, Optional, Sequence, Tuple

DUE_SOON_DAYS = 30        # a date-based schedule is "due soon" this many days ahead
DUE_SOON_HOURS = 10.0     # an hours-based schedule is "due soon" this many engine hours ahead


def current_engine_hours(readings: Sequence[float], entries: Sequence[Optional[float]]) -> Optional[float]:
    """The engine's latest known hours: the highest figure ever recorded, from a reading or a maintenance entry. None if none."""
    known = [h for h in list(readings) + list(entries) if h is not None]
    return max(known) if known else None


def due_status(schedule: Dict, current_hours: Optional[float], today: date) -> Dict:
    """Where a maintenance schedule stands today.

    `schedule` carries every_days, every_hours, last_done_date (ISO), last_done_hours, base_date (ISO) and base_hours: the
    starting point, used until the schedule is first done. Overdue means past the date or past the hours; due soon means
    within DUE_SOON_DAYS or DUE_SOON_HOURS of either. Hours are judged only when the engine's hours are known.
    """
    next_date: Optional[date] = None
    if schedule.get("every_days"):
        anchor = date.fromisoformat(schedule["last_done_date"] or schedule["base_date"])
        next_date = anchor + timedelta(days=int(schedule["every_days"]))
    next_hours: Optional[float] = None
    if schedule.get("every_hours"):
        anchor_hours = schedule["last_done_hours"] if schedule.get("last_done_hours") is not None else schedule["base_hours"]
        next_hours = float(anchor_hours) + float(schedule["every_hours"])

    overdue = False
    soon = False
    remaining_days = (next_date - today).days if next_date else None
    remaining_hours = (next_hours - current_hours) if (next_hours is not None and current_hours is not None) else None
    if remaining_days is not None:
        overdue = overdue or remaining_days < 0
        soon = soon or remaining_days <= DUE_SOON_DAYS
    if remaining_hours is not None:
        overdue = overdue or remaining_hours < 0
        soon = soon or remaining_hours <= DUE_SOON_HOURS
    status = "overdue" if overdue else "due_soon" if soon else "ok"
    return {
        "status": status,
        "next_date": next_date.isoformat() if next_date else None,
        "next_hours": next_hours,
        "remaining_days": remaining_days,
        "remaining_hours": remaining_hours,
    }


def split_cents(amount_cents: int, shares: Sequence[Tuple[str, float]]) -> Dict[str, int]:
    """Divide an amount among owners in proportion to their shares. The parts add back to the amount exactly.

    Each part is rounded down; the cents left over go to the largest fractions (ties go to the earlier owner in `shares`).
    """
    if amount_cents < 0:
        raise ValueError("an amount cannot be negative")
    total = sum(float(share) for _, share in shares)
    if not shares or total <= 0:
        return {user_id: 0 for user_id, _ in shares}
    exact = [(user_id, amount_cents * float(share) / total) for user_id, share in shares]
    parts = {user_id: int(value) for user_id, value in exact}
    leftover = amount_cents - sum(parts.values())
    order = sorted(range(len(exact)), key=lambda i: (-(exact[i][1] - int(exact[i][1])), i))
    for i in order[:leftover]:
        parts[exact[i][0]] += 1
    return parts


def balances(costs: Sequence[Dict], owners: Sequence[Tuple[str, float]], names: Dict[str, str]) -> List[Dict]:
    """What each person is owed (positive) or owes (negative), across all the costs.

    A cost is paid by one person and split across the owners. The payer is credited the full amount; each owner is debited
    their share. The result is in cents, one row per person who paid or owes anything, largest creditor first.
    """
    running: Dict[str, int] = {}
    for cost in costs:
        running[cost["paid_by"]] = running.get(cost["paid_by"], 0) + int(cost["amount_cents"])
        for user_id, part in split_cents(int(cost["amount_cents"]), owners).items():
            running[user_id] = running.get(user_id, 0) - part
    rows = [{"user_id": user_id, "name": names.get(user_id, ""), "balance_cents": amount} for user_id, amount in running.items() if amount]
    return sorted(rows, key=lambda row: (-row["balance_cents"], row["name"].lower()))
