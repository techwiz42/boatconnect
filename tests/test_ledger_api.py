"""The general ledger over the API: costs post to it, settlements clear it, and only owners see it."""


def add_owner(boat_id, admin, make_person, email, name, share):
    person = make_person(email, name)
    request = person.post(f"/api/boats/{boat_id}/join-requests", json={"role": "owner", "share_percent": share}).json()["id"]
    assert admin.post(f"/api/join-requests/{request}/decision", json={"approve": True}).status_code == 200
    return person


def test_a_cost_posts_to_the_ledger_and_the_balances_come_from_it(approved_boat, make_person, admin):
    boat_id, sam = approved_boat
    olly = add_owner(boat_id, admin, make_person, "olly@example.com", "Olly Owner", 25)
    assert sam.post(f"/api/boats/{boat_id}/costs", json={"date": "2026-06-01", "description": "Fuel", "category": "fuel",
                                                         "amount_cents": 12000, "paid_by": sam.id}).status_code == 201
    balances = {r["name"]: r["balance_cents"] for r in sam.get(f"/api/boats/{boat_id}/costs").json()["balances"]}
    # Sam (50 of 75 shares) carries 8000 and paid 12000; Olly (25 of 75) carries 4000.
    assert balances == {"Sam Skipper": 4000, "Olly Owner": -4000}
    assert olly.get(f"/api/boats/{boat_id}/costs").status_code == 200


def test_crew_cannot_pay_a_shared_cost(approved_boat, make_person):
    boat_id, sam = approved_boat
    cass = make_person("cass@example.com", "Cass Crew")
    request = cass.post(f"/api/boats/{boat_id}/join-requests", json={"role": "crew"}).json()["id"]
    assert sam.post(f"/api/join-requests/{request}/decision", json={"approve": True}).status_code == 200
    assert {m["name"] for m in sam.get(f"/api/boats/{boat_id}").json()["members"]} >= {"Cass Crew"}
    refused = sam.post(f"/api/boats/{boat_id}/costs", json={"date": "2026-06-01", "description": "Fuel", "amount_cents": 500,
                                                            "paid_by": cass.id})
    assert refused.status_code == 409


def test_a_settlement_between_owners_clears_the_balance(approved_boat, make_person, admin):
    boat_id, sam = approved_boat
    olly = add_owner(boat_id, admin, make_person, "olly@example.com", "Olly Owner", 25)
    sam.post(f"/api/boats/{boat_id}/costs", json={"date": "2026-06-01", "description": "Fuel", "amount_cents": 12000, "paid_by": sam.id})
    paid = olly.post(f"/api/boats/{boat_id}/settlements", json={"date": "2026-06-05", "memo": "Olly pays Sam", "amount_cents": 4000,
                                                                "from_user": olly.id, "to_user": sam.id})
    assert paid.status_code == 201, paid.text
    assert sam.get(f"/api/boats/{boat_id}/costs").json()["balances"] == []
    refused = sam.post(f"/api/boats/{boat_id}/settlements", json={"date": "2026-06-05", "amount_cents": 100,
                                                                  "from_user": sam.id, "to_user": "nobody"})
    assert refused.status_code == 409


def test_the_ledger_is_for_owners_and_reports_by_period(approved_boat, make_person, admin):
    boat_id, sam = approved_boat
    olly = add_owner(boat_id, admin, make_person, "olly@example.com", "Olly Owner", 25)
    sam.post(f"/api/boats/{boat_id}/costs", json={"date": "2026-06-01", "description": "Fuel", "category": "fuel", "amount_cents": 12000, "paid_by": sam.id})
    sam.post(f"/api/boats/{boat_id}/costs", json={"date": "2026-07-01", "description": "Slip", "category": "moorage", "amount_cents": 30000, "paid_by": olly.id})
    june = sam.get(f"/api/boats/{boat_id}/ledger", params={"start": "2026-06-01", "end": "2026-06-30"}).json()
    assert {a["name"]: a["balance_cents"] for a in june["accounts"]} == {"Fuel": 12000, "Costs allocated to owners": -12000}
    assert len(june["journal"]) == 2
    everything = sam.get(f"/api/boats/{boat_id}/ledger").json()
    assert sum(a["balance_cents"] for a in everything["accounts"] if a["kind"] == "expense") == 42000
    assert [e["kind"] for e in everything["journal"]].count("cost") == 4
    # Capital balances net to zero across the owners.
    assert sum(c["balance_cents"] for c in everything["capital"]) == 0
    cass = make_person("cass@example.com", "Cass Crew")
    assert cass.get(f"/api/boats/{boat_id}/ledger").status_code == 403
    assert sam.get(f"/api/boats/{boat_id}/ledger", params={"start": "June"}).status_code == 400


def test_the_csv_export_is_for_owners_and_protects_against_formulas(approved_boat, make_person):
    boat_id, sam = approved_boat
    sam.post(f"/api/boats/{boat_id}/costs", json={"date": "2026-06-01", "description": "=HYPERLINK(\"x\")", "category": "fuel",
                                                  "amount_cents": 1234, "paid_by": sam.id})
    reply = sam.get(f"/api/boats/{boat_id}/ledger.csv")
    assert reply.status_code == 200 and reply.headers["content-type"].startswith("text/csv")
    lines = reply.text.strip().splitlines()
    assert lines[0] == "date,entry,kind,memo,account,debit,credit"
    assert any("'=HYPERLINK" in line for line in lines[1:])
    assert any(",12.34," in line or line.endswith(",12.34") for line in lines[1:])
    cass = make_person("cass@example.com", "Cass Crew")
    assert cass.get(f"/api/boats/{boat_id}/ledger.csv").status_code == 403
