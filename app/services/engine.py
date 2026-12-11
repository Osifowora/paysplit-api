"""Pay-ins, pay cycles and payouts: where the split engine meets the ledger and the payment port.

The engine knows providers only through app.providers.base (PaymentProvider and its normalised
records), never a vendor client. Payout statuses: pending | retrying | success | failed | reversed | skipped.

Safety properties:
- Splits start only when income is confirmed (a recorded pay-in) or the user asks (Run Now). The
  expected salary date is an estimate for display and reminders; it never starts a split.
- A pay-in is split at most once: it is claimed (cycle_id set) under a row lock. An automatic cycle is
  keyed by its first pay-in (`credit:<id>`) and a manual one by its Idempotency-Key, both UNIQUE per user.
- Each payout has a deterministic reference `ps.<cycle>.<rule>` that is also the provider's
  idempotency key, so a retry can never create a second transfer.
- Unknown outcomes (timeouts, 5xx) mark the payout `retrying`; it is sent again with the same
  key. Only definite answers move money in the ledger.
"""
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import LAGOS_TZ, get_settings
from app.errors import AppError
from app.models import Beneficiary, Notification, PayCycle, PayIn, Payout, SplitRule, User, Wallet, utcnow
from app.services import ledger
from app.providers.base import BankRecipient, IncomingCredit, PaymentProvider, ProviderError, TransferResult
from app.services.notify import naira, notify, receipt_number
from app.services.split_engine import RuleInput, plan_split
from app.services.wallets import get_collection_wallet

log = logging.getLogger("paysplit.engine")

ACTIVE_PAYOUT_STATES = ("pending", "retrying", "success")  # count towards daily limits
IN_FLIGHT = ("pending", "retrying")


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def lagos_now() -> datetime:
    return datetime.now(LAGOS_TZ)


def payouts_used_today(db: Session, user_id: str) -> int:
    """Beneficiary payouts counted against today's (Lagos) tier limit."""
    day_start = lagos_now().replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    return int(db.scalar(select(func.coalesce(func.sum(Payout.amount_kobo), 0)).where(
        Payout.user_id == user_id, Payout.destination_type == "beneficiary",
        Payout.status.in_(ACTIVE_PAYOUT_STATES), Payout.created_at >= day_start)))


def _on_day(month_start: datetime, day: int) -> datetime:
    """`day` of that month, or the month's last day when it is shorter (31 -> 30 Apr, 28/29 Feb)."""
    last = ((month_start + timedelta(days=32)).replace(day=1) - timedelta(days=1)).day
    return month_start.replace(day=min(day, last))


def expected_date_in_month(pay_day: int, now: datetime) -> datetime:
    today = now.astimezone(LAGOS_TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    return _on_day(today.replace(day=1), pay_day)


def next_pay_date(pay_day: int, now: datetime) -> datetime:
    """The next expected salary date (Lagos): this month's, or next month's once it has passed."""
    today = now.astimezone(LAGOS_TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    this_month = _on_day(today.replace(day=1), pay_day)
    if today <= this_month:
        return this_month
    return _on_day((today.replace(day=1) + timedelta(days=32)).replace(day=1), pay_day)


def salary_status(db: Session, user: User, now: datetime) -> str:
    """received (income arrived this month) | awaited (expected date passed, nothing yet) | expected | not_set."""
    month_start = now.astimezone(LAGOS_TZ).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if db.scalar(select(PayIn.id).where(PayIn.user_id == user.id,
                                        PayIn.received_at >= month_start.astimezone(timezone.utc)).limit(1)):
        return "received"
    if not user.pay_day:
        return "not_set"
    return "awaited" if now.astimezone(LAGOS_TZ) >= expected_date_in_month(user.pay_day, now) else "expected"


def tier_daily_limit(tier: int) -> int:
    s = get_settings()
    return {1: s.tier1_daily_payout_limit_kobo, 2: s.tier2_daily_payout_limit_kobo}.get(tier, 0)


# ---------------------------------------------------------------- pay-ins


def record_payin(db: Session, wallet: Wallet, credit: IncomingCredit) -> PayIn | None:
    """Record a credit to a collection account once. Returns None if it was already recorded."""
    if credit.amount_kobo <= 0 or db.scalar(select(PayIn).where(PayIn.provider_reference == credit.reference)):
        return None
    amount = credit.amount_kobo
    payin = PayIn(
        user_id=wallet.user_id,
        wallet_id=wallet.id,
        provider_reference=credit.reference,
        amount_kobo=amount,
        sender_name=credit.sender_name,
        sender_account=credit.sender_account,
        sender_bank_code=credit.sender_bank_code,
        is_test=credit.reference.startswith("admintest."),
    )
    db.add(payin)
    db.flush()
    ledger.post_entry(
        db,
        reference=f"payin:{credit.reference}",
        kind="pay_in",
        description=f"Income received from {payin.sender_name or 'bank transfer'}",
        lines=[(ledger.system_account(db, "external"), -amount), (ledger.collection_account(db, wallet.user_id), amount)],
        user_id=wallet.user_id,
        payin_id=payin.id,
    )
    user = db.get(User, wallet.user_id)
    notify(db, user, "payin.received", "Income received",
           f"{naira(amount)} arrived in your PaySplit collection account.", {"pay_in_id": payin.id})
    return payin


def sync_collection_credits(db: Session, payments: PaymentProvider, wallet: Wallet) -> list[PayIn]:
    """Polling fallback for when webhooks are not configured: read the account's credits and record the
    ones we have not seen. Only used when webhooks are off, so the two paths never both record a credit."""
    new = [p for p in (record_payin(db, wallet, c) for c in payments.list_incoming_credits(wallet.provider_reference))
           if p]
    db.commit()
    return new


# ---------------------------------------------------------------- cycles


def unsplit_income(db: Session, user_id: str) -> int:
    """Confirmed income not yet split: what Run Now would share out."""
    return int(db.scalar(select(func.coalesce(func.sum(PayIn.amount_kobo), 0)).where(
        PayIn.user_id == user_id, PayIn.cycle_id.is_(None))))


def active_rules(db: Session, user_id: str) -> list[SplitRule]:
    return list(db.scalars(select(SplitRule).where(
        SplitRule.user_id == user_id, SplitRule.status == "active", SplitRule.deleted_at.is_(None))))


def recipient_for(db: Session, rule: SplitRule) -> dict | None:
    """Snapshot of where the rule pays, or None if the destination can't receive money now."""
    if rule.destination_type == "beneficiary":
        ben = db.get(Beneficiary, rule.beneficiary_id) if rule.beneficiary_id else None
        if ben is None or ben.deleted_at is not None:
            return None
        return {"bank_code": ben.bank_code, "bank_name": ben.bank_name, "account_number": ben.account_number,
                "account_name": ben.account_name, "narration": ben.narration}
    w = db.get(Wallet, rule.wallet_id) if rule.wallet_id else None
    if w is None or w.archived_at is not None or w.provider_status != "active":
        return None
    return {"wallet_name": w.name, "wallet_reference": w.provider_reference}


def evaluate_split(db: Session, user: User, base: int, rules: list[SplitRule] | None = None):
    """The plan for `base`, with every check the real run applies (destination, daily limit). Used by
    run_cycle and by the Run Now preview, so the preview shows exactly what would happen."""
    rules = active_rules(db, user.id) if rules is None else rules
    by_id = {r.id: r for r in rules}
    room = [tier_daily_limit(user.kyc_tier) - payouts_used_today(db, user.id)]

    def check(rinput: RuleInput, amount: int) -> str | None:
        rule = by_id[rinput.rule_id]
        if recipient_for(db, rule) is None:
            return "destination_unavailable"
        if rule.destination_type == "beneficiary":
            if amount > room[0]:
                return "tier_limit"
            room[0] -= amount
        return None

    plan = plan_split(base, [RuleInput(r.id, r.kind, r.priority, r.amount_kobo, r.basis_points, r.created_at)
                             for r in rules], get_settings().min_transfer_kobo, check)
    return by_id, plan


def run_cycle(db: Session, payments: PaymentProvider, user: User, trigger: str,
              period_key: str | None = None) -> PayCycle:
    """Split all confirmed, not-yet-split income for this user. Idempotent: a manual run per Idempotency-Key
    (`period_key`), an automatic run per first pay-in (`period_key=None`)."""
    if user.kyc_tier < 1:
        raise AppError(403, "kyc_required", "Splitting is blocked until your identity is verified")
    collection_wallet = get_collection_wallet(db, user.id)
    if collection_wallet is None:
        raise AppError(409, "no_collection_account", "Open a collection account first")

    if period_key is not None:
        existing = db.scalar(select(PayCycle).where(PayCycle.user_id == user.id, PayCycle.period_key == period_key))
        if existing is not None:
            return existing

    payins = list(
        db.scalars(
            select(PayIn).where(PayIn.user_id == user.id, PayIn.cycle_id.is_(None))
            .order_by(PayIn.received_at, PayIn.id).with_for_update()
        )
    )
    base = sum(p.amount_kobo for p in payins)
    if base <= 0:
        db.rollback()
        raise AppError(409, "nothing_to_split", "There is no new income to split")
    period_key = period_key or f"credit:{payins[0].id}"

    cycle = PayCycle(user_id=user.id, period_key=period_key, trigger=trigger, base_kobo=base)
    try:
        with db.begin_nested():
            db.add(cycle)
            db.flush()
    except IntegrityError:
        db.rollback()
        existing = db.scalar(select(PayCycle).where(PayCycle.user_id == user.id, PayCycle.period_key == period_key))
        if existing is None:
            raise
        return existing

    for p in payins:
        p.cycle_id = cycle.id

    by_id, plan = evaluate_split(db, user, base)
    collection = ledger.collection_account(db, user.id)
    transit = ledger.in_transit_account(db, user.id)
    allocated = 0
    pending: list[Payout] = []
    for alloc in plan.allocations:
        rule = by_id[alloc.rule_id]
        status = "pending" if alloc.status == "allocated" else "skipped"
        payout = Payout(
            cycle_id=cycle.id, user_id=user.id, rule_id=rule.id, rule_name=rule.name,
            destination_type=rule.destination_type, beneficiary_id=rule.beneficiary_id, wallet_id=rule.wallet_id,
            recipient=recipient_for(db, rule), amount_kobo=alloc.requested_kobo, available_kobo=alloc.available_kobo,
            status=status, failure_reason=alloc.reason, reference=f"ps.{cycle.id}.{rule.id}",
        )
        db.add(payout)
        db.flush()
        if status == "pending":
            allocated += payout.amount_kobo
            ledger.post_entry(
                db, reference=f"payout:{payout.id}:reserve", kind="payout_reserve",
                description=f"Reserved for {rule.name}",
                lines=[(collection, -payout.amount_kobo), (transit, payout.amount_kobo)],
                user_id=user.id, cycle_id=cycle.id, payout_id=payout.id,
            )
            pending.append(payout)

    cycle.allocated_kobo = allocated
    cycle.remainder_kobo = base - allocated
    short = [a for a in plan.allocations if a.reason == "insufficient_funds"]
    if short:
        names = ", ".join(f"{by_id[a.rule_id].name} (needed {naira(a.requested_kobo)}, {naira(a.available_kobo)} "
                          f"left)" for a in short)
        notify(db, user, "split.insufficient_funds", "Not enough income for every rule",
               f"This split had {naira(base)} to share. These rules were skipped because the money ran out: "
               f"{names}. Rules are paid in priority order; adjust them or the amounts if this keeps happening.",
               {"cycle_id": cycle.id})
    db.commit()

    for payout in pending:
        dispatch_payout(db, payments, payout)
    refresh_cycle(db, cycle)
    return cycle


def cycle_status(states: list[str]) -> str:
    """PRD statuses: pending while anything awaits the bank; successful when every rule succeeded;
    partially_completed when some succeeded and others were skipped or failed; failed when none did."""
    if any(s in IN_FLIGHT for s in states):
        return "pending"
    succeeded = sum(1 for s in states if s == "success")
    if succeeded == len(states):
        return "successful"  # includes a cycle with no active rules: everything stays in the account
    return "partially_completed" if succeeded else "failed"


def refresh_cycle(db: Session, cycle: PayCycle) -> None:
    db.refresh(cycle)
    new = cycle_status([p.status for p in cycle.payouts])
    first_finish = new != "pending" and cycle.completed_at is None
    cycle.status = new
    if first_finish:
        cycle.completed_at = utcnow()
        user = db.get(User, cycle.user_id)
        sent = sum(p.amount_kobo for p in cycle.payouts if p.status == "success")
        notify(db, user, "split.completed" if new == "successful" else "split.finished_with_issues",
               "Your split is done" if new == "successful" else "Your split finished with issues",
               f"PaySplit split {naira(cycle.base_kobo)}: {naira(sent)} delivered, "
               f"{naira(cycle.base_kobo - sent)} left in your collection account. "
               f"Status: {new.replace('_', ' ')}.",
               {"cycle_id": cycle.id})
    db.commit()


# ---------------------------------------------------------------- payouts


def dispatch_payout(db: Session, payments: PaymentProvider, payout: Payout) -> None:
    """Send (or re-send, with the same reference) one payout."""
    if payout.status not in IN_FLIGHT:
        return
    collection_wallet = get_collection_wallet(db, payout.user_id)
    payout.attempts += 1
    db.commit()
    narration = (payout.recipient or {}).get("narration") or f"PaySplit {payout.rule_name}"
    try:
        if payout.destination_type == "beneficiary":
            r = payout.recipient or {}
            result = payments.transfer(
                payout.reference, payout.amount_kobo, narration,
                BankRecipient(r["bank_code"], r["account_number"], r["account_name"], r.get("bank_name")),
                collection_wallet.provider_reference,
            )
        else:
            target = db.get(Wallet, payout.wallet_id)
            result = payments.move_to_wallet(payout.reference, payout.amount_kobo, narration,
                                             collection_wallet.provider_reference, target.provider_reference)
    except ProviderError as e:
        if e.retryable:
            if payout.status != "retrying":  # tell the user once, not on every attempt
                notify(db, db.get(User, payout.user_id), "transfer.retrying", "A transfer is being retried",
                       f"{naira(payout.amount_kobo)} to {payout.rule_name} hit a temporary problem at the bank "
                       f"network. PaySplit will retry it automatically; it cannot be paid twice.",
                       {"payout_id": payout.id})
            payout.status = "retrying"
            payout.failure_reason = f"will retry: {e.code}"[:300]
            db.commit()
            log.warning("Payout %s retryable error %s", payout.id, e.code)
            refresh_cycle(db, payout.cycle)
            return
        fail_payout(db, payout, f"{e.code}: {e.message}")
        return
    apply_transfer_result(db, payout, result)


def apply_transfer_result(db: Session, payout: Payout, result: TransferResult) -> None:
    """Apply a normalised transfer state (from a response, a status lookup or a webhook)."""
    payout.provider_id = result.provider_id or payout.provider_id
    if result.fee_kobo and not payout.fee_kobo and result.status != "failed":
        payout.fee_kobo = result.fee_kobo
        ledger.post_entry(
            db, reference=f"payout:{payout.id}:fee", kind="transfer_fee",
            description=f"Transfer fee for {payout.rule_name}",
            lines=[(ledger.collection_account(db, payout.user_id), -result.fee_kobo),
                   (ledger.system_account(db, "fees"), result.fee_kobo)],
            user_id=payout.user_id, cycle_id=payout.cycle_id, payout_id=payout.id,
        )
    if result.status == "pending":
        if payout.status == "retrying":
            payout.status = "pending"
            payout.failure_reason = None
    elif result.status == "success":
        _settle(db, payout)
    elif result.status == "failed":
        fail_payout(db, payout, result.failure_reason or "Transfer failed at the provider", commit=False)
    elif result.status == "reversed":
        _reverse(db, payout, result.failure_reason or "Transfer was reversed")
    db.commit()
    refresh_cycle(db, payout.cycle)


def _settle(db: Session, payout: Payout) -> None:
    if payout.status in ("success", "failed", "reversed"):
        return
    dest = (ledger.system_account(db, "external") if payout.destination_type == "beneficiary"
            else ledger.savings_account(db, db.get(Wallet, payout.wallet_id)))
    ledger.post_entry(
        db, reference=f"payout:{payout.id}:settle", kind="payout_settled",
        description=f"Paid {payout.rule_name}",
        lines=[(ledger.in_transit_account(db, payout.user_id), -payout.amount_kobo), (dest, payout.amount_kobo)],
        user_id=payout.user_id, cycle_id=payout.cycle_id, payout_id=payout.id,
    )
    payout.status = "success"
    payout.failure_reason = None
    payout.completed_at = utcnow()
    r = payout.recipient or {}
    to = (f"{r.get('account_name')} · {r.get('bank_name') or r.get('bank_code')} ·····{str(r.get('account_number'))[-4:]}"
          if payout.destination_type == "beneficiary" else f"your {r.get('wallet_name', 'savings')} wallet")
    notify(db, db.get(User, payout.user_id), "payout.receipt", f"Receipt {receipt_number(payout.id)}",
           f"Receipt {receipt_number(payout.id)}\nRule: {payout.rule_name}\nAmount: {naira(payout.amount_kobo)}\n"
           f"Fee: {naira(payout.fee_kobo)}\nTo: {to}\nReference: {payout.reference}\n"
           f"Completed: {utcnow().astimezone(LAGOS_TZ):%d %b %Y %H:%M} (Lagos)", {"payout_id": payout.id})


def fail_payout(db: Session, payout: Payout, reason: str, commit: bool = True) -> None:
    if payout.status in ("failed", "reversed", "skipped"):
        return
    if payout.status == "success":
        _reverse(db, payout, reason)
    else:
        collection = ledger.collection_account(db, payout.user_id)
        ledger.post_entry(
            db, reference=f"payout:{payout.id}:release", kind="payout_released",
            description=f"Returned: {payout.rule_name} failed",
            lines=[(ledger.in_transit_account(db, payout.user_id), -payout.amount_kobo),
                   (collection, payout.amount_kobo)],
            user_id=payout.user_id, cycle_id=payout.cycle_id, payout_id=payout.id,
        )
        if payout.fee_kobo:  # a failed transfer returns its fee too
            ledger.post_entry(
                db, reference=f"payout:{payout.id}:fee-refund", kind="transfer_fee_refund",
                description=f"Fee returned for {payout.rule_name}",
                lines=[(ledger.system_account(db, "fees"), -payout.fee_kobo), (collection, payout.fee_kobo)],
                user_id=payout.user_id, cycle_id=payout.cycle_id, payout_id=payout.id,
            )
        payout.status = "failed"
        payout.failure_reason = reason[:300]
        payout.completed_at = utcnow()
        user = db.get(User, payout.user_id)
        notify(db, user, "transfer.failed", "A transfer failed",
               f"{naira(payout.amount_kobo)} to {payout.rule_name} failed ({reason[:120]}). "
               f"The money is back in your collection account.", {"payout_id": payout.id})
    if commit:
        db.commit()
        refresh_cycle(db, payout.cycle)


def _reverse(db: Session, payout: Payout, reason: str) -> None:
    if payout.status in ("reversed", "failed", "skipped"):
        return
    source = (ledger.system_account(db, "external") if payout.status == "success"
              else ledger.in_transit_account(db, payout.user_id))
    ledger.post_entry(
        db, reference=f"payout:{payout.id}:reversal", kind="payout_reversed",
        description=f"Reversed: {payout.rule_name}",
        lines=[(source, -payout.amount_kobo), (ledger.collection_account(db, payout.user_id), payout.amount_kobo)],
        user_id=payout.user_id, cycle_id=payout.cycle_id, payout_id=payout.id,
    )
    payout.status = "reversed"
    payout.failure_reason = reason[:300]
    payout.completed_at = utcnow()
    user = db.get(User, payout.user_id)
    notify(db, user, "transfer.reversed", "A transfer was reversed",
           f"{naira(payout.amount_kobo)} to {payout.rule_name} was reversed and returned to your collection "
           f"account.", {"payout_id": payout.id})


# ---------------------------------------------------------------- scheduled work


def run_scheduled(db: Session, payments: PaymentProvider, now: datetime | None = None) -> dict:
    """Called by the cron endpoint: unsplit income, retries, status polling and scheduled notices."""
    now = now or lagos_now()
    report = {"credits_found": 0, "cycles_started": 0, "cycles_skipped": 0, "payouts_retried": 0,
              "payouts_polled": 0, "notices_sent": 0, "errors": []}

    if not payments.webhooks_enabled:
        for wallet in db.scalars(select(Wallet).where(Wallet.kind == "collection",
                                                      Wallet.provider_status == "active")).all():
            try:
                found = sync_collection_credits(db, payments, wallet)
            except ProviderError as e:
                report["errors"].append({"wallet_id": wallet.id, "code": e.code})
                continue
            report["credits_found"] += len(found)

    # Confirmed income not yet split, for users with automatic splitting on. This catches a split that was
    # cut short (e.g. a serverless function frozen after answering a webhook). The expected salary date
    # plays no part: only income that has actually arrived is split.
    started = utcnow()
    users = db.scalars(
        select(User).join(PayIn, PayIn.user_id == User.id)
        .where(PayIn.cycle_id.is_(None), User.auto_split_on_credit.is_(True), User.kyc_tier >= 1).distinct()
    ).all()
    for user in users:
        try:
            cycle = run_cycle(db, payments, user, "credit")
            if _aware(cycle.created_at) >= started:
                report["cycles_started"] += 1
        except AppError as e:
            db.rollback()
            report["cycles_skipped"] += 1
            report["errors"].append({"user_id": user.id, "code": e.code})

    report["notices_sent"] = send_scheduled_notices(db, now)

    # Not yet accepted by the provider (temporary error, or the process stopped mid-send): send again.
    cutoff = utcnow() - timedelta(seconds=30)
    resend = db.scalars(select(Payout).where(
        Payout.updated_at < cutoff,
        (Payout.status == "retrying") | ((Payout.status == "pending") & Payout.provider_id.is_(None)),
    )).all()
    for payout in resend:
        dispatch_payout(db, payments, payout)
        report["payouts_retried"] += 1

    # Accepted but not final: ask the provider (fallback for missed webhooks).
    cutoff = utcnow() - timedelta(minutes=2)
    for payout in db.scalars(
        select(Payout).where(Payout.status == "pending", Payout.provider_id.is_not(None),
                             Payout.destination_type == "beneficiary", Payout.updated_at < cutoff)
    ).all():
        try:
            apply_transfer_result(db, payout, payments.get_transfer(payout.reference))
            report["payouts_polled"] += 1
        except ProviderError as e:
            report["errors"].append({"payout_id": payout.id, "code": e.code})
    return report


# ---------------------------------------------------------------- scheduled notices


def _already_sent(db: Session, user_id: str, kind: str, key: str, value: str) -> bool:
    """Was this notice (e.g. the reminder for pay date 2026-12-25) already sent? Checks recent ones only."""
    recent = utcnow() - timedelta(days=62)
    rows = db.scalars(select(Notification.data).where(
        Notification.user_id == user_id, Notification.kind == kind, Notification.created_at >= recent)).all()
    return any((d or {}).get(key) == value for d in rows)


def send_scheduled_notices(db: Session, now: datetime) -> int:
    """Reminders the day before the expected salary date, and last month's summary (from the 1st).
    The job runs often, so each notice is sent at most once per day / month."""
    now = now.astimezone(LAGOS_TZ)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    month_start = today.replace(day=1)
    sent = 0

    tomorrow = today + timedelta(days=1)
    pay_date = f"{tomorrow:%Y-%m-%d}"
    for user in db.scalars(select(User).where(User.pay_day.is_not(None), User.kyc_tier >= 1)).all():
        if next_pay_date(user.pay_day, today) != tomorrow or _already_sent(db, user.id, "split.upcoming",
                                                                           "pay_date", pay_date):
            continue
        rules = len(active_rules(db, user.id))
        notify(db, user, "split.upcoming", "Salary expected tomorrow",
               f"Your salary is expected tomorrow. When it arrives in your PaySplit account, it will be split "
               f"across {rules} active rule(s). Review them now if anything has changed. (This is an estimate: "
               f"nothing is split until the money is actually received.)", {"pay_date": pay_date})
        sent += 1

    prev_start = (month_start - timedelta(days=1)).replace(day=1)
    since, until = prev_start.astimezone(timezone.utc), month_start.astimezone(timezone.utc)
    for user in db.scalars(select(User).join(PayCycle, PayCycle.user_id == User.id).where(
            PayCycle.created_at >= since, PayCycle.created_at < until).distinct()).all():
        if _already_sent(db, user.id, "split.monthly_summary", "month", f"{prev_start:%Y-%m}"):
            continue
        cycles = db.scalars(select(PayCycle).where(PayCycle.user_id == user.id, PayCycle.created_at >= since,
                                                   PayCycle.created_at < until)).all()
        payouts = [p for c in cycles for p in c.payouts]
        income = sum(c.base_kobo for c in cycles)
        paid = sum(p.amount_kobo for p in payouts if p.status == "success" and p.destination_type == "beneficiary")
        saved = sum(p.amount_kobo for p in payouts if p.status == "success" and p.destination_type == "wallet")
        fees = sum(p.fee_kobo for p in payouts if p.status == "success")
        failed = sum(1 for p in payouts if p.status in ("failed", "reversed"))
        skipped = sum(1 for p in payouts if p.status == "skipped")
        notify(db, user, "split.monthly_summary", f"Your {prev_start:%B %Y} summary",
               f"{prev_start:%B %Y} at a glance:\nIncome split: {naira(income)} in {len(cycles)} cycle(s)\n"
               f"Sent to people: {naira(paid)}\nSaved: {naira(saved)}\nFees: {naira(fees)}\n"
               f"Failed transfers: {failed}\nSkipped rules: {skipped}\n"
               f"Download the full statement from GET /v1/statements.",
               {"month": f"{prev_start:%Y-%m}"})
        sent += 1
    db.commit()
    return sent
