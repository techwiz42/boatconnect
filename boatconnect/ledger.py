"""The boat's general ledger: double-entry journal entries for costs, the expenses they are split into, and settlements.

Pure functions over plain values; the store records what these produce, and the server reports it.

Accounts. Each expense category is an expense account, which shows what was spent. Each owner has a capital account:
what the boat owes them (positive) or what they owe the boat (negative). Crew are not in the ledger: they carry no share
of costs and cannot pay them. A clearing account, costs allocated to owners, holds the other side of the split.

Postings. A cost is posted in two entries:
  1. the expense is debited and the payer's capital account credited with the full amount;
  2. each owner's capital account is debited with their share, and the allocation account credited with the total.
A settlement moves money between two owners: the receiver's capital account is debited and the payer's credited.
Every entry balances, so all the account balances always sum to zero.
"""
from __future__ import annotations

from typing import Dict, List, Optional, Sequence, Tuple

from .workspace import split_cents

EXPENSE_CATEGORIES = {
    "fuel": "Fuel",
    "moorage": "Moorage",
    "maintenance": "Maintenance",
    "insurance": "Insurance",
    "other": "Other costs",
}


def expense_key(category: str) -> str:
    """The expense account for a category; anything not in the standard list goes to Other costs."""
    key = category.strip().lower() if category else ""
    return f"expense:{key}" if key in EXPENSE_CATEGORIES else "expense:other"


def expense_name(key: str) -> str:
    return EXPENSE_CATEGORIES.get(key.split(":", 1)[1], key.split(":", 1)[1].title())


ALLOCATED = "allocated:costs"
COMPANY_BANK = "bank:company"
BOAT = "asset:boat"


def capital_key(user_id: str) -> str:
    return f"capital:{user_id}"


def line(account: str, debit: int = 0, credit: int = 0) -> Dict:
    if debit < 0 or credit < 0:
        raise ValueError("a ledger line cannot be negative")
    if (debit > 0) == (credit > 0):
        raise ValueError("a ledger line is either a debit or a credit")
    return {"account": account, "debit_cents": debit, "credit_cents": credit}


def cost_entries(amount_cents: int, category: str, paid_by: str, owners: Sequence[Tuple[str, float]]) -> List[Dict]:
    """The two journal entries for one cost. `owners` are (user_id, share) pairs; they must not be empty."""
    if amount_cents <= 0:
        raise ValueError("a cost must be more than zero")
    if not owners:
        raise ValueError("a cost needs at least one owner to share it")
    expense = expense_key(category)
    paid = [line(expense, debit=amount_cents), line(capital_key(paid_by), credit=amount_cents)]
    shares = split_cents(amount_cents, owners)
    allocation = [line(capital_key(user_id), debit=part) for user_id, part in shares.items() if part]
    allocation.append(line(ALLOCATED, credit=amount_cents))
    return [{"memo": "paid by owner", "lines": paid}, {"memo": "shared among owners", "lines": allocation}]


def company_cost_entries(amount_cents: int, category: str, owners: Sequence[Tuple[str, float]]) -> List[Dict]:
    """A cost the company pays from its bank account. The expense is debited and the bank credited; then, as for any cost,
    each owner's capital is debited with their share (the company's expenses are shared equally by interest)."""
    if amount_cents <= 0:
        raise ValueError("a cost must be more than zero")
    if not owners:
        raise ValueError("a cost needs at least one owner to share it")
    paid = [line(expense_key(category), debit=amount_cents), line(COMPANY_BANK, credit=amount_cents)]
    shares = split_cents(amount_cents, owners)
    allocation = [line(capital_key(user_id), debit=part) for user_id, part in shares.items() if part]
    allocation.append(line(ALLOCATED, credit=amount_cents))
    return [{"memo": "paid from company account", "lines": paid}, {"memo": "shared among owners", "lines": allocation}]


def boat_entry(amount_cents: int, member: str) -> Dict:
    """The boat contributed to the company: the boat is an asset, and the member who contributed it is credited."""
    if amount_cents <= 0:
        raise ValueError("the boat's value must be more than zero")
    return {"memo": "boat contributed to the company", "lines": [line(BOAT, debit=amount_cents), line(capital_key(member), credit=amount_cents)]}


def balance_check(lines: Sequence[Dict]) -> Dict:
    """Assets (the bank account and the boat) against owner capital. They must be equal: the company owes its owners exactly
    what it holds."""
    totals: Dict[str, int] = {}
    for l in lines:
        totals[l["account"]] = totals.get(l["account"], 0) + l["debit_cents"] - l["credit_cents"]
    assets = totals.get(COMPANY_BANK, 0) + totals.get(BOAT, 0)
    capital = -sum(v for k, v in totals.items() if k.startswith("capital:"))
    return {"assets_cents": assets, "capital_cents": capital, "balanced": assets == capital}


def contribution_entry(amount_cents: int, member: str) -> Dict:
    """A member pays into the company bank account: the bank is debited and the member's capital credited."""
    if amount_cents <= 0:
        raise ValueError("a payment must be more than zero")
    return {"memo": "paid into company account", "lines": [line(COMPANY_BANK, debit=amount_cents), line(capital_key(member), credit=amount_cents)]}


def settlement_entry(amount_cents: int, from_user: str, to_user: str) -> Dict:
    """One member pays another: the receiver's capital is debited, the payer's credited."""
    if amount_cents <= 0:
        raise ValueError("a settlement must be more than zero")
    if from_user == to_user:
        raise ValueError("a member cannot settle with themselves")
    return {"memo": "settlement", "lines": [line(capital_key(to_user), debit=amount_cents),
                                            line(capital_key(from_user), credit=amount_cents)]}


def is_balanced(entry: Dict) -> bool:
    return sum(l["debit_cents"] for l in entry["lines"]) == sum(l["credit_cents"] for l in entry["lines"])


def account_balances(lines: Sequence[Dict], names: Dict[str, str]) -> List[Dict]:
    """The balance of every account touched by `lines`: debits minus credits. Capital accounts read as owed to the member
    when positive; expense accounts read as spending."""
    totals: Dict[str, int] = {}
    for l in lines:
        totals[l["account"]] = totals.get(l["account"], 0) + l["debit_cents"] - l["credit_cents"]
    rows = []
    for key, amount in totals.items():
        if key == COMPANY_BANK:
            label, kind, balance = "Company bank account", "bank", amount
        elif key == BOAT:
            label, kind, balance = "Boat", "bank", amount
        elif key == ALLOCATED:
            label, kind, balance = "Costs allocated to owners", "allocation", amount
        elif key.startswith("capital:"):
            user_id = key.split(":", 1)[1]
            name = names.get(user_id, "")
            label = f"Capital: {name}" if name else "Capital"
            kind = "capital"
            balance = -amount   # what the boat owes the member; positive means owed to them
        else:
            label = expense_name(key)
            kind = "expense"
            balance = amount    # what has been spent in the category
        rows.append({"account": key, "name": label, "kind": kind, "balance_cents": balance})
    return sorted(rows, key=lambda r: ({"expense": 0, "allocation": 1, "bank": 2, "capital": 3}[r["kind"]], r["name"].lower()))


def capital_balances(lines: Sequence[Dict], names: Dict[str, str]) -> List[Dict]:
    """Each member's capital balance, in the same shape the balances endpoint has always returned: owed to a member is
    positive, a member who owes the boat is negative. Members with no activity are left out."""
    rows = [r for r in account_balances(lines, names) if r["kind"] == "capital" and r["balance_cents"]]
    out = [{"user_id": r["account"].split(":", 1)[1], "name": names.get(r["account"].split(":", 1)[1], ""),
            "balance_cents": r["balance_cents"]} for r in rows]
    return sorted(out, key=lambda row: (-row["balance_cents"], row["name"].lower()))


def within(lines: Sequence[Dict], start: Optional[str], end: Optional[str]) -> List[Dict]:
    """The lines dated from `start` to `end`, both inclusive; either bound may be None. Dates are ISO (YYYY-MM-DD)."""
    return [l for l in lines if (start is None or l["date"] >= start) and (end is None or l["date"] <= end)]


def account_label(key: str, names: Dict[str, str]) -> str:
    """What an account is called for people: never its internal key."""
    if key == BOAT:
        return "Boat"
    if key == COMPANY_BANK:
        return "Company bank account"
    if key == ALLOCATED:
        return "Costs allocated to owners"
    if key.startswith("capital:"):
        name = names.get(key.split(":", 1)[1], "")
        return f"{name}'s Capital Account" if name else "Owner's Capital Account"
    return expense_name(key)


def journal(lines: Sequence[Dict], names: Optional[Dict[str, str]] = None) -> List[Dict]:
    """The journal: each posted entry with its lines, in date order. Each entry says who posted it and when; an adjustment
    says which entry it reverses and why."""
    entries: Dict[tuple, Dict] = {}
    for l in lines:
        key = (l["date"], l["source_id"], l["entry_no"])
        entry = entries.setdefault(key, {"date": l["date"], "source_id": l["source_id"], "kind": l["kind"], "memo": l["memo"],
                                         "posted_by": l.get("created_by_name"), "posted_at": l.get("created_at"),
                                         "adjusts": l.get("adjusts"), "lines": []})
        entry["lines"].append({"account": l["account"], "account_name": account_label(l["account"], names or {}),
                               "debit_cents": l["debit_cents"], "credit_cents": l["credit_cents"]})
    return [entries[k] for k in sorted(entries)]


def dollars(cents: int) -> str:
    return f"{cents // 100}.{cents % 100:02d}"


def csv_safe(text: str) -> str:
    """A cell that a spreadsheet would read as a formula gets a leading apostrophe, so it stays text."""
    return "'" + text if text[:1] in ("=", "+", "-", "@") else text
