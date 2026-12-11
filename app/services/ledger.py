"""Double-entry ledger.

Every movement is a JournalEntry whose lines sum to zero. Entries are append-only: nothing is
updated or deleted, and corrections are new entries (release, reversal, fee refund).

Balances are derived from the lines, never stored and mutated: `balance` and `balances` sum them.
Each line also records the account's running balance after it, computed while the account row is
locked, so concurrent posts to one account are serialised.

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
    running = balances(db, ids)
    for acct, amt in lines:
        running[acct.id] += int(amt)
        db.add(LedgerLine(entry_id=entry.id, account_id=locked[acct.id].id, amount_kobo=amt,
                          balance_after_kobo=running[acct.id]))
    db.flush()
    return entry


def balances(db: Session, account_ids) -> dict[str, int]:
    """Derived balances: the sum of each account's lines."""
    ids = list(account_ids)
    out = {i: 0 for i in ids}
    if ids:
        rows = db.execute(select(LedgerLine.account_id, func.sum(LedgerLine.amount_kobo))
                          .where(LedgerLine.account_id.in_(ids)).group_by(LedgerLine.account_id))
        out.update({aid: int(total) for aid, total in rows})
    return out


def balance(db: Session, account: LedgerAccount) -> int:
    return balances(db, [account.id])[account.id]


NEVER_NEGATIVE = ("collection", "in_transit", "savings", "fees")


def verify_balances(db: Session, user_id: str | None = None) -> list[dict]:
    """Accounts in an impossible state (should be empty): user money and fees can never be negative.
    Only system:external, the outside world, goes negative as money enters PaySplit."""
    q = (
        select(LedgerAccount, func.coalesce(func.sum(LedgerLine.amount_kobo), 0))
        .outerjoin(LedgerLine, LedgerLine.account_id == LedgerAccount.id)
        .where(LedgerAccount.code.in_(NEVER_NEGATIVE))
        .group_by(LedgerAccount.id)
    )
    if user_id:
        q = q.where(LedgerAccount.user_id == user_id)
    return [{"account": a.key, "balance": int(total)} for a, total in db.execute(q) if int(total) < 0]


def trial_balance(db: Session) -> int:
    """Sum of every line in the system. Must always be 0: money is never created or lost."""
    return int(db.scalar(select(func.coalesce(func.sum(LedgerLine.amount_kobo), 0))))
