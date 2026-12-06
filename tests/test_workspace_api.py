"""The boat's workspace over the API: who may change what, and what the records say back."""
import io
from datetime import date, timedelta

from fastapi.testclient import TestClient
from PIL import Image


def jpeg(width=40, height=30):
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), (10, 120, 200)).save(buffer, "JPEG")
    return buffer.getvalue()


def test_an_owner_records_inventory_and_a_manual_link_and_a_crew_or_stranger_only_reads(approved_boat, make_person):
    boat_id, owner = approved_boat
    stranger = make_person("stranger@example.com", "Stranger")
    made = owner.post(f"/api/boats/{boat_id}/inventory", json={"name": "Autopilot", "category": "Electronics", "location": "Helm"})
    assert made.status_code == 201, made.text
    item_id = made.json()["id"]
    link = owner.post(f"/api/boats/{boat_id}/inventory/{item_id}/links", json={"label": "Manual", "url": "https://example.com/manual.pdf"})
    assert link.status_code == 201, link.text
    listed = owner.get(f"/api/boats/{boat_id}/inventory").json()
    assert listed[0]["name"] == "Autopilot" and listed[0]["links"][0]["url"] == "https://example.com/manual.pdf"
    assert stranger.post(f"/api/boats/{boat_id}/inventory", json={"name": "x"}).status_code == 403
    assert stranger.get(f"/api/boats/{boat_id}/inventory").status_code == 403


def test_a_link_must_be_a_web_address(approved_boat):
    boat_id, owner = approved_boat
    item_id = owner.post(f"/api/boats/{boat_id}/inventory", json={"name": "Flare kit"}).json()["id"]
    for bad in ["javascript:alert(1)", "file:///etc/passwd", "ftp://example.com/x", "https://has space.example"]:
        reply = owner.post(f"/api/boats/{boat_id}/inventory/{item_id}/links", json={"label": "x", "url": bad})
        assert reply.status_code == 409, bad


def test_a_checklist_run_is_a_copy_of_its_template(approved_boat):
    boat_id, owner = approved_boat
    template = owner.post(f"/api/boats/{boat_id}/checklists/templates", json={"name": "Pre-departure", "items": ["Fuel", "Bilge", "Radio"]}).json()["id"]
    run_id = owner.post(f"/api/boats/{boat_id}/checklists/runs", json={"template_id": template}).json()["id"]
    assert owner.put(f"/api/boats/{boat_id}/checklists/runs/{run_id}/items/0", json={"checked": True}).status_code == 200
    lists = owner.get(f"/api/boats/{boat_id}/checklists").json()
    run = lists["runs"][0]
    assert run["name"] == "Pre-departure" and [i["text"] for i in run["items"]] == ["Fuel", "Bilge", "Radio"]
    assert run["items"][0]["checked_at"] is not None and run["items"][1]["checked_at"] is None
    assert lists["templates"][0]["items"] == ["Fuel", "Bilge", "Radio"]


def test_maintenance_shows_what_is_overdue_by_engine_hours_and_by_date(approved_boat):
    boat_id, owner = approved_boat
    today = date.today()
    owner.post(f"/api/boats/{boat_id}/maintenance/hours", json={"date": today.isoformat(), "hours": 480})
    owner.post(f"/api/boats/{boat_id}/maintenance/schedules", json={"description": "Oil", "every_hours": 100})
    owner.post(f"/api/boats/{boat_id}/maintenance/schedules", json={"description": "Survey", "every_days": 365})
    record = owner.get(f"/api/boats/{boat_id}/maintenance").json()
    assert record["current_hours"] == 480
    oil = next(s for s in record["schedules"] if s["description"] == "Oil")
    assert oil["due"]["status"] == "ok" and oil["due"]["next_hours"] == 580
    owner.post(f"/api/boats/{boat_id}/maintenance/hours", json={"date": today.isoformat(), "hours": 575})
    assert next(s for s in owner.get(f"/api/boats/{boat_id}/maintenance").json()["schedules"] if s["description"] == "Oil")["due"]["status"] == "due_soon"


def test_completing_a_schedule_moves_its_due_point_and_logs_the_entry(approved_boat):
    boat_id, owner = approved_boat
    owner.post(f"/api/boats/{boat_id}/maintenance/hours", json={"date": date.today().isoformat(), "hours": 600})
    sid = owner.post(f"/api/boats/{boat_id}/maintenance/schedules", json={"description": "Impeller", "every_hours": 200}).json()["id"]
    owner.post(f"/api/boats/{boat_id}/maintenance/schedules/{sid}/done",
               json={"date": date.today().isoformat(), "engine_hours": 650, "cost_cents": 4500})
    record = owner.get(f"/api/boats/{boat_id}/maintenance").json()
    schedule = next(s for s in record["schedules"] if s["id"] == sid)
    assert schedule["due"]["next_hours"] == 850 and schedule["due"]["status"] == "ok"
    entry = next(e for e in record["entries"] if e["description"] == "Impeller")
    assert entry["cost_cents"] == 4500 and entry["engine_hours"] == 650


def test_a_cost_must_be_paid_by_someone_who_belongs_to_the_boat(approved_boat, make_person, admin):
    boat_id, owner = approved_boat
    stranger = make_person("ghost@example.com", "Ghost")
    refused = owner.post(f"/api/boats/{boat_id}/costs", json={"date": "2026-06-01", "description": "Fuel", "amount_cents": 12000, "paid_by": stranger.id})
    assert refused.status_code == 409
    accepted = owner.post(f"/api/boats/{boat_id}/costs", json={"date": "2026-06-01", "description": "Fuel", "amount_cents": 12000, "paid_by": owner.id})
    assert accepted.status_code == 201
    costs = owner.get(f"/api/boats/{boat_id}/costs").json()
    assert costs["costs"][0]["paid_by_name"] == "Sam Skipper"
    assert owner.get(f"/api/boats/{boat_id}/costs").status_code == 200
    assert stranger.get(f"/api/boats/{boat_id}/costs").status_code == 403


def test_the_gallery_is_public_and_only_owners_change_it(app, approved_boat, make_person):
    boat_id, owner = approved_boat
    visitor = make_person("visitor@example.com", "Visitor")
    anonymous = TestClient(app)                                                   # not signed in at all
    uploaded = owner.post(f"/api/boats/{boat_id}/gallery?caption=Sunset", content=jpeg(), headers={"content-type": "image/jpeg"})
    assert uploaded.status_code == 201, uploaded.text
    photo_id = uploaded.json()["id"]
    listed = anonymous.get(f"/api/boats/{boat_id}/gallery").json()
    assert listed[0]["caption"] == "Sunset"
    image = anonymous.get(f"/api/boats/{boat_id}/gallery/{photo_id}")
    assert image.status_code == 200 and image.headers["content-type"] == "image/jpeg"
    assert visitor.post(f"/api/boats/{boat_id}/gallery", content=jpeg(), headers={"content-type": "image/jpeg"}).status_code == 403
    assert visitor.delete(f"/api/boats/{boat_id}/gallery/{photo_id}").status_code == 403
    assert owner.delete(f"/api/boats/{boat_id}/gallery/{photo_id}").status_code == 200
    assert visitor.get(f"/api/boats/{boat_id}/gallery").json() == []


def test_something_that_is_not_a_picture_is_not_kept_in_the_gallery(approved_boat):
    boat_id, owner = approved_boat
    refused = owner.post(f"/api/boats/{boat_id}/gallery", content=b"not a picture at all", headers={"content-type": "image/jpeg"})
    assert refused.status_code == 422
    assert owner.get(f"/api/boats/{boat_id}/gallery").json() == []


def test_an_hours_schedule_cannot_be_marked_done_without_the_hours(approved_boat):
    boat_id, owner = approved_boat
    owner.post(f"/api/boats/{boat_id}/maintenance/hours", json={"date": date.today().isoformat(), "hours": 600})
    sid = owner.post(f"/api/boats/{boat_id}/maintenance/schedules", json={"description": "Impeller", "every_hours": 200}).json()["id"]
    refused = owner.post(f"/api/boats/{boat_id}/maintenance/schedules/{sid}/done", json={"date": date.today().isoformat(), "engine_hours": None, "cost_cents": None})
    assert refused.status_code == 409
