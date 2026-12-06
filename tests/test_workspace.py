"""The boat's working rules: due dates, engine hours and cost splits. Pure functions; no database."""
from datetime import date

import pytest

from boatconnect.workspace import balances, current_engine_hours, due_status, split_cents

TODAY = date(2026, 6, 1)


def schedule(**kw):
    base = dict(every_days=None, every_hours=None, last_done_date=None, last_done_hours=None, base_date="2026-01-01", base_hours=0.0)
    return {**base, **kw}


def test_a_date_schedule_is_due_from_its_last_completion_not_from_when_it_was_created():
    status = due_status(schedule(every_days=180, last_done_date="2026-05-01"), None, TODAY)
    assert status["next_date"] == "2026-10-28" and status["status"] == "ok"


def test_a_date_schedule_never_done_is_counted_from_its_creation():
    status = due_status(schedule(every_days=90), None, TODAY)           # created 2026-01-01, due 2026-04-01
    assert status["next_date"] == "2026-04-01" and status["status"] == "overdue"


def test_a_date_schedule_within_thirty_days_is_due_soon():
    status = due_status(schedule(every_days=100, last_done_date="2026-03-01"), None, TODAY)   # due 2026-06-09
    assert status["status"] == "due_soon"


def test_an_hours_schedule_uses_the_hours_when_it_was_last_done():
    status = due_status(schedule(every_hours=100, last_done_hours=480.0), 540.0, TODAY)
    assert status["next_hours"] == 580.0 and status["remaining_hours"] == 40.0 and status["status"] == "ok"


def test_an_hours_schedule_is_due_soon_within_ten_hours_and_overdue_past_them():
    assert due_status(schedule(every_hours=100, last_done_hours=480.0), 575.0, TODAY)["status"] == "due_soon"
    assert due_status(schedule(every_hours=100, last_done_hours=480.0), 590.0, TODAY)["status"] == "overdue"


def test_hours_are_not_judged_when_the_engine_hours_are_unknown():
    status = due_status(schedule(every_hours=100, last_done_hours=480.0), None, TODAY)
    assert status["status"] == "ok" and status["remaining_hours"] is None


def test_a_schedule_with_both_intervals_is_overdue_when_either_is_passed():
    status = due_status(schedule(every_days=365, every_hours=50, last_done_date="2026-05-20", last_done_hours=100.0), 160.0, TODAY)
    assert status["status"] == "overdue"


def test_the_engines_hours_are_the_highest_figure_recorded():
    assert current_engine_hours([510.0, 500.0], [None, 520.0]) == 520.0
    assert current_engine_hours([], []) is None


def test_a_cost_splits_by_share_and_the_parts_add_back_to_the_amount():
    parts = split_cents(10_001, [("a", 50), ("b", 30), ("c", 20)])
    assert sum(parts.values()) == 10_001
    assert parts["a"] > parts["b"] > parts["c"]


def test_an_even_split_leaves_no_cent_behind():
    parts = split_cents(100, [("a", 1), ("b", 1), ("c", 1)])
    assert sorted(parts.values()) == [33, 33, 34] and sum(parts.values()) == 100


def test_a_negative_amount_is_refused():
    with pytest.raises(ValueError):
        split_cents(-1, [("a", 100)])


def test_balances_credit_the_payer_and_debit_each_owner_their_share():
    owners = [("sam", 50.0), ("lee", 50.0)]
    costs = [{"paid_by": "sam", "amount_cents": 30_000}]          # a $300 fuel bill, paid by Sam
    rows = {r["user_id"]: r["balance_cents"] for r in balances(costs, owners, {"sam": "Sam", "lee": "Lee"})}
    assert rows == {"sam": 15_000, "lee": -15_000}


def test_balances_net_out_across_costs_and_leave_out_people_who_are_square():
    owners = [("sam", 50.0), ("lee", 50.0)]
    costs = [{"paid_by": "sam", "amount_cents": 20_000}, {"paid_by": "lee", "amount_cents": 20_000}]
    assert balances(costs, owners, {"sam": "Sam", "lee": "Lee"}) == []
