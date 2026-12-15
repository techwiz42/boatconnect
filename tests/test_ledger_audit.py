"""Every ledger change says who made it and when. Adjustments reverse an entry and keep the original in the journal."""


def journal_entry(client, boat_id, memo):
    journal = client.get(f"/api/boats/{boat_id}/ledger").json()["journal"]
    return next(e for e in journal if e["memo"] == memo and e["adjusts"] is None)


def test_each_entry_says_who_posted_it_and_when(approved_boat):
    boat_id, sam = approved_boat
    sam.post(f"/api/boats/{boat_id}/boat-value", json={"date": "2026-01-01", "memo": "Scooter", "amount_cents": 1500000, "member": sam.id})
    entry = journal_entry(sam, boat_id, "Scooter")
    assert entry["posted_by"] == "Sam Skipper"
    assert entry["posted_at"] is not None


def test_a_reversal_is_flagged_with_who_when_and_why_and_the_original_stays(approved_boat):
    boat_id, sam = approved_boat
    sam.post(f"/api/boats/{boat_id}/boat-value", json={"date": "2026-01-01", "memo": "Scooter", "amount_cents": 1500, "member": sam.id})
    original = journal_entry(sam, boat_id, "Scooter")
    reply = sam.post(f"/api/boats/{boat_id}/ledger/{original['source_id']}/reverse", json={"reason": "Typed in by mistake"})
    assert reply.status_code == 201, reply.text
    ledger = sam.get(f"/api/boats/{boat_id}/ledger").json()
    assert ledger["boat_value_cents"] == 0
    assert ledger["check"]["balanced"] is True
    still_there = next(e for e in ledger["journal"] if e["source_id"] == original["source_id"])
    assert still_there["reversal"]["reason"] == "Typed in by mistake"
    assert still_there["reversal"]["reversed_by"] == "Sam Skipper"
    adjustment = next(e for e in ledger["journal"] if e["adjusts"] == original["source_id"])
    assert adjustment["memo"] == "Reversal: Typed in by mistake" and adjustment["posted_by"] == "Sam Skipper"


def test_an_adjustment_needs_a_reason_and_only_happens_once(approved_boat):
    boat_id, sam = approved_boat
    sam.post(f"/api/boats/{boat_id}/boat-value", json={"date": "2026-01-01", "memo": "Scooter", "amount_cents": 1500, "member": sam.id})
    original = journal_entry(sam, boat_id, "Scooter")
    url = f"/api/boats/{boat_id}/ledger/{original['source_id']}/reverse"
    assert sam.post(url, json={"reason": "x"}).status_code == 422
    assert sam.post(url, json={"reason": "Wrong amount"}).status_code == 201
    assert sam.post(url, json={"reason": "Again"}).status_code == 409
    reversal = next(e for e in sam.get(f"/api/boats/{boat_id}/ledger").json()["journal"] if e["adjusts"] == original["source_id"])
    assert sam.post(f"/api/boats/{boat_id}/ledger/{reversal['source_id']}/reverse", json={"reason": "Undo the undo"}).status_code == 409


def test_crew_cannot_adjust_the_ledger(approved_boat, make_person):
    boat_id, sam = approved_boat
    sam.post(f"/api/boats/{boat_id}/boat-value", json={"date": "2026-01-01", "memo": "Scooter", "amount_cents": 1500, "member": sam.id})
    original = journal_entry(sam, boat_id, "Scooter")
    cass = make_person("cass@example.com", "Cass Crew")
    assert cass.post(f"/api/boats/{boat_id}/ledger/{original['source_id']}/reverse", json={"reason": "Nope"}).status_code == 403


def test_removing_a_cost_keeps_its_history_and_flags_the_removal(approved_boat):
    boat_id, sam = approved_boat
    sam.post(f"/api/boats/{boat_id}/costs", json={"date": "2026-06-01", "description": "Fuel", "amount_cents": 12000, "paid_by": sam.id})
    cost_id = sam.get(f"/api/boats/{boat_id}/costs").json()["costs"][0]["id"]
    assert sam.delete(f"/api/boats/{boat_id}/costs/{cost_id}").status_code == 200
    ledger = sam.get(f"/api/boats/{boat_id}/ledger").json()
    assert sam.get(f"/api/boats/{boat_id}/costs").json()["costs"] == []
    assert ledger["check"]["balanced"] is True
    removed = next(e for e in ledger["journal"] if e["source_id"] == cost_id)
    assert removed["reversal"]["reason"] == "Cost removed from the lists"
    assert removed["reversal"]["reversed_by"] == "Sam Skipper"


def test_the_journal_names_accounts_for_people_and_never_shows_an_internal_id(approved_boat):
    boat_id, sam = approved_boat
    sam.post(f"/api/boats/{boat_id}/boat-value", json={"date": "2026-01-01", "memo": "Scooter", "amount_cents": 1500000, "member": sam.id})
    sam.post(f"/api/boats/{boat_id}/costs", json={"date": "2026-06-01", "description": "Fuel", "category": "fuel", "amount_cents": 12000, "paid_by": sam.id})
    names = [l["account_name"] for e in sam.get(f"/api/boats/{boat_id}/ledger").json()["journal"] for l in e["lines"]]
    assert "Boat" in names and "Sam Skipper's Capital Account" in names and "Fuel" in names and "Costs allocated to owners" in names
    assert not any(sam.id in n for n in names)
    csv = sam.get(f"/api/boats/{boat_id}/ledger.csv").text
    assert sam.id not in csv and "Sam Skipper's Capital Account" in csv
