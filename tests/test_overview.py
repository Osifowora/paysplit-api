"""Dashboard, data export, history filters and ledger-derived balances."""
import json

from app.db import SessionLocal
from app.models import LedgerAccount
from tests.test_api import NGN, credit, setup_rules, verified_user


def test_dashboard_shows_balances_next_split_and_activity(client, hepaid):
    h = verified_user(client)
    setup_rules(client, h)
    client.put("/v1/me/pay-schedule", json={"pay_day": 25, "auto_split_on_credit": True}, headers=h)
    credit(client, h, 600_000 * NGN, "va-1")
    d = client.get("/v1/dashboard", headers=h).json()
    assert d["verification"]["verification_status"] == "approved" and d["verification"]["tier"] == 2
    assert d["verification"]["used_today_kobo"] == 210_000 * NGN  # tithe + mum + bro reserved today
    assert d["collection_account"]["account_number"]
    ns = d["next_split"]
    assert ns["automatic"] and ns["expected_salary_date"].endswith("-25") and ns["salary_status"] == "received"
    assert ns["unsplit_income_kobo"] == 0 and ns["run_now_available"] is False
    assert d["next_split"]["active_rules"] == 4 and d["last_cycle"]["base_kobo"] == 600_000 * NGN
    assert len(d["recent_activity"]) == 5 and d["unread_notifications"] > 0
    by = {a["account"]: a["balance_kobo"] for a in d["balances"]["accounts"]}
    assert by["collection"] == 190_000 * NGN - 3 * 1075 and by["savings"] == 200_000 * NGN


def test_history_filters(client, hepaid):
    h = verified_user(client)
    setup_rules(client, h)
    credit(client, h, 600_000 * NGN, "va-1")
    tx = lambda **p: client.get("/v1/transactions", params=p, headers=h).json()  # noqa: E731
    assert tx(status="pending")["total"] == 6  # 3 bank transfers in flight: a reservation and a fee each
    assert all(t["status"] == "pending" for t in tx(status="pending")["items"])
    assert tx(kind="pay_in")["items"][0]["amount_kobo"] == 600_000 * NGN
    savings = next(w for w in client.get("/v1/wallets", headers=h).json())
    assert tx(account=savings["id"])["total"] == 1
    assert tx(q="Tithe")["total"] >= 1 and tx(q="no-such-thing")["total"] == 0
    assert client.get("/v1/transactions", params={"account": "nope"}, headers=h).status_code == 404
    assert client.get("/v1/payouts", params={"destination_type": "wallet"}, headers=h).json()["total"] == 1


def test_data_export_has_everything_and_nothing_secret(client, hepaid):
    h = verified_user(client)
    setup_rules(client, h)
    credit(client, h, 600_000 * NGN, "va-1")
    r = client.get("/v1/me/export", headers=h)
    assert r.status_code == 200 and "attachment" in r.headers["content-disposition"]
    data = r.json()
    for key in ("profile", "verification", "sessions", "beneficiaries", "split_rules", "pay_ins", "payouts",
                "ledger_transactions", "notifications", "audit_log"):
        assert data[key], key
    raw = json.dumps(data)
    assert "22222222222" not in raw and "password" not in raw.lower() and "refresh_token" not in raw
    actions = [a["action"] for a in client.get("/v1/me/audit-log", headers=h).json()["items"]]
    assert "privacy.data_exported" in actions


def test_balances_have_no_stored_column_and_are_derived_from_lines():
    assert not hasattr(LedgerAccount, "balance_kobo")


def test_dashboard_month_summary_separates_income_from_allocations(client, hepaid):
    h = verified_user(client)
    savings = setup_rules(client, h)
    credit(client, h, 600_000 * NGN, "va-1")
    d = client.get("/v1/dashboard", headers=h).json()
    m = d["this_month"]
    assert m["salary_received_kobo"] == 600_000 * NGN
    assert m["to_wallets_kobo"] == 200_000 * NGN and m["to_beneficiaries_kobo"] == 0  # transfers still pending
    assert m["pending_kobo"] == 210_000 * NGN and m["allocated_kobo"] == 200_000 * NGN
    assert d["total_wallet_balance_kobo"] == 200_000 * NGN and d["wallets"][0]["id"] == savings["id"]
    client.post(f"/v1/wallets/{savings['id']}/move-to-salary", json={"amount_kobo": 10_000 * NGN},
                headers={**h, "Idempotency-Key": "move-dash"})
    d2 = client.get("/v1/dashboard", headers=h).json()
    assert d2["this_month"]["salary_received_kobo"] == 600_000 * NGN  # an internal move is not new income
    assert d2["salary_remaining_kobo"] == d["salary_remaining_kobo"] + 10_000 * NGN
