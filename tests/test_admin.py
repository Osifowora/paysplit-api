"""PRD admin: separate sign-in, password reset and profile, overview, users, salary transactions and
admin-initiated test pay-ins that run the customer split logic."""
import pytest

from app.config import get_settings
from app.db import SessionLocal
from app.models import Admin
from app.security import hash_password
from tests.conftest import signup
from tests.test_api import NGN, setup_rules, verified_user


@pytest.fixture
def admin(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "hepaid_secret_key", "hp_test_fake")
    with SessionLocal() as db:
        db.add(Admin(email="ops@example.com", password_hash=hash_password("Adm1nPassw0rd"), first_name="Ops"))
        db.commit()
    r = client.post("/v1/admin/auth/login", json={"email": "ops@example.com", "password": "Adm1nPassw0rd"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def test_admin_and_customer_tokens_never_cross(client, admin):
    customer = verified_user(client)
    assert client.get("/v1/admin/overview", headers=customer).status_code == 401
    assert client.get("/v1/dashboard", headers=admin).status_code == 401
    assert client.get("/v1/admin/overview").status_code == 401
    bad = client.post("/v1/admin/auth/login", json={"email": "ops@example.com", "password": "wrong-pass1"})
    assert bad.status_code == 401


def test_admin_profile_password_reset_and_logout(client, admin, emails):
    r = client.patch("/v1/admin/me", json={"last_name": "Team", "phone": "+2348031234567"}, headers=admin)
    assert (r.json()["first_name"], r.json()["last_name"]) == ("Ops", "Team")
    assert client.post("/v1/admin/me/password", json={"current_password": "nope", "new_password": "N3wPassw0rd"},
                       headers=admin).status_code == 400
    client.post("/v1/admin/auth/password/forgot", json={"email": "ops@example.com"})
    code = [e for e in emails if "admin password" in e["subject"]][-1]["text"].split("\n\n")[1].strip()
    r = client.post("/v1/admin/auth/password/reset", json={"token": code, "new_password": "Fresh1Passw0rd"})
    assert r.status_code == 200
    assert client.get("/v1/admin/me", headers=admin).status_code == 401  # reset signed every session out
    r = client.post("/v1/admin/auth/login", json={"email": "ops@example.com", "password": "Fresh1Passw0rd"})
    h = {"Authorization": f"Bearer {r.json()['access_token']}"}
    assert client.post("/v1/admin/auth/logout", headers=h).status_code == 200
    assert client.get("/v1/admin/me", headers=h).status_code == 401


def test_overview_users_and_eligibility(client, admin):
    signup(client, "new@example.com")
    verified_user(client, "ok@example.com")
    o = client.get("/v1/admin/overview", headers=admin).json()
    assert (o["total_users"], o["verified_users"], o["unverified_users"], o["eligible_for_test_pay_in"]) == (2, 1, 1, 1)
    users = {u["email"]: u for u in client.get("/v1/admin/users", headers=admin).json()["items"]}
    assert users["ok@example.com"]["eligible_for_pay_in"] and users["ok@example.com"]["verification_status"] == "approved"
    assert users["new@example.com"]["ineligible_reason"] == "Identity not verified"
    assert client.get("/v1/admin/users", params={"q": "ok@"}, headers=admin).json()["total"] == 1
    r = client.post("/v1/admin/pay-ins", json={"user_id": users["new@example.com"]["id"], "amount_kobo": 100},
                    headers={**admin, "Idempotency-Key": "admin-run-x"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "not_eligible"


def test_test_pay_in_runs_the_real_split_and_is_kept_separate(client, admin, hepaid):
    h = verified_user(client)
    setup_rules(client, h)
    uid = client.get("/v1/me", headers=h).json()["id"]
    review = client.get(f"/v1/admin/users/{uid}/pay-in-review", params={"amount_kobo": 600_000 * NGN},
                        headers=admin).json()
    assert [r["priority"] for r in review["active_rules"]] == [1, 2, 3, 4]
    assert review["preview"]["remainder_kobo"] == 190_000 * NGN

    key = {**admin, "Idempotency-Key": "admin-run-1"}
    run = client.post("/v1/admin/pay-ins", json={"user_id": uid, "amount_kobo": 600_000 * NGN}, headers=key).json()
    assert run["status"] == "confirmed" and run["confirmed_kobo"] == 600_000 * NGN
    split = run["split"]
    assert split["trigger"] in ("admin", "credit") and split["base_kobo"] == 600_000 * NGN
    assert split["remainder_kobo"] == 190_000 * NGN and split["status"] == "pending"  # transfers at the bank
    assert {p["rule_name"]: p["status"] for p in split["payouts"]}["Save"] == "success"
    again = client.post("/v1/admin/pay-ins", json={"user_id": uid, "amount_kobo": 600_000 * NGN}, headers=key).json()
    assert again["id"] == run["id"] and hepaid.transfer_calls == 3  # nothing sent twice

    o = client.get("/v1/admin/overview", headers=admin).json()
    assert o["total_test_pay_ins_kobo"] == 600_000 * NGN and o["total_salary_received_kobo"] == 0
    tx = client.get("/v1/admin/salary-transactions", params={"test": True}, headers=admin).json()
    assert tx["total"] == 1 and tx["items"][0]["is_test"] and tx["items"][0]["split_status"] == "pending"
    detail = client.get(f"/v1/admin/users/{uid}", headers=admin).json()
    assert detail["beneficiaries"][0]["account_number"].startswith("******")
    assert {r["name"]: r["executions"] for r in detail["rules"]}["Save"] == 1
    assert client.get("/v1/admin/runs", headers=admin).json()["items"][0]["id"] == run["id"]
    assert client.get(f"/v1/admin/executions/{split['id']}", headers=admin).json()["id"] == split["id"]


def test_test_pay_ins_refused_with_live_keys(client, admin, monkeypatch):
    monkeypatch.setattr(get_settings(), "hepaid_secret_key", "hp_live_x")
    h = verified_user(client)
    uid = client.get("/v1/me", headers=h).json()["id"]
    r = client.post("/v1/admin/pay-ins", json={"user_id": uid, "amount_kobo": 100},
                    headers={**admin, "Idempotency-Key": "admin-run-live"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "live_mode"
