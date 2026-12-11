"""PRD records and settings: transaction types and details, PDF statements and receipts, notification
preferences."""
from tests.test_api import NGN, credit, setup_rules, verified_user


def test_transaction_types_details_and_filters(client, hepaid):
    h = verified_user(client)
    savings = setup_rules(client, h)
    credit(client, h, 600_000 * NGN, "va-1")
    salary = client.get("/v1/transactions", params={"type": "salary_received"}, headers=h).json()["items"][0]
    assert (salary["source"], salary["destination"], salary["category"]) == ("ACME LTD", "Salary account", "salary")
    assert salary["provider_reference"] == "va-1"
    to_wallet = client.get("/v1/transactions", params={"type": "wallet_allocation"}, headers=h).json()["items"]
    assert to_wallet and all(t["destination"] == "Wallet: Rainy day" and t["rule_name"] == "Save" for t in to_wallet)
    transfers = client.get("/v1/transactions", params={"type": "beneficiary_transfer"}, headers=h).json()["items"]
    assert transfers and all(t["status"] == "pending" and not t["receipt_available"] for t in transfers)
    detail = client.get(f"/v1/transactions/{transfers[0]['id']}", headers=h).json()
    assert detail["destination"].endswith(")") and detail["fee_kobo"] >= 0 and detail["rule_id"]
    assert client.get("/v1/transactions", params={"type": "nope"}, headers=h).status_code == 422
    client.post(f"/v1/wallets/{savings['id']}/move-to-salary", json={"amount_kobo": 1_000 * NGN},
                headers={**h, "Idempotency-Key": "move-rec-1"})
    move = client.get("/v1/transactions", params={"type": "wallet_to_salary"}, headers=h).json()["items"][0]
    assert (move["source"], move["destination"]) == ("Rainy day", "Salary account")


def test_pdf_statement_and_receipt(client, hepaid):
    h = verified_user(client)
    setup_rules(client, h)
    credit(client, h, 600_000 * NGN, "va-1")
    r = client.get("/v1/statements", params={"format": "pdf"}, headers=h)
    assert r.status_code == 200 and r.headers["content-type"] == "application/pdf" and r.content[:5] == b"%PDF-"
    save = next(p for p in client.get("/v1/payouts", headers=h).json()["items"] if p["rule_name"] == "Save")
    r = client.get(f"/v1/payouts/{save['id']}/receipt", params={"format": "pdf"}, headers=h)
    assert r.status_code == 200 and r.content[:5] == b"%PDF-" and "PSR-" in r.headers["content-disposition"]


def test_notification_preferences_silence_optional_email_only(client, hepaid, emails):
    h = verified_user(client)
    prefs = client.get("/v1/me/notification-preferences", headers=h).json()
    assert {t["key"] for t in prefs["optional"]} >= {"salary_received", "receipts", "monthly_summary"}
    assert all(t["email"] for t in prefs["optional"]) and prefs["channels"]["sms"] == "not available yet"
    r = client.put("/v1/me/notification-preferences", json={"email": {"transfer_failed": False}}, headers=h)
    assert r.status_code == 422  # failed-transfer alerts are mandatory
    r = client.put("/v1/me/notification-preferences", json={"email": {"salary_received": False, "receipts": False}},
                   headers=h)
    assert {t["key"]: t["email"] for t in r.json()["optional"]}["receipts"] is False
    setup_rules(client, h)
    emails.clear()
    credit(client, h, 600_000 * NGN, "va-1")
    subjects = [e["subject"] for e in emails]
    assert not any("Income received" in s or "Receipt" in s for s in subjects)
    kinds = {n["kind"] for n in client.get("/v1/notifications", headers=h).json()["items"]}
    assert {"payin.received", "payout.receipt"} <= kinds  # still recorded in the app
