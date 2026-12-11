"""Exercise a deployed PaySplit API: sign-up and the email-verification gate with a throwaway account, then
the signed-in checks with an existing verified account.

Run: python -m scripts.live_check https://your-deployment.vercel.app [cron-secret] [email password]
"""
import sys
import uuid

import httpx


def main(base: str, cron_secret: str | None = None, email: str | None = None, password: str | None = None) -> None:
    c = httpx.Client(base_url=base.rstrip("/"), timeout=60)

    def show(label, r, expect):
        ok = r.status_code == expect
        print(f"{'OK  ' if ok else 'FAIL'} {label}: {r.status_code}"
              + ("" if ok else f" {r.text[:300]}"))
        return r

    show("health/ready", c.get("/health/ready"), 200)
    show("countries", c.get("/v1/countries"), 200)
    new = f"paysplit.check+{uuid.uuid4().hex[:8]}@example.com"
    body = {"email": new, "password": "Passw0rd123", "confirm_password": "Passw0rd123",
            "first_name": "Ada", "last_name": "Obi"}
    show("signup: passwords must match", c.post("/v1/auth/signup", json={**body, "confirm_password": "x1234567"}), 422)
    tokens = show("signup", c.post("/v1/auth/signup", json=body), 201).json()
    h = {"Authorization": f"Bearer {tokens['access_token']}"}
    show("duplicate signup rejected", c.post("/v1/auth/signup", json=body), 409)
    show("me (allowed before email verification)", c.get("/v1/me", headers=h), 200)
    show("onboarding (allowed before email verification)", c.get("/v1/onboarding", headers=h), 200)
    show("dashboard blocked until email verified", c.get("/v1/dashboard", headers=h), 403)
    show("wrong email code rejected", c.post("/v1/auth/email/verify", json={"code": "000000"}, headers=h), 400)
    show("wrong password rejected", c.post("/v1/auth/login", json={"email": new, "password": "nope12345"}), 401)
    show("refresh", c.post("/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]}), 200)
    show("forgot password", c.post("/v1/auth/password/forgot", json={"email": new}), 202)
    show("unauthenticated rejected", c.get("/v1/beneficiaries"), 401)
    show("bad webhook signature rejected", c.post("/v1/webhooks/hepaid", content=b"{}",
                                                  headers={"HePaid-Signature": "t=1,v1=x"}), 401)
    show("cron without secret rejected", c.post("/v1/internal/cron"), 401)
    show("admin API rejects customers", c.get("/v1/admin/overview", headers=h), 401)
    if cron_secret:
        r = show("cron", c.post("/v1/internal/cron", headers={"X-Cron-Secret": cron_secret}), 200)
        print(f"     {r.json()}")
    show("logout", c.post("/v1/auth/logout", headers=h), 200)
    show("token dead after logout", c.get("/v1/me", headers=h), 401)

    if email and password:
        r = show("login (verified account)", c.post("/v1/auth/login", json={"email": email, "password": password}), 200)
        h = {"Authorization": f"Bearer {r.json()['access_token']}"}
        for label, path in (("dashboard", "/v1/dashboard"), ("kyc status", "/v1/kyc/status"),
                            ("rules", "/v1/rules"), ("Run Now review", "/v1/cycles/preview"),
                            ("transactions", "/v1/transactions"), ("banks (HePaid)", "/v1/banks"),
                            ("notification preferences", "/v1/me/notification-preferences")):
            show(label, c.get(path, headers=h), 200)
        show("PDF statement", c.get("/v1/statements", params={"format": "pdf"}, headers=h), 200)


if __name__ == "__main__":
    main(*sys.argv[1:5])
