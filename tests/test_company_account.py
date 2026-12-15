"""The company bank account: setting it up, costs it pays, and money members pay into it."""


def test_the_company_account_takes_a_name_and_refuses_a_full_account_number(approved_boat, make_person):
    boat_id, sam = approved_boat
    assert sam.put(f"/api/boats/{boat_id}/company-account", json={"label": "SV Scooter, LLC operating - ending 4821"}).status_code == 200
    refused = sam.put(f"/api/boats/{boat_id}/company-account", json={"label": "SV Scooter operating 123456789012"})
    assert refused.status_code == 409
    cass = make_person("cass@example.com", "Cass Crew")
    assert cass.put(f"/api/boats/{boat_id}/company-account", json={"label": "x"}).status_code == 403
    ledger = sam.get(f"/api/boats/{boat_id}/ledger").json()
    assert ledger["company_account"] == "SV Scooter, LLC operating - ending 4821"


def test_a_cost_paid_from_the_company_account_is_shared_by_share_and_leaves_the_bank_short(approved_boat):
    boat_id, sam = approved_boat
    assert sam.post(f"/api/boats/{boat_id}/costs", json={"date": "2026-06-01", "description": "Slip", "category": "moorage",
                                                         "amount_cents": 86000, "paid_by_company": True}).status_code == 409
    sam.put(f"/api/boats/{boat_id}/company-account", json={"label": "SV Scooter, LLC operating - ending 4821"})
    made = sam.post(f"/api/boats/{boat_id}/costs", json={"date": "2026-06-01", "description": "Slip", "category": "moorage",
                                                         "amount_cents": 86000, "paid_by_company": True})
    assert made.status_code == 201, made.text
    both = sam.post(f"/api/boats/{boat_id}/costs", json={"date": "2026-06-01", "description": "x", "amount_cents": 100,
                                                         "paid_by": sam.id, "paid_by_company": True})
    assert both.status_code == 409
    costs = sam.get(f"/api/boats/{boat_id}/costs").json()
    assert costs["costs"][0]["paid_by_name"] == "Company account"
    assert costs["balances"] == [{"user_id": sam.id, "name": "Sam Skipper", "balance_cents": -86000}]   # Sam carries the whole cost (100%)
    ledger = sam.get(f"/api/boats/{boat_id}/ledger").json()
    assert ledger["bank_balance_cents"] == -86000
    assert {a["name"]: a["balance_cents"] for a in ledger["accounts"]} == {"Moorage": 86000, "Costs allocated to owners": -86000}


def test_a_member_payment_into_the_company_is_owed_back_and_the_bank_holds_it(approved_boat, make_person, admin):
    boat_id, sam = approved_boat
    sam.put(f"/api/boats/{boat_id}/company-account", json={"label": "SV Scooter, LLC operating - ending 4821"})
    sam.post(f"/api/boats/{boat_id}/costs", json={"date": "2026-06-01", "description": "Slip", "amount_cents": 50000, "paid_by_company": True})
    paid = sam.post(f"/api/boats/{boat_id}/contributions", json={"date": "2026-06-02", "memo": "June share", "amount_cents": 40000, "member": sam.id})
    assert paid.status_code == 201, paid.text
    ledger = sam.get(f"/api/boats/{boat_id}/ledger").json()
    assert ledger["bank_balance_cents"] == -10000                          # 40000 in, 50000 out
    assert {c["name"]: c["balance_cents"] for c in ledger["capital"]} == {"Sam Skipper": -10000}   # 40000 paid in, 50000 carried
    cass = make_person("cass@example.com", "Cass Crew")
    request = cass.post(f"/api/boats/{boat_id}/join-requests", json={"role": "crew"}).json()["id"]
    sam.post(f"/api/join-requests/{request}/decision", json={"approve": True})
    assert cass.post(f"/api/boats/{boat_id}/contributions", json={"date": "2026-06-03", "amount_cents": 100, "member": cass.id}).status_code == 403


def test_a_payment_into_the_company_needs_the_account_first(approved_boat):
    boat_id, sam = approved_boat
    refused = sam.post(f"/api/boats/{boat_id}/contributions", json={"date": "2026-06-02", "amount_cents": 100, "member": sam.id})
    assert refused.status_code == 409


def test_the_boat_is_an_asset_and_the_balance_check_holds(approved_boat):
    boat_id, sam = approved_boat
    before = sam.get(f"/api/boats/{boat_id}/ledger").json()
    assert before["check"] == {"assets_cents": 0, "capital_cents": 0, "balanced": True}
    assert sam.post(f"/api/boats/{boat_id}/boat-value", json={"date": "2026-01-01", "memo": "Scooter contributed", "amount_cents": 1500000,
                                                              "member": sam.id}).status_code == 201
    ledger = sam.get(f"/api/boats/{boat_id}/ledger").json()
    assert ledger["boat_value_cents"] == 1500000
    assert ledger["capital"] == [{"user_id": sam.id, "name": "Sam Skipper", "balance_cents": 1500000}]
    assert ledger["check"] == {"assets_cents": 1500000, "capital_cents": 1500000, "balanced": True}


def test_every_owner_appears_in_capital_even_with_nothing_posted(approved_boat, make_person, admin):
    boat_id, sam = approved_boat
    olly = make_person("olly@example.com", "Olly Owner")
    request = olly.post(f"/api/boats/{boat_id}/join-requests", json={"role": "owner", "share_percent": 25}).json()["id"]
    admin.post(f"/api/join-requests/{request}/decision", json={"approve": True})
    ledger = sam.get(f"/api/boats/{boat_id}/ledger").json()
    assert {c["name"]: c["balance_cents"] for c in ledger["capital"]} == {"Sam Skipper": 0, "Olly Owner": 0}


def test_a_boat_value_is_recorded_by_an_owner_only(approved_boat, make_person):
    boat_id, sam = approved_boat
    cass = make_person("cass@example.com", "Cass Crew")
    assert cass.post(f"/api/boats/{boat_id}/boat-value", json={"date": "2026-01-01", "amount_cents": 100, "member": cass.id}).status_code == 403
