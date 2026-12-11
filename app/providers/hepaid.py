"""HePaid payment gateway client (test mode) and webhook signature check."""
import hashlib
import hmac
import logging
import time
import uuid

import httpx

from app.config import get_settings

log = logging.getLogger("paysplit.hepaid")

_RETRYABLE_CODES = {"idempotency_in_progress", "rate_limited", "gateway_unavailable", "network_error"}


class HePaidError(Exception):
    def __init__(self, status: int, code: str, message: str, details=None):
        super().__init__(f"{status} {code}: {message}")
        self.status = status
        self.code = code
        self.message = message
        self.details = details

    @property
    def retryable(self) -> bool:
        """True when the outcome is unknown or temporary: retry with the SAME idempotency key."""
        return self.status >= 500 or self.status == 429 or self.code in _RETRYABLE_CODES


class HePaidClient:
    def __init__(self, base_url: str, secret_key: str, timeout: float = 20.0, transport=None):
        self._http = httpx.Client(
            base_url=base_url.rstrip("/"),
            timeout=timeout,
            transport=transport,
            headers={"Authorization": f"Bearer {secret_key}", "Accept": "application/json"},
        )

    def _request(self, method: str, path: str, *, json=None, params=None, idempotency_key: str | None = None):
        headers = {}
        if method != "GET":
            headers["Idempotency-Key"] = idempotency_key or str(uuid.uuid4())
        try:
            resp = self._http.request(method, path, json=json, params=params, headers=headers)
        except httpx.HTTPError as exc:
            log.warning("HePaid %s %s network error: %s", method, path, exc)
            raise HePaidError(0, "network_error", str(exc)) from exc
        try:
            body = resp.json()
        except ValueError:
            raise HePaidError(resp.status_code, "bad_response", resp.text[:200])
        if resp.is_success and body.get("success", True):
            return body.get("data")
        err = body.get("error") or {}
        raise HePaidError(resp.status_code, err.get("code", "unknown"), err.get("message", ""), err.get("details"))

    # -- wallets
    def create_wallet(self, *, reference, email, external_id, name, identity_type, identity_number,
                      account_name=None, phone=None):
        body = {
            "reference": reference,
            "customer": {"email": email, "externalId": external_id, "name": name},
            "identity": {"type": identity_type, "number": identity_number},
            "currency": "NGN",
            "topUpFeePayer": "Organization",
            "metadata": {"app": "paysplit"},
        }
        if account_name:
            body["accountName"] = account_name[:100]
        if phone:
            body["customer"]["phone"] = phone
        return self._request("POST", "/wallets", json=body, idempotency_key=f"wallet-create:{reference}")

    def get_wallet(self, reference: str):
        return self._request("GET", f"/wallets/{reference}")

    def list_wallet_transactions(self, reference: str, page: int = 1, page_size: int = 50):
        return self._request("GET", f"/wallets/{reference}/transactions",
                             params={"page": page, "pageSize": page_size})

    def credit_wallet(self, *, wallet_reference, reference, amount, narration, source_wallet_reference=None):
        body = {"reference": reference, "amount": amount, "narration": narration[:100], "currency": "NGN"}
        if source_wallet_reference:
            body["sourceWalletReference"] = source_wallet_reference
        return self._request("POST", f"/wallets/{wallet_reference}/credits", json=body, idempotency_key=reference)

    # -- transfers
    def create_transfer(self, *, reference, amount, narration, bank_code, account_number, account_name,
                        bank_name=None, source_wallet=None):
        body = {
            "reference": reference,
            "amount": amount,
            "currency": "NGN",
            "narration": narration[:100],
            "recipient": {"bankCode": bank_code, "accountNumber": account_number, "accountName": account_name},
        }
        if bank_name:
            body["recipient"]["bankName"] = bank_name
        if source_wallet:
            body["sourceWallet"] = source_wallet
        return self._request("POST", "/transfers", json=body, idempotency_key=reference)

    def get_transfer(self, reference: str):
        return self._request("GET", f"/transfers/{reference}")

    # -- banks
    def list_banks(self):
        return self._request("GET", "/banks", params={"currency": "NGN"})

    def resolve_account(self, bank_code: str, account_number: str):
        return self._request(
            "GET", "/banks/resolve", params={"currency": "NGN", "bankCode": bank_code, "accountNumber": account_number}
        )

    def get_balances(self):
        return self._request("GET", "/balances")


_client: HePaidClient | None = None


def get_hepaid() -> HePaidClient:
    global _client
    if _client is None:
        s = get_settings()
        _client = HePaidClient(s.hepaid_base_url, s.hepaid_secret_key)
    return _client


def set_hepaid(client) -> None:
    """Swap the client (tests)."""
    global _client
    _client = client


def verify_webhook_signature(raw_body: bytes, header: str | None, secret: str, tolerance_s: int = 300) -> bool:
    """HePaid-Signature: t=<unix>,v1=<hex HMAC-SHA256 of '{t}.{raw body}' keyed by the whole whsec_ secret>."""
    if not header or not secret:
        return False
    parts = dict(p.split("=", 1) for p in header.split(",") if "=" in p)
    t, sig = parts.get("t"), parts.get("v1")
    if not t or not sig or not t.isdigit():
        return False
    if abs(time.time() - int(t)) > tolerance_s:
        return False
    expected = hmac.new(secret.encode(), f"{t}.".encode() + raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, sig.strip().lower())


def sign_webhook(raw_body: bytes, secret: str, t: int | None = None) -> str:
    t = t or int(time.time())
    sig = hmac.new(secret.encode(), f"{t}.".encode() + raw_body, hashlib.sha256).hexdigest()
    return f"t={t},v1={sig}"
