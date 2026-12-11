"""Check what the HePaid test environment supports. Run: python -m scripts.hepaid_smoke"""
import json
import sys
import uuid

from app.providers.hepaid import HePaidError, get_hepaid


def step(name, fn):
    try:
        out = fn()
        print(f"OK   {name}: {json.dumps(out, default=str)[:400]}")
        return out
    except HePaidError as e:
        print(f"FAIL {name}: {e.status} {e.code} {e.message} {e.details}")


def main():
    hp = get_hepaid()
    step("balances", hp.get_balances)
    banks = step("banks", hp.list_banks)
    if banks:
        print(f"     {len(banks)} banks")
    step("resolve 058/0123456789", lambda: hp.resolve_account("058", "0123456789"))
    ref = f"smoke.{uuid.uuid4().hex[:12]}"
    w = step("create wallet", lambda: hp.create_wallet(
        reference=ref, email=f"{ref}@example.com", external_id=ref, name="Smoke Test",
        identity_type="Bvn", identity_number=sys.argv[1] if len(sys.argv) > 1 else "22222222222",
        account_name="PaySplit Smoke"))
    if w:
        step("get wallet", lambda: hp.get_wallet(ref))
        ref2 = f"smoke.{uuid.uuid4().hex[:12]}"
        step("create 2nd wallet same customer", lambda: hp.create_wallet(
            reference=ref2, email=f"{ref}@example.com", external_id=ref, name="Smoke Test",
            identity_type="Bvn", identity_number="22222222222", account_name="PaySplit Savings"))


if __name__ == "__main__":
    main()
