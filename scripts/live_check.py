"""Exercise a deployed PaySplit API end to end (up to the KYC step).

Run: python -m scripts.live_check https://your-deployment.vercel.app [cron-secret]
"""
import sys
import uuid

import httpx


def main(base: str, cron_secret: str | None = None) -> None:
    c = httpx.Client(base_url=base.rstrip("/"), timeout=60)

    def show(label, r, expect):
        ok = r.status_code == expect
        print(f"{'OK  ' if ok else 'FAIL'} {label}: {r.status_code}"
              + ("" if ok else f" {r.text[:300]}"))
        return r

    email = f"paysplit.check+{uuid.uuid4().hex[:8]}@example.com"
    r = show("signup", c.post("/v1/auth/signup", json={"email": email, "password": "Passw0rd123",
                                                       "full_name": "Ada Obi"}), 201)
    tokens = r.json()
    h = {"Authorization": f"Bearer {tokens['access_token']}"}
    show("me", c.get("/v1/me", headers=h), 200)
    show("duplicate signup rejected", c.post("/v1/auth/signup", json={"email": email, "password": "Passw0rd123",
                                                                      "full_name": "Ada Obi"}), 409)
    show("wrong password rejected", c.post("/v1/auth/login", json={"email": email, "password": "nope12345"}), 401)
    show("login", c.post("/v1/auth/login", json={"email": email, "password": "Passw0rd123"}), 200)
    show("refresh", c.post("/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]}), 200)
    show("sessions", c.get("/v1/auth/sessions", headers=h), 200)
    show("kyc status", c.get("/v1/kyc/status", headers=h), 200)
    show("collection account blocked before KYC", c.post("/v1/collection-account", headers=h), 403)
    show("manual run blocked before KYC", c.post("/v1/cycles/run", headers={**h, "Idempotency-Key": uuid.uuid4().hex}),
         403)
    banks = show("banks (HePaid)", c.get("/v1/banks", headers=h), 200)
    print(f"     {len(banks.json())} banks")
    show("pay schedule", c.put("/v1/me/pay-schedule", headers=h,
                               json={"expected_salary_day": 25, "expected_income_kobo": 60000000, "auto_split_on_credit": True}), 200)
    show("balances", c.get("/v1/balances", headers=h), 200)
    show("notifications", c.get("/v1/notifications", headers=h), 200)
    show("audit log", c.get("/v1/me/audit-log", headers=h), 200)
    show("forgot password", c.post("/v1/auth/password/forgot", json={"email": email}), 202)
    show("unauthenticated rejected", c.get("/v1/beneficiaries"), 401)
    show("bad webhook signature rejected", c.post("/v1/webhooks/hepaid", content=b"{}",
                                                  headers={"HePaid-Signature": "t=1,v1=x"}), 401)
    show("cron without secret rejected", c.post("/v1/internal/cron"), 401)
    if cron_secret:
        r = show("cron", c.post("/v1/internal/cron", headers={"X-Cron-Secret": cron_secret}), 200)
        print(f"     {r.json()}")
    show("logout", c.post("/v1/auth/logout", headers=h), 200)
    show("token dead after logout", c.get("/v1/me", headers=h), 401)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else None)
