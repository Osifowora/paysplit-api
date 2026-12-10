"""Double-entry ledger.

Every movement is a JournalEntry whose lines sum to zero. Account balances are
kept on the account row (updated under a row lock in the same transaction) so
reads are cheap; `verify_balances` recomputes them from the lines.

Sign convention: a positive line increases the account. `system:external`
represents the outside world and goes negative as money enters PaySplit.
"""
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.errors import AppError
from app.models import JournalEntry, LedgerAccount, LedgerLine, Wallet


def _get_or_create(db: Session, key: str, **fields) -> LedgerAccount:
    acct = db.scalar(select(LedgerAccount).where(LedgerAccount.key == key))
    if acct is None:
        acct = LedgerAccount(key=key, **fields)
        db.add(acct)
        db.flush()
    return acct


def system_account(db: Session, code: str) -> LedgerAccount:
    return _get_or_create(db, f"system:{code}", code=code, name=f"System {code}")


def collection_account(db: Session, user_id: str) -> LedgerAccount:
    return _get_or_create(db, f"user:{user_id}:collection", user_id=user_id, code="collection", name="Collection")


def in_transit_account(db: Session, user_id: str) -> LedgerAccount:
    return _get_or_create(db, f"user:{user_id}:in_transit", user_id=user_id, code="in_transit", name="In transit")


def savings_account(db: Session, wallet: Wallet) -> LedgerAccount:
    return _get_or_create(
        db, f"wallet:{wallet.id}", user_id=wallet.user_id, code="savings", wallet_id=wallet.id, name=wallet.name
    )


def post_entry(
    db: Session,
    *,
    reference: str,
    kind: str,
    description: str,
    lines: list[tuple[LedgerAccount, int]],
    user_id: str | None = None,
    cycle_id: str | None = None,
    payout_id: str | None = None,
    payin_id: str | None = None,
) -> JournalEntry:
    """Post a balanced entry. Posting the same reference twice returns the first entry."""
    existing = db.scalar(select(JournalEntry).where(JournalEntry.reference == reference))
    if existing is not None:
        return existing
    lines = [(a, amt) for a, amt in lines if amt != 0]
    if not lines:
        raise AppError(500, "ledger_error", "An entry needs at least one non-zero line")
    if sum(amt for _, amt in lines) != 0:
        raise AppError(500, "ledger_error", "Entry does not balance")

    # Lock the affected accounts in a fixed order so concurrent posts can't deadlock.
    ids = sorted({a.id for a, _ in lines})
    locked = {
        a.id: a
        for a in db.scalars(select(LedgerAccount).where(LedgerAccount.id.in_(ids)).with_for_update())
    }

    entry = JournalEntry(
        reference=reference,
        kind=kind,
        description=description,
        user_id=user_id,
        cycle_id=cycle_id,
        payout_id=payout_id,
        payin_id=payin_id,
    )
    db.add(entry)
    db.flush()
    for acct, amt in lines:
        a = locked[acct.id]
        a.balance_kobo = int(a.balance_kobo) + int(amt)
        db.add(LedgerLine(entry_id=entry.id, account_id=a.id, amount_kobo=amt, balance_after_kobo=a.balance_kobo))
    db.flush()
    return entry


def verify_balances(db: Session, user_id: str | None = None) -> list[dict]:
    """Accounts whose stored balance differs from the sum of their lines (should be empty)."""
    q = (
        select(LedgerAccount, func.coalesce(func.sum(LedgerLine.amount_kobo), 0))
        .outerjoin(LedgerLine, LedgerLine.account_id == LedgerAccount.id)
        .group_by(LedgerAccount.id)
    )
    if user_id:
        q = q.where(LedgerAccount.user_id == user_id)
    return [
        {"account": a.key, "stored": a.balance_kobo, "computed": int(total)}
        for a, total in db.execute(q)
        if int(total) != a.balance_kobo
    ]


def trial_balance(db: Session) -> int:
    """Sum of every line in the system. Must always be 0: money is never created or lost."""
    return int(db.scalar(select(func.coalesce(func.sum(LedgerLine.amount_kobo), 0))))
