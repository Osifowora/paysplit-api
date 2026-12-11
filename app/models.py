"""Database models.

All money is stored as integer kobo (BigInteger). Nothing in the ledger is
ever updated or deleted: corrections are new entries.
"""
import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base


def new_id() -> str:
    return str(uuid.uuid4())


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _id() -> Mapped[str]:
    return mapped_column(String(36), primary_key=True, default=new_id)


def _created() -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class User(Base):
    __tablename__ = "users"

    id: Mapped[str] = _id()
    email: Mapped[str] = mapped_column(String(254), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    full_name: Mapped[str] = mapped_column(String(200))  # "first last", used for the KYC name match
    first_name: Mapped[str | None] = mapped_column(String(100))
    last_name: Mapped[str | None] = mapped_column(String(100))
    phone: Mapped[str | None] = mapped_column(String(20))  # international form, validated for the country
    country: Mapped[str | None] = mapped_column(String(2))  # ISO code, picks the onboarding/KYC flow
    email_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)

    # KYC: 0 = unverified, 1 = identity (BVN/NIN) verified, 2 = identity + liveness
    kyc_tier: Mapped[int] = mapped_column(Integer, default=0)
    kyc_id_type: Mapped[str | None] = mapped_column(String(8))
    kyc_id_encrypted: Mapped[str | None] = mapped_column(Text)
    kyc_id_last4: Mapped[str | None] = mapped_column(String(4))
    kyc_verified_name: Mapped[str | None] = mapped_column(String(200))

    # Pay schedule
    pay_day: Mapped[int | None] = mapped_column(Integer)  # expected salary day 1..31 (an estimate, never a trigger)
    expected_income_kobo: Mapped[int | None] = mapped_column(BigInteger)
    auto_split_on_credit: Mapped[bool] = mapped_column(Boolean, default=True)
    notification_prefs: Mapped[dict | None] = mapped_column(JSON().with_variant(JSONB, "postgresql"))  # {"email": {"receipts": false, ...}}

    @property
    def expected_salary_day(self) -> int | None:
        return self.pay_day

    @property
    def email_verified(self) -> bool:
        return self.email_verified_at is not None

    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class AuthSession(Base):
    __tablename__ = "auth_sessions"

    id: Mapped[str] = _id()
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    refresh_token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    user_agent: Mapped[str | None] = mapped_column(String(300))
    ip: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = _created()
    last_used_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Admin(Base):
    """PaySplit staff. A separate table and token type: customer accounts can never reach the admin API."""

    __tablename__ = "admins"

    id: Mapped[str] = _id()
    email: Mapped[str] = mapped_column(String(254), unique=True, index=True)
    password_hash: Mapped[str | None] = mapped_column(String(255))
    first_name: Mapped[str | None] = mapped_column(String(100))
    last_name: Mapped[str | None] = mapped_column(String(100))
    phone: Mapped[str | None] = mapped_column(String(20))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class AdminSession(Base):
    __tablename__ = "admin_sessions"

    id: Mapped[str] = _id()
    admin_id: Mapped[str] = mapped_column(ForeignKey("admins.id"), index=True)
    ip: Mapped[str | None] = mapped_column(String(64))
    user_agent: Mapped[str | None] = mapped_column(String(300))
    created_at: Mapped[datetime] = _created()
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AdminPasswordReset(Base):
    __tablename__ = "admin_password_resets"

    id: Mapped[str] = _id()
    admin_id: Mapped[str] = mapped_column(ForeignKey("admins.id"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created()


class AdminRun(Base):
    """An admin-initiated test salary pay-in and the split it produced."""

    __tablename__ = "admin_runs"
    __table_args__ = (UniqueConstraint("admin_id", "idempotency_key", name="uq_admin_run_key"),)

    id: Mapped[str] = _id()
    admin_id: Mapped[str] = mapped_column(ForeignKey("admins.id"), index=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    amount_kobo: Mapped[int] = mapped_column(BigInteger)
    reference: Mapped[str] = mapped_column(String(100), unique=True)  # provider reference of the pay-in
    idempotency_key: Mapped[str] = mapped_column(String(100))
    # submitted (sent, not yet confirmed) | confirmed (pay-in recorded) | failed
    status: Mapped[str] = mapped_column(String(16), default="submitted")
    pay_in_id: Mapped[str | None] = mapped_column(ForeignKey("pay_ins.id"))
    cycle_id: Mapped[str | None] = mapped_column(ForeignKey("pay_cycles.id"))
    error: Mapped[str | None] = mapped_column(String(300))
    created_at: Mapped[datetime] = _created()


class EmailVerification(Base):
    """A 6-digit code emailed at sign-up (or on resend). Only a hash is stored; 5 tries per code."""

    __tablename__ = "email_verifications"

    id: Mapped[str] = _id()
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    code_hash: Mapped[str] = mapped_column(String(64))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created()


class PasswordReset(Base):
    __tablename__ = "password_resets"

    id: Mapped[str] = _id()
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created()


class KycCheck(Base):
    """One row per verification attempt. Stores outcomes, never raw ID numbers or images."""

    __tablename__ = "kyc_checks"

    id: Mapped[str] = _id()
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    check_type: Mapped[str] = mapped_column(String(16))  # bvn | nin | liveness
    status: Mapped[str] = mapped_column(String(16))  # approved | rejected | error
    id_last4: Mapped[str | None] = mapped_column(String(4))
    summary: Mapped[dict | None] = mapped_column(JSON)
    failure_reason: Mapped[str | None] = mapped_column(String(300))
    created_at: Mapped[datetime] = _created()


class Wallet(Base):
    """A HePaid wallet. kind='collection' receives salary; kind='savings' holds savings."""

    __tablename__ = "wallets"
    __table_args__ = (UniqueConstraint("user_id", "name", name="uq_wallet_user_name"),)

    id: Mapped[str] = _id()
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    kind: Mapped[str] = mapped_column(String(16))
    name: Mapped[str] = mapped_column(String(100))
    category: Mapped[str | None] = mapped_column(String(16))  # savings | emergency | rent | bills | ...
    description: Mapped[str | None] = mapped_column(String(300))
    target_kobo: Mapped[int | None] = mapped_column(BigInteger)  # informational: never locks funds
    provider_reference: Mapped[str] = mapped_column(String(100), unique=True)
    provider_id: Mapped[str | None] = mapped_column(String(64))
    provider_status: Mapped[str] = mapped_column(String(16), default="pending")  # pending | active | failed
    account_number: Mapped[str | None] = mapped_column(String(20))
    bank_name: Mapped[str | None] = mapped_column(String(100))
    bank_code: Mapped[str | None] = mapped_column(String(10))
    account_name: Mapped[str | None] = mapped_column(String(200))
    failure_reason: Mapped[str | None] = mapped_column(String(300))
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created()


class Beneficiary(Base):
    __tablename__ = "beneficiaries"

    id: Mapped[str] = _id()
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    label: Mapped[str] = mapped_column(String(100))
    category: Mapped[str | None] = mapped_column(String(16))  # family | personal | rent | utilities | ...
    narration: Mapped[str | None] = mapped_column(String(60))  # sent with every transfer
    bank_code: Mapped[str] = mapped_column(String(10))
    bank_name: Mapped[str | None] = mapped_column(String(100))
    account_number: Mapped[str] = mapped_column(String(10))
    account_name: Mapped[str] = mapped_column(String(200))
    name_verified: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = _created()
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class WalletMovement(Base):
    """Money moved from a wallet back to the user's own salary (collection) account. An internal movement,
    not a beneficiary transfer. The ledger moves only once the provider confirms it."""

    __tablename__ = "wallet_movements"
    __table_args__ = (UniqueConstraint("user_id", "idempotency_key", name="uq_movement_user_key"),)

    id: Mapped[str] = _id()
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    wallet_id: Mapped[str] = mapped_column(ForeignKey("wallets.id"), index=True)
    amount_kobo: Mapped[int] = mapped_column(BigInteger)
    fee_kobo: Mapped[int] = mapped_column(BigInteger, default=0)
    status: Mapped[str] = mapped_column(String(16), default="pending")  # pending | success | failed
    reference: Mapped[str] = mapped_column(String(100), unique=True)  # also the provider's idempotency key
    idempotency_key: Mapped[str] = mapped_column(String(100))
    failure_reason: Mapped[str | None] = mapped_column(String(300))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = _created()
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class SplitRule(Base):
    __tablename__ = "split_rules"

    id: Mapped[str] = _id()
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    name: Mapped[str] = mapped_column(String(100))
    kind: Mapped[str] = mapped_column(String(16))  # fixed | percentage
    amount_kobo: Mapped[int | None] = mapped_column(BigInteger)
    basis_points: Mapped[int | None] = mapped_column(Integer)  # 1000 = 10%
    destination_type: Mapped[str] = mapped_column(String(16))  # beneficiary | wallet
    beneficiary_id: Mapped[str | None] = mapped_column(ForeignKey("beneficiaries.id"))
    wallet_id: Mapped[str | None] = mapped_column(ForeignKey("wallets.id"))
    priority: Mapped[int] = mapped_column(Integer, default=10)  # 1 (first) .. 10 (last)
    status: Mapped[str] = mapped_column(String(16), default="draft")  # draft | active | paused
    active: Mapped[bool] = mapped_column(Boolean, default=False)  # kept in step with status == "active"
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


# ---------------------------------------------------------------- ledger


class LedgerAccount(Base):
    """key examples: user:<id>:collection, user:<id>:in_transit, wallet:<id>,
    system:external, system:fees."""

    __tablename__ = "ledger_accounts"

    id: Mapped[str] = _id()
    key: Mapped[str] = mapped_column(String(100), unique=True)
    user_id: Mapped[str | None] = mapped_column(ForeignKey("users.id"), index=True)
    code: Mapped[str] = mapped_column(String(16))  # collection | in_transit | savings | external | fees
    wallet_id: Mapped[str | None] = mapped_column(ForeignKey("wallets.id"))
    name: Mapped[str] = mapped_column(String(100))
    # No stored balance: balances are always derived from ledger_lines (see services/ledger.py).
    created_at: Mapped[datetime] = _created()


class JournalEntry(Base):
    __tablename__ = "journal_entries"

    id: Mapped[str] = _id()
    reference: Mapped[str] = mapped_column(String(150), unique=True)  # makes posting idempotent
    kind: Mapped[str] = mapped_column(String(32))
    description: Mapped[str] = mapped_column(String(300))
    user_id: Mapped[str | None] = mapped_column(ForeignKey("users.id"), index=True)
    cycle_id: Mapped[str | None] = mapped_column(ForeignKey("pay_cycles.id"))
    payout_id: Mapped[str | None] = mapped_column(ForeignKey("payouts.id"))
    payin_id: Mapped[str | None] = mapped_column(ForeignKey("pay_ins.id"))
    created_at: Mapped[datetime] = _created()

    lines: Mapped[list["LedgerLine"]] = relationship(back_populates="entry", order_by="LedgerLine.amount_kobo")


class LedgerLine(Base):
    __tablename__ = "ledger_lines"

    id: Mapped[str] = _id()
    entry_id: Mapped[str] = mapped_column(ForeignKey("journal_entries.id"), index=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("ledger_accounts.id"), index=True)
    amount_kobo: Mapped[int] = mapped_column(BigInteger)  # signed; lines of an entry sum to 0
    balance_after_kobo: Mapped[int] = mapped_column(BigInteger)

    entry: Mapped[JournalEntry] = relationship(back_populates="lines")
    account: Mapped[LedgerAccount] = relationship()


# ---------------------------------------------------------------- money movement


class PayIn(Base):
    __tablename__ = "pay_ins"

    id: Mapped[str] = _id()
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    wallet_id: Mapped[str] = mapped_column(ForeignKey("wallets.id"))
    provider_reference: Mapped[str] = mapped_column(String(150), unique=True)
    amount_kobo: Mapped[int] = mapped_column(BigInteger)
    sender_name: Mapped[str | None] = mapped_column(String(200))
    is_test: Mapped[bool | None] = mapped_column(Boolean, default=False)  # admin-initiated test pay-in
    sender_account: Mapped[str | None] = mapped_column(String(20))
    sender_bank_code: Mapped[str | None] = mapped_column(String(10))
    cycle_id: Mapped[str | None] = mapped_column(ForeignKey("pay_cycles.id"), index=True)
    received_at: Mapped[datetime] = _created()


class PayCycle(Base):
    __tablename__ = "pay_cycles"
    __table_args__ = (UniqueConstraint("user_id", "period_key", name="uq_cycle_user_period"),)

    id: Mapped[str] = _id()
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    period_key: Mapped[str] = mapped_column(String(150))  # credit:<first pay-in id> or manual:<idempotency key>
    trigger: Mapped[str] = mapped_column(String(16))  # credit (automatic) | manual | admin
    # pending | successful | partially_completed | failed
    status: Mapped[str] = mapped_column(String(20), default="pending")
    base_kobo: Mapped[int] = mapped_column(BigInteger, default=0)
    allocated_kobo: Mapped[int] = mapped_column(BigInteger, default=0)
    remainder_kobo: Mapped[int] = mapped_column(BigInteger, default=0)
    created_at: Mapped[datetime] = _created()
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    payouts: Mapped[list["Payout"]] = relationship(back_populates="cycle", order_by="Payout.created_at")

    def _sum(self, destination_type: str) -> int:
        return sum(p.amount_kobo for p in self.payouts if p.status == "success" and p.destination_type == destination_type)

    @property
    def to_wallets_kobo(self) -> int:
        return self._sum("wallet")

    @property
    def to_beneficiaries_kobo(self) -> int:
        return self._sum("beneficiary")

    @property
    def in_flight_kobo(self) -> int:
        return sum(p.amount_kobo for p in self.payouts if p.status in ("pending", "retrying"))


class Payout(Base):
    __tablename__ = "payouts"

    id: Mapped[str] = _id()
    cycle_id: Mapped[str] = mapped_column(ForeignKey("pay_cycles.id"), index=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    rule_id: Mapped[str] = mapped_column(ForeignKey("split_rules.id"))
    rule_name: Mapped[str] = mapped_column(String(100))
    destination_type: Mapped[str] = mapped_column(String(16))
    beneficiary_id: Mapped[str | None] = mapped_column(ForeignKey("beneficiaries.id"))
    wallet_id: Mapped[str | None] = mapped_column(ForeignKey("wallets.id"))
    recipient: Mapped[dict | None] = mapped_column(JSON)  # snapshot at send time
    amount_kobo: Mapped[int] = mapped_column(BigInteger)  # the amount the rule asked for
    available_kobo: Mapped[int | None] = mapped_column(BigInteger)  # funds left when the rule's turn came
    fee_kobo: Mapped[int] = mapped_column(BigInteger, default=0)
    # pending | retrying -> success | failed | reversed ; or skipped (with the reason in failure_reason)
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    reference: Mapped[str] = mapped_column(String(100), unique=True)
    provider_id: Mapped[str | None] = mapped_column(String(64))
    failure_reason: Mapped[str | None] = mapped_column(String(300))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    cycle: Mapped[PayCycle] = relationship(back_populates="payouts")

    @property
    def requested_kobo(self) -> int:
        return self.amount_kobo

    @property
    def allocated_kobo(self) -> int:
        """What the rule actually got: nothing if it was skipped, failed or reversed."""
        return self.amount_kobo if self.status in ("pending", "retrying", "success") else 0


# ---------------------------------------------------------------- platform


class WebhookEvent(Base):
    __tablename__ = "webhook_events"

    id: Mapped[str] = _id()
    provider: Mapped[str] = mapped_column(String(16))
    event_id: Mapped[str] = mapped_column(String(100), unique=True)
    event_type: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict] = mapped_column(JSON)
    received_at: Mapped[datetime] = _created()
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error: Mapped[str | None] = mapped_column(String(500))


class Notification(Base):
    __tablename__ = "notifications"

    id: Mapped[str] = _id()
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    kind: Mapped[str] = mapped_column(String(40))
    title: Mapped[str] = mapped_column(String(150))
    body: Mapped[str] = mapped_column(Text)
    data: Mapped[dict | None] = mapped_column(JSON)
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created()


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id: Mapped[str] = _id()
    user_id: Mapped[str | None] = mapped_column(ForeignKey("users.id"), index=True)
    action: Mapped[str] = mapped_column(String(60))
    target_type: Mapped[str | None] = mapped_column(String(40))
    target_id: Mapped[str | None] = mapped_column(String(64))
    ip: Mapped[str | None] = mapped_column(String(64))
    details: Mapped[dict | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = _created()
