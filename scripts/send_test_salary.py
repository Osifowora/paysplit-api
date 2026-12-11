"""Send test salary into a user's collection account, from the HePaid sandbox balance (test money only).

This is how an employer paying from its own HePaid balance looks. The API picks it up on the next
sync/cron (or webhook) and splits it.

Run: python -m scripts.send_test_salary https://your-deployment.vercel.app user@example.com 'password' 600000
Needs HEPAID_SECRET_KEY (a hp_test_ key) in .env.
"""
import sys
import uuid

import httpx

from app.config import get_settings
from app.services.hepaid import get_hepaid


def main(base: str, email: str, password: str, naira: str = "600000") -> None:
    if not get_settings().hepaid_secret_key.startswith("hp_test_"):
        sys.exit("Refusing to run: HEPAID_SECRET_KEY is not a test key.")
    c = httpx.Client(base_url=base.rstrip("/"), timeout=90)
    r = c.post("/v1/auth/login", json={"email": email, "password": password})
    r.raise_for_status()
    h = {"Authorization": f"Bearer {r.json()['access_token']}"}
    user_id = c.get("/v1/me", headers=h).json()["id"]
    amount = int(naira) * 100
    ref = f"salary.test.{uuid.uuid4().hex[:12]}"
    get_hepaid().credit_wallet(wallet_reference=f"col.{user_id}", reference=ref, amount=amount,
                               narration="Test salary")
    print(f"Credited NGN {int(naira):,} ({ref}). Syncing...")
    print(c.post("/v1/collection-account/sync", headers=h).json())


if __name__ == "__main__":
    main(*sys.argv[1:5])
