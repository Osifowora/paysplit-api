import logging
import re

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import get_db
from app.deps import client_ip, get_current_user
from app.errors import AppError
from app.models import KycCheck, User
from app.regions import REGIONS
from app.schemas import IdentityIn, KycCheckOut, KycStatusOut, LivenessIn
from app.security import decrypt_field, encrypt_field, rate_limiter
from app.providers.base import ProviderError, UnsupportedRegion
from app.providers.registry import SUPPORTED_COUNTRIES, payment_provider, verification_provider
from app.services.engine import tier_daily_limit
from app.services.notify import audit, notify
from app.services.wallets import ensure_collection_wallet, open_pending_wallets

log = logging.getLogger("paysplit.kyc")
router = APIRouter(prefix="/v1/kyc", tags=["KYC"])


def names_match(full_name: str, first: str, last: str) -> bool:
    """The ID's first and last names must both appear in the account name (order and case ignored)."""
    tokens = {t.lower() for t in full_name.replace("-", " ").split()}
    return bool(first and last) and first.lower() in tokens and last.lower() in tokens


def _latest(db: Session, user: User, types: tuple[str, ...]) -> KycCheck | None:
    return db.scalar(select(KycCheck).where(KycCheck.user_id == user.id, KycCheck.check_type.in_(types),
                                            KycCheck.status != "error").order_by(KycCheck.created_at.desc()))


def _outcome(passed: bool, last: KycCheck | None) -> str:
    if passed:
        return "approved"
    return "rejected" if last is not None and last.status == "rejected" else "pending"


def _overall(db: Session, user: User) -> tuple[str, str | None]:
    """The PRD's overall status and the user's next step. Provider results are mapped onto one set:
    approved only when every mandatory check passed; a provider outage or a fixable mismatch is
    action_required, not a rejection."""
    region = REGIONS.get(user.country or "")
    if user.country is None or not user.phone:
        return "not_started", "Add your country and phone number at PATCH /v1/me"
    if region is None or not region.verification_available:
        return "not_started", "Verification for your country isn't available yet"
    ids = " or ".join(d.label for d in region.id_documents)
    if user.kyc_tier >= 1:
        if region.liveness == "required" and user.kyc_tier < 2:
            live = db.scalar(select(KycCheck).where(KycCheck.user_id == user.id, KycCheck.check_type == "liveness")
                             .order_by(KycCheck.created_at.desc()))
            if live is None:
                return "in_progress", "Complete the selfie liveness check at POST /v1/kyc/liveness"
            return "action_required", "Your liveness check didn't pass; try again at POST /v1/kyc/liveness"
        if user.kyc_tier < 2:
            return "approved", "Optional: a selfie liveness check (POST /v1/kyc/liveness) raises your limits"
        return "approved", None
    last = db.scalar(select(KycCheck).where(KycCheck.user_id == user.id,
                                            KycCheck.check_type.in_([d.id_type for d in region.id_documents]))
                     .order_by(KycCheck.created_at.desc()))
    if last is None:
        return "not_started", f"Verify your {ids} at POST /v1/kyc/identity"
    if last.status == "in_review":
        return "pending_review", "Your details are being reviewed; we'll notify you"
    if last.status == "error" or (last.failure_reason or "").startswith("Name"):
        return "action_required", (f"Check your name matches your ID, then retry your {ids}"
                                   if last.status == "rejected" else "The check couldn't finish; try again shortly")
    if last.status == "rejected":
        return "rejected", "We couldn't verify this ID. Contact support if you think this is wrong"
    return "in_progress", f"Verify your {ids} at POST /v1/kyc/identity"


def _status(db: Session, user: User) -> KycStatusOut:
    overall, next_step = _overall(db, user)
    return KycStatusOut(status=overall, country=user.country,
        verification_status=_outcome(user.kyc_tier >= 1, _latest(db, user, ("bvn", "nin"))),
        liveness_status=_outcome(user.kyc_tier >= 2, _latest(db, user, ("liveness",))),
        tier=user.kyc_tier, id_type=user.kyc_id_type, id_last4=user.kyc_id_last4,
        verified_name=user.kyc_verified_name, can_receive=user.kyc_tier >= 1, can_disburse=user.kyc_tier >= 1,
        daily_payout_limit_kobo=tier_daily_limit(user.kyc_tier), next_step=next_step,
    )


@router.get("/status", response_model=KycStatusOut)
def kyc_status(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Tier 0: unverified, no collection account or payouts. Tier 1: BVN/NIN verified, limited payouts.
    Tier 2: BVN/NIN + selfie liveness, full limits. `status` is the overall PRD status (not_started,
    in_progress, pending_review, action_required, approved, rejected, reverification_required); the
    per-check statuses are pending | in_review | approved | rejected."""
    return _status(db, user)


@router.get("/checks", response_model=list[KycCheckOut])
def kyc_checks(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return db.scalars(select(KycCheck).where(KycCheck.user_id == user.id).order_by(KycCheck.created_at.desc())).all()


@router.post("/identity", response_model=KycStatusOut)
def verify_identity(body: IdentityIn, request: Request, user: User = Depends(get_current_user),
                    db: Session = Depends(get_db)):
    """Verify one identity document for your profile country (Nigeria: BVN or NIN, through Dojah or
    Prembly). On success your identity is approved (tier 1), your salary account is opened and any wallets
    you set up earlier are opened at the bank."""
    rate_limiter.check(f"kyc:{user.id}", limit=5, window_seconds=3600)
    if user.kyc_tier >= 1:
        raise AppError(409, "already_verified", "Identity is already verified")
    if not user.country or not user.phone:
        raise AppError(409, "profile_incomplete", "Add your country and phone number first (PATCH /v1/me)")
    if body.country and body.country.upper() != user.country:
        raise AppError(422, "country_mismatch", "Verify with the country on your profile")
    region = REGIONS[user.country]
    doc = next((d for d in region.id_documents if d.id_type == body.id_type), None)
    if doc is None:
        raise AppError(422, "invalid_id_type", f"For {region.name}, choose one of: "
                       f"{', '.join(d.id_type for d in region.id_documents)}")
    if not re.fullmatch(doc.pattern, body.id_number):
        raise AppError(422, "invalid_id_number", f"A {doc.label} is {doc.hint}")
    try:
        if not region.verification_available:
            raise UnsupportedRegion(user.country)
        kyc = verification_provider(user.country)
    except UnsupportedRegion:
        raise AppError(422, "unsupported_region", f"Verification in {region.name} isn't available yet. "
                       f"Available: {', '.join(SUPPORTED_COUNTRIES)}")
    last4 = body.id_number[-4:]
    check = KycCheck(user_id=user.id, check_type=body.id_type, status="error", id_last4=last4)
    db.add(check)
    try:
        record = kyc.lookup_identity(body.id_type, body.id_number)
    except ProviderError as e:
        check.failure_reason = f"provider error {e.status}"
        audit(db, "kyc.identity_error", user_id=user.id, ip=client_ip(request), details={"status": e.status})
        db.commit()
        if e.code == "not_found":
            raise AppError(422, "kyc_not_found", "We couldn't find that ID number")
        raise AppError(502, "kyc_provider_error", "Verification provider is unavailable, try again shortly")

    first, last = record.first_name, record.last_name
    matched = names_match(user.full_name, first, last)
    check.summary = {"name_match": matched, "provider": kyc.name, "country": kyc.country}
    if get_settings().kyc_require_name_match and not matched:
        check.status = "rejected"
        check.failure_reason = "Name on the ID does not match the account name"
        audit(db, "kyc.identity_failed", user_id=user.id, ip=client_ip(request), details={"reason": "name_mismatch"})
        notify(db, user, "kyc.failed", "Identity verification failed",
               "The name on your ID does not match your PaySplit account name.")
        db.commit()
        raise AppError(422, "kyc_name_mismatch", "The name on the ID does not match your account name")

    check.status = "approved"
    user.kyc_tier = 1
    user.kyc_id_type = body.id_type
    user.kyc_id_encrypted = encrypt_field(body.id_number)
    user.kyc_id_last4 = last4
    user.kyc_verified_name = f"{first} {last}".strip() or user.full_name
    audit(db, "kyc.identity_verified", user_id=user.id, ip=client_ip(request), details={"id_type": body.id_type})
    notify(db, user, "kyc.verified", "Identity verified",
           "Your identity is verified (tier 1). Your collection account is being opened.")
    db.commit()

    try:
        ensure_collection_wallet(db, payment_provider(), user)
    except AppError as e:  # verification stands; the account can be opened later via POST /v1/collection-account
        log.warning("Collection account for %s not opened yet: %s", user.id, e.message)
    open_pending_wallets(db, payment_provider(), user)
    return _status(db, user)


@router.post("/liveness", response_model=KycStatusOut)
def verify_liveness(body: LivenessIn, request: Request, user: User = Depends(get_current_user),
                    db: Session = Depends(get_db)):
    """Selfie liveness check plus a face match against the verified BVN/NIN photo. Success gives tier 2."""
    rate_limiter.check(f"liveness:{user.id}", limit=5, window_seconds=3600)
    if user.kyc_tier < 1:
        raise AppError(409, "identity_first", "Verify your BVN or NIN first")
    if user.kyc_tier >= 2:
        raise AppError(409, "already_verified", "Liveness is already verified")
    check = KycCheck(user_id=user.id, check_type="liveness", status="error", id_last4=user.kyc_id_last4)
    db.add(check)
    identity = _latest(db, user, ("bvn", "nin"))
    kyc = verification_provider(((identity.summary or {}) if identity else {}).get("country", "NG"))
    try:
        result = kyc.check_liveness(user.kyc_id_type, decrypt_field(user.kyc_id_encrypted), body.selfie_image)
    except ProviderError as e:
        check.failure_reason = f"provider error {e.status}"
        db.commit()
        raise AppError(502 if e.status in (0,) or e.status >= 500 else 422, "kyc_provider_error",
                       "Liveness check could not be completed", {"provider_status": e.status})

    check.summary = {"liveness_score": result.liveness_score,
                     "face_match_confidence": result.face_match_confidence, "provider": kyc.name}
    if result.status != "approved":
        check.status = "rejected"
        check.failure_reason = "Liveness or face match failed"
        audit(db, "kyc.liveness_failed", user_id=user.id, ip=client_ip(request), details=check.summary)
        notify(db, user, "kyc.failed", "Liveness check failed", "Your selfie check did not pass. Please try again "
               "in good light, facing the camera.")
        db.commit()
        raise AppError(422, "liveness_failed", "Liveness or face match failed", check.summary)
    check.status = "approved"
    user.kyc_tier = 2
    audit(db, "kyc.liveness_verified", user_id=user.id, ip=client_ip(request), details=check.summary)
    notify(db, user, "kyc.verified", "Fully verified", "Your liveness check passed. Full payout limits are active.")
    db.commit()
    return _status(db, user)
