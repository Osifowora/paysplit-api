"""Set up a demo user on a deployed PaySplit API, from sign-up to split rules (the brief's example).

Run: python -m scripts.live_flow https://your-deployment.vercel.app demo@example.com 'Passw0rd123'

Uses the Dojah sandbox BVN 22222222222, whose record is "John Doe Adamu", so the account is named to match.
Re-running with the same email signs in and reuses what already exists.
"""
import json
import sys

import httpx

NGN = 100


def main(base: str, email: str, password: str) -> None:
    c = httpx.Client(base_url=base.rstrip("/"), timeout=90)

    def call(label, method, path, expect=(200, 201), **kw):
        r = c.request(method, path, **kw)
        ok = r.status_code in expect
        print(f"{'OK  ' if ok else 'FAIL'} {label}: {r.status_code}" + ("" if ok else f" {r.text[:300]}"))
        return r

    r = call("signup", "POST", "/v1/auth/signup", expect=(201, 409),
             json={"email": email, "password": password, "confirm_password": password,
                   "first_name": "John", "last_name": "Adamu"})
    if r.status_code == 409:
        r = call("login", "POST", "/v1/auth/login", json={"email": email, "password": password})
    h = {"Authorization": f"Bearer {r.json()['access_token']}"}

    me = call("me", "GET", "/v1/me", headers=h).json()
    if not me["email_verified"]:
        code = input(f"     Enter the 6-digit code emailed to {email}: ").strip()
        call("verify email", "POST", "/v1/auth/email/verify", headers=h, json={"code": code})
    if not me.get("country") or not me.get("phone"):
        call("profile: country and phone", "PATCH", "/v1/me", headers=h,
             json={"country": "NG", "phone": "08031234567"})

    status = call("kyc status", "GET", "/v1/kyc/status", headers=h).json()
    if status["tier"] == 0:
        call("verify BVN (Dojah)", "POST", "/v1/kyc/identity", headers=h,
             json={"id_type": "bvn", "id_number": "22222222222"})
        status = call("kyc status", "GET", "/v1/kyc/status", headers=h).json()
    print(f"     tier {status['tier']}, daily payout limit NGN {status['daily_payout_limit_kobo'] // NGN:,}")

    col = call("open collection account (HePaid)", "POST", "/v1/collection-account", headers=h).json()
    print(f"     {col.get('bank_name')} {col.get('account_number')} ({col.get('provider_status')})")

    existing = {b["label"]: b for b in call("list beneficiaries", "GET", "/v1/beneficiaries", headers=h).json()}
    bens = {}
    for label, bank, acct, name in (("Church", "058", "0123456789", "Grace Chapel"),
                                    ("Mum", "044", "0690000031", "Mary Adamu"),
                                    ("Brother", "057", "2211223344", "Musa Adamu")):
        bens[label] = existing.get(label) or call(f"add beneficiary {label}", "POST", "/v1/beneficiaries", headers=h,
                                                  json={"label": label, "category": "family" if label != "Church" else "other", "bank_code": bank, "account_number": acct,
                                                        "account_name": name}).json()

    wallets = {w["name"]: w for w in call("list wallets", "GET", "/v1/wallets", headers=h).json()}
    savings = wallets.get("Savings") or call("create savings wallet (HePaid)", "POST", "/v1/wallets", headers=h,
                                             json={"name": "Savings", "category": "savings", "target_kobo": 2_000_000 * NGN}).json()
    print(f"     savings wallet {savings.get('provider_status')}")

    if not call("list rules", "GET", "/v1/rules", headers=h).json():
        for rule in (
            {"name": "Tithe 10%", "kind": "percentage", "basis_points": 1000, "destination_type": "beneficiary",
             "beneficiary_id": bens["Church"]["id"], "priority": 1},
            {"name": "Mum", "kind": "fixed", "amount_kobo": 100_000 * NGN, "destination_type": "beneficiary",
             "beneficiary_id": bens["Mum"]["id"], "priority": 2},
            {"name": "Brother", "kind": "fixed", "amount_kobo": 50_000 * NGN, "destination_type": "beneficiary",
             "beneficiary_id": bens["Brother"]["id"], "priority": 3},
            {"name": "Save", "kind": "fixed", "amount_kobo": 200_000 * NGN, "destination_type": "wallet",
             "wallet_id": savings["id"], "priority": 4},
        ):
            r = call(f"create rule {rule['name']} (draft)", "POST", "/v1/rules", headers=h, json=rule).json()
            call(f"activate rule {rule['name']}", "POST", f"/v1/rules/{r['id']}/activate", headers=h)

    call("pay schedule", "PUT", "/v1/me/pay-schedule", headers=h,
         json={"expected_salary_day": 25, "expected_income_kobo": 600_000 * NGN, "auto_split_on_credit": True})
    p = call("preview NGN 600,000", "GET", "/v1/rules/preview", headers=h,
             params={"amount_kobo": 600_000 * NGN}).json()
    for line in p.get("lines", []):
        print(f"     {line['rule_name']:<10} NGN {line['amount_kobo'] // NGN:>9,}  {line['status']}"
              + (f" ({line['reason']})" if line["reason"] else ""))
    print(f"     remainder NGN {p.get('remainder_kobo', 0) // NGN:,}")
    print(json.dumps({"collection_account": col.get("account_number"), "bank": col.get("bank_name")}))


if __name__ == "__main__":
    main(*sys.argv[1:4])
