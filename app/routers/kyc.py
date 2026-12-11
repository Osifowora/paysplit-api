import logging

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import get_db
from app.deps import client_ip, get_current_user
from app.errors import AppError
from app.models import KycCheck, User
from app.schemas import IdentityIn, KycCheckOut, KycStatusOut, LivenessIn
from app.security import decrypt_field, encrypt_field, rate_limiter
from app.services.dojah import names_from_entity, names_match
from app.services.kyc import KycError, get_kyc, provider_name
from app.services.engine import tier_daily_limit
from app.services.hepaid import get_hepaid
from app.services.notify import audit, notify
from app.services.wallets import ensure_collection_wallet

log = logging.getLogger("paysplit.kyc")
router = APIRouter(prefix="/v1/kyc", tags=["KYC"])


def _status(user: User) -> KycStatusOut:
    next_step = {0: "Submit your BVN or NIN to POST /v1/kyc/identity",
                 1: "Complete a selfie liveness check at POST /v1/kyc/liveness for higher limits"}.get(user.kyc_tier)
    return KycStatusOut(
        tier=user.kyc_tier, id_type=user.kyc_id_type, id_last4=user.kyc_id_last4,
        verified_name=user.kyc_verified_name, can_receive=user.kyc_tier >= 1, can_disburse=user.kyc_tier >= 1,
        daily_payout_limit_kobo=tier_daily_limit(user.kyc_tier), next_step=next_step,
    )


@router.get("/status", response_model=KycStatusOut)
def kyc_status(user: User = Depends(get_current_user)):
    """Tier 0: unverified, no collection account or payouts. Tier 1: BVN/NIN verified, limited payouts.
    Tier 2: BVN/NIN + selfie liveness, full limits."""
    return _status(user)


@router.get("/checks", response_model=list[KycCheckOut])
def kyc_checks(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return db.scalars(select(KycCheck).where(KycCheck.user_id == user.id).order_by(KycCheck.created_at.desc())).all()


@router.post("/identity", response_model=KycStatusOut)
def verify_identity(body: IdentityIn, request: Request, user: User = Depends(get_current_user),
                    db: Session = Depends(get_db)):
    """Verify a BVN or NIN with the KYC provider (Prembly or Dojah). On success the user reaches tier 1 and a collection account is opened."""
    rate_limiter.check(f"kyc:{user.id}", limit=5, window_seconds=3600)
    if user.kyc_tier >= 1:
        raise AppError(409, "already_verified", "Identity is already verified")
    last4 = body.id_number[-4:]
    check = KycCheck(user_id=user.id, check_type=body.id_type, status="error", id_last4=last4)
    db.add(check)
    try:
        kyc = get_kyc()
        entity = kyc.lookup_bvn(body.id_number) if body.id_type == "bvn" else kyc.lookup_nin(body.id_number)
    except KycError as e:
        check.failure_reason = f"provider error {e.status}"
        audit(db, "kyc.identity_error", user_id=user.id, ip=client_ip(request), details={"status": e.status})
        db.commit()
        if e.status in (400, 404, 422):
            raise AppError(422, "kyc_not_found", "We couldn't find that ID number")
        raise AppError(502, "kyc_provider_error", "Verification provider is unavailable, try again shortly")

    first, last = names_from_entity(entity)
    matched = names_match(user.full_name, first, last)
    check.summary = {"name_match": matched, "provider": provider_name()}
    if get_settings().kyc_require_name_match and not matched:
        check.status = "failed"
        check.failure_reason = "Name on the ID does not match the account name"
        audit(db, "kyc.identity_failed", user_id=user.id, ip=client_ip(request), details={"reason": "name_mismatch"})
        notify(db, user, "kyc.failed", "Identity verification failed",
               "The name on your ID does not match your PaySplit account name.")
        db.commit()
        raise AppError(422, "kyc_name_mismatch", "The name on the ID does not match your account name")

    check.status = "passed"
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
        ensure_collection_wallet(db, get_hepaid(), user)
    except AppError as e:  # verification stands; the account can be opened later via POST /v1/collection-account
        log.warning("Collection account for %s not opened yet: %s", user.id, e.message)
    return _status(user)


@router.post("/liveness", response_model=KycStatusOut)
def verify_liveness(body: LivenessIn, request: Request, user: User = Depends(get_current_user),
                    db: Session = Depends(get_db)):
    """Selfie liveness check plus a face match against the verified BVN/NIN photo. Success gives tier 2."""
    rate_limiter.check(f"liveness:{user.id}", limit=5, window_seconds=3600)
    if user.kyc_tier < 1:
        raise AppError(409, "identity_first", "Verify your BVN or NIN first")
    if user.kyc_tier >= 2:
        raise AppError(409, "already_verified", "Liveness is already verified")
    s = get_settings()
    check = KycCheck(user_id=user.id, check_type="liveness", status="error", id_last4=user.kyc_id_last4)
    db.add(check)
    try:
        kyc = get_kyc()
        live = (kyc.liveness(body.selfie_image).get("liveness") or {})
        match = kyc.verify_selfie(user.kyc_id_type, decrypt_field(user.kyc_id_encrypted), body.selfie_image,
                                    s.kyc_selfie_threshold).get("selfie_verification") or {}
    except KycError as e:
        check.failure_reason = f"provider error {e.status}"
        db.commit()
        raise AppError(502 if e.status in (0,) or e.status >= 500 else 422, "kyc_provider_error",
                       "Liveness check could not be completed", {"provider_status": e.status})

    passed = bool(live.get("liveness_check")) and bool(match.get("match"))
    check.summary = {"liveness_probability": live.get("liveness_probability"),
                     "face_match_confidence": match.get("confidence_value"), "provider": provider_name()}
    if not passed:
        check.status = "failed"
        check.failure_reason = "Liveness or face match failed"
        audit(db, "kyc.liveness_failed", user_id=user.id, ip=client_ip(request), details=check.summary)
        notify(db, user, "kyc.failed", "Liveness check failed", "Your selfie check did not pass. Please try again "
               "in good light, facing the camera.")
        db.commit()
        raise AppError(422, "liveness_failed", "Liveness or face match failed", check.summary)
    check.status = "passed"
    user.kyc_tier = 2
    audit(db, "kyc.liveness_verified", user_id=user.id, ip=client_ip(request), details=check.summary)
    notify(db, user, "kyc.verified", "Fully verified", "Your liveness check passed. Full payout limits are active.")
    db.commit()
    return _status(user)
