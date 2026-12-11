"""Request/response models. All amounts are integer kobo (NGN x 100)."""
import re
from datetime import date, datetime
from typing import Generic, Literal, TypeVar

from pydantic import AliasChoices, BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator

T = TypeVar("T")


class ORM(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class Page(BaseModel, Generic[T]):
    items: list[T]
    total: int
    limit: int
    offset: int


class Message(BaseModel):
    message: str


# ---------------------------------------------------------------- auth

def _strong(pw: str) -> str:
    if len(pw) < 8 or not re.search(r"[A-Za-z]", pw) or not re.search(r"\d", pw):
        raise ValueError("Password needs at least 8 characters, including a letter and a digit")
    return pw


_NAME = r"^[^\d@<>]{1,100}$"


class SignupIn(BaseModel):
    first_name: str = Field(min_length=1, max_length=100, pattern=_NAME)
    last_name: str = Field(min_length=1, max_length=100, pattern=_NAME)
    email: EmailStr
    password: str = Field(min_length=8, max_length=128,
                          description="At least 8 characters, including a letter and a digit")
    confirm_password: str = Field(max_length=128)

    _pw = field_validator("password")(_strong)

    @model_validator(mode="after")
    def _match(self):
        if self.password != self.confirm_password:
            raise ValueError("Password and confirm password do not match")
        return self


class EmailCodeIn(BaseModel):
    code: str = Field(pattern=r"^\d{6}$", description="The 6-digit code from the verification email")


class LoginIn(BaseModel):
    email: EmailStr
    password: str = Field(max_length=128)


class RefreshIn(BaseModel):
    refresh_token: str = Field(max_length=200)


class TokenOut(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int
    session_id: str


class ForgotPasswordIn(BaseModel):
    email: EmailStr


class ResetPasswordIn(BaseModel):
    token: str = Field(max_length=200)
    new_password: str = Field(min_length=8, max_length=128)

    _pw = field_validator("new_password")(_strong)


class ChangePasswordIn(BaseModel):
    current_password: str = Field(max_length=128)
    new_password: str = Field(min_length=8, max_length=128)

    _pw = field_validator("new_password")(_strong)


class SessionOut(ORM):
    id: str
    user_agent: str | None
    ip: str | None
    created_at: datetime
    last_used_at: datetime
    expires_at: datetime
    current: bool = False


class UserOut(ORM):
    id: str
    email: str
    email_verified: bool
    first_name: str | None
    last_name: str | None
    full_name: str
    country: str | None
    phone: str | None
    kyc_tier: int
    kyc_id_type: str | None
    kyc_id_last4: str | None
    expected_salary_day: int | None
    expected_income_kobo: int | None
    auto_split_on_credit: bool
    created_at: datetime


class ProfileUpdateIn(BaseModel):
    first_name: str | None = Field(default=None, min_length=1, max_length=100, pattern=_NAME)
    last_name: str | None = Field(default=None, min_length=1, max_length=100, pattern=_NAME)
    country: str | None = Field(default=None, pattern=r"^[A-Za-z]{2}$", description="See GET /v1/countries")
    phone: str | None = Field(default=None, max_length=20,
                              description="Validated for the country and stored as +<dial code><number>")


class IdDocumentOut(BaseModel):
    id_type: str
    label: str
    pattern: str
    hint: str


class CountryOut(BaseModel):
    code: str
    name: str
    currency: str
    dial_code: str
    id_documents: list[IdDocumentOut] = Field(description="Choose one")
    extra_fields: list[str] = Field(description="Further identity fields this jurisdiction needs")
    liveness: Literal["required", "optional"]
    verification_available: bool = Field(description="False: configured but not launched yet")


class NotificationTopic(BaseModel):
    key: str
    description: str
    email: bool


class NotificationPrefsOut(BaseModel):
    optional: list[NotificationTopic]
    mandatory: list[str] = Field(description="Always sent; can't be switched off")
    channels: dict[str, str] = Field(description="Channel availability at launch")


class NotificationPrefsIn(BaseModel):
    email: dict[str, bool] = Field(description="Topic key -> on/off, e.g. {\"receipts\": false}")


class OnboardingStep(BaseModel):
    key: Literal["email", "profile", "identity", "liveness", "salary_account", "salary_date", "destination", "rule"]
    title: str
    status: Literal["done", "todo", "blocked", "optional"]
    action: str | None = Field(description="The endpoint that completes the step")


class OnboardingOut(BaseModel):
    complete: bool = Field(description="Every required step is done")
    can_transact: bool = Field(description="Verified, with a salary account: financial actions are unlocked")
    next_step: OnboardingStep | None
    steps: list[OnboardingStep]
    restricted_until_verified: list[str]


class PayScheduleIn(BaseModel):
    expected_salary_day: int | None = Field(
        default=None, ge=1, le=31, validation_alias=AliasChoices("expected_salary_day", "pay_day"),
        description="Day of the month salary normally arrives (Lagos). In shorter months the last day is used. "
                    "An estimate for display and reminders: it never starts a split by itself.")
    expected_income_kobo: int | None = Field(default=None, gt=0)
    auto_split_on_credit: bool = Field(True, description="Split automatically as soon as salary is confirmed")


# ---------------------------------------------------------------- KYC

class IdentityIn(BaseModel):
    id_type: str = Field(description="One of the country's id_documents (Nigeria: bvn or nin)")
    id_number: str = Field(min_length=5, max_length=40)
    country: str | None = Field(None, pattern=r"^[A-Za-z]{2}$",
                                description="Optional; must match your profile country, which picks the provider")


class LivenessIn(BaseModel):
    selfie_image: str = Field(min_length=100, max_length=8_000_000, description="Base64 JPEG (data URI allowed)")


class KycStatusOut(BaseModel):
    status: Literal["not_started", "in_progress", "pending_review", "action_required", "approved", "rejected",
                    "reverification_required"] = Field(
        description="Overall KYC status. approved only once every mandatory check has passed")
    country: str | None
    verification_status: Literal["pending", "in_review", "approved", "rejected"]
    liveness_status: Literal["pending", "in_review", "approved", "rejected"]
    tier: int
    id_type: str | None
    id_last4: str | None
    verified_name: str | None
    can_receive: bool
    can_disburse: bool
    daily_payout_limit_kobo: int
    next_step: str | None


class KycCheckOut(ORM):
    id: str
    check_type: str
    status: str = Field(description="approved | rejected | error (provider unavailable, not an outcome)")
    id_last4: str | None
    summary: dict | None
    failure_reason: str | None
    created_at: datetime


# ---------------------------------------------------------------- wallets / accounts

WalletCategory = Literal["savings", "emergency", "rent", "bills", "education", "travel", "investment", "other"]
BeneficiaryCategory = Literal["family", "personal", "rent", "utilities", "education", "bills", "other"]


class WalletIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    category: WalletCategory
    target_kobo: int | None = Field(default=None, gt=0, description="Optional and informational: never locks funds")
    description: str | None = Field(default=None, max_length=300)


class WalletUpdateIn(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    category: WalletCategory | None = None
    target_kobo: int | None = Field(default=None, gt=0, description="Send null to remove the target")
    description: str | None = Field(default=None, max_length=300)


class LinkedRule(BaseModel):
    id: str
    name: str
    status: str
    kind: str
    amount_kobo: int | None
    basis_points: int | None
    priority: int


class WalletOut(ORM):
    id: str
    kind: str
    name: str
    category: str | None
    description: str | None
    target_kobo: int | None
    target_progress_percent: float | None = Field(None, description="Balance / target, when a target is set")
    rule: LinkedRule | None = Field(None, description="The wallet's split rule; null means create one")
    provider_status: str
    account_number: str | None
    bank_name: str | None
    account_name: str | None
    failure_reason: str | None
    balance_kobo: int = 0
    created_at: datetime


class ReconcileOut(BaseModel):
    ledger_balance_kobo: int
    provider_available_kobo: int | None
    provider_in_transit_kobo: int | None
    in_transit_kobo: int
    matches: bool | None
    note: str


# ---------------------------------------------------------------- beneficiaries

class BeneficiaryIn(BaseModel):
    label: str = Field(min_length=1, max_length=100, description="Beneficiary name")
    category: BeneficiaryCategory
    narration: str | None = Field(default=None, max_length=60, description="Sent with each transfer")
    bank_code: str = Field(pattern=r"^\d{3,6}$")
    account_number: str = Field(pattern=r"^\d{10}$")
    account_name: str | None = Field(
        default=None, max_length=200,
        description="Only used in test mode when the provider cannot look the account up",
    )


class BeneficiaryUpdateIn(BaseModel):
    label: str | None = Field(default=None, min_length=1, max_length=100)
    category: BeneficiaryCategory | None = None
    narration: str | None = Field(default=None, max_length=60)
    bank_code: str | None = Field(default=None, pattern=r"^\d{3,6}$")
    account_number: str | None = Field(default=None, pattern=r"^\d{10}$",
                                       description="With bank_code: the new account is looked up again")
    account_name: str | None = Field(default=None, max_length=200, description="Test mode only, as on create")


class BeneficiaryOut(ORM):
    id: str
    label: str
    category: str | None
    narration: str | None
    bank_code: str
    bank_name: str | None
    account_number: str = Field(description="Masked (******6789) unless ?reveal=true on the detail view")
    account_name: str
    name_verified: bool
    rule: LinkedRule | None = None
    created_at: datetime


class WalletMovementIn(BaseModel):
    amount_kobo: int = Field(gt=0)


class WalletMovementOut(ORM):
    id: str
    wallet_id: str
    amount_kobo: int
    fee_kobo: int
    status: str = Field(description="pending | success | failed")
    reference: str
    failure_reason: str | None
    created_at: datetime
    completed_at: datetime | None


class MoveQuoteOut(BaseModel):
    source_wallet: str
    destination: str = Field(description="Your salary account")
    amount_kobo: int
    fee_kobo: int
    available_kobo: int
    allowed: bool
    reason: str | None


class BankOut(BaseModel):
    code: str
    name: str


# ---------------------------------------------------------------- rules

class RuleIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    kind: Literal["fixed", "percentage"]
    amount_kobo: int | None = Field(default=None, gt=0)
    basis_points: int | None = Field(default=None, gt=0, le=10_000, description="1000 = 10%")
    destination_type: Literal["beneficiary", "wallet"]
    beneficiary_id: str | None = None
    wallet_id: str | None = None
    priority: int = Field(ge=1, le=10, description="1 runs first, 10 last; ties go to the older rule")

    @model_validator(mode="after")
    def _shape(self):
        if self.kind == "fixed" and (self.amount_kobo is None or self.basis_points is not None):
            raise ValueError("A fixed rule needs amount_kobo and no basis_points")
        if self.kind == "percentage" and (self.basis_points is None or self.amount_kobo is not None):
            raise ValueError("A percentage rule needs basis_points and no amount_kobo")
        if self.destination_type == "beneficiary" and (not self.beneficiary_id or self.wallet_id):
            raise ValueError("A beneficiary rule needs beneficiary_id only")
        if self.destination_type == "wallet" and (not self.wallet_id or self.beneficiary_id):
            raise ValueError("A wallet rule needs wallet_id only")
        return self


class RuleOut(ORM):
    id: str
    name: str
    kind: str
    amount_kobo: int | None
    basis_points: int | None
    destination_type: str
    beneficiary_id: str | None
    wallet_id: str | None
    priority: int
    status: Literal["draft", "active", "paused"]
    created_at: datetime
    updated_at: datetime
    destination_name: str | None = None
    destination_category: str | None = None
    can_execute: bool = False
    blocked_reason: str | None = Field(None, description="Why this rule would not run right now, if it would not")


class RuleDetailOut(RuleOut):
    executions: list["PayoutOut"] = Field(description="This rule's results in past splits, newest first")


class PreviewLine(BaseModel):
    rule_id: str
    rule_name: str
    requested_kobo: int
    available_kobo: int = Field(description="Funds left when this rule's turn came")
    amount_kobo: int
    status: str
    reason: str | None


class PreviewOut(BaseModel):
    source: Literal["amount", "expected_income", "unsplit_income"] = "amount"
    base_kobo: int
    allocated_kobo: int
    remainder_kobo: int
    lines: list[PreviewLine]


# ---------------------------------------------------------------- cycles / money

class PayoutOut(ORM):
    id: str
    cycle_id: str
    rule_id: str
    rule_name: str
    destination_type: str
    beneficiary_id: str | None
    wallet_id: str | None
    recipient: dict | None
    amount_kobo: int = Field(description="Same as requested_kobo")
    requested_kobo: int
    available_kobo: int | None = Field(description="Funds left when this rule's turn came")
    allocated_kobo: int = Field(description="What the rule actually got (0 if skipped, failed or reversed)")
    fee_kobo: int
    status: str = Field(description="pending | retrying | success | failed | reversed | skipped")
    reference: str
    failure_reason: str | None
    attempts: int
    created_at: datetime
    completed_at: datetime | None


class CycleOut(ORM):
    id: str
    period_key: str
    trigger: str = Field(description="credit (automatic, on confirmed salary) | manual (Run Now) | admin (test pay-in)")
    status: str = Field(description="pending | successful | partially_completed | failed")
    base_kobo: int = Field(description="Salary split in this execution")
    allocated_kobo: int = Field(description="Reserved for rules when the split ran")
    remainder_kobo: int
    to_wallets_kobo: int = Field(description="Delivered to wallets")
    to_beneficiaries_kobo: int = Field(description="Delivered to beneficiaries")
    in_flight_kobo: int = Field(description="Awaiting the bank")
    created_at: datetime
    completed_at: datetime | None


class CycleDetailOut(CycleOut):
    payouts: list[PayoutOut]


class PayInOut(ORM):
    id: str
    provider_reference: str
    amount_kobo: int
    sender_name: str | None
    sender_account: str | None
    cycle_id: str | None
    received_at: datetime


class LineOut(BaseModel):
    account: str
    account_name: str
    amount_kobo: int
    balance_after_kobo: int


class TransactionOut(BaseModel):
    id: str
    reference: str
    kind: str = Field(description="Ledger entry kind")
    type: str = Field(description="salary_received | wallet_allocation | beneficiary_transfer | wallet_to_salary | "
                                  "fee | refund | reversal | adjustment")
    description: str
    amount_kobo: int = Field(description="Net effect on this user's money (collection + savings)")
    status: str = Field(description="pending | retrying | success | failed | reversed (the payout's status for "
                                    "payout entries; income and adjustments are success)")
    source: str | None
    destination: str | None
    category: str | None = Field(description="salary, wallet or beneficiary")
    rule_id: str | None
    rule_name: str | None
    provider_reference: str | None
    fee_kobo: int
    failure_reason: str | None
    receipt_available: bool = Field(description="GET /v1/payouts/{payout_id}/receipt (format=pdf to download)")
    cycle_id: str | None
    payout_id: str | None
    pay_in_id: str | None
    created_at: datetime
    lines: list[LineOut]


class BalanceOut(BaseModel):
    account: str
    name: str
    wallet_id: str | None
    balance_kobo: int


class BalancesOut(BaseModel):
    currency: str = "NGN"
    total_kobo: int
    accounts: list[BalanceOut]


class StatementLine(BaseModel):
    date: datetime
    reference: str
    description: str
    amount_kobo: int
    balance_after_kobo: int


class StatementOut(BaseModel):
    account: str
    name: str
    from_date: datetime
    to_date: datetime
    opening_balance_kobo: int
    closing_balance_kobo: int
    total_in_kobo: int
    total_out_kobo: int
    lines: list[StatementLine]


class ReceiptOut(BaseModel):
    receipt_number: str
    status: str
    amount_kobo: int
    fee_kobo: int
    destination: dict | None
    rule_name: str
    cycle_id: str
    created_at: datetime
    completed_at: datetime | None
    provider_reference: str
    failure_reason: str | None


class NotificationOut(ORM):
    id: str
    kind: str
    title: str
    body: str
    data: dict | None
    read_at: datetime | None
    created_at: datetime


class AuditOut(ORM):
    id: str
    action: str
    target_type: str | None
    target_id: str | None
    ip: str | None
    details: dict | None
    created_at: datetime


# ---------------------------------------------------------------- dashboard & export

class DashboardVerification(BaseModel):
    verification_status: str
    liveness_status: str
    tier: int
    daily_payout_limit_kobo: int
    used_today_kobo: int
    next_step: str | None


class NextSplitOut(BaseModel):
    automatic: bool = Field(description="Splits run as soon as salary is confirmed")
    expected_salary_date: date | None = Field(description="Expected, not confirmed (Lagos)")
    expected_split_date: date | None = Field(description="The split follows the salary, once it arrives")
    salary_status: Literal["received", "awaited", "expected", "not_set"] = Field(
        description="received this month | awaited (expected date passed, nothing yet) | expected | not_set")
    unsplit_income_kobo: int = Field(description="Confirmed income not yet split")
    run_now_available: bool
    active_rules: int
    expected_income_kobo: int | None


class CollectionDetails(BaseModel):
    bank_name: str | None
    account_number: str | None
    account_name: str | None
    status: str


class PeriodSummary(BaseModel):
    label: str = Field(description="e.g. 'December 2026 (Lagos)'")
    from_date: date
    salary_received_kobo: int = Field(description="Confirmed income only; internal moves are never counted")
    allocated_kobo: int = Field(description="Delivered by splits (successful only)")
    to_wallets_kobo: int
    to_beneficiaries_kobo: int
    pending_kobo: int = Field(description="Sent and awaiting the bank: not counted as delivered")


class DashboardOut(BaseModel):
    this_month: PeriodSummary
    salary_remaining_kobo: int = Field(description="Balance of the salary (collection) account")
    total_wallet_balance_kobo: int
    wallets: list[WalletOut]
    onboarding: OnboardingOut = Field(description="Setup prompts: what is left and what stays locked until verified")
    verification: DashboardVerification
    balances: BalancesOut
    collection_account: CollectionDetails | None
    next_split: NextSplitOut
    last_cycle: CycleOut | None
    recent_activity: list[TransactionOut]
    unread_notifications: int


RuleDetailOut.model_rebuild()


class WalletDetailOut(WalletOut):
    total_allocated_kobo: int = Field(description="Received from salary splits, all time")
    total_moved_to_salary_kobo: int = Field(description="Moved back to the salary account, all time")
    pending_kobo: int = Field(description="Moves back to the salary account still awaiting confirmation")
    available_kobo: int = Field(description="Balance minus pending moves")
    recent_activity: list[TransactionOut]
    movements: list[WalletMovementOut]


class BeneficiaryDetailOut(BeneficiaryOut):
    total_sent_kobo: int
    transfers: list[PayoutOut] = Field(description="Recent transfers, newest first; full list at "
                                                   "GET /v1/payouts?beneficiary_id=")


# ---------------------------------------------------------------- admin

class AdminLoginIn(BaseModel):
    email: EmailStr
    password: str = Field(max_length=128)


class AdminTokenOut(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int
    session_id: str


class AdminOut(ORM):
    id: str
    email: str
    first_name: str | None
    last_name: str | None
    phone: str | None
    created_at: datetime


class AdminProfileIn(BaseModel):
    first_name: str | None = Field(default=None, min_length=1, max_length=100)
    last_name: str | None = Field(default=None, min_length=1, max_length=100)
    phone: str | None = Field(default=None, pattern=r"^\+?\d{10,14}$")


class AdminOverviewOut(BaseModel):
    total_users: int
    verified_users: int
    unverified_users: int
    eligible_for_test_pay_in: int
    total_salary_received_kobo: int = Field(description="Confirmed salary receipts, excluding admin test pay-ins")
    total_test_pay_ins_kobo: int = Field(description="Admin-initiated test pay-ins (kept separate)")
    salary_receipts: int
    split_executions: int


class AdminUserRow(BaseModel):
    id: str
    email: str
    full_name: str
    country: str | None
    email_verified: bool
    verification_status: str = Field(description="The user's overall KYC status")
    kyc_tier: int
    salary_account_status: str | None
    eligible_for_pay_in: bool
    ineligible_reason: str | None
    created_at: datetime


class AdminSalaryTx(BaseModel):
    id: str
    user_id: str
    user_email: str
    amount_kobo: int
    provider_reference: str
    sender_name: str | None
    is_test: bool
    received_at: datetime
    cycle_id: str | None
    split_status: str = Field(description="unsplit | pending | successful | partially_completed | failed")


class AdminRuleRow(RuleOut):
    executions: int
    last_result: str | None


class AdminUserDetail(BaseModel):
    user: AdminUserRow
    phone: str | None
    expected_salary_day: int | None
    salary_account: WalletOut | None
    wallets: list[WalletOut]
    beneficiaries: list[BeneficiaryOut]
    rules: list[AdminRuleRow]
    salary_transactions: list[AdminSalaryTx]
    executions: list[CycleOut]


class PayInReviewOut(BaseModel):
    user: AdminUserRow
    salary_account: WalletOut | None
    active_rules: list[RuleOut]
    preview: PreviewOut | None = Field(description="Filled when amount_kobo is given")


class AdminPayInIn(BaseModel):
    user_id: str
    amount_kobo: int = Field(gt=0, le=100_000_000_00)


class AdminRunOut(BaseModel):
    id: str
    admin_email: str
    user_id: str
    user_email: str
    amount_kobo: int = Field(description="Submitted")
    confirmed_kobo: int = Field(description="Confirmed by the provider (0 until then)")
    reference: str
    status: str = Field(description="submitted | confirmed | failed: the pay-in. The split has its own status")
    error: str | None
    created_at: datetime
    split: CycleDetailOut | None = Field(description="Each rule's requested and allocated amount, destination, "
                                                     "status or skip reason, and the remaining salary")
