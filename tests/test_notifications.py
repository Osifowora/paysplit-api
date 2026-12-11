"""The notices the Project Scope lists: insufficient funds, retrying, receipts, upcoming split,
monthly summary, new sign-in, plus verification results and split outcomes."""
from datetime import datetime, timedelta

from app.config import LAGOS_TZ
from app.db import SessionLocal
from app.models import PayCycle, User
from app.providers.hepaid import HePaidError
from app.providers.registry import payment_provider
from app.services.engine import send_scheduled_notices
from tests.test_api import NGN, credit, setup_rules, verified_user


def kinds(client, h):
    return [n["kind"] for n in client.get("/v1/notifications", headers=h).json()["items"]]


def test_insufficient_funds_retrying_and_receipts(client, hepaid, emails):
    h = verified_user(client)
    setup_rules(client, h)
    hepaid.next_transfer_error = HePaidError(503, "gateway_unavailable", "down")
    credit(client, h, 300_000 * NGN, "va-small")  # 30k + 100k + 50k fit; savings 200k doesn't
    k = kinds(client, h)
    assert "split.insufficient_funds" in k and "transfer.retrying" in k
    assert k.count("payout.receipt") == 0  # transfers still in flight, nothing settled yet
    subjects = [e["subject"] for e in emails]
    assert any("Not enough income" in s for s in subjects) and any("being retried" in s for s in subjects)


def test_receipt_email_per_settled_payout(client, hepaid, emails):
    h = verified_user(client)
    setup_rules(client, h)
    credit(client, h, 600_000 * NGN, "va-1")  # savings settles inside the request
    receipts = [e for e in emails if e["subject"].startswith("PaySplit: Receipt PSR-")]
    assert len(receipts) == 1 and "Rule: Save" in receipts[0]["text"] and "NGN 200,000.00" in receipts[0]["text"]


def test_upcoming_split_reminder_once_and_monthly_summary_once(client, hepaid, emails):
    h = verified_user(client)
    setup_rules(client, h)
    client.put("/v1/me/pay-schedule", json={"pay_day": 25, "auto_split_on_credit": True}, headers=h)
    credit(client, h, 600_000 * NGN, "va-nov")
    with SessionLocal() as db:  # pretend the cycle ran last month
        cycle = db.query(PayCycle).one()
        cycle.created_at = datetime(2026, 11, 25, 9, tzinfo=LAGOS_TZ)
        db.commit()
        dec_24 = datetime(2026, 12, 24, 10, tzinfo=LAGOS_TZ)
        assert send_scheduled_notices(db, dec_24) == 2  # reminder for the 25th + November summary
        assert send_scheduled_notices(db, dec_24 + timedelta(hours=1)) == 0  # never twice
    k = kinds(client, h)
    assert k.count("split.upcoming") == 1 and k.count("split.monthly_summary") == 1
    summary = next(e for e in emails if "November 2026 summary" in e["subject"])
    assert "Income split: NGN 600,000.00" in summary["text"] and "Saved: NGN 200,000.00" in summary["text"]


def test_new_device_sign_in_alert(client, emails):
    h = verified_user(client)
    creds = {"email": "ada@example.com", "password": "Passw0rd!"}
    client.post("/v1/auth/login", json=creds, headers={"User-Agent": "phone-app/1.0"})
    client.post("/v1/auth/login", json=creds, headers={"User-Agent": "phone-app/1.0"})  # same device again
    assert kinds(client, h).count("security.new_login") == 1


def test_verification_result_is_notified(client):
    h = verified_user(client)
    k = kinds(client, h)
    assert k.count("kyc.verified") == 2  # identity (tier 1), then liveness (tier 2)
    status = client.get("/v1/kyc/status", headers=h).json()
    assert status["verification_status"] == "approved" and status["liveness_status"] == "approved"
