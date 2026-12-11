from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db import get_db
from app.deps import client_ip, get_current_user, get_signed_in_user
from app.errors import AppError
from app.regions import REGIONS, normalise_phone
from app.models import AuditLog, SplitRule, User
from app.schemas import (AuditOut, NotificationPrefsIn, NotificationPrefsOut, NotificationTopic, Page, PayScheduleIn,
                         ProfileUpdateIn, UserOut)
from app.services.notify import OPTIONAL_TOPICS, audit
from app.services.split_engine import RuleInput, validate_rule_set

router = APIRouter(prefix="/v1/me", tags=["Profile"])


@router.get("", response_model=UserOut)
def get_profile(user: User = Depends(get_signed_in_user)):
    return user


@router.patch("", response_model=UserOut)
def update_profile(body: ProfileUpdateIn, request: Request, user: User = Depends(get_current_user),
                   db: Session = Depends(get_db)):
    """Profile setup and edits: country (see GET /v1/countries) and a phone number valid for it, and your
    name. Name and country are locked once your identity is verified."""
    changes = body.model_dump(exclude_none=True)
    if "country" in changes:
        changes["country"] = changes["country"].upper()
        if changes["country"] not in REGIONS:
            raise AppError(422, "unsupported_country", "PaySplit doesn't support that country yet",
                           {"supported": list(REGIONS)})
    if user.kyc_tier > 0:
        for field in ("first_name", "last_name", "country"):
            if field in changes and changes[field] != getattr(user, field):
                raise AppError(409, f"{'country' if field == 'country' else 'name'}_locked",
                               "Name and country are locked after identity verification")
    country = changes.get("country", user.country)
    if "phone" in changes or ("country" in changes and user.phone):
        if not country:
            raise AppError(422, "country_required", "Choose your country before adding a phone number")
        try:
            changes["phone"] = normalise_phone(country, changes.get("phone", user.phone))
        except ValueError as e:
            raise AppError(422, "invalid_phone", str(e))
    for k, v in changes.items():
        setattr(user, k, v)
    if "first_name" in changes or "last_name" in changes:
        user.full_name = f"{user.first_name or ''} {user.last_name or ''}".strip()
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


MANDATORY = ["Welcome and email verification", "Identity verification results", "Security alerts (new sign-ins, "
             "password changes)", "Failed and reversed transfers"]


def _prefs(user: User) -> NotificationPrefsOut:
    email = (user.notification_prefs or {}).get("email") or {}
    return NotificationPrefsOut(
        optional=[NotificationTopic(key=k, description=d, email=email.get(k, True))
                  for k, (d, _) in OPTIONAL_TOPICS.items()],
        mandatory=MANDATORY,
        channels={"email": "available", "in_app": "always on", "push": "not available yet", "sms": "not available yet"})


@router.get("/notification-preferences", response_model=NotificationPrefsOut)
def get_notification_prefs(user: User = Depends(get_current_user)):
    """Optional email topics and their settings. In-app notifications are always recorded."""
    return _prefs(user)


@router.put("/notification-preferences", response_model=NotificationPrefsOut)
def set_notification_prefs(body: NotificationPrefsIn, request: Request, user: User = Depends(get_current_user),
                           db: Session = Depends(get_db)):
    """Switch optional email topics on or off. Mandatory notices can't be switched off, and preferences never
    change how money moves."""
    unknown = set(body.email) - set(OPTIONAL_TOPICS)
    if unknown:
        raise AppError(422, "unknown_topic", f"Not optional: {', '.join(sorted(unknown))}",
                       {"optional": list(OPTIONAL_TOPICS)})
    current = dict((user.notification_prefs or {}).get("email") or {})
    current.update(body.email)
    user.notification_prefs = {**(user.notification_prefs or {}), "email": current}
    audit(db, "notifications.preferences_updated", user_id=user.id, ip=client_ip(request), details=body.email)
    db.commit()
    return _prefs(user)


@router.get("/audit-log", response_model=Page[AuditOut])
def my_audit_log(limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
                 user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Security-relevant actions on your account."""
    q = select(AuditLog).where(AuditLog.user_id == user.id)
    total = db.scalar(select(func.count()).select_from(q.subquery()))
    items = db.scalars(q.order_by(AuditLog.created_at.desc()).limit(limit).offset(offset)).all()
    return Page(items=items, total=total, limit=limit, offset=offset)
