"""PRD rules: drafts before verification, one rule per destination, pause/resume, execution history,
and the expected salary date never starting a split."""
from datetime import datetime

from app.config import LAGOS_TZ
from app.db import SessionLocal
from app.providers.registry import payment_provider
from app.services.engine import next_pay_date, run_scheduled
from tests.conftest import signup
from tests.test_api import NGN, credit, setup_rules, verified_user


def _ben(client, h, n="0123456789"):
    r = client.post("/v1/beneficiaries", json={"category": "family", "label": "Mum", "bank_code": "058", "account_number": n}, headers=h)
    assert r.status_code == 201, r.text
    return r.json()


def _rule(ben_id, **kw):
    return {"name": "Mum", "kind": "fixed", "amount_kobo": 10_000 * NGN, "priority": 1,
            "destination_type": "beneficiary", "beneficiary_id": ben_id, **kw}


def test_unverified_user_can_save_drafts_but_not_activate(client):
    h = signup(client, "new@example.com")
    ben = _ben(client, h)
    r = client.post("/v1/rules", json=_rule(ben["id"]), headers=h)
    assert r.status_code == 201 and r.json()["status"] == "draft"
    assert r.json()["can_execute"] is False and "activate" in r.json()["blocked_reason"]
    r = client.post(f"/v1/rules/{r.json()['id']}/activate", headers=h)
    assert r.status_code == 403 and r.json()["error"]["code"] == "kyc_required"


def test_one_rule_per_destination_points_to_the_existing_rule(client):
    h = verified_user(client)
    ben = _ben(client, h)
    first = client.post("/v1/rules", json=_rule(ben["id"]), headers=h).json()
    r = client.post("/v1/rules", json=_rule(ben["id"], name="Again"), headers=h)
    assert r.status_code == 409 and r.json()["error"]["code"] == "destination_has_rule"
    assert r.json()["error"]["details"]["rule_id"] == first["id"]
    # reconfiguring the existing rule is fine; deleting it frees the destination
    assert client.put(f"/v1/rules/{first['id']}", json=_rule(ben["id"], amount_kobo=5_000 * NGN),
                      headers=h).status_code == 200
    assert client.delete(f"/v1/rules/{first['id']}", headers=h).status_code == 204
    assert client.post("/v1/rules", json=_rule(ben["id"]), headers=h).status_code == 201


def test_pause_resume_filters_and_execution_history(client, hepaid):
    h = verified_user(client)
    setup_rules(client, h)
    rules = client.get("/v1/rules", headers=h).json()
    assert [r["priority"] for r in rules] == [1, 2, 3, 4] and all(r["can_execute"] for r in rules)
    mum = next(r for r in rules if r["name"] == "Mum")
    assert client.post(f"/v1/rules/{mum['id']}/pause", headers=h).json()["status"] == "paused"
    assert [r["name"] for r in client.get("/v1/rules", params={"status": "paused"}, headers=h).json()] == ["Mum"]

    credit(client, h, 600_000 * NGN, "va-1")
    cycle = client.get("/v1/cycles", headers=h).json()["items"][0]
    detail = client.get(f"/v1/cycles/{cycle['id']}", headers=h).json()
    assert "Mum" not in {p["rule_name"] for p in detail["payouts"]}  # paused rules don't run
    save = next(p for p in detail["payouts"] if p["rule_name"] == "Save")
    assert save["allocated_kobo"] == save["requested_kobo"] == 200_000 * NGN and cycle["to_wallets_kobo"] == save["amount_kobo"]

    assert client.post(f"/v1/rules/{mum['id']}/resume", headers=h).json()["status"] == "active"
    tithe = next(r for r in rules if r["name"] == "Tithe")
    history = client.get(f"/v1/rules/{tithe['id']}", headers=h).json()["executions"]
    assert len(history) == 1 and history[0]["cycle_id"] == cycle["id"]


def test_skipped_rule_records_requested_and_available_and_split_is_partial(client, hepaid):
    h = verified_user(client)
    setup_rules(client, h)
    credit(client, h, 200_000 * NGN, "va-small")  # tithe 20k, mum 100k, bro 50k, then save 200k won't fit
    cycle = client.get("/v1/cycles", headers=h).json()["items"][0]
    detail = client.get(f"/v1/cycles/{cycle['id']}", headers=h).json()
    save = next(p for p in detail["payouts"] if p["rule_name"] == "Save")
    assert (save["status"], save["failure_reason"]) == ("skipped", "insufficient_funds")
    assert save["requested_kobo"] == 200_000 * NGN and save["available_kobo"] == 30_000 * NGN
    assert save["allocated_kobo"] == 0 and cycle["status"] == "pending"  # transfers still at the bank
    for p in detail["payouts"]:
        if p["status"] == "pending":
            from tests.conftest import send_webhook
            send_webhook(client, "transfer.succeeded", dict(hepaid.transfers[p["reference"]], status="Succeeded"))
    assert client.get(f"/v1/cycles/{cycle['id']}", headers=h).json()["status"] == "partially_completed"


def test_expected_salary_date_never_starts_a_split(client, hepaid):
    h = verified_user(client)
    setup_rules(client, h)
    client.put("/v1/me/pay-schedule", json={"expected_salary_day": 31, "auto_split_on_credit": False}, headers=h)
    credit(client, h, 600_000 * NGN, "va-1")  # income arrives, auto split off
    with SessionLocal() as db:
        run_scheduled(db, payment_provider(), datetime(2027, 1, 31, 12, tzinfo=LAGOS_TZ))  # expected day arrives
    assert client.get("/v1/cycles", headers=h).json()["total"] == 0  # still waits for the user
    d = client.get("/v1/dashboard", headers=h).json()["next_split"]
    assert d["run_now_available"] and d["unsplit_income_kobo"] == 600_000 * NGN


def test_expected_day_falls_back_to_the_last_day_of_short_months():
    feb = datetime(2027, 2, 10, tzinfo=LAGOS_TZ)
    assert next_pay_date(31, feb).date().isoformat() == "2027-02-28"
    assert next_pay_date(31, datetime(2027, 3, 1, tzinfo=LAGOS_TZ)).date().isoformat() == "2027-03-31"
    assert next_pay_date(30, datetime(2027, 4, 30, 9, tzinfo=LAGOS_TZ)).date().isoformat() == "2027-04-30"
    assert next_pay_date(31, datetime(2027, 4, 30, 9, tzinfo=LAGOS_TZ)).date().isoformat() == "2027-04-30"
