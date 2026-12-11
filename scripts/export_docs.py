"""Regenerate docs/openapi.json and docs/paysplit.postman_collection.json from the app.

Run: python -m scripts.export_docs
"""
import json
import re
from pathlib import Path

from app.main import app

DOCS = Path(__file__).resolve().parent.parent / "docs"

PUBLIC = {"/v1/auth/signup", "/v1/auth/login", "/v1/auth/refresh", "/v1/auth/password/forgot",
          "/v1/auth/password/reset", "/v1/webhooks/hepaid", "/v1/internal/cron", "/health", "/health/ready",
          "/v1/countries"}

BODIES = {
    ("POST", "/v1/auth/signup"): {"email": "{{email}}", "password": "{{password}}", "confirm_password": "{{password}}",
                                  "first_name": "John", "last_name": "Adamu"},
    ("POST", "/v1/auth/login"): {"email": "{{email}}", "password": "{{password}}"},
    ("POST", "/v1/auth/refresh"): {"refresh_token": "{{refreshToken}}"},
    ("POST", "/v1/auth/password/forgot"): {"email": "{{email}}"},
    ("POST", "/v1/auth/password/reset"): {"token": "<code from email>", "new_password": "NewPassw0rd"},
    ("POST", "/v1/auth/password/change"): {"current_password": "{{password}}", "new_password": "NewPassw0rd"},
    ("PATCH", "/v1/me"): {"country": "NG", "phone": "08031234567"},
    ("POST", "/v1/auth/email/verify"): {"code": "<6-digit code from the email>"},
    ("PUT", "/v1/me/notification-preferences"): {"email": {"receipts": False}},
    ("POST", "/v1/wallets/{wallet_id}/move-to-salary"): {"amount_kobo": 500000},
    ("POST", "/v1/admin/auth/login"): {"email": "admin@example.com", "password": "<admin password>"},
    ("POST", "/v1/admin/auth/password/forgot"): {"email": "admin@example.com"},
    ("POST", "/v1/admin/auth/password/reset"): {"token": "<code from email>", "new_password": "NewPassw0rd"},
    ("PATCH", "/v1/admin/me"): {"first_name": "Ada", "last_name": "Ops", "phone": "+2348031234567"},
    ("POST", "/v1/admin/me/password"): {"current_password": "<current>", "new_password": "NewPassw0rd"},
    ("POST", "/v1/admin/pay-ins"): {"user_id": "{{user_id}}", "amount_kobo": 60000000},
    ("PUT", "/v1/me/pay-schedule"): {"expected_salary_day": 25, "expected_income_kobo": 60000000, "auto_split_on_credit": True},
    ("POST", "/v1/kyc/identity"): {"id_type": "bvn", "id_number": "22222222222"},
    ("POST", "/v1/kyc/liveness"): {"selfie_image": "<base64 JPEG selfie>"},
    ("POST", "/v1/wallets"): {"name": "Rainy day", "category": "emergency", "target_kobo": 100000000},
    ("PATCH", "/v1/wallets/{wallet_id}"): {"name": "Emergency fund"},
    ("POST", "/v1/beneficiaries"): {"label": "Mum", "category": "family", "bank_code": "058", "account_number": "0123456789",
                                    "account_name": "Grace Obi"},
    ("PATCH", "/v1/beneficiaries/{beneficiary_id}"): {"label": "Mother"},
    ("POST", "/v1/rules"): {"name": "Mum", "kind": "fixed", "amount_kobo": 10000000,
                            "destination_type": "beneficiary", "beneficiary_id": "{{beneficiary_id}}", "priority": 2},
    ("PUT", "/v1/rules/{rule_id}"): {"name": "Save 10%", "kind": "percentage", "basis_points": 1000,
                                     "destination_type": "wallet", "wallet_id": "{{wallet_id}}", "priority": 1},
}

# Test scripts that store ids/tokens in collection variables so requests can be run in order.
CAPTURE = {
    ("POST", "/v1/auth/signup"): ["accessToken:access_token", "refreshToken:refresh_token"],
    ("POST", "/v1/auth/login"): ["accessToken:access_token", "refreshToken:refresh_token"],
    ("POST", "/v1/admin/auth/login"): ["adminToken:access_token"],
    ("POST", "/v1/auth/refresh"): ["accessToken:access_token", "refreshToken:refresh_token"],
    ("POST", "/v1/wallets"): ["wallet_id:id"],
    ("POST", "/v1/beneficiaries"): ["beneficiary_id:id"],
    ("POST", "/v1/rules"): ["rule_id:id"],
    ("POST", "/v1/cycles/run"): ["cycle_id:id"],
}

ORDER = ["Health", "Auth", "Onboarding", "Profile", "Dashboard", "KYC", "Collection account", "Wallets",
         "Beneficiaries", "Split rules", "Pay cycles", "Transactions", "Notifications", "Admin", "Webhooks & jobs"]
IDEMPOTENT = {"/v1/cycles/run", "/v1/wallets/{wallet_id}/move-to-salary", "/v1/admin/pay-ins"}


def _url(path: str, params: list[dict]) -> dict:
    p = re.sub(r"\{(\w+)\}", r"{{\1}}", path)
    query = [{"key": q["name"], "value": "", "disabled": True,
              "description": (q.get("description") or "")[:200]} for q in params if q.get("in") == "query"]
    url = {"raw": "{{baseUrl}}" + p, "host": ["{{baseUrl}}"], "path": [s for s in p.split("/") if s]}
    if query:
        url["query"] = query
    return url


def _item(method: str, path: str, op: dict) -> dict:
    headers = [{"key": "Content-Type", "value": "application/json"}] if method in ("POST", "PUT", "PATCH") else []
    if path in IDEMPOTENT and method == "POST":
        headers.append({"key": "Idempotency-Key", "value": "{{$guid}}"})
    if path == "/v1/internal/cron":
        headers.append({"key": "X-Cron-Secret", "value": "{{cronSecret}}"})
    request = {"method": method, "header": headers, "url": _url(path, op.get("parameters", [])),
               "description": op.get("description") or op.get("summary", "")}
    body = BODIES.get((method, path))
    if body is not None:
        request["body"] = {"mode": "raw", "raw": json.dumps(body, indent=2)}
    if path.startswith("/v1/admin/") and not path.startswith("/v1/admin/auth/"):
        request["auth"] = {"type": "bearer", "bearer": [{"key": "token", "value": "{{adminToken}}", "type": "string"}]}
    if path in PUBLIC or path in ("/v1/admin/auth/login", "/v1/admin/auth/password/forgot",
                                  "/v1/admin/auth/password/reset"):
        request["auth"] = {"type": "noauth"}
    item = {"name": op.get("summary") or f"{method} {path}", "request": request}
    if (method, path) in CAPTURE:
        lines = ["const body = pm.response.json();"]
        for pair in CAPTURE[(method, path)]:
            var, field = pair.split(":")
            lines.append(f"if (body.{field}) pm.collectionVariables.set('{var}', body.{field});")
        item["event"] = [{"listen": "test", "script": {"type": "text/javascript", "exec": lines}}]
    return item


def build_postman(spec: dict) -> dict:
    folders: dict[str, list] = {}
    for path, ops in spec["paths"].items():
        for method, op in ops.items():
            tag = (op.get("tags") or ["Other"])[0]
            folders.setdefault(tag, []).append(_item(method.upper(), path, op))
    names = sorted(folders, key=lambda t: ORDER.index(t) if t in ORDER else 99)
    variables = {"baseUrl": "https://paysplit-api-eight.vercel.app", "email": "ada@example.com", "password": "Passw0rd123",
                 "accessToken": "", "refreshToken": "", "wallet_id": "", "beneficiary_id": "", "rule_id": "",
                 "cycle_id": "", "cronSecret": "", "adminToken": "", "user_id": ""}
    return {
        "info": {"name": "PaySplit API", "description": spec["info"].get("description", ""),
                 "schema": "https://schema.getpostman.com/json/collection/v2.1.0/collection.json"},
        "auth": {"type": "bearer", "bearer": [{"key": "token", "value": "{{accessToken}}", "type": "string"}]},
        "variable": [{"key": k, "value": v} for k, v in variables.items()],
        "item": [{"name": n, "item": folders[n]} for n in names],
    }


def main():
    spec = app.openapi()
    (DOCS / "openapi.json").write_text(json.dumps(spec, indent=2), encoding="utf-8")
    (DOCS / "paysplit.postman_collection.json").write_text(json.dumps(build_postman(spec), indent=2),
                                                           encoding="utf-8")
    print(f"Wrote openapi.json ({len(spec['paths'])} paths) and the Postman collection")


if __name__ == "__main__":
    main()
