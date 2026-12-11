"""Split rules: one per wallet or beneficiary, saved as drafts and activated after review.

Statuses: draft (saved, never runs) -> active (runs on every confirmed salary) <-> paused. Drafts can be
created before identity verification; activating needs verification, so nothing can run before it.
"""
from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import get_db
from app.deps import client_ip, get_current_user
from app.errors import AppError, not_found
from app.models import Beneficiary, Payout, SplitRule, User, Wallet, utcnow
from app.schemas import PayoutOut, PreviewLine, PreviewOut, RuleDetailOut, RuleIn, RuleOut
from app.services.engine import active_rules, recipient_for
from app.services.notify import audit
from app.services.split_engine import RuleInput, plan_split, validate_rule_set

router = APIRouter(prefix="/v1/rules", tags=["Split rules"])


def _to_input(r) -> RuleInput:
    return RuleInput(r.id, r.kind, r.priority, r.amount_kobo, r.basis_points, getattr(r, "created_at", None))


def _destination(db: Session, rule) -> Beneficiary | Wallet | None:
    if rule.destination_type == "beneficiary":
        b = db.get(Beneficiary, rule.beneficiary_id) if rule.beneficiary_id else None
        return b if b is not None and b.deleted_at is None else None
    w = db.get(Wallet, rule.wallet_id) if rule.wallet_id else None
    return w if w is not None and w.kind == "savings" and w.archived_at is None else None


def rule_for_destination(db: Session, user_id: str, *, wallet_id: str | None = None,
                         beneficiary_id: str | None = None) -> SplitRule | None:
    """The one live rule for a wallet or beneficiary, if any."""
    q = select(SplitRule).where(SplitRule.user_id == user_id, SplitRule.deleted_at.is_(None))
    q = q.where(SplitRule.wallet_id == wallet_id) if wallet_id else q.where(SplitRule.beneficiary_id == beneficiary_id)
    return db.scalar(q)


def _check_destination(db: Session, user: User, body: RuleIn, rule_id: str | None) -> None:
    dest = _destination(db, body)
    if dest is None or dest.user_id != user.id:
        raise AppError(422, "invalid_destination",
                       "Beneficiary not found" if body.destination_type == "beneficiary" else "Wallet not found")
    other = rule_for_destination(db, user.id, wallet_id=body.wallet_id, beneficiary_id=body.beneficiary_id)
    if other is not None and other.id != rule_id:
        raise AppError(409, "destination_has_rule",
                       f"This {body.destination_type} already has a rule ({other.name}). Reconfigure that rule "
                       f"instead: PUT /v1/rules/{other.id}", {"rule_id": other.id})


def _check_set(db: Session, user: User, candidate: RuleInput) -> None:
    others = [_to_input(r) for r in active_rules(db, user.id) if r.id != candidate.rule_id]
    problems = validate_rule_set(others + [candidate], user.expected_income_kobo)
    if problems:
        raise AppError(422, "rules_exceed_income", problems[0], {"problems": problems})


def blocked_reason(db: Session, user: User, r: SplitRule) -> str | None:
    """Why the rule would not run on the next salary, so a rule is never shown as working when it isn't."""
    if r.status == "draft":
        return "Draft: review and activate it to use it"
    if r.status == "paused":
        return "Paused"
    if user.kyc_tier < 1:
        return "Verify your identity to allow splits"
    if _destination(db, r) is None:
        return f"The {r.destination_type} was removed"
    if recipient_for(db, r) is None:
        return "The wallet is still being set up at the bank"
    return None


def _out(db: Session, user: User, r: SplitRule, detail: bool = False):
    dest = _destination(db, r)
    reason = blocked_reason(db, user, r)
    extra = {"destination_name": (dest.label if isinstance(dest, Beneficiary) else dest.name) if dest else None,
             "destination_category": dest.category if dest else None,
             "can_execute": reason is None, "blocked_reason": reason}
    if not detail:
        return RuleOut.model_validate(r).model_copy(update=extra)
    runs = db.scalars(select(Payout).where(Payout.rule_id == r.id).order_by(Payout.created_at.desc()).limit(50)).all()
    data = RuleOut.model_validate(r).model_dump() | extra
    return RuleDetailOut(**data, executions=[PayoutOut.model_validate(p) for p in runs])


def _own(db: Session, user: User, rule_id: str) -> SplitRule:
    r = db.get(SplitRule, rule_id)
    if r is None or r.user_id != user.id or r.deleted_at is not None:
        raise not_found("Rule")
    return r


def _set_status(r: SplitRule, new: str) -> None:
    r.status = new
    r.active = new == "active"


@router.get("", response_model=list[RuleOut])
def list_rules(status_filter: str | None = Query(None, alias="status", pattern="^(draft|active|paused)$"),
               user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Your rules in execution order (priority 1 first; ties go to the older rule). Filter by status."""
    q = select(SplitRule).where(SplitRule.user_id == user.id, SplitRule.deleted_at.is_(None))
    if status_filter:
        q = q.where(SplitRule.status == status_filter)
    return [_out(db, user, r) for r in db.scalars(q.order_by(SplitRule.priority, SplitRule.created_at))]


@router.post("", response_model=RuleOut, status_code=status.HTTP_201_CREATED)
def create_rule(body: RuleIn, request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Save a rule as a **draft**: a fixed amount (kobo) or a percentage (basis points) of the confirmed salary,
    for one wallet or beneficiary. A destination can have only one rule (409 `destination_has_rule` points to
    it). Review it with GET /v1/rules/{id}, then POST /v1/rules/{id}/activate. Allowed before verification."""
    _check_destination(db, user, body, None)
    r = SplitRule(user_id=user.id, status="draft", active=False, **body.model_dump())
    db.add(r)
    db.flush()
    audit(db, "rule.created", user_id=user.id, target_type="rule", target_id=r.id, ip=client_ip(request),
          details=body.model_dump())
    db.commit()
    return _out(db, user, r)


@router.get("/preview", response_model=PreviewOut)
def preview(amount_kobo: int | None = Query(None, gt=0, description="Defaults to your expected income"),
            user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """What-if: how an income of this size would be split by your active rules. Nothing moves.
    For what Run Now would do with the money actually waiting, use GET /v1/cycles/preview."""
    base = amount_kobo or user.expected_income_kobo
    if not base:
        raise AppError(422, "amount_required", "Pass amount_kobo or set an expected income")
    rules = active_rules(db, user.id)
    names = {r.id: r.name for r in rules}
    plan = plan_split(base, [_to_input(r) for r in rules], get_settings().min_transfer_kobo)
    return PreviewOut(
        source="amount" if amount_kobo else "expected_income",
        base_kobo=base, allocated_kobo=plan.allocated_kobo, remainder_kobo=plan.remainder_kobo,
        lines=[PreviewLine(rule_id=a.rule_id, rule_name=names[a.rule_id], requested_kobo=a.requested_kobo,
                           available_kobo=a.available_kobo, amount_kobo=a.amount_kobo, status=a.status,
                           reason=a.reason) for a in plan.allocations],
    )


@router.get("/{rule_id}", response_model=RuleDetailOut)
def get_rule(rule_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """The full rule (the review before activation) and its results in past splits."""
    return _out(db, user, _own(db, user, rule_id), detail=True)


@router.put("/{rule_id}", response_model=RuleOut)
def replace_rule(rule_id: str, body: RuleIn, request: Request, user: User = Depends(get_current_user),
                 db: Session = Depends(get_db)):
    """Reconfigure a rule (also from its wallet or beneficiary). It keeps its status; an active rule is
    re-checked against your other active rules."""
    r = _own(db, user, rule_id)
    _check_destination(db, user, body, r.id)
    if r.status == "active":
        _check_set(db, user, RuleInput(r.id, body.kind, body.priority, body.amount_kobo, body.basis_points))
    for k, v in body.model_dump().items():
        setattr(r, k, v)
    audit(db, "rule.updated", user_id=user.id, target_type="rule", target_id=r.id, ip=client_ip(request),
          details=body.model_dump())
    db.commit()
    return _out(db, user, r)


@router.post("/{rule_id}/activate", response_model=RuleOut)
def activate_rule(rule_id: str, request: Request, user: User = Depends(get_current_user),
                  db: Session = Depends(get_db)):
    """Confirm a reviewed draft (or resume a paused rule). Needs identity verification."""
    r = _own(db, user, rule_id)
    if user.kyc_tier < 1:
        raise AppError(403, "kyc_required", "Verify your identity before activating rules. Your draft is saved.",
                       {"next_step": "POST /v1/kyc/identity"})
    if _destination(db, r) is None:
        raise AppError(409, "destination_unavailable", f"The {r.destination_type} for this rule was removed")
    _check_set(db, user, _to_input(r))
    _set_status(r, "active")
    audit(db, "rule.activated", user_id=user.id, target_type="rule", target_id=r.id, ip=client_ip(request))
    db.commit()
    return _out(db, user, r)


@router.post("/{rule_id}/pause", response_model=RuleOut)
def pause_rule(rule_id: str, request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Stop the rule from running in future splits. Past results are kept."""
    r = _own(db, user, rule_id)
    if r.status != "active":
        raise AppError(409, "not_active", "Only an active rule can be paused")
    _set_status(r, "paused")
    audit(db, "rule.paused", user_id=user.id, target_type="rule", target_id=r.id, ip=client_ip(request))
    db.commit()
    return _out(db, user, r)


@router.post("/{rule_id}/resume", response_model=RuleOut)
def resume_rule(rule_id: str, request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Make a paused rule active again (same checks as activation)."""
    return activate_rule(rule_id, request, user, db)


@router.delete("/{rule_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_rule(rule_id: str, request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Soft delete: past results keep pointing at the rule, and the destination is free for a new rule."""
    r = _own(db, user, rule_id)
    r.deleted_at = utcnow()
    _set_status(r, "paused")
    audit(db, "rule.deleted", user_id=user.id, target_type="rule", target_id=r.id, ip=client_ip(request))
    db.commit()
