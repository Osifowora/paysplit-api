"""Onboarding: the countries PaySplit is configured for, and where a user is in the journey (PRD FR-02/03)."""
from fastapi import APIRouter, Depends
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db import get_db
from app.deps import get_signed_in_user
from app.models import Beneficiary, SplitRule, User, Wallet
from app.regions import REGIONS
from app.schemas import CountryOut, IdDocumentOut, OnboardingOut, OnboardingStep
from app.services.wallets import get_collection_wallet

router = APIRouter(prefix="/v1", tags=["Onboarding"])

RESTRICTED = [
    "Activating or running split rules", "Receiving salary into a PaySplit account",
    "Transfers to beneficiaries", "Moving money between your wallets and salary account",
]


@router.get("/countries", response_model=list[CountryOut])
def countries():
    """Countries PaySplit is configured for: phone format, identity documents and extra fields to show, and
    whether liveness is required. Only countries with `verification_available` can complete KYC today."""
    return [CountryOut(code=r.code, name=r.name, currency=r.currency, dial_code=r.dial_code,
                       id_documents=[IdDocumentOut(**d.__dict__) for d in r.id_documents],
                       extra_fields=list(r.extra_fields), liveness=r.liveness,
                       verification_available=r.verification_available) for r in REGIONS.values()]


def onboarding_for(db: Session, user: User) -> OnboardingOut:
    region = REGIONS.get(user.country or "")
    verified = user.kyc_tier >= 1
    col = get_collection_wallet(db, user.id)
    has_dest = bool(db.scalar(select(func.count(Wallet.id)).where(Wallet.user_id == user.id, Wallet.kind == "savings",
                                                                  Wallet.archived_at.is_(None)))
                    or db.scalar(select(func.count(Beneficiary.id)).where(Beneficiary.user_id == user.id,
                                                                          Beneficiary.deleted_at.is_(None))))
    active_rule = bool(db.scalar(select(func.count(SplitRule.id)).where(
        SplitRule.user_id == user.id, SplitRule.status == "active", SplitRule.deleted_at.is_(None))))
    email = user.email_verified_at is not None
    profile = bool(user.country and user.phone)
    liveness_required = region is not None and region.liveness == "required"

    def step(key, title, done, action, blocked=False, optional=False):
        state = "done" if done else "blocked" if blocked else "optional" if optional else "todo"
        return OnboardingStep(key=key, title=title, status=state, action=None if done else action)

    steps = [
        step("email", "Verify your email", email, "POST /v1/auth/email/verify"),
        step("profile", "Add your country and phone number", profile, "PATCH /v1/me", blocked=not email),
        step("identity", f"Verify your identity ({' or '.join(d.label for d in region.id_documents)})" if region
             else "Verify your identity", verified, "POST /v1/kyc/identity", blocked=not profile),
        step("liveness", "Selfie liveness check", user.kyc_tier >= 2, "POST /v1/kyc/liveness",
             blocked=not verified, optional=not liveness_required),
        step("salary_account", "Get your salary account", bool(col and col.provider_status == "active"),
             "POST /v1/collection-account", blocked=not verified),
        step("salary_date", "Set your expected salary date", bool(user.pay_day), "PUT /v1/me/pay-schedule",
             blocked=not email),
        step("destination", "Create a wallet or save a beneficiary", has_dest, "POST /v1/wallets", blocked=not email),
        step("rule", "Activate a split rule", active_rule, "POST /v1/rules/{id}/activate", blocked=not verified),
    ]
    todo = [s for s in steps if s.status in ("todo", "blocked")]
    return OnboardingOut(
        complete=not todo, can_transact=bool(verified and col and col.provider_status == "active"),
        next_step=next((s for s in steps if s.status == "todo"), None), steps=steps,
        restricted_until_verified=[] if verified else RESTRICTED)


@router.get("/onboarding", response_model=OnboardingOut)
def onboarding(user: User = Depends(get_signed_in_user), db: Session = Depends(get_db)):
    """Where you are in onboarding: each step done or not, the next one, and what stays locked until your
    identity is verified. Completed steps never need repeating. Works before email verification."""
    return onboarding_for(db, user)
