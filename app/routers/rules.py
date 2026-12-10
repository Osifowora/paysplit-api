from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import get_db
from app.deps import client_ip, get_current_user
from app.errors import AppError, not_found
from app.models import Beneficiary, SplitRule, User, Wallet, utcnow
from app.schemas import PreviewLine, PreviewOut, RuleIn, RuleOut
from app.services.notify import audit
from app.services.split_engine import RuleInput, plan_split, validate_rule_set

router = APIRouter(prefix="/v1/rules", tags=["Split rules"])


def _active_rules(db: Session, user_id: str, exclude: str | None = None) -> list[SplitRule]:
    q = select(SplitRule).where(SplitRule.user_id == user_id, SplitRule.deleted_at.is_(None),
                                SplitRule.active.is_(True))
    return [r for r in db.scalars(q) if r.id != exclude]


def _to_input(r) -> RuleInput:
    return RuleInput(r.id, r.kind, r.priority, r.amount_kobo, r.basis_points, getattr(r, "created_at", None))


def _check_destination(db: Session, user: User, body: RuleIn) -> None:
    if body.destination_type == "beneficiary":
        b = db.get(Beneficiary, body.beneficiary_id)
        if b is None or b.user_id != user.id or b.deleted_at is not None:
            raise AppError(422, "invalid_destination", "Beneficiary not found")
    else:
        w = db.get(Wallet, body.wallet_id)
        if w is None or w.user_id != user.id or w.kind != "savings" or w.archived_at is not None:
            raise AppError(422, "invalid_destination", "Savings wallet not found")


def _check_set(db: Session, user: User, body: RuleIn, rule_id: str | None) -> None:
    if not body.active:
        return
    candidate = RuleInput(rule_id or "new", body.kind, body.priority, body.amount_kobo, body.basis_points)
    problems = validate_rule_set([_to_input(r) for r in _active_rules(db, user.id, rule_id)] + [candidate],
                                 user.expected_income_kobo)
    if problems:
        raise AppError(422, "rules_exceed_income", problems[0], {"problems": problems})


@router.get("", response_model=list[RuleOut])
def list_rules(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return db.scalars(select(SplitRule).where(SplitRule.user_id == user.id, SplitRule.deleted_at.is_(None))
                      .order_by(SplitRule.priority, SplitRule.created_at)).all()


@router.post("", response_model=RuleOut, status_code=status.HTTP_201_CREATED)
def create_rule(body: RuleIn, request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """A fixed amount (kobo) or a percentage (basis points) of each income, sent to a beneficiary or a savings
    wallet. Rules run in priority order (lowest first). Percentages are of the whole income."""
    _check_destination(db, user, body)
    _check_set(db, user, body, None)
    r = SplitRule(user_id=user.id, **body.model_dump())
    db.add(r)
    db.flush()
    audit(db, "rule.created", user_id=user.id, target_type="rule", target_id=r.id, ip=client_ip(request),
          details=body.model_dump())
    db.commit()
    return r


@router.get("/preview", response_model=PreviewOut)
def preview(amount_kobo: int | None = Query(None, gt=0, description="Defaults to your expected income"),
            user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Dry run: how an income would be split right now. Nothing moves."""
    base = amount_kobo or user.expected_income_kobo
    if not base:
        raise AppError(422, "amount_required", "Pass amount_kobo or set an expected income")
    rules = _active_rules(db, user.id)
    names = {r.id: r.name for r in rules}
    plan = plan_split(base, [_to_input(r) for r in rules], get_settings().min_transfer_kobo)
    return PreviewOut(
        base_kobo=base, allocated_kobo=plan.allocated_kobo, remainder_kobo=plan.remainder_kobo,
        lines=[PreviewLine(rule_id=a.rule_id, rule_name=names[a.rule_id], requested_kobo=a.requested_kobo,
                           amount_kobo=a.amount_kobo, status=a.status, reason=a.reason) for a in plan.allocations],
    )


def _own(db: Session, user: User, rule_id: str) -> SplitRule:
    r = db.get(SplitRule, rule_id)
    if r is None or r.user_id != user.id or r.deleted_at is not None:
        raise not_found("Rule")
    return r


@router.get("/{rule_id}", response_model=RuleOut)
def get_rule(rule_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return _own(db, user, rule_id)


@router.put("/{rule_id}", response_model=RuleOut)
def replace_rule(rule_id: str, body: RuleIn, request: Request, user: User = Depends(get_current_user),
                 db: Session = Depends(get_db)):
    r = _own(db, user, rule_id)
    _check_destination(db, user, body)
    _check_set(db, user, body, r.id)
    for k, v in body.model_dump().items():
        setattr(r, k, v)
    audit(db, "rule.updated", user_id=user.id, target_type="rule", target_id=r.id, ip=client_ip(request),
          details=body.model_dump())
    db.commit()
    return r


@router.delete("/{rule_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_rule(rule_id: str, request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Soft delete: past payouts keep pointing at the rule."""
    r = _own(db, user, rule_id)
    r.deleted_at = utcnow()
    r.active = False
    audit(db, "rule.deleted", user_id=user.id, target_type="rule", target_id=r.id, ip=client_ip(request))
    db.commit()
