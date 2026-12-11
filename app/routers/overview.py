"""The at-a-glance dashboard and the personal-data export."""
import json
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.db import get_db
from app.deps import client_ip, get_current_session, get_current_user
from app.models import (
    AuditLog,
    AuthSession,
    Beneficiary,
    JournalEntry,
    KycCheck,
    LedgerLine,
    Notification,
    PayCycle,
    PayIn,
    Payout,
    SplitRule,
    User,
    Wallet,
)
from app.routers.accounts import _wallet_out
from app.routers.kyc import _status as kyc_status
from app.routers.onboarding import onboarding_for
from app.routers.money import _payout_statuses, _tx_out, _user_accounts, balances_for
from app.schemas import (
    AuditOut,
    BeneficiaryOut,
    CollectionDetails,
    CycleOut,
    DashboardOut,
    DashboardVerification,
    KycCheckOut,
    NextSplitOut,
    NotificationOut,
    PayInOut,
    PayoutOut,
    PeriodSummary,
    RuleOut,
    SessionOut,
    UserOut,
)
from app.security import rate_limiter
from app.services import ledger
from app.services.engine import active_rules, lagos_now, next_pay_date, payouts_used_today, salary_status, unsplit_income
from app.services.notify import audit
from app.services.wallets import get_collection_wallet

router = APIRouter(prefix="/v1")


def _recent(db: Session, user: User, limit: int | None):
    q = (select(JournalEntry).where(JournalEntry.user_id == user.id)
         .options(selectinload(JournalEntry.lines).selectinload(LedgerLine.account))
         .order_by(JournalEntry.created_at.desc()))
    rows = db.scalars(q.limit(limit) if limit else q).all()
    mine = {a.id for a in _user_accounts(db, user.id)}
    statuses = _payout_statuses(db, rows)
    return [_tx_out(e, mine, statuses) for e in rows]


@router.get("/dashboard", response_model=DashboardOut, tags=["Dashboard"])
def dashboard(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Everything the home screen needs in one call: verification status and limits, balances, the
    collection account's bank details, the expected salary date (labelled as expected), whether salary is
    awaited, whether Run Now is available, the last split and recent activity."""
    kyc = kyc_status(db, user)
    col = get_collection_wallet(db, user.id)
    now = lagos_now()
    unsplit = unsplit_income(db, user.id)
    rules = len(active_rules(db, user.id))
    expected = next_pay_date(user.pay_day, now).date() if user.pay_day else None
    last = db.scalar(select(PayCycle).where(PayCycle.user_id == user.id).order_by(PayCycle.created_at.desc()))
    unread = db.scalar(select(func.count(Notification.id)).where(Notification.user_id == user.id,
                                                                 Notification.read_at.is_(None)))
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    since = month_start.astimezone(timezone.utc)
    received = int(db.scalar(select(func.coalesce(func.sum(PayIn.amount_kobo), 0))
                             .where(PayIn.user_id == user.id, PayIn.received_at >= since)))
    month_payouts = db.scalars(select(Payout).where(Payout.user_id == user.id, Payout.created_at >= since)).all()

    def delivered(kind):
        return sum(p.amount_kobo for p in month_payouts if p.status == "success" and p.destination_type == kind)

    wallets = [_wallet_out(db, w) for w in db.scalars(select(Wallet).where(
        Wallet.user_id == user.id, Wallet.kind == "savings", Wallet.archived_at.is_(None)).order_by(Wallet.created_at))]
    balances = balances_for(db, user.id)
    out = DashboardOut(
        this_month=PeriodSummary(
            label=f"{month_start:%B %Y} (Lagos)", from_date=month_start.date(), salary_received_kobo=received,
            allocated_kobo=delivered("wallet") + delivered("beneficiary"), to_wallets_kobo=delivered("wallet"),
            to_beneficiaries_kobo=delivered("beneficiary"),
            pending_kobo=sum(p.amount_kobo for p in month_payouts if p.status in ("pending", "retrying"))),
        salary_remaining_kobo=ledger.balance(db, ledger.collection_account(db, user.id)) if col else 0,
        total_wallet_balance_kobo=sum(w.balance_kobo for w in wallets),
        wallets=wallets,
        onboarding=onboarding_for(db, user),
        verification=DashboardVerification(
            verification_status=kyc.verification_status, liveness_status=kyc.liveness_status, tier=kyc.tier,
            daily_payout_limit_kobo=kyc.daily_payout_limit_kobo, used_today_kobo=payouts_used_today(db, user.id),
            next_step=kyc.next_step),
        balances=balances,
        collection_account=CollectionDetails(bank_name=col.bank_name, account_number=col.account_number,
                                             account_name=col.account_name, status=col.provider_status) if col else None,
        next_split=NextSplitOut(
            automatic=user.auto_split_on_credit, expected_salary_date=expected, expected_split_date=expected,
            salary_status=salary_status(db, user, now), unsplit_income_kobo=unsplit,
            run_now_available=bool(unsplit and rules and user.kyc_tier >= 1 and col),
            active_rules=rules, expected_income_kobo=user.expected_income_kobo),
        last_cycle=CycleOut.model_validate(last) if last else None,
        recent_activity=_recent(db, user, 5),
        unread_notifications=unread,
    )
    db.commit()  # ledger account rows may have been created on first view
    return out


def _dump(model, rows) -> list[dict]:
    return [model.model_validate(r).model_dump(mode="json") for r in rows]


@router.get("/me/export", tags=["Profile"], responses={200: {"content": {"application/json": {}}}})
def export_my_data(request: Request, user: User = Depends(get_current_user),
                   session: AuthSession = Depends(get_current_session), db: Session = Depends(get_db)):
    """Download everything PaySplit holds about you as one JSON file (data portability).
    ID numbers are included only as their last 4 digits; passwords and tokens are never exported."""
    rate_limiter.check(f"export:{user.id}", limit=5, window_seconds=3600)
    mine = lambda model, *order: db.scalars(  # noqa: E731
        select(model).where(model.user_id == user.id).order_by(*order)).all()
    data = {
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "profile": UserOut.model_validate(user).model_dump(mode="json"),
        "verification": {
            "status": kyc_status(db, user).model_dump(mode="json"),
            "checks": _dump(KycCheckOut, mine(KycCheck, KycCheck.created_at)),
        },
        "sessions": _dump(SessionOut, mine(AuthSession, AuthSession.created_at)),
        "collection_and_savings_accounts": [
            _wallet_out(db, w).model_dump(mode="json") for w in mine(Wallet, Wallet.created_at)],
        "beneficiaries": _dump(BeneficiaryOut, mine(Beneficiary, Beneficiary.created_at)),
        "split_rules": _dump(RuleOut, mine(SplitRule, SplitRule.created_at)),
        "pay_ins": _dump(PayInOut, mine(PayIn, PayIn.received_at)),
        "pay_cycles": _dump(CycleOut, mine(PayCycle, PayCycle.created_at)),
        "payouts": _dump(PayoutOut, mine(Payout, Payout.created_at)),
        "ledger_transactions": [t.model_dump(mode="json") for t in reversed(_recent(db, user, None))],
        "notifications": _dump(NotificationOut, mine(Notification, Notification.created_at)),
        "audit_log": _dump(AuditOut, mine(AuditLog, AuditLog.created_at)),
    }
    audit(db, "privacy.data_exported", user_id=user.id, ip=client_ip(request), details={"session_id": session.id})
    db.commit()
    return Response(json.dumps(data, indent=2), media_type="application/json",
                    headers={"Content-Disposition": 'attachment; filename="paysplit-my-data.json"'})
