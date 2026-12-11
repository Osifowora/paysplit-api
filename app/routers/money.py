import csv
import io
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import Response
from sqlalchemy import func, or_, select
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
    PreviewLine,
    PreviewOut,
    ReceiptOut,
    StatementLine,
    StatementOut,
    TransactionOut,
)
from app.providers.registry import payment_provider
from app.services.engine import evaluate_split, run_cycle, unsplit_income
from app.services import ledger
from app.services.notify import audit, receipt_number
from app.services.pdf import receipt_pdf, statement_pdf

router = APIRouter(prefix="/v1")

USER_FACING = ("collection", "savings")


# ---------------------------------------------------------------- cycles

@router.get("/cycles/preview", response_model=PreviewOut, tags=["Pay cycles"])
def run_now_preview(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """The review before Run Now: your active rules applied to the confirmed income not yet split, with the
    same checks the real run makes (funds left, destination, daily limit). Nothing moves."""
    base = unsplit_income(db, user.id)
    by_id, plan = evaluate_split(db, user, base)
    return PreviewOut(
        source="unsplit_income", base_kobo=base, allocated_kobo=plan.allocated_kobo,
        remainder_kobo=plan.remainder_kobo,
        lines=[PreviewLine(rule_id=a.rule_id, rule_name=by_id[a.rule_id].name, requested_kobo=a.requested_kobo,
                           available_kobo=a.available_kobo, amount_kobo=a.amount_kobo, status=a.status,
                           reason=a.reason) for a in plan.allocations])


@router.post("/cycles/run", response_model=CycleDetailOut, tags=["Pay cycles"])
def run_now(request: Request, idempotency_key: str = Header(..., alias="Idempotency-Key", min_length=8, max_length=100),
            user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Run Now: split confirmed income that has not been split yet (review it first with GET
    /v1/cycles/preview). Money already split or reserved is never split again, and repeating a request
    with the same Idempotency-Key returns the same execution. Recorded as trigger `manual`."""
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
def list_payins(from_date: datetime | None = Query(None, alias="from"), to_date: datetime | None = Query(None, alias="to"),
                limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0),
                user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Income received into the collection account, newest first. Filter by date with from/to."""
    q = select(PayIn).where(PayIn.user_id == user.id)
    if from_date:
        q = q.where(PayIn.received_at >= from_date)
    if to_date:
        q = q.where(PayIn.received_at < to_date)
    total = db.scalar(select(func.count()).select_from(q.subquery()))
    items = db.scalars(q.order_by(PayIn.received_at.desc()).limit(limit).offset(offset)).all()
    return Page(items=items, total=total, limit=limit, offset=offset)


@router.get("/payouts", response_model=Page[PayoutOut], tags=["Pay cycles"])
def list_payouts(status: str | None = Query(None, description="pending | retrying | success | failed | reversed | skipped"),
                 destination_type: str | None = Query(None, pattern="^(beneficiary|wallet)$"),
                 rule_id: str | None = None, cycle_id: str | None = None,
                 beneficiary_id: str | None = None, wallet_id: str | None = None,
                 from_date: datetime | None = Query(None, alias="from"), to_date: datetime | None = Query(None, alias="to"),
                 limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0),
                 user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Every payout (one per rule per cycle), newest first, with filters."""
    q = select(Payout).where(Payout.user_id == user.id)
    for column, value in ((Payout.status, status), (Payout.destination_type, destination_type),
                          (Payout.rule_id, rule_id), (Payout.cycle_id, cycle_id),
                          (Payout.beneficiary_id, beneficiary_id), (Payout.wallet_id, wallet_id)):
        if value:
            q = q.where(column == value)
    if from_date:
        q = q.where(Payout.created_at >= from_date)
    if to_date:
        q = q.where(Payout.created_at < to_date)
    total = db.scalar(select(func.count()).select_from(q.subquery()))
    items = db.scalars(q.order_by(Payout.created_at.desc()).limit(limit).offset(offset)).all()
    return Page(items=items, total=total, limit=limit, offset=offset)


@router.get("/payouts/{payout_id}/receipt", response_model=ReceiptOut, tags=["Transactions"],
            responses={200: {"content": {"application/pdf": {}}}})
def payout_receipt(payout_id: str, format: str = Query("json", pattern="^(json|pdf)$"),
                   user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """The receipt for a payout, from the authoritative record. format=pdf downloads it."""
    p = db.get(Payout, payout_id)
    if p is None or p.user_id != user.id or p.status == "skipped":
        raise not_found("Receipt")
    r = ReceiptOut(
        receipt_number=receipt_number(p.id), status=p.status, amount_kobo=p.amount_kobo, fee_kobo=p.fee_kobo,
        destination=p.recipient, rule_name=p.rule_name, cycle_id=p.cycle_id, created_at=p.created_at,
        completed_at=p.completed_at, provider_reference=p.reference, failure_reason=p.failure_reason,
    )
    if format == "pdf":
        return Response(receipt_pdf(r, user.full_name), media_type="application/pdf",
                        headers={"Content-Disposition": f'attachment; filename="{r.receipt_number}.pdf"'})
    return r


# ---------------------------------------------------------------- balances & history

def _user_accounts(db: Session, user_id: str) -> list[LedgerAccount]:
    return list(db.scalars(select(LedgerAccount).where(LedgerAccount.user_id == user_id).order_by(LedgerAccount.code)))


@router.get("/balances", response_model=BalancesOut, tags=["Transactions"])
def balances(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Collection (unsplit), in transit (sent, awaiting the bank) and each savings wallet."""
    return balances_for(db, user.id)


def balances_for(db: Session, user_id: str) -> BalancesOut:
    accts = [a for a in _user_accounts(db, user_id) if not a.wallet_id or
             db.get(Wallet, a.wallet_id).archived_at is None]
    derived = ledger.balances(db, [a.id for a in accts])
    return BalancesOut(
        total_kobo=sum(derived.values()),
        accounts=[BalanceOut(account=a.code, name=a.name, wallet_id=a.wallet_id, balance_kobo=derived[a.id])
                  for a in accts],
    )


def _payout_statuses(db: Session, entries) -> dict:
    """The payouts and pay-ins behind these entries, by id (for status, source and destination)."""
    pids = {e.payout_id for e in entries if e.payout_id}
    iids = {e.payin_id for e in entries if e.payin_id}
    out = {p.id: p for p in db.scalars(select(Payout).where(Payout.id.in_(pids)))} if pids else {}
    out.update({p.id: p for p in db.scalars(select(PayIn).where(PayIn.id.in_(iids)))} if iids else {})
    return out


SALARY_ACCOUNT = "Salary account"
TX_TYPES = {
    "salary_received": (["pay_in"], None),
    "wallet_allocation": (["payout_reserve", "payout_settled"], "wallet"),
    "beneficiary_transfer": (["payout_reserve", "payout_settled"], "beneficiary"),
    "refund": (["payout_released"], None),
    "reversal": (["payout_reversed"], None),
    "fee": (["transfer_fee", "transfer_fee_refund"], None),
    "wallet_to_salary": (["wallet_to_salary"], None),
}


def _tx_type(entry: JournalEntry, payout: Payout | None) -> str:
    for name, (kinds, dest) in TX_TYPES.items():
        if entry.kind in kinds and (dest is None or (payout is not None and payout.destination_type == dest)):
            return name
    return "adjustment"


def _to_name(p: Payout) -> str:
    r = p.recipient or {}
    if p.destination_type == "wallet":
        return f"Wallet: {r.get('wallet_name', p.rule_name)}"
    return f"{r.get('account_name')} ({r.get('bank_name') or r.get('bank_code')} ******{str(r.get('account_number'))[-4:]})"


def _tx_out(entry: JournalEntry, mine: set[str], related: dict) -> TransactionOut:
    lines = [l for l in entry.lines if l.account_id in mine]
    net = sum(l.amount_kobo for l in lines if l.account.code in USER_FACING)
    payout = related.get(entry.payout_id) if entry.payout_id else None
    payin = related.get(entry.payin_id) if entry.payin_id else None
    kind = _tx_type(entry, payout)
    source = destination = None
    if payin is not None:
        source, destination = payin.sender_name or "Bank transfer", SALARY_ACCOUNT
    elif payout is not None:
        source, destination = SALARY_ACCOUNT, _to_name(payout)
        if kind in ("refund", "reversal"):
            source, destination = destination, SALARY_ACCOUNT
    elif kind == "wallet_to_salary":
        source, destination = entry.description.removeprefix("Moved from ").split(" to your")[0], SALARY_ACCOUNT
    return TransactionOut(
        id=entry.id, reference=entry.reference, kind=entry.kind, type=kind, description=entry.description,
        amount_kobo=net, status=payout.status if payout is not None else "success",
        source=source, destination=destination,
        category="salary" if payin is not None else (payout.destination_type if payout is not None else None),
        rule_id=payout.rule_id if payout is not None else None,
        rule_name=payout.rule_name if payout is not None else None,
        provider_reference=payout.reference if payout is not None else (payin.provider_reference if payin else None),
        fee_kobo=payout.fee_kobo if payout is not None else 0,
        failure_reason=payout.failure_reason if payout is not None else None,
        receipt_available=payout is not None and payout.status == "success",
        cycle_id=entry.cycle_id, payout_id=entry.payout_id, pay_in_id=entry.payin_id, created_at=entry.created_at,
        lines=[LineOut(account=l.account.code, account_name=l.account.name, amount_kobo=l.amount_kobo,
                       balance_after_kobo=l.balance_after_kobo) for l in lines],
    )


@router.get("/transactions", response_model=Page[TransactionOut], tags=["Transactions"])
def transactions(type_: str | None = Query(None, alias="type", description="salary_received | wallet_allocation | "
                                            "beneficiary_transfer | wallet_to_salary | fee | refund | reversal"),
                 kind: str | None = Query(None, description="Ledger entry kind: pay_in, payout_reserve, ..."),
                 status: str | None = Query(None, description="pending | retrying | success | failed | reversed"),
                 account: str | None = Query(None, description="'collection', 'in_transit' or a wallet id"),
                 beneficiary_id: str | None = Query(None, description="Transfers to this beneficiary"),
                 q_text: str | None = Query(None, alias="q", max_length=100, description="Search description or reference"),
                 from_date: datetime | None = Query(None, alias="from"), to_date: datetime | None = Query(None, alias="to"),
                 limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
                 user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Every ledger movement on your accounts, newest first, filterable and paginated."""
    accounts = _user_accounts(db, user.id)
    mine = {a.id for a in accounts}
    q = select(JournalEntry).where(JournalEntry.user_id == user.id)
    if kind:
        q = q.where(JournalEntry.kind == kind)
    if type_:
        if type_ not in TX_TYPES:
            raise AppError(422, "invalid_type", f"type is one of: {', '.join(TX_TYPES)}")
        kinds, dest = TX_TYPES[type_]
        q = q.where(JournalEntry.kind.in_(kinds))
        if dest:
            q = q.where(JournalEntry.payout_id.in_(select(Payout.id).where(Payout.user_id == user.id,
                                                                           Payout.destination_type == dest)))
    if status:
        q = q.outerjoin(Payout, Payout.id == JournalEntry.payout_id)
        q = q.where(or_(Payout.status == "success", JournalEntry.payout_id.is_(None))) if status == "success" \
            else q.where(Payout.status == status)
    if account:
        acct = next((a for a in accounts
                     if (a.code == account and a.code != "savings") or (a.wallet_id and a.wallet_id == account)), None)
        if acct is None:
            raise not_found("Account")
        q = q.where(JournalEntry.id.in_(select(LedgerLine.entry_id).where(LedgerLine.account_id == acct.id)))
    if beneficiary_id:
        q = q.where(JournalEntry.payout_id.in_(select(Payout.id).where(Payout.user_id == user.id,
                                                                       Payout.beneficiary_id == beneficiary_id)))
    if q_text:
        like = f"%{q_text.strip()}%"
        q = q.where(or_(JournalEntry.description.ilike(like), JournalEntry.reference.ilike(like)))
    if from_date:
        q = q.where(JournalEntry.created_at >= from_date)
    if to_date:
        q = q.where(JournalEntry.created_at < to_date)
    total = db.scalar(select(func.count()).select_from(q.subquery()))
    rows = db.scalars(q.options(selectinload(JournalEntry.lines).selectinload(LedgerLine.account))
                      .order_by(JournalEntry.created_at.desc()).limit(limit).offset(offset)).all()
    statuses = _payout_statuses(db, rows)
    return Page(items=[_tx_out(e, mine, statuses) for e in rows], total=total, limit=limit, offset=offset)


@router.get("/transactions/{entry_id}", response_model=TransactionOut, tags=["Transactions"])
def transaction(entry_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    e = db.get(JournalEntry, entry_id)
    if e is None or e.user_id != user.id:
        raise not_found("Transaction")
    return _tx_out(e, {a.id for a in _user_accounts(db, user.id)}, _payout_statuses(db, [e]))


@router.get("/statements", response_model=StatementOut, tags=["Transactions"],
            responses={200: {"content": {"text/csv": {}, "application/pdf": {}}}})
def statement(account: str = Query("collection", description="'collection' or a savings wallet id"),
              from_date: datetime | None = Query(None, alias="from"), to_date: datetime | None = Query(None, alias="to"),
              format: str = Query("json", pattern="^(json|csv|pdf)$"),
              user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Account statement for a period, with opening and closing balances that reconcile with the lines.
    Defaults to the last 30 days. format=csv or format=pdf downloads it."""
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
    if format == "pdf":
        return Response(statement_pdf(out, user.full_name), media_type="application/pdf",
                         headers={"Content-Disposition": f'attachment; filename="statement-{account}.pdf"'})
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
