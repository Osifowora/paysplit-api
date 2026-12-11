"""Admin API (PRD FR-29..33): separate sign-in, platform overview, users, salary transactions, destinations,
rules and execution outcomes, and admin-initiated test salary pay-ins.

Admins live in their own table with their own token type ("admin"): a customer token is rejected here and
an admin token is rejected by the customer API. Every admin action is written to the audit log.
"""
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Header, Query, Request, status
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import get_db
from app.deps import _aware, bearer, client_ip
from app.errors import AppError, not_found
from app.models import (Admin, AdminPasswordReset, AdminRun, AdminSession, Beneficiary, PayCycle, PayIn, Payout,
                        SplitRule, User, Wallet, new_id)
from app.providers.base import ProviderError
from app.providers.registry import payment_provider
from app.routers.accounts import _ben_out, _wallet_out
from app.routers.kyc import _overall
from app.routers.rules import _out as rule_out
from app.schemas import (AdminLoginIn, AdminOut, AdminOverviewOut, AdminPayInIn, AdminProfileIn, AdminRuleRow,
                         AdminRunOut, AdminSalaryTx, AdminTokenOut, AdminUserDetail, AdminUserRow, ChangePasswordIn,
                         CycleDetailOut, CycleOut, ForgotPasswordIn, Message, Page, PayInReviewOut, PreviewLine,
                         PreviewOut, ResetPasswordIn)
from app.security import (create_access_token, decode_access_token, hash_password, new_opaque_token, rate_limiter,
                          sha256, verify_password)
from app.services.engine import active_rules, evaluate_split, record_payin, run_cycle
from app.services.notify import audit, send_email
from app.services.wallets import get_collection_wallet

router = APIRouter(prefix="/v1/admin", tags=["Admin"])


def _now() -> datetime:
    return datetime.now(timezone.utc)


def get_current_admin(creds: HTTPAuthorizationCredentials | None = Depends(bearer),
                      db: Session = Depends(get_db)) -> Admin:
    if creds is None:
        raise AppError(401, "unauthorized", "Missing bearer token")
    payload = decode_access_token(creds.credentials, typ="admin")
    session = db.get(AdminSession, payload.get("sid"))
    if (session is None or session.admin_id != payload.get("sub") or session.revoked_at is not None
            or _aware(session.expires_at) <= _now()):
        raise AppError(401, "session_revoked", "Session is no longer valid")
    admin = db.get(Admin, session.admin_id)
    if admin is None or not admin.is_active:
        raise AppError(401, "unauthorized", "Account is not active")
    return admin


def _audit(db: Session, admin: Admin, action: str, request: Request | None = None, user_id: str | None = None,
           **details) -> None:
    audit(db, f"admin.{action}", user_id=user_id, ip=client_ip(request) if request else None,
          details={"admin_id": admin.id, **details})


# ---------------------------------------------------------------- auth & profile

@router.post("/auth/login", response_model=AdminTokenOut)
def admin_login(body: AdminLoginIn, request: Request, db: Session = Depends(get_db)):
    """Admin sign-in. Sessions last two hours and can be revoked; there is no admin sign-up."""
    ip = client_ip(request)
    rate_limiter.check(f"admin-login:{ip}", limit=10, window_seconds=900)
    rate_limiter.check(f"admin-login:{body.email.lower()}", limit=5, window_seconds=900)
    admin = db.scalar(select(Admin).where(Admin.email == body.email.lower()))
    if not verify_password(body.password, admin.password_hash if admin else None) or not admin.is_active:
        audit(db, "admin.login_failed", ip=ip, details={"admin_id": admin.id if admin else None})
        db.commit()
        raise AppError(401, "invalid_credentials", "Email or password is incorrect")
    ttl = get_settings().admin_session_minutes * 60
    session = AdminSession(admin_id=admin.id, ip=ip, user_agent=(request.headers.get("user-agent") or "")[:300],
                           expires_at=_now() + timedelta(seconds=ttl))
    db.add(session)
    db.flush()
    token, ttl = create_access_token(admin.id, session.id, typ="admin", ttl=ttl)
    _audit(db, admin, "login", request, session_id=session.id)
    db.commit()
    return AdminTokenOut(access_token=token, expires_in=ttl, session_id=session.id)


@router.post("/auth/logout", response_model=Message)
def admin_logout(request: Request, creds: HTTPAuthorizationCredentials | None = Depends(bearer),
                 admin: Admin = Depends(get_current_admin), db: Session = Depends(get_db)):
    session = db.get(AdminSession, decode_access_token(creds.credentials, typ="admin")["sid"])
    session.revoked_at = _now()
    _audit(db, admin, "logout", request)
    db.commit()
    return Message(message="Logged out")


@router.post("/auth/password/forgot", response_model=Message, status_code=status.HTTP_202_ACCEPTED)
def admin_forgot(body: ForgotPasswordIn, request: Request, db: Session = Depends(get_db)):
    """Email a reset code. Same answer whether or not the email is an admin's."""
    rate_limiter.check(f"admin-forgot:{client_ip(request)}", limit=5, window_seconds=900)
    admin = db.scalar(select(Admin).where(Admin.email == body.email.lower()))
    if admin is not None and admin.is_active:
        token = new_opaque_token()
        minutes = get_settings().password_reset_minutes
        db.add(AdminPasswordReset(admin_id=admin.id, token_hash=sha256(token),
                                  expires_at=_now() + timedelta(minutes=minutes)))
        _audit(db, admin, "password_reset_requested", request)
        db.commit()
        send_email(admin.email, "Reset your PaySplit admin password",
                   f"Use this code to reset your admin password (valid {minutes} minutes):\n\n{token}\n\n"
                   f"Send it to POST /v1/admin/auth/password/reset. If you didn't ask for this, tell the team.")
    return Message(message="If that email belongs to an admin, a reset code is on its way")


@router.post("/auth/password/reset", response_model=Message)
def admin_reset(body: ResetPasswordIn, request: Request, db: Session = Depends(get_db)):
    rate_limiter.check(f"admin-reset:{client_ip(request)}", limit=10, window_seconds=900)
    pr = db.scalar(select(AdminPasswordReset).where(AdminPasswordReset.token_hash == sha256(body.token)))
    if pr is None or pr.used_at is not None or _aware(pr.expires_at) <= _now():
        raise AppError(400, "invalid_reset_token", "Reset code is invalid or expired")
    admin = db.get(Admin, pr.admin_id)
    admin.password_hash = hash_password(body.new_password)
    pr.used_at = _now()
    for s in db.scalars(select(AdminSession).where(AdminSession.admin_id == admin.id,
                                                   AdminSession.revoked_at.is_(None))):
        s.revoked_at = _now()
    _audit(db, admin, "password_reset", request)
    db.commit()
    return Message(message="Password updated; sign in again")


@router.get("/me", response_model=AdminOut)
def admin_me(admin: Admin = Depends(get_current_admin)):
    return admin


@router.patch("/me", response_model=AdminOut)
def admin_update_me(body: AdminProfileIn, request: Request, admin: Admin = Depends(get_current_admin),
                    db: Session = Depends(get_db)):
    """Edit first name, last name and phone number (audited)."""
    changes = body.model_dump(exclude_none=True)
    for k, v in changes.items():
        setattr(admin, k, v)
    _audit(db, admin, "profile_updated", request, fields=list(changes))
    db.commit()
    return admin


@router.post("/me/password", response_model=Message)
def admin_change_password(body: ChangePasswordIn, request: Request, admin: Admin = Depends(get_current_admin),
                          db: Session = Depends(get_db)):
    """Change password: needs the current one; other admin sessions are signed out."""
    if not verify_password(body.current_password, admin.password_hash):
        raise AppError(400, "invalid_credentials", "Current password is incorrect")
    admin.password_hash = hash_password(body.new_password)
    _audit(db, admin, "password_changed", request)
    db.commit()
    return Message(message="Password changed")


# ---------------------------------------------------------------- users

def _row(db: Session, u: User) -> AdminUserRow:
    col = get_collection_wallet(db, u.id)
    overall, _ = _overall(db, u)
    reason = None
    if u.kyc_tier < 1:
        reason = "Identity not verified"
    elif col is None or col.provider_status != "active":
        reason = "No provisioned salary account"
    elif not u.is_active:
        reason = "Account is not active"
    return AdminUserRow(id=u.id, email=u.email, full_name=u.full_name, country=u.country,
                        email_verified=u.email_verified_at is not None, verification_status=overall,
                        kyc_tier=u.kyc_tier, salary_account_status=col.provider_status if col else None,
                        eligible_for_pay_in=reason is None, ineligible_reason=reason, created_at=u.created_at)


@router.get("/overview", response_model=AdminOverviewOut)
def admin_overview(admin: Admin = Depends(get_current_admin), db: Session = Depends(get_db)):
    """Registered, verified and unverified users, and the confirmed salary paid through PaySplit."""
    total = db.scalar(select(func.count(User.id)))
    verified = db.scalar(select(func.count(User.id)).where(User.kyc_tier >= 1))
    eligible = db.scalar(select(func.count(User.id)).join(Wallet, Wallet.user_id == User.id).where(
        User.kyc_tier >= 1, Wallet.kind == "collection", Wallet.provider_status == "active"))

    def paid(test: bool):
        cond = PayIn.is_test.is_(True) if test else or_(PayIn.is_test.is_(False), PayIn.is_test.is_(None))
        return int(db.scalar(select(func.coalesce(func.sum(PayIn.amount_kobo), 0)).where(cond)))

    return AdminOverviewOut(
        total_users=total, verified_users=verified, unverified_users=total - verified,
        eligible_for_test_pay_in=eligible, total_salary_received_kobo=paid(False), total_test_pay_ins_kobo=paid(True),
        salary_receipts=db.scalar(select(func.count(PayIn.id))), split_executions=db.scalar(select(func.count(PayCycle.id))))


@router.get("/users", response_model=Page[AdminUserRow])
def admin_users(q: str | None = Query(None, max_length=100, description="Search name or email"),
                verification: str | None = Query(None, pattern="^(verified|unverified)$"),
                eligible: bool | None = Query(None, description="Only users who can (or can't) get a test pay-in"),
                limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
                admin: Admin = Depends(get_current_admin), db: Session = Depends(get_db)):
    """Registered users with verification status and test pay-in eligibility (and the reason when not)."""
    query = select(User)
    if q:
        like = f"%{q.strip()}%"
        query = query.where(or_(User.email.ilike(like), User.full_name.ilike(like)))
    if verification:
        query = query.where(User.kyc_tier >= 1 if verification == "verified" else User.kyc_tier < 1)
    rows = [_row(db, u) for u in db.scalars(query.order_by(User.created_at.desc()))]
    if eligible is not None:
        rows = [r for r in rows if r.eligible_for_pay_in == eligible]
    return Page(items=rows[offset:offset + limit], total=len(rows), limit=limit, offset=offset)


def _user(db: Session, user_id: str) -> User:
    u = db.get(User, user_id)
    if u is None:
        raise not_found("User")
    return u


def _salary_tx(db: Session, p: PayIn, email: str | None = None) -> AdminSalaryTx:
    cycle = db.get(PayCycle, p.cycle_id) if p.cycle_id else None
    return AdminSalaryTx(id=p.id, user_id=p.user_id, user_email=email or db.get(User, p.user_id).email,
                         amount_kobo=p.amount_kobo, provider_reference=p.provider_reference, sender_name=p.sender_name,
                         is_test=bool(p.is_test), received_at=p.received_at, cycle_id=p.cycle_id,
                         split_status=cycle.status if cycle else "unsplit")


@router.get("/users/{user_id}", response_model=AdminUserDetail)
def admin_user(user_id: str, request: Request, admin: Admin = Depends(get_current_admin),
               db: Session = Depends(get_db)):
    """Profile, verification, salary account, salary transactions, wallets, beneficiaries (masked), rules with
    their execution results, and split history."""
    u = _user(db, user_id)
    col = get_collection_wallet(db, u.id)
    rules = db.scalars(select(SplitRule).where(SplitRule.user_id == u.id, SplitRule.deleted_at.is_(None))
                       .order_by(SplitRule.priority, SplitRule.created_at)).all()
    rule_rows = []
    for r in rules:
        last = db.scalar(select(Payout).where(Payout.rule_id == r.id).order_by(Payout.created_at.desc()))
        rule_rows.append(AdminRuleRow(**rule_out(db, u, r).model_dump(),
                                      executions=db.scalar(select(func.count(Payout.id)).where(Payout.rule_id == r.id)),
                                      last_result=(f"{last.status}" + (f" ({last.failure_reason})"
                                                                       if last.failure_reason else "")) if last else None))
    _audit(db, admin, "user_viewed", request, user_id=u.id)
    db.commit()
    return AdminUserDetail(
        user=_row(db, u), phone=u.phone, expected_salary_day=u.pay_day,
        salary_account=_wallet_out(db, col) if col else None,
        wallets=[_wallet_out(db, w) for w in db.scalars(select(Wallet).where(
            Wallet.user_id == u.id, Wallet.kind == "savings").order_by(Wallet.created_at))],
        beneficiaries=[_ben_out(db, b) for b in db.scalars(select(Beneficiary).where(
            Beneficiary.user_id == u.id).order_by(Beneficiary.created_at))],
        rules=rule_rows,
        salary_transactions=[_salary_tx(db, p, u.email) for p in db.scalars(
            select(PayIn).where(PayIn.user_id == u.id).order_by(PayIn.received_at.desc()).limit(50))],
        executions=[CycleOut.model_validate(c) for c in db.scalars(
            select(PayCycle).where(PayCycle.user_id == u.id).order_by(PayCycle.created_at.desc()).limit(50))],
    )


@router.get("/salary-transactions", response_model=Page[AdminSalaryTx])
def admin_salary_transactions(user_id: str | None = None, q: str | None = Query(None, max_length=100,
                                                                               description="Email or reference"),
                              split_status: str | None = Query(None, description="unsplit | pending | successful | "
                                                                                 "partially_completed | failed"),
                              test: bool | None = Query(None, description="Only test (or only real) pay-ins"),
                              from_date: datetime | None = Query(None, alias="from"),
                              to_date: datetime | None = Query(None, alias="to"),
                              limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
                              admin: Admin = Depends(get_current_admin), db: Session = Depends(get_db)):
    """Every salary receipt on the platform, newest first, with filters."""
    query = select(PayIn, User.email).join(User, User.id == PayIn.user_id)
    if user_id:
        query = query.where(PayIn.user_id == user_id)
    if q:
        like = f"%{q.strip()}%"
        query = query.where(or_(User.email.ilike(like), PayIn.provider_reference.ilike(like)))
    if test is not None:
        query = query.where(PayIn.is_test.is_(True) if test else or_(PayIn.is_test.is_(False), PayIn.is_test.is_(None)))
    if from_date:
        query = query.where(PayIn.received_at >= from_date)
    if to_date:
        query = query.where(PayIn.received_at < to_date)
    rows = [_salary_tx(db, p, email) for p, email in db.execute(query.order_by(PayIn.received_at.desc())).all()]
    if split_status:
        rows = [r for r in rows if r.split_status == split_status]
    return Page(items=rows[offset:offset + limit], total=len(rows), limit=limit, offset=offset)


@router.get("/salary-transactions/{pay_in_id}", response_model=AdminSalaryTx)
def admin_salary_transaction(pay_in_id: str, admin: Admin = Depends(get_current_admin), db: Session = Depends(get_db)):
    p = db.get(PayIn, pay_in_id)
    if p is None:
        raise not_found("Salary transaction")
    return _salary_tx(db, p)


@router.get("/executions/{cycle_id}", response_model=CycleDetailOut)
def admin_execution(cycle_id: str, admin: Admin = Depends(get_current_admin), db: Session = Depends(get_db)):
    """A split execution's full breakdown: each rule, destination, requested and allocated amount, status and
    skip reason."""
    c = db.get(PayCycle, cycle_id)
    if c is None:
        raise not_found("Execution")
    return c


# ---------------------------------------------------------------- test pay-ins

def _test_mode() -> bool:
    return get_settings().hepaid_secret_key.startswith("hp_test_")


@router.get("/users/{user_id}/pay-in-review", response_model=PayInReviewOut)
def pay_in_review(user_id: str, amount_kobo: int | None = Query(None, gt=0),
                  admin: Admin = Depends(get_current_admin), db: Session = Depends(get_db)):
    """Before a test pay-in: the user's salary account and active rules (destination, method, value, priority),
    and with amount_kobo, how that amount would be split."""
    u = _user(db, user_id)
    col = get_collection_wallet(db, u.id)
    rules = sorted(active_rules(db, u.id), key=lambda r: (r.priority, r.created_at))
    preview = None
    if amount_kobo:
        by_id, plan = evaluate_split(db, u, amount_kobo)
        preview = PreviewOut(source="amount", base_kobo=amount_kobo, allocated_kobo=plan.allocated_kobo,
                             remainder_kobo=plan.remainder_kobo,
                             lines=[PreviewLine(rule_id=a.rule_id, rule_name=by_id[a.rule_id].name,
                                                requested_kobo=a.requested_kobo, available_kobo=a.available_kobo,
                                                amount_kobo=a.amount_kobo, status=a.status, reason=a.reason)
                                    for a in plan.allocations])
    return PayInReviewOut(user=_row(db, u), salary_account=_wallet_out(db, col) if col else None,
                          active_rules=[rule_out(db, u, r) for r in rules], preview=preview)


def _run_out(db: Session, run: AdminRun) -> AdminRunOut:
    payin = db.get(PayIn, run.pay_in_id) if run.pay_in_id else None
    cycle = db.get(PayCycle, run.cycle_id) if run.cycle_id else None
    return AdminRunOut(id=run.id, admin_email=db.get(Admin, run.admin_id).email, user_id=run.user_id,
                       user_email=db.get(User, run.user_id).email, amount_kobo=run.amount_kobo,
                       confirmed_kobo=payin.amount_kobo if payin else 0, reference=run.reference, status=run.status,
                       error=run.error, created_at=run.created_at,
                       split=CycleDetailOut.model_validate(cycle) if cycle else None)


def _confirm(db: Session, run: AdminRun) -> None:
    """Confirm the pay-in from the provider's own record of the account's credits (the same event flow as a
    real salary: a webhook may record it first), then split it with the customer split logic."""
    payments = payment_provider()
    user = db.get(User, run.user_id)
    col = get_collection_wallet(db, user.id)
    payin = db.scalar(select(PayIn).where(PayIn.provider_reference == run.reference))
    if payin is None:
        try:
            credit = next((c for c in payments.list_incoming_credits(col.provider_reference)
                           if c.reference == run.reference), None)
        except ProviderError as e:
            run.error = f"confirmation pending: {e.code}"
            db.commit()
            return
        if credit is None:
            db.commit()  # not visible at the provider yet: stays submitted; GET /runs/{id} checks again
            return
        payin = record_payin(db, col, credit) or db.scalar(select(PayIn).where(PayIn.provider_reference == run.reference))
        db.commit()
    run.status, run.pay_in_id, run.error = "confirmed", payin.id, None
    db.commit()
    if payin.cycle_id is None:
        try:
            run_cycle(db, payments, user, "admin", f"admin:{run.id}")
        except AppError as e:
            run.error = f"split not run: {e.code}"
    db.refresh(payin)
    run.cycle_id = payin.cycle_id
    db.commit()


@router.post("/pay-ins", response_model=AdminRunOut, status_code=status.HTTP_201_CREATED)
def admin_pay_in(body: AdminPayInIn, request: Request,
                 idempotency_key: str = Header(..., alias="Idempotency-Key", min_length=8, max_length=100),
                 admin: Admin = Depends(get_current_admin), db: Session = Depends(get_db)):
    """Send a test salary into an eligible user's salary account through the payment provider (sandbox only),
    confirm it from the provider, and run the user's split. Repeating the Idempotency-Key returns the same run.
    The run's status is `submitted` until the provider confirms the credit; it never claims success early."""
    run = db.scalar(select(AdminRun).where(AdminRun.admin_id == admin.id, AdminRun.idempotency_key == idempotency_key))
    if run is None:
        if not _test_mode():
            raise AppError(403, "live_mode", "Test pay-ins are only available with the provider's test environment")
        row = _row(db, _user(db, body.user_id))
        if not row.eligible_for_pay_in:
            raise AppError(409, "not_eligible", row.ineligible_reason)
        run_id = new_id()
        run = AdminRun(id=run_id, admin_id=admin.id, user_id=body.user_id, amount_kobo=body.amount_kobo,
                       reference=f"admintest.{run_id}", idempotency_key=idempotency_key)
        db.add(run)
        _audit(db, admin, "test_pay_in", request, user_id=body.user_id, run_id=run_id, amount_kobo=body.amount_kobo)
        db.commit()
        col = get_collection_wallet(db, body.user_id)
        try:
            payment_provider().pay_in(col.provider_reference, run.reference, body.amount_kobo,
                                      "PaySplit admin test salary")
        except ProviderError as e:
            if not e.retryable:
                run.status, run.error = "failed", f"{e.code}: {e.message}"[:300]
                db.commit()
                return _run_out(db, run)
            run.error = f"provider unsure: {e.code}"  # stays submitted; confirmation will tell
            db.commit()
    if run.status == "submitted":
        _confirm(db, run)
    return _run_out(db, run)


@router.get("/runs", response_model=Page[AdminRunOut])
def admin_runs(user_id: str | None = None, limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0),
               admin: Admin = Depends(get_current_admin), db: Session = Depends(get_db)):
    """History of admin-initiated test pay-ins, newest first."""
    query = select(AdminRun)
    if user_id:
        query = query.where(AdminRun.user_id == user_id)
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    runs = db.scalars(query.order_by(AdminRun.created_at.desc()).limit(limit).offset(offset)).all()
    return Page(items=[_run_out(db, r) for r in runs], total=total, limit=limit, offset=offset)


@router.get("/runs/{run_id}", response_model=AdminRunOut)
def admin_run(run_id: str, admin: Admin = Depends(get_current_admin), db: Session = Depends(get_db)):
    """One run and its outcome. A run still `submitted` is checked with the provider again."""
    run = db.get(AdminRun, run_id)
    if run is None:
        raise not_found("Run")
    if run.status == "submitted":
        _confirm(db, run)
    return _run_out(db, run)
