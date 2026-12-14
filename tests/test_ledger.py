import pytest

from boatconnect import ledger, workspace


OWNERS = [("ann", 50.0), ("bob", 50.0)]
NAMES = {"ann": "Ann", "bob": "Bob", "cy": "Cy"}


def posted(*costs):
    lines = []
    for amount, category, paid_by, owners in costs:
        for entry in ledger.cost_entries(amount, category, paid_by, owners):
            assert ledger.is_balanced(entry)
            lines.extend(entry["lines"])
    return lines


def test_every_cost_entry_balances():
    for entry in ledger.cost_entries(10001, "fuel", "ann", [("ann", 1.0), ("bob", 2.0), ("cy", 0.0)]):
        assert ledger.is_balanced(entry)


def test_capital_balances_match_the_existing_split_rules():
    costs = [
        {"amount_cents": 10001, "category": "fuel", "paid_by": "ann"},
        {"amount_cents": 4000, "category": "moorage", "paid_by": "bob"},
        {"amount_cents": 333, "category": "maintenance", "paid_by": "ann"},
    ]
    lines = posted(*[(c["amount_cents"], c["category"], c["paid_by"], OWNERS) for c in costs])
    assert ledger.capital_balances(lines, NAMES) == workspace.balances(costs, OWNERS, NAMES)


def test_expenses_are_recorded_by_category_and_sum_to_the_costs():
    lines = posted((1000, "fuel", "ann", OWNERS), (500, "fuel", "bob", OWNERS), (300, "Unknown thing", "ann", OWNERS))
    expenses = {r["account"]: r["balance_cents"] for r in ledger.account_balances(lines, NAMES) if r["kind"] == "expense"}
    assert expenses == {"expense:fuel": 1500, "expense:other": 300}
    allocated = [r for r in ledger.account_balances(lines, NAMES) if r["kind"] == "allocation"]
    assert allocated == [{"account": "allocated:costs", "name": "Costs allocated to owners", "kind": "allocation",
                          "balance_cents": -1800}]


def test_a_settlement_moves_balances_toward_zero_and_stays_balanced():
    lines = posted((1000, "fuel", "ann", OWNERS))
    entry = ledger.settlement_entry(500, from_user="bob", to_user="ann")
    assert ledger.is_balanced(entry)
    balances = {r["user_id"]: r["balance_cents"] for r in ledger.capital_balances(lines + entry["lines"], NAMES)}
    assert balances == {}


def test_bad_input_is_refused():
    with pytest.raises(ValueError):
        ledger.cost_entries(0, "fuel", "ann", OWNERS)
    with pytest.raises(ValueError):
        ledger.cost_entries(100, "fuel", "ann", [])
    with pytest.raises(ValueError):
        ledger.settlement_entry(100, from_user="ann", to_user="ann")
    with pytest.raises(ValueError):
        ledger.line("expense:fuel", debit=5, credit=5)


def test_a_cost_paid_by_an_owner_is_owed_back_and_the_other_owner_carries_their_share():
    lines = posted((1000, "fuel", "ann", OWNERS))
    balances = {r["user_id"]: r["balance_cents"] for r in ledger.capital_balances(lines, NAMES)}
    assert balances == {"ann": 500, "bob": -500}
