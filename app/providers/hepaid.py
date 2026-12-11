"""HePaid: the HTTP client, and the adapter that puts it behind the PaymentProvider port."""
import hashlib
import hmac
import logging
import time
import uuid

import json
from contextlib import contextmanager

import httpx

from app.config import get_settings
from app.providers.base import (
    AccountHolder,
    AccountInfo,
    BankRecipient,
    IncomingCredit,
    ProviderError,
    ProviderEvent,
    ResolvedAccount,
    TransferResult,
)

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


# ---------------------------------------------------------------- adapter

_TRANSFER_STATUS = {"Succeeded": "success", "Pending": "pending", "Processing": "pending",
                    "Failed": "failed", "Reversed": "reversed"}
_INCOME_TYPES = ("TopUp", "Credit")  # bank transfer into the account number; credit from another HePaid balance
_OWN_PREFIX = "ps."  # references PaySplit gives its own movements: never income


@contextmanager
def _translated():
    try:
        yield
    except HePaidError as e:
        raise ProviderError(e.status, e.code, e.message, e.retryable, e.details) from e


def _account(data: dict) -> AccountInfo:
    funding = data.get("fundingAccount") or {}
    acc = (funding.get("accounts") or [{}])[0]
    bal = data.get("balance") or {}
    return AccountInfo(
        status=(data.get("status") or "pending").lower(),
        provider_id=data.get("id"),
        account_number=acc.get("accountNumber"),
        bank_name=acc.get("bankName"),
        bank_code=acc.get("bankCode"),
        account_name=acc.get("accountName") or funding.get("accountName"),
        available_kobo=int(bal["available"]) if bal.get("available") is not None else None,
        in_transit_kobo=int(bal["inTransit"]) if bal.get("inTransit") is not None else None,
        failure_reason=data.get("failureReason"),
    )


def _transfer(data: dict, default: str = "pending") -> TransferResult:
    return TransferResult(
        status=_TRANSFER_STATUS.get(data.get("status") or "", default),
        reference=data.get("reference"),
        provider_id=data.get("id"),
        fee_kobo=int(data.get("fee") or 0),
        failure_reason=data.get("failureReason"),
    )


class HePaidPaymentProvider:
    name = "hepaid"

    def __init__(self, client: HePaidClient):
        self._c = client

    def open_account(self, reference: str, holder: AccountHolder) -> AccountInfo:
        with _translated():
            try:
                data = self._c.create_wallet(
                    reference=reference, email=holder.email, external_id=holder.external_id, name=holder.name,
                    identity_type="Bvn" if holder.id_type == "bvn" else "Nin", identity_number=holder.id_number,
                    account_name=holder.account_name, phone=holder.phone)
            except HePaidError as e:
                if e.code != "duplicate_reference":
                    raise
                data = self._c.get_wallet(reference)  # already opened under this reference
        return _account(data or {})

    def get_account(self, reference: str) -> AccountInfo:
        with _translated():
            return _account(self._c.get_wallet(reference) or {})

    def list_incoming_credits(self, account_reference: str) -> list[IncomingCredit]:
        with _translated():
            data = self._c.list_wallet_transactions(account_reference) or {}
        credits = []
        for item in data.get("items") or []:
            ref = str(item.get("reference") or item.get("id") or "")
            amount = int(item.get("amount") or 0)
            if item.get("type") in _INCOME_TYPES and amount > 0 and ref and not ref.startswith(_OWN_PREFIX):
                sender = item.get("sender") or {}
                credits.append(IncomingCredit(ref, amount, sender.get("accountName"), sender.get("accountNumber"),
                                              sender.get("bankCode")))
        return credits

    def pay_in(self, account_reference: str, reference: str, amount_kobo: int, narration: str) -> None:
        with _translated():
            self._c.credit_wallet(wallet_reference=account_reference, reference=reference, amount=amount_kobo,
                                  narration=narration)

    def transfer(self, reference: str, amount_kobo: int, narration: str, recipient: BankRecipient,
                 source_account: str) -> TransferResult:
        with _translated():
            try:
                data = self._c.create_transfer(
                    reference=reference, amount=amount_kobo, narration=narration, bank_code=recipient.bank_code,
                    account_number=recipient.account_number, account_name=recipient.account_name,
                    bank_name=recipient.bank_name, source_wallet=source_account)
            except HePaidError as e:
                if e.code != "duplicate_reference":
                    raise
                data = self._c.get_transfer(reference)  # sent before: read its real state
        return _transfer(data or {})

    def move_to_wallet(self, reference: str, amount_kobo: int, narration: str, source_account: str,
                       target_account: str) -> TransferResult:
        with _translated():
            try:
                data = self._c.credit_wallet(wallet_reference=target_account, reference=reference,
                                             amount=amount_kobo, narration=narration,
                                             source_wallet_reference=source_account) or {}
            except HePaidError as e:
                if e.code != "duplicate_reference":
                    raise
                data = {"reference": reference}  # the credit already happened under this reference
        # Wallet-to-wallet credits settle inside the request.
        return TransferResult("success", reference, data.get("id"), 0, None)

    def get_transfer(self, reference: str) -> TransferResult:
        with _translated():
            return _transfer(self._c.get_transfer(reference) or {})

    def list_banks(self) -> list[dict]:
        with _translated():
            return [{"code": b["code"], "name": b["name"]} for b in (self._c.list_banks() or [])]

    def resolve_account(self, bank_code: str, account_number: str) -> ResolvedAccount:
        with _translated():
            info = self._c.resolve_account(bank_code, account_number) or {}
        if not info.get("accountName"):
            raise ProviderError(422, "invalid_recipient", "Account name not returned")
        return ResolvedAccount(info["accountName"], info.get("bankName"))

    @property
    def webhooks_enabled(self) -> bool:
        return bool(get_settings().hepaid_webhook_secret)

    def verify_webhook(self, raw_body: bytes, headers) -> bool:
        return verify_webhook_signature(raw_body, headers.get("HePaid-Signature"),
                                        get_settings().hepaid_webhook_secret)

    def parse_webhook(self, raw_body: bytes) -> ProviderEvent:
        event = json.loads(raw_body)
        event_id, etype, data = str(event.get("id")), event.get("type", ""), event.get("data") or {}
        if etype in ("wallet.credited", "virtual_account.credited"):
            holder = data.get("wallet") or data.get("virtualAccount") or {}
            txn = data.get("transaction") or {}
            ref = txn.get("reference") or txn.get("id")
            amount = int(txn.get("amountPaid") or txn.get("amount") or 0)
            final = not txn.get("status") or txn.get("status") == "Succeeded"
            if not ref or amount <= 0 or not final:
                return ProviderEvent(event_id, "ignored", etype, payload=event)
            sender = txn.get("sender") or {}
            credit = IncomingCredit(str(ref), amount, sender.get("accountName"), sender.get("accountNumber"),
                                    sender.get("bankCode"))
            return ProviderEvent(event_id, "credit", etype, holder.get("reference"), credit=credit, payload=event)
        if etype in ("transfer.succeeded", "transfer.failed", "transfer.reversed"):
            return ProviderEvent(event_id, "transfer", etype, transfer=_transfer(data), payload=event)
        return ProviderEvent(event_id, "ignored", etype, payload=event)
