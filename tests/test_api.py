from app.db import SessionLocal
from app.services import ledger
from app.providers.hepaid import HePaidError
from tests.conftest import send_webhook, signup

NGN = 100
SELFIE = "data:image/jpeg;base64," + "A" * 200


def verified_user(client, email="ada@example.com", liveness=True):
    h = signup(client, email)
    r = client.post("/v1/kyc/identity", json={"id_type": "bvn", "id_number": "22222222222"}, headers=h)
    assert r.status_code == 200, r.text
    if liveness:
        r = client.post("/v1/kyc/liveness", json={"selfie_image": SELFIE}, headers=h)
        assert r.status_code == 200, r.text
        assert r.json()["tier"] == 2
    return h


def setup_rules(client, h):
    mother = client.post("/v1/beneficiaries", json={"category": "family", "label": "Mum", "bank_code": "058",
                                                    "account_number": "0123456789"}, headers=h).json()
    brother = client.post("/v1/beneficiaries", json={"category": "family", "label": "Bro", "bank_code": "044",
                                                     "account_number": "9876543210"}, headers=h).json()
    church = client.post("/v1/beneficiaries", json={"category": "family", "label": "Church", "bank_code": "044",
                                                    "account_number": "1111111111"}, headers=h).json()
    savings = client.post("/v1/wallets", json={"category": "savings", "name": "Rainy day"}, headers=h)
    assert savings.status_code == 201, savings.text
    savings = savings.json()
    rules = [
        {"name": "Tithe", "kind": "percentage", "basis_points": 1000, "destination_type": "beneficiary",
         "beneficiary_id": church["id"], "priority": 1},
        {"name": "Mum", "kind": "fixed", "amount_kobo": 100_000 * NGN, "destination_type": "beneficiary",
         "beneficiary_id": mother["id"], "priority": 2},
        {"name": "Bro", "kind": "fixed", "amount_kobo": 50_000 * NGN, "destination_type": "beneficiary",
         "beneficiary_id": brother["id"], "priority": 3},
        {"name": "Save", "kind": "fixed", "amount_kobo": 200_000 * NGN, "destination_type": "wallet",
         "wallet_id": savings["id"], "priority": 4},
    ]
    for rule in rules:
        r = client.post("/v1/rules", json=rule, headers=h)
        assert r.status_code == 201, r.text
        assert r.json()["status"] == "draft"
        r = client.post(f"/v1/rules/{r.json()['id']}/activate", headers=h)
        assert r.status_code == 200 and r.json()["status"] == "active", r.text
    return savings


def credit(client, h, amount, ref, event_id=None):
    col = client.get("/v1/collection-account", headers=h).json()
    return send_webhook(client, "wallet.credited", {
        "transaction": {"reference": ref, "status": "Succeeded", "amount": amount, "amountPaid": amount, "fee": 0,
                        "sender": {"accountName": "ACME LTD", "accountNumber": "0001112223", "bankCode": "058"}},
        "wallet": {"reference": f"col.{col_owner(client, h)}"},
    }, event_id)


def col_owner(client, h):
    return client.get("/v1/me", headers=h).json()["id"]


def assert_books_balance():
    with SessionLocal() as db:
        assert ledger.trial_balance(db) == 0
        assert ledger.verify_balances(db) == []


def test_full_flow_split_transfer_outcomes_and_reconciliation(client, hepaid, emails):
    h = verified_user(client)
    col = client.get("/v1/collection-account", headers=h).json()
    assert col["provider_status"] == "active" and col["account_number"]
    savings = setup_rules(client, h)

    preview = client.get("/v1/rules/preview", params={"amount_kobo": 600_000 * NGN}, headers=h).json()
    assert preview["remainder_kobo"] == 190_000 * NGN

    # Salary arrives -> automatic split (on credit)
    assert credit(client, h, 600_000 * NGN, "va-salary-1").status_code == 200
    cycles = client.get("/v1/cycles", headers=h).json()
    assert cycles["total"] == 1
    cycle = client.get(f"/v1/cycles/{cycles['items'][0]['id']}", headers=h).json()
    assert cycle["trigger"] == "credit" and cycle["base_kobo"] == 600_000 * NGN
    assert cycle["remainder_kobo"] == 190_000 * NGN
    by_name = {p["rule_name"]: p for p in cycle["payouts"]}
    assert by_name["Save"]["status"] == "success"
    assert {by_name[n]["status"] for n in ("Tithe", "Mum", "Bro")} == {"pending"}
    assert hepaid.transfer_calls == 3

    # Provider callbacks: two succeed, one fails
    for name, status in (("Tithe", "Succeeded"), ("Mum", "Succeeded"), ("Bro", "Failed")):
        t = dict(hepaid.transfers[by_name[name]["reference"]], status=status,
                 failureReason="Account closed" if status == "Failed" else None)
        assert send_webhook(client, f"transfer.{status.lower()}", t).status_code == 200

    cycle = client.get(f"/v1/cycles/{cycle['id']}", headers=h).json()
    assert cycle["status"] == "partially_completed"
    bal = {a["account"]: a["balance_kobo"] for a in client.get("/v1/balances", headers=h).json()["accounts"]}
    fees = 2 * hepaid.fee  # the failed transfer's fee came back
    assert bal["collection"] == 190_000 * NGN + 50_000 * NGN - fees
    assert bal["savings"] == 200_000 * NGN
    assert bal["in_transit"] == 0
    assert_books_balance()

    # A late duplicate callback changes nothing
    t = dict(hepaid.transfers[by_name["Mum"]["reference"]], status="Succeeded")
    send_webhook(client, "transfer.succeeded", t)
    bal2 = {a["account"]: a["balance_kobo"] for a in client.get("/v1/balances", headers=h).json()["accounts"]}
    assert bal2 == bal

    # Receipts, statements, history, notifications
    receipt = client.get(f"/v1/payouts/{by_name['Mum']['id']}/receipt", headers=h).json()
    assert receipt["status"] == "success" and receipt["amount_kobo"] == 100_000 * NGN
    st = client.get("/v1/statements", headers=h).json()
    assert st["closing_balance_kobo"] == bal["collection"]
    assert client.get("/v1/statements", params={"format": "csv"}, headers=h).text.startswith("date,")
    st_sav = client.get("/v1/statements", params={"account": savings["id"]}, headers=h).json()
    assert st_sav["closing_balance_kobo"] == 200_000 * NGN
    tx = client.get("/v1/transactions", params={"kind": "pay_in"}, headers=h).json()
    assert tx["total"] == 1 and tx["items"][0]["amount_kobo"] == 600_000 * NGN
    kinds = {n["kind"] for n in client.get("/v1/notifications", headers=h).json()["items"]}
    assert {"payin.received", "transfer.failed", "split.finished_with_issues", "kyc.verified"} <= kinds
    assert any("transfer failed" in e["subject"].lower() for e in emails)


def test_webhooks_are_idempotent_and_never_double_split(client, hepaid):
    h = verified_user(client)
    setup_rules(client, h)
    assert credit(client, h, 600_000 * NGN, "va-1", event_id="evt-1").status_code == 200
    # same event redelivered, and same transaction under a new event id
    assert credit(client, h, 600_000 * NGN, "va-1", event_id="evt-1").json().get("duplicate") is True
    assert credit(client, h, 600_000 * NGN, "va-1", event_id="evt-2").status_code == 200
    assert client.get("/v1/pay-ins", headers=h).json()["total"] == 1
    assert client.get("/v1/cycles", headers=h).json()["total"] == 1
    assert hepaid.transfer_calls == 3

    # A second confirmed salary is split on its own; the first is never split again
    credit(client, h, 100_000 * NGN, "va-2")
    cycles = client.get("/v1/cycles", headers=h).json()
    assert cycles["total"] == 2 and cycles["items"][0]["base_kobo"] == 100_000 * NGN
    r = client.post("/v1/cycles/run", headers={**h, "Idempotency-Key": "manual-0000"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "nothing_to_split"

    # With automatic splitting off, Run Now splits it, idempotently on its key
    client.put("/v1/me/pay-schedule", json={"auto_split_on_credit": False}, headers=h)
    credit(client, h, 100_000 * NGN, "va-3")
    assert client.get("/v1/cycles", headers=h).json()["total"] == 2
    review = client.get("/v1/cycles/preview", headers=h).json()
    assert review["source"] == "unsplit_income" and review["base_kobo"] == 100_000 * NGN
    r1 = client.post("/v1/cycles/run", headers={**h, "Idempotency-Key": "manual-0001"})
    r2 = client.post("/v1/cycles/run", headers={**h, "Idempotency-Key": "manual-0001"})
    assert r1.status_code == 200 and r1.json()["id"] == r2.json()["id"]
    assert r1.json()["base_kobo"] == 100_000 * NGN and r1.json()["trigger"] == "manual"
    assert [(p["rule_name"], p["status"]) for p in r1.json()["payouts"]] == [
        (line["rule_name"], "pending" if line["status"] == "allocated" else "skipped") for line in review["lines"]]
    # nothing left to split
    r3 = client.post("/v1/cycles/run", headers={**h, "Idempotency-Key": "manual-0002"})
    assert r3.status_code == 409 and r3.json()["error"]["code"] == "nothing_to_split"
    assert_books_balance()


def test_retryable_error_marks_payout_retrying_then_cron_resends_same_reference(client, hepaid):
    h = verified_user(client)
    setup_rules(client, h)
    hepaid.next_transfer_error = HePaidError(503, "gateway_unavailable", "down")
    credit(client, h, 600_000 * NGN, "va-1")
    payouts = client.get("/v1/payouts", params={"status": "retrying"}, headers=h).json()["items"]
    assert len(payouts) == 1
    # cron retries it (age check bypassed by back-dating)
    with SessionLocal() as db:
        from app.models import Payout
        p = db.get(Payout, payouts[0]["id"])
        from datetime import timedelta
        p.updated_at = p.updated_at - timedelta(minutes=5)
        db.commit()
    r = client.post("/v1/internal/cron", headers={"X-Cron-Secret": "cron-test"})
    assert r.status_code == 200 and r.json()["payouts_retried"] == 1
    assert client.get("/v1/payouts", params={"status": "retrying"}, headers=h).json()["total"] == 0
    assert len(hepaid.transfers) == 3  # one transfer per beneficiary, never two
    assert_books_balance()


def test_definite_provider_error_fails_payout_and_returns_money(client, hepaid):
    h = verified_user(client)
    setup_rules(client, h)
    hepaid.next_transfer_error = HePaidError(422, "insufficient_balance", "not enough")
    credit(client, h, 600_000 * NGN, "va-1")
    failed = client.get("/v1/payouts", params={"status": "failed"}, headers=h).json()
    assert failed["total"] == 1
    assert_books_balance()


def test_unverified_user_cannot_disburse_and_tier1_has_limits(client, hepaid):
    h = signup(client)
    assert client.post("/v1/collection-account", headers=h).json()["error"]["code"] == "kyc_required"
    assert client.post("/v1/cycles/run", headers={**h, "Idempotency-Key": "manual-0001"}).status_code == 403
    w = client.post("/v1/wallets", json={"category": "savings", "name": "x"}, headers=h)  # configuration is allowed before KYC...
    assert w.status_code == 201 and w.json()["provider_status"] == "pending"
    assert client.post(f"/v1/wallets/{w.json()['id']}/retry-provisioning", headers=h).status_code == 403
    client.post("/v1/kyc/identity", json={"id_type": "bvn", "id_number": "22222222222"}, headers=h)
    assert client.get(f"/v1/wallets/{w.json()['id']}", headers=h).json()["provider_status"] == "active"  # ...opens later

    h1 = verified_user(client, "tier1@example.com", liveness=False)
    setup_rules(client, h1)
    credit(client, h1, 600_000 * NGN, "va-t1")
    payouts = client.get("/v1/payouts", headers=h1).json()["items"]
    reasons = {p["rule_name"]: p["failure_reason"] for p in payouts if p["status"] == "skipped"}
    # Tier 1 limit is NGN 100,000/day of beneficiary payouts: Tithe (60k) fits, Mum (100k) doesn't, Bro (50k) doesn't
    assert reasons == {"Mum": "tier_limit", "Bro": "tier_limit"}
    assert_books_balance()


def test_authorization_and_sessions(client):
    a = verified_user(client, "a@example.com")
    b = signup(client, "b@example.com")
    ben = client.post("/v1/beneficiaries", json={"category": "family", "label": "Mum", "bank_code": "058", "account_number": "0123456789"},
                      headers=a).json()
    assert client.get(f"/v1/beneficiaries/{ben['id']}", headers=b).status_code == 404
    assert client.delete(f"/v1/beneficiaries/{ben['id']}", headers=b).status_code == 404
    assert client.get("/v1/beneficiaries").status_code == 401
    assert client.get("/v1/me", headers={"Authorization": "Bearer nonsense"}).status_code == 401

    assert client.post("/v1/auth/logout", headers=b).status_code == 200
    assert client.get("/v1/me", headers=b).status_code == 401


def test_password_reset_flow(client, emails):
    signup(client)
    assert client.post("/v1/auth/password/forgot", json={"email": "ada@example.com"}).status_code == 202
    assert client.post("/v1/auth/password/forgot", json={"email": "nobody@example.com"}).status_code == 202
    token = [e for e in emails if "Reset" in e["subject"]][0]["text"].split("\n\n")[2].strip()
    r = client.post("/v1/auth/password/reset", json={"token": token, "new_password": "N3wPassword"})
    assert r.status_code == 200
    assert client.post("/v1/auth/password/reset", json={"token": token, "new_password": "N3wPassword"}).status_code == 400
    assert client.post("/v1/auth/login", json={"email": "ada@example.com", "password": "N3wPassword"}).status_code == 200
    assert client.post("/v1/auth/login", json={"email": "ada@example.com", "password": "Passw0rd!"}).status_code == 401


def test_refresh_rotates(client):
    r = client.post("/v1/auth/signup", json={"email": "r@example.com", "password": "Passw0rd!",
                                             "confirm_password": "Passw0rd!", "first_name": "R", "last_name": "R"})
    old = r.json()["refresh_token"]
    r2 = client.post("/v1/auth/refresh", json={"refresh_token": old})
    assert r2.status_code == 200
    assert client.post("/v1/auth/refresh", json={"refresh_token": old}).status_code == 401


def test_polling_fallback_records_income_once_when_webhooks_are_off(client, hepaid, monkeypatch):
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "hepaid_webhook_secret", "")
    h = verified_user(client)
    setup_rules(client, h)
    uid = col_owner(client, h)
    hepaid.wallets[f"col.{uid}"]["entries"] = [
        {"id": "e1", "type": "TopUp", "amount": 600_000 * NGN, "fee": 0, "reference": "va-poll-1",
         "sender": {"accountName": "ACME LTD"}},
        {"id": "e2", "type": "Withdrawal", "amount": -5_000, "fee": 0, "reference": "x"},
        {"id": "e3", "type": "Credit", "amount": 25_000 * NGN, "fee": 0, "reference": "employer-bonus-1"},
        {"id": "e4", "type": "Credit", "amount": 5_000, "fee": 0, "reference": "ps.own-movement"},
    ]
    r = client.post("/v1/collection-account/sync", headers=h)
    assert r.status_code == 200 and len(r.json()) == 2  # top-up + wallet credit; own reference ignored
    assert client.get("/v1/cycles", headers=h).json()["total"] == 1  # auto split ran
    assert client.post("/v1/collection-account/sync", headers=h).json() == []  # not recorded twice
    cron = client.post("/v1/internal/cron", headers={"X-Cron-Secret": "cron-test"}).json()
    assert cron["credits_found"] == 0
    assert client.get("/v1/pay-ins", headers=h).json()["total"] == 2
    assert_books_balance()


def test_bad_webhook_signature_rejected(client):
    r = client.post("/v1/webhooks/hepaid", content=b'{"id":"x","type":"ping"}',
                    headers={"HePaid-Signature": "t=1,v1=abc"})
    assert r.status_code == 401


def test_rules_cannot_exceed_income(client):
    h = verified_user(client)
    ben = client.post("/v1/beneficiaries", json={"category": "family", "label": "Mum", "bank_code": "058", "account_number": "0123456789"},
                      headers=h).json()
    client.put("/v1/me/pay-schedule", json={"expected_income_kobo": 100_000, "auto_split_on_credit": True}, headers=h)
    r = client.post("/v1/rules", json={"name": "Too much", "kind": "fixed", "amount_kobo": 200_000, "priority": 1,
                                       "destination_type": "beneficiary", "beneficiary_id": ben["id"]}, headers=h)
    assert r.status_code == 201  # a draft can be saved...
    r = client.post(f"/v1/rules/{r.json()['id']}/activate", headers=h)
    assert r.status_code == 422 and r.json()["error"]["code"] == "rules_exceed_income"  # ...but not activated
    for bad in ({"kind": "percentage", "basis_points": 20_000, "priority": 1},
                {"kind": "fixed", "amount_kobo": 100, "priority": 11}):
        r = client.post("/v1/rules", json={"name": "Bad", "destination_type": "beneficiary",
                                           "beneficiary_id": ben["id"], **bad}, headers=h)
        assert r.status_code == 422


def test_root_redirects_to_docs(client):
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 307 and r.headers["location"] == "/docs"
