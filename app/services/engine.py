"""Pay-ins, pay cycles and payouts: where the split engine meets the ledger and HePaid.

Safety properties:
- One automatic cycle per user per month: UNIQUE(user_id, period_key).
- A pay-in is split at most once: it is claimed (cycle_id set) under a row lock.
- Each payout has a deterministic reference `ps.<cycle>.<rule>` that is also its
  HePaid idempotency key, so a retry can never create a second transfer.
- Unknown outcomes (timeouts, 5xx) leave the payout `pending` to be retried
  with the same key; only definite answers move money in the ledger.
"""
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import LAGOS_TZ, get_settings
from app.errors import AppError
from app.models import Beneficiary, PayCycle, PayIn, Payout, SplitRule, User, Wallet, utcnow
from app.services import ledger
from app.services.hepaid import HePaidClient, HePaidError
from app.services.notify import naira, notify
from app.services.split_engine import RuleInput, plan_split
from app.services.wallets import get_collection_wallet

log = logging.getLogger("paysplit.engine")

ACTIVE_PAYOUT_STATES = ("pending", "processing", "succeeded")


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def lagos_now() -> datetime:
    return datetime.now(LAGOS_TZ)


def period_key_for(dt: datetime) -> str:
    return dt.astimezone(LAGOS_TZ).strftime("%Y-%m")


def tier_daily_limit(tier: int) -> int:
    s = get_settings()
    return {1: s.tier1_daily_payout_limit_kobo, 2: s.tier2_daily_payout_limit_kobo}.get(tier, 0)


# ---------------------------------------------------------------- pay-ins


def record_payin(db: Session, wallet: Wallet, txn: dict) -> PayIn | None:
    """Record a credit to a collection wallet. Returns None for duplicates/non-final credits."""
    ref = txn.get("reference") or txn.get("id")
    if not ref or (txn.get("status") and txn.get("status") != "Succeeded"):
        return None
    if db.scalar(select(PayIn).where(PayIn.provider_reference == ref)):
        return None
    amount = int(txn.get("amountPaid") or txn.get("amount") or 0)
    if amount <= 0:
        return None
    sender = txn.get("sender") or {}
    payin = PayIn(
        user_id=wallet.user_id,
        wallet_id=wallet.id,
        provider_reference=ref,
        amount_kobo=amount,
        sender_name=sender.get("accountName"),
        sender_account=sender.get("accountNumber"),
        sender_bank_code=sender.get("bankCode"),
    )
    db.add(payin)
    db.flush()
    ledger.post_entry(
        db,
        reference=f"payin:{ref}",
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


INCOME_TYPES = ("TopUp", "Credit")


def sync_collection_credits(db: Session, hepaid: HePaidClient, wallet: Wallet) -> list[PayIn]:
    """Polling fallback for when HePaid webhooks are not configured: read the wallet statement and
    record top-ups we have not seen. Only used when no webhook secret is set, so the two paths never
    both record the same credit."""
    data = hepaid.list_wallet_transactions(wallet.provider_reference) or {}
    new = []
    for item in data.get("items") or []:
        # TopUp = bank transfer into the account number; Credit = wallet credit from an employer's
        # HePaid balance. Our own movements use "ps." references and are never income.
        ref = str(item.get("reference") or item.get("id") or "")
        if item.get("type") not in INCOME_TYPES or int(item.get("amount") or 0) <= 0 or ref.startswith("ps."):
            continue
        payin = record_payin(db, wallet, {"reference": item.get("reference") or item.get("id"),
                                          "status": "Succeeded", "amount": int(item["amount"]),
                                          "sender": item.get("sender") or {}})
        if payin:
            new.append(payin)
    db.commit()
    return new


def webhooks_configured() -> bool:
    return bool(get_settings().hepaid_webhook_secret)


# ---------------------------------------------------------------- cycles


def run_cycle(db: Session, hepaid: HePaidClient, user: User, trigger: str, period_key: str) -> PayCycle:
    """Split all unsplit income for this user. Idempotent per (user, period_key)."""
    if user.kyc_tier < 1:
        raise AppError(403, "kyc_required", "Disbursement is blocked until your identity is verified")
    collection_wallet = get_collection_wallet(db, user.id)
    if collection_wallet is None:
        raise AppError(409, "no_collection_account", "Open a collection account first")

    existing = db.scalar(select(PayCycle).where(PayCycle.user_id == user.id, PayCycle.period_key == period_key))
    if existing is not None:
        return existing

    payins = list(
        db.scalars(
            select(PayIn).where(PayIn.user_id == user.id, PayIn.cycle_id.is_(None)).with_for_update()
        )
    )
    base = sum(p.amount_kobo for p in payins)
    if base <= 0:
        db.rollback()
        raise AppError(409, "nothing_to_split", "There is no new income to split")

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

    rules = list(
        db.scalars(
            select(SplitRule).where(
                SplitRule.user_id == user.id, SplitRule.active.is_(True), SplitRule.deleted_at.is_(None)
            )
        )
    )
    by_id = {r.id: r for r in rules}
    plan = plan_split(
        base,
        [RuleInput(r.id, r.kind, r.priority, r.amount_kobo, r.basis_points, r.created_at) for r in rules],
        get_settings().min_transfer_kobo,
    )

    limit = tier_daily_limit(user.kyc_tier)
    day_start = lagos_now().replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    used_today = int(
        db.scalar(
            select(func.coalesce(func.sum(Payout.amount_kobo), 0)).where(
                Payout.user_id == user.id,
                Payout.destination_type == "beneficiary",
                Payout.status.in_(ACTIVE_PAYOUT_STATES),
                Payout.created_at >= day_start,
            )
        )
    )

    collection = ledger.collection_account(db, user.id)
    transit = ledger.in_transit_account(db, user.id)
    allocated = 0
    pending: list[Payout] = []
    for alloc in plan.allocations:
        rule = by_id[alloc.rule_id]
        status = "pending" if alloc.status == "allocated" else "skipped"
        reason = alloc.reason
        recipient = None
        if rule.destination_type == "beneficiary":
            ben = db.get(Beneficiary, rule.beneficiary_id) if rule.beneficiary_id else None
            if ben is None or ben.deleted_at is not None:
                status, reason = "skipped", "destination_unavailable"
            else:
                recipient = {"bank_code": ben.bank_code, "bank_name": ben.bank_name,
                             "account_number": ben.account_number, "account_name": ben.account_name}
                if status == "pending":
                    if used_today + alloc.amount_kobo > limit:
                        status, reason = "skipped", "tier_limit"
                    else:
                        used_today += alloc.amount_kobo
        else:
            w = db.get(Wallet, rule.wallet_id) if rule.wallet_id else None
            if w is None or w.archived_at is not None or w.provider_status != "Active":
                status, reason = "skipped", "destination_unavailable"
            else:
                recipient = {"wallet_name": w.name, "wallet_reference": w.provider_reference}

        payout = Payout(
            cycle_id=cycle.id, user_id=user.id, rule_id=rule.id, rule_name=rule.name,
            destination_type=rule.destination_type, beneficiary_id=rule.beneficiary_id, wallet_id=rule.wallet_id,
            recipient=recipient, amount_kobo=alloc.requested_kobo, status=status, failure_reason=reason,
            reference=f"ps.{cycle.id}.{rule.id}",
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
    db.commit()

    for payout in pending:
        dispatch_payout(db, hepaid, payout)
    refresh_cycle(db, cycle)
    return cycle


def refresh_cycle(db: Session, cycle: PayCycle) -> None:
    db.refresh(cycle)
    states = [p.status for p in cycle.payouts if p.status != "skipped"]
    if any(s in ("pending", "processing") for s in states):
        new = "processing"
    elif not states or all(s == "succeeded" for s in states):
        new = "completed"
    elif all(s in ("failed", "reversed") for s in states):
        new = "failed"
    else:
        new = "partially_failed"
    first_finish = new != "processing" and cycle.completed_at is None
    cycle.status = new
    if first_finish:
        cycle.completed_at = utcnow()
        user = db.get(User, cycle.user_id)
        sent = sum(p.amount_kobo for p in cycle.payouts if p.status == "succeeded")
        notify(db, user, "split.completed" if new == "completed" else "split.finished_with_issues",
               "Your split is done" if new == "completed" else "Your split finished with issues",
               f"PaySplit split {naira(cycle.base_kobo)}: {naira(sent)} delivered, "
               f"{naira(cycle.remainder_kobo)} left in your collection account. Status: {new}.",
               {"cycle_id": cycle.id})
    db.commit()


# ---------------------------------------------------------------- payouts


def dispatch_payout(db: Session, hepaid: HePaidClient, payout: Payout) -> None:
    if payout.status != "pending":
        return
    collection_wallet = get_collection_wallet(db, payout.user_id)
    payout.attempts += 1
    db.commit()
    narration = f"PaySplit {payout.rule_name}"
    try:
        if payout.destination_type == "beneficiary":
            r = payout.recipient or {}
            data = hepaid.create_transfer(
                reference=payout.reference, amount=payout.amount_kobo, narration=narration,
                bank_code=r["bank_code"], account_number=r["account_number"], account_name=r["account_name"],
                bank_name=r.get("bank_name"), source_wallet=collection_wallet.provider_reference,
            )
        else:
            target = db.get(Wallet, payout.wallet_id)
            data = hepaid.credit_wallet(
                wallet_reference=target.provider_reference, reference=payout.reference,
                amount=payout.amount_kobo, narration=narration,
                source_wallet_reference=collection_wallet.provider_reference,
            )
            data = {**(data or {}), "status": "Succeeded"}  # wallet credits settle in the request
    except HePaidError as e:
        if e.retryable:
            payout.failure_reason = f"will retry: {e.code}"[:300]
            db.commit()
            log.warning("Payout %s retryable error %s", payout.id, e)
            return
        if e.code == "duplicate_reference":
            # Already created at HePaid under this reference: read its real state.
            if payout.destination_type == "beneficiary":
                try:
                    data = hepaid.get_transfer(payout.reference)
                except HePaidError as e2:
                    payout.failure_reason = f"lookup failed: {e2.code}"[:300]
                    db.commit()
                    return
            else:
                data = {"status": "Succeeded"}
        else:
            fail_payout(db, payout, f"{e.code}: {e.message}")
            return
    apply_provider_state(db, payout, data or {})


def apply_provider_state(db: Session, payout: Payout, data: dict) -> None:
    """Apply a HePaid transfer/credit state (from a response, a lookup or a webhook)."""
    payout.provider_id = data.get("id") or payout.provider_id
    fee = int(data.get("fee") or 0)
    status = data.get("status")
    if fee and not payout.fee_kobo and status != "Failed":
        payout.fee_kobo = fee
        ledger.post_entry(
            db, reference=f"payout:{payout.id}:fee", kind="transfer_fee",
            description=f"Transfer fee for {payout.rule_name}",
            lines=[(ledger.collection_account(db, payout.user_id), -fee), (ledger.system_account(db, "fees"), fee)],
            user_id=payout.user_id, cycle_id=payout.cycle_id, payout_id=payout.id,
        )
    if status in ("Pending", "Processing"):
        if payout.status == "pending":
            payout.status = "processing"
        db.commit()
    elif status == "Succeeded":
        _settle(db, payout)
    elif status == "Failed":
        fail_payout(db, payout, data.get("failureReason") or "Transfer failed at the provider", commit=False)
    elif status == "Reversed":
        _reverse(db, payout, data.get("failureReason") or "Transfer was reversed")
    db.commit()
    refresh_cycle(db, payout.cycle)


def _settle(db: Session, payout: Payout) -> None:
    if payout.status in ("succeeded", "failed", "reversed"):
        return
    dest = (ledger.system_account(db, "external") if payout.destination_type == "beneficiary"
            else ledger.savings_account(db, db.get(Wallet, payout.wallet_id)))
    ledger.post_entry(
        db, reference=f"payout:{payout.id}:settle", kind="payout_settled",
        description=f"Paid {payout.rule_name}",
        lines=[(ledger.in_transit_account(db, payout.user_id), -payout.amount_kobo), (dest, payout.amount_kobo)],
        user_id=payout.user_id, cycle_id=payout.cycle_id, payout_id=payout.id,
    )
    payout.status = "succeeded"
    payout.failure_reason = None
    payout.completed_at = utcnow()


def fail_payout(db: Session, payout: Payout, reason: str, commit: bool = True) -> None:
    if payout.status in ("failed", "reversed", "skipped"):
        return
    if payout.status == "succeeded":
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
    source = (ledger.system_account(db, "external") if payout.status == "succeeded"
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


def run_scheduled(db: Session, hepaid: HePaidClient, now: datetime | None = None) -> dict:
    """Called by the cron endpoint: due pay-day cycles, retries and status polling."""
    now = now or lagos_now()
    report = {"credits_found": 0, "cycles_started": 0, "cycles_skipped": 0, "payouts_retried": 0,
              "payouts_polled": 0, "errors": []}

    if not webhooks_configured():
        for wallet in db.scalars(select(Wallet).where(Wallet.kind == "collection",
                                                      Wallet.provider_status == "Active")).all():
            try:
                found = sync_collection_credits(db, hepaid, wallet)
            except HePaidError as e:
                report["errors"].append({"wallet_id": wallet.id, "code": e.code})
                continue
            report["credits_found"] += len(found)

    # Users with income not yet split. Auto-split users are included too, so a split that was cut
    # short (e.g. a serverless function frozen after answering a webhook) is picked up here.
    started = utcnow()
    users = db.scalars(
        select(User).join(PayIn, PayIn.user_id == User.id).where(PayIn.cycle_id.is_(None)).distinct()
    ).all()
    for user in users:
        if user.auto_split_on_credit:
            trigger = "credit"
        elif user.pay_day and user.pay_day <= now.day:
            trigger = "schedule"
        else:
            continue
        try:
            cycle = run_cycle(db, hepaid, user, trigger, period_key_for(now))
            if _aware(cycle.created_at) >= started:
                report["cycles_started"] += 1
        except AppError as e:
            db.rollback()
            report["cycles_skipped"] += 1
            report["errors"].append({"user_id": user.id, "code": e.code})

    cutoff = utcnow() - timedelta(seconds=30)
    for payout in db.scalars(select(Payout).where(Payout.status == "pending", Payout.updated_at < cutoff)).all():
        dispatch_payout(db, hepaid, payout)
        report["payouts_retried"] += 1

    cutoff = utcnow() - timedelta(minutes=2)
    for payout in db.scalars(
        select(Payout).where(Payout.status == "processing", Payout.destination_type == "beneficiary",
                             Payout.updated_at < cutoff)
    ).all():
        try:
            apply_provider_state(db, payout, hepaid.get_transfer(payout.reference) or {})
            report["payouts_polled"] += 1
        except HePaidError as e:
            report["errors"].append({"payout_id": payout.id, "code": e.code})
    return report
