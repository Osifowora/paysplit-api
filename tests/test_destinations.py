"""PRD wallets and beneficiaries: categories, targets, masked numbers, linked rules, details and
Move to Salary Account."""
from tests.conftest import signup
from tests.test_api import NGN, assert_books_balance, credit, setup_rules, verified_user


def test_wallet_categories_targets_and_linked_rule(client, hepaid):
    h = verified_user(client)
    assert client.post("/v1/wallets", json={"name": "No category"}, headers=h).status_code == 422
    assert client.post("/v1/wallets", json={"name": "W", "category": "yacht"}, headers=h).status_code == 422
    savings = setup_rules(client, h)
    credit(client, h, 600_000 * NGN, "va-1")
    w = client.get(f"/v1/wallets/{savings['id']}", headers=h).json()
    assert w["category"] == "savings" and w["balance_kobo"] == 200_000 * NGN
    assert w["rule"]["name"] == "Save" and w["rule"]["status"] == "active"
    assert w["total_allocated_kobo"] == 200_000 * NGN and w["total_moved_to_salary_kobo"] == 0
    assert w["recent_activity"][0]["kind"] == "payout_settled"
    r = client.patch(f"/v1/wallets/{savings['id']}", json={"target_kobo": 400_000 * NGN, "description": "Rainy days"},
                     headers=h).json()
    assert r["target_progress_percent"] == 50.0 and r["description"] == "Rainy days"
    r = client.patch(f"/v1/wallets/{savings['id']}", json={"target_kobo": None}, headers=h).json()
    assert r["target_kobo"] is None and r["target_progress_percent"] is None
    # a wallet with money in it can't be deleted
    assert client.delete(f"/v1/wallets/{savings['id']}", headers=h).json()["error"]["code"] in (
        "wallet_not_empty", "wallet_in_use")


def test_move_to_salary_account(client, hepaid):
    h = verified_user(client)
    savings = setup_rules(client, h)
    credit(client, h, 600_000 * NGN, "va-1")
    wid = savings["id"]
    quote = client.get(f"/v1/wallets/{wid}/move-to-salary", params={"amount_kobo": 300_000 * NGN}, headers=h).json()
    assert quote["allowed"] is False and quote["available_kobo"] == 200_000 * NGN
    r = client.post(f"/v1/wallets/{wid}/move-to-salary", json={"amount_kobo": 300_000 * NGN},
                    headers={**h, "Idempotency-Key": "move-too-much"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "move_not_allowed"

    before = {a["account"]: a["balance_kobo"] for a in client.get("/v1/balances", headers=h).json()["accounts"]}
    key = {**h, "Idempotency-Key": "move-0001"}
    m1 = client.post(f"/v1/wallets/{wid}/move-to-salary", json={"amount_kobo": 50_000 * NGN}, headers=key).json()
    m2 = client.post(f"/v1/wallets/{wid}/move-to-salary", json={"amount_kobo": 50_000 * NGN}, headers=key).json()
    assert m1["status"] == "success" and m1["id"] == m2["id"] and m1["fee_kobo"] == 0
    after = {a["account"]: a["balance_kobo"] for a in client.get("/v1/balances", headers=h).json()["accounts"]}
    assert after["savings"] == before["savings"] - 50_000 * NGN  # moved once, not twice
    assert after["collection"] == before["collection"] + 50_000 * NGN
    w = client.get(f"/v1/wallets/{wid}", headers=h).json()
    assert w["total_moved_to_salary_kobo"] == 50_000 * NGN and w["movements"][0]["status"] == "success"
    tx = client.get("/v1/transactions", params={"kind": "wallet_to_salary"}, headers=h).json()
    assert tx["total"] == 1 and tx["items"][0]["amount_kobo"] == 0  # internal: total money unchanged
    assert_books_balance()


def test_move_needs_verification(client):
    h = signup(client, "u@example.com")
    w = client.post("/v1/wallets", json={"name": "Rent", "category": "rent"}, headers=h).json()
    r = client.post(f"/v1/wallets/{w['id']}/move-to-salary", json={"amount_kobo": 100},
                    headers={**h, "Idempotency-Key": "move-0002"})
    assert r.status_code == 403


def test_beneficiary_masking_reveal_edit_and_history(client, hepaid):
    h = verified_user(client)
    setup_rules(client, h)
    bens = client.get("/v1/beneficiaries", headers=h).json()
    mum = next(b for b in bens if b["label"] == "Mum")
    assert mum["account_number"] == "******6789" and mum["category"] == "family" and mum["rule"]["name"] == "Mum"
    assert client.get(f"/v1/beneficiaries/{mum['id']}", params={"reveal": True},
                      headers=h).json()["account_number"] == "0123456789"
    r = client.patch(f"/v1/beneficiaries/{mum['id']}", json={"narration": "Upkeep", "category": "personal"}, headers=h)
    assert r.json()["narration"] == "Upkeep" and r.json()["category"] == "personal"
    assert client.patch(f"/v1/beneficiaries/{mum['id']}", json={"account_number": "0000000001"},
                        headers=h).json()["error"]["code"] == "bank_and_account_required"
    r = client.patch(f"/v1/beneficiaries/{mum['id']}", json={"bank_code": "044", "account_number": "0000000001"},
                     headers=h)
    assert r.status_code == 200 and r.json()["account_number"] == "******0001"

    credit(client, h, 600_000 * NGN, "va-1")
    detail = client.get(f"/v1/beneficiaries/{mum['id']}", headers=h).json()
    assert len(detail["transfers"]) == 1 and detail["transfers"][0]["recipient"]["account_number"] == "0000000001"
    assert detail["transfers"][0]["recipient"]["narration"] == "Upkeep"
    assert client.get("/v1/payouts", params={"beneficiary_id": mum["id"]}, headers=h).json()["total"] == 1
    assert client.get("/v1/transactions", params={"beneficiary_id": mum["id"]}, headers=h).json()["total"] >= 1
