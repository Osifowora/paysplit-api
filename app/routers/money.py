import csv
import io
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.db import get_db
from app.deps import _aware, client_ip, get_current_user
from app.errors import AppError, not_found
from app.models import (
    JournalEntry,
    LedgerAccount,
    LedgerLine,
    Notification,
    PayCycle,
    PayIn,
    Payout,
    User,
    Wallet,
    utcnow,
)
from app.schemas import (
    BalanceOut,
    BalancesOut,
    CycleDetailOut,
    CycleOut,
    LineOut,
    Message,
    NotificationOut,
    Page,
    PayInOut,
    PayoutOut,
    ReceiptOut,
    StatementLine,
    StatementOut,
    TransactionOut,
)
from app.services.engine import run_cycle
from app.providers.registry import payment_provider
from app.services.notify import receipt_number
from app.services.notify import audit

router = APIRouter(prefix="/v1")

USER_FACING = ("collection", "savings")


# ---------------------------------------------------------------- cycles

@router.post("/cycles/run", response_model=CycleDetailOut, tags=["Pay cycles"])
def run_now(request: Request, idempotency_key: str = Header(..., alias="Idempotency-Key", min_length=8, max_length=100),
            user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Split all income received since the last split, now. Repeating a request with the same
    Idempotency-Key returns the same cycle instead of running again."""
    cycle = run_cycle(db, payment_provider(), user, "manual", f"manual:{idempotency_key}")
    audit(db, "cycle.manual_run", user_id=user.id, target_type="cycle", target_id=cycle.id, ip=client_ip(request))
    db.commit()
    db.refresh(cycle)
    return cycle


@router.get("/cycles", response_model=Page[CycleOut], tags=["Pay cycles"])
def list_cycles(limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0),
                user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    q = select(PayCycle).where(PayCycle.user_id == user.id)
    total = db.scalar(select(func.count()).select_from(q.subquery()))
    items = db.scalars(q.order_by(PayCycle.created_at.desc()).limit(limit).offset(offset)).all()
    return Page(items=items, total=total, limit=limit, offset=offset)


@router.get("/cycles/{cycle_id}", response_model=CycleDetailOut, tags=["Pay cycles"])
def get_cycle(cycle_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    c = db.scalar(select(PayCycle).options(selectinload(PayCycle.payouts)).where(PayCycle.id == cycle_id))
    if c is None or c.user_id != user.id:
        raise not_found("Cycle")
    return c


@router.get("/pay-ins", response_model=Page[PayInOut], tags=["Pay cycles"])
def list_payins(limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0),
                user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Income received into the collection account."""
    q = select(PayIn).where(PayIn.user_id == user.id)
    total = db.scalar(select(func.count()).select_from(q.subquery()))
    items = db.scalars(q.order_by(PayIn.received_at.desc()).limit(limit).offset(offset)).all()
    return Page(items=items, total=total, limit=limit, offset=offset)


@router.get("/payouts", response_model=Page[PayoutOut], tags=["Pay cycles"])
def list_payouts(status: str | None = Query(None), limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0),
                 user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    q = select(Payout).where(Payout.user_id == user.id)
    if status:
        q = q.where(Payout.status == status)
    total = db.scalar(select(func.count()).select_from(q.subquery()))
    items = db.scalars(q.order_by(Payout.created_at.desc()).limit(limit).offset(offset)).all()
    return Page(items=items, total=total, limit=limit, offset=offset)


@router.get("/payouts/{payout_id}/receipt", response_model=ReceiptOut, tags=["Transactions"])
def payout_receipt(payout_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    p = db.get(Payout, payout_id)
    if p is None or p.user_id != user.id or p.status == "skipped":
        raise not_found("Receipt")
    return ReceiptOut(
        receipt_number=receipt_number(p.id), status=p.status, amount_kobo=p.amount_kobo, fee_kobo=p.fee_kobo,
        destination=p.recipient, rule_name=p.rule_name, cycle_id=p.cycle_id, created_at=p.created_at,
        completed_at=p.completed_at, provider_reference=p.reference, failure_reason=p.failure_reason,
    )


# ---------------------------------------------------------------- balances & history

def _user_accounts(db: Session, user_id: str) -> list[LedgerAccount]:
    return list(db.scalars(select(LedgerAccount).where(LedgerAccount.user_id == user_id).order_by(LedgerAccount.code)))


@router.get("/balances", response_model=BalancesOut, tags=["Transactions"])
def balances(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Collection (unsplit), in transit (sent, awaiting the bank) and each savings wallet."""
    accts = [a for a in _user_accounts(db, user.id) if not a.wallet_id or
             db.get(Wallet, a.wallet_id).archived_at is None]
    return BalancesOut(
        total_kobo=sum(a.balance_kobo for a in accts),
        accounts=[BalanceOut(account=a.code, name=a.name, wallet_id=a.wallet_id, balance_kobo=a.balance_kobo)
                  for a in accts],
    )


def _tx_out(entry: JournalEntry, mine: set[str]) -> TransactionOut:
    lines = [l for l in entry.lines if l.account_id in mine]
    net = sum(l.amount_kobo for l in lines if l.account.code in USER_FACING)
    return TransactionOut(
        id=entry.id, reference=entry.reference, kind=entry.kind, description=entry.description, amount_kobo=net,
        cycle_id=entry.cycle_id, payout_id=entry.payout_id, pay_in_id=entry.payin_id, created_at=entry.created_at,
        lines=[LineOut(account=l.account.code, account_name=l.account.name, amount_kobo=l.amount_kobo,
                       balance_after_kobo=l.balance_after_kobo) for l in lines],
    )


@router.get("/transactions", response_model=Page[TransactionOut], tags=["Transactions"])
def transactions(kind: str | None = Query(None, description="pay_in, payout_reserve, payout_settled, ..."),
                 from_date: datetime | None = Query(None, alias="from"), to_date: datetime | None = Query(None, alias="to"),
                 limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
                 user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Every ledger movement on your accounts, newest first."""
    mine = {a.id for a in _user_accounts(db, user.id)}
    q = select(JournalEntry).where(JournalEntry.user_id == user.id)
    if kind:
        q = q.where(JournalEntry.kind == kind)
    if from_date:
        q = q.where(JournalEntry.created_at >= from_date)
    if to_date:
        q = q.where(JournalEntry.created_at < to_date)
    total = db.scalar(select(func.count()).select_from(q.subquery()))
    rows = db.scalars(q.options(selectinload(JournalEntry.lines).selectinload(LedgerLine.account))
                      .order_by(JournalEntry.created_at.desc()).limit(limit).offset(offset)).all()
    return Page(items=[_tx_out(e, mine) for e in rows], total=total, limit=limit, offset=offset)


@router.get("/transactions/{entry_id}", response_model=TransactionOut, tags=["Transactions"])
def transaction(entry_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    e = db.get(JournalEntry, entry_id)
    if e is None or e.user_id != user.id:
        raise not_found("Transaction")
    return _tx_out(e, {a.id for a in _user_accounts(db, user.id)})


@router.get("/statements", response_model=StatementOut, tags=["Transactions"],
            responses={200: {"content": {"text/csv": {}}}})
def statement(account: str = Query("collection", description="'collection' or a savings wallet id"),
              from_date: datetime | None = Query(None, alias="from"), to_date: datetime | None = Query(None, alias="to"),
              format: str = Query("json", pattern="^(json|csv)$"),
              user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Account statement with opening and closing balances. Defaults to the last 30 days. format=csv downloads it."""
    key = f"user:{user.id}:collection" if account == "collection" else f"wallet:{account}"
    acct = db.scalar(select(LedgerAccount).where(LedgerAccount.key == key, LedgerAccount.user_id == user.id))
    if acct is None:
        raise not_found("Account")
    end = _aware(to_date) if to_date else utcnow()
    start = _aware(from_date) if from_date else end - timedelta(days=30)
    if start >= end:
        raise AppError(422, "invalid_range", "'from' must be before 'to'")
    base = select(LedgerLine, JournalEntry).join(JournalEntry, LedgerLine.entry_id == JournalEntry.id) \
        .where(LedgerLine.account_id == acct.id)
    opening = int(db.scalar(select(func.coalesce(func.sum(LedgerLine.amount_kobo), 0))
                            .join(JournalEntry, LedgerLine.entry_id == JournalEntry.id)
                            .where(LedgerLine.account_id == acct.id, JournalEntry.created_at < start)))
    rows = db.execute(base.where(JournalEntry.created_at >= start, JournalEntry.created_at < end)
                      .order_by(JournalEntry.created_at, LedgerLine.id)).all()
    lines, running = [], opening
    for line, entry in rows:
        running += line.amount_kobo
        lines.append(StatementLine(date=entry.created_at, reference=entry.reference, description=entry.description,
                                   amount_kobo=line.amount_kobo, balance_after_kobo=running))
    out = StatementOut(
        account=account, name=acct.name, from_date=start, to_date=end, opening_balance_kobo=opening,
        closing_balance_kobo=running, total_in_kobo=sum(l.amount_kobo for l in lines if l.amount_kobo > 0),
        total_out_kobo=-sum(l.amount_kobo for l in lines if l.amount_kobo < 0), lines=lines,
    )
    if format == "csv":
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["date", "reference", "description", "amount_ngn", "balance_ngn"])
        w.writerow([start.isoformat(), "", "Opening balance", "", f"{opening / 100:.2f}"])
        for l in lines:
            w.writerow([l.date.isoformat(), l.reference, l.description, f"{l.amount_kobo / 100:.2f}",
                        f"{l.balance_after_kobo / 100:.2f}"])
        w.writerow([end.isoformat(), "", "Closing balance", "", f"{running / 100:.2f}"])
        return Response(buf.getvalue(), media_type="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="statement-{account}.csv"'})
    return out


# ---------------------------------------------------------------- notifications

@router.get("/notifications", response_model=Page[NotificationOut], tags=["Notifications"])
def notifications(unread_only: bool = False, limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
                  user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    q = select(Notification).where(Notification.user_id == user.id)
    if unread_only:
        q = q.where(Notification.read_at.is_(None))
    total = db.scalar(select(func.count()).select_from(q.subquery()))
    items = db.scalars(q.order_by(Notification.created_at.desc()).limit(limit).offset(offset)).all()
    return Page(items=items, total=total, limit=limit, offset=offset)


@router.post("/notifications/{notification_id}/read", response_model=NotificationOut, tags=["Notifications"])
def mark_read(notification_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    n = db.get(Notification, notification_id)
    if n is None or n.user_id != user.id:
        raise not_found("Notification")
    n.read_at = n.read_at or datetime.now(timezone.utc)
    db.commit()
    return n


@router.post("/notifications/read-all", response_model=Message, tags=["Notifications"])
def mark_all_read(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    for n in db.scalars(select(Notification).where(Notification.user_id == user.id, Notification.read_at.is_(None))):
        n.read_at = datetime.now(timezone.utc)
    db.commit()
    return Message(message="All notifications marked as read")
