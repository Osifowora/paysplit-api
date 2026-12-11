"""Provider ports: the only view of third parties that the core (split engine, ledger, scheduler) has.

Each vendor sits behind an adapter that maps its responses onto these records and status sets, so
swapping HePaid for Paystack, or Dojah for Smile ID, means writing one adapter and nothing else.

Status sets
- Verification: pending | in_review | approved | rejected
- Transfer:     pending | success | failed | reversed   (the payout record adds retrying and skipped)
"""
from dataclasses import dataclass, field
from typing import Literal, Protocol

VerificationStatus = Literal["pending", "in_review", "approved", "rejected"]
TransferStatus = Literal["pending", "success", "failed", "reversed"]
AccountStatus = Literal["pending", "active", "failed"]


class ProviderError(Exception):
    """A provider call that did not give a definite answer (retryable) or refused the request."""

    def __init__(self, status: int, code: str, message: str = "", retryable: bool = False, details=None):
        super().__init__(f"{status} {code}: {message}")
        self.status = status
        self.code = code
        self.message = message
        self.retryable = retryable
        self.details = details


class UnsupportedRegion(Exception):
    def __init__(self, country: str):
        super().__init__(country)
        self.country = country


# ---------------------------------------------------------------- payments


@dataclass(frozen=True)
class AccountHolder:
    email: str
    external_id: str
    name: str
    id_type: str  # bvn | nin
    id_number: str
    account_name: str | None = None
    phone: str | None = None


@dataclass(frozen=True)
class AccountInfo:
    status: AccountStatus
    provider_id: str | None = None
    account_number: str | None = None
    bank_name: str | None = None
    bank_code: str | None = None
    account_name: str | None = None
    available_kobo: int | None = None
    in_transit_kobo: int | None = None
    failure_reason: str | None = None


@dataclass(frozen=True)
class BankRecipient:
    bank_code: str
    account_number: str
    account_name: str
    bank_name: str | None = None


@dataclass(frozen=True)
class TransferResult:
    status: TransferStatus
    reference: str | None = None
    provider_id: str | None = None
    fee_kobo: int = 0
    failure_reason: str | None = None


@dataclass(frozen=True)
class IncomingCredit:
    """Money that arrived in a collection account (a pay-in)."""
    reference: str
    amount_kobo: int
    sender_name: str | None = None
    sender_account: str | None = None
    sender_bank_code: str | None = None


@dataclass(frozen=True)
class ResolvedAccount:
    account_name: str
    bank_name: str | None = None


@dataclass(frozen=True)
class ProviderEvent:
    """A webhook, normalised. kind: credit | transfer | ignored."""
    event_id: str
    kind: str
    raw_type: str
    account_reference: str | None = None
    credit: IncomingCredit | None = None
    transfer: TransferResult | None = None
    payload: dict = field(default_factory=dict)


class PaymentProvider(Protocol):
    name: str

    def open_account(self, reference: str, holder: AccountHolder) -> AccountInfo: ...
    def get_account(self, reference: str) -> AccountInfo: ...
    def list_incoming_credits(self, account_reference: str) -> list[IncomingCredit]: ...
    def pay_in(self, account_reference: str, reference: str, amount_kobo: int, narration: str) -> None:
        """Sandbox only: simulate salary arriving in an account."""
    def transfer(self, reference: str, amount_kobo: int, narration: str, recipient: BankRecipient,
                 source_account: str) -> TransferResult: ...
    def move_to_wallet(self, reference: str, amount_kobo: int, narration: str, source_account: str,
                       target_account: str) -> TransferResult: ...
    def get_transfer(self, reference: str) -> TransferResult: ...
    def list_banks(self) -> list[dict]: ...
    def resolve_account(self, bank_code: str, account_number: str) -> ResolvedAccount: ...
    @property
    def webhooks_enabled(self) -> bool: ...
    def verify_webhook(self, raw_body: bytes, headers) -> bool: ...
    def parse_webhook(self, raw_body: bytes) -> ProviderEvent: ...


# ---------------------------------------------------------------- verification


@dataclass(frozen=True)
class IdentityRecord:
    first_name: str
    last_name: str
    middle_name: str = ""


@dataclass(frozen=True)
class LivenessResult:
    status: VerificationStatus  # approved | rejected
    liveness_score: float | None = None
    face_match_confidence: float | None = None


class VerificationProvider(Protocol):
    name: str
    country: str

    def lookup_identity(self, id_type: str, id_number: str) -> IdentityRecord:
        """Raise ProviderError(404, "not_found") when the registry has no such record."""
    def check_liveness(self, id_type: str, id_number: str, selfie_b64: str) -> LivenessResult: ...
