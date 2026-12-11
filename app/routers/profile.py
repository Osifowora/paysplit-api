from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db import get_db
from app.deps import client_ip, get_current_user
from app.errors import AppError
from app.models import AuditLog, SplitRule, User
from app.schemas import AuditOut, Page, PayScheduleIn, ProfileUpdateIn, UserOut
from app.services.notify import audit
from app.services.split_engine import RuleInput, validate_rule_set

router = APIRouter(prefix="/v1/me", tags=["Profile"])


@router.get("", response_model=UserOut)
def get_profile(user: User = Depends(get_current_user)):
    return user


@router.patch("", response_model=UserOut)
def update_profile(body: ProfileUpdateIn, request: Request, user: User = Depends(get_current_user),
                   db: Session = Depends(get_db)):
    if body.full_name is not None and user.kyc_tier > 0 and body.full_name != user.full_name:
        raise AppError(409, "name_locked", "Your name is locked after identity verification")
    changes = body.model_dump(exclude_none=True)
    for k, v in changes.items():
        setattr(user, k, v)
    audit(db, "profile.updated", user_id=user.id, ip=client_ip(request), details={"fields": list(changes)})
    db.commit()
    return user


@router.put("/pay-schedule", response_model=UserOut)
def set_pay_schedule(body: PayScheduleIn, request: Request, user: User = Depends(get_current_user),
                     db: Session = Depends(get_db)):
    """Your expected salary day (1-31) and income, and whether to split automatically when salary arrives.
    The expected day is shown on the dashboard and used for reminders; it never starts a split."""
    if body.expected_income_kobo:
        rules = db.scalars(select(SplitRule).where(SplitRule.user_id == user.id, SplitRule.active.is_(True),
                                                   SplitRule.deleted_at.is_(None))).all()
        problems = validate_rule_set(
            [RuleInput(r.id, r.kind, r.priority, r.amount_kobo, r.basis_points) for r in rules],
            body.expected_income_kobo)
        if problems:
            raise AppError(422, "rules_exceed_income", problems[0], {"problems": problems})
    user.pay_day = body.expected_salary_day
    user.expected_income_kobo = body.expected_income_kobo
    user.auto_split_on_credit = body.auto_split_on_credit
    audit(db, "pay_schedule.updated", user_id=user.id, ip=client_ip(request), details=body.model_dump())
    db.commit()
    return user


@router.get("/audit-log", response_model=Page[AuditOut])
def my_audit_log(limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
                 user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Security-relevant actions on your account."""
    q = select(AuditLog).where(AuditLog.user_id == user.id)
    total = db.scalar(select(func.count()).select_from(q.subquery()))
    items = db.scalars(q.order_by(AuditLog.created_at.desc()).limit(limit).offset(offset)).all()
    return Page(items=items, total=total, limit=limit, offset=offset)
