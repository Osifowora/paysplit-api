import time

from fastapi import APIRouter, BackgroundTasks, Depends, Request, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import get_db
from app.deps import client_ip, get_current_user
from app.errors import AppError, not_found
from app.models import Beneficiary, LedgerAccount, SplitRule, User, Wallet, new_id, utcnow
from app.schemas import (
    BankOut,
    BeneficiaryIn,
    BeneficiaryOut,
    BeneficiaryUpdateIn,
    PayInOut,
    ReconcileOut,
    WalletIn,
    WalletOut,
    WalletUpdateIn,
)
from app.services import ledger
from app.providers.base import ProviderError
from app.providers.registry import payment_provider
from app.services.engine import sync_collection_credits
from app.services.notify import audit
from app.services.wallets import apply_account_info, ensure_collection_wallet, get_collection_wallet, provision

router = APIRouter(prefix="/v1")


def _wallet_out(db: Session, w: Wallet) -> WalletOut:
    key = f"user:{w.user_id}:collection" if w.kind == "collection" else f"wallet:{w.id}"
    acct = db.scalar(select(LedgerAccount).where(LedgerAccount.key == key))
    return WalletOut.model_validate(w).model_copy(update={"balance_kobo": ledger.balance(db, acct) if acct else 0})


# ---------------------------------------------------------------- collection account

@router.post("/collection-account", response_model=WalletOut, tags=["Collection account"])
def open_collection_account(request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Open (or finish opening) the dedicated account that receives salary. Needs KYC tier 1. Idempotent."""
    w = ensure_collection_wallet(db, payment_provider(), user)
    audit(db, "collection_account.opened", user_id=user.id, target_type="wallet", target_id=w.id,
          ip=client_ip(request))
    db.commit()
    return _wallet_out(db, w)


@router.get("/collection-account", response_model=WalletOut, tags=["Collection account"])
def get_collection_account(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Bank details to give your employer, and the balance not yet split."""
    w = get_collection_wallet(db, user.id)
    if w is None:
        raise not_found("Collection account")
    if w.provider_status == "pending":
        try:
            apply_account_info(w, payment_provider().get_account(w.provider_reference))
            db.commit()
        except ProviderError:
            pass
    return _wallet_out(db, w)


@router.post("/collection-account/sync", response_model=list[PayInOut], tags=["Collection account"])
def sync_collection(background: BackgroundTasks, user: User = Depends(get_current_user),
                    db: Session = Depends(get_db)):
    """Check the provider for income not yet recorded (fallback when webhooks are not configured).
    New income triggers the automatic split if it is enabled."""
    payments = payment_provider()
    if payments.webhooks_enabled:
        raise AppError(409, "webhooks_active", "Income is recorded from webhooks; no sync needed")
    w = get_collection_wallet(db, user.id)
    if w is None or w.provider_status != "active":
        raise not_found("Collection account")
    try:
        found = sync_collection_credits(db, payments, w)
    except ProviderError as e:
        raise AppError(502, "provider_error", f"Could not read the account: {e.code}")
    if found and user.auto_split_on_credit:
        from app.routers.webhooks import _auto_split
        background.add_task(_auto_split, user.id)
    return found


@router.get("/collection-account/reconcile", response_model=ReconcileOut, tags=["Collection account"])
def reconcile_collection(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Compare PaySplit's ledger with the balance the payment provider holds for this account."""
    w = get_collection_wallet(db, user.id)
    if w is None:
        raise not_found("Collection account")
    ledger_bal = ledger.balance(db, ledger.collection_account(db, user.id))
    transit = ledger.balance(db, ledger.in_transit_account(db, user.id))
    db.commit()
    try:
        info = payment_provider().get_account(w.provider_reference)
    except ProviderError as e:
        return ReconcileOut(ledger_balance_kobo=ledger_bal, provider_available_kobo=None,
                            provider_in_transit_kobo=None, in_transit_kobo=transit, matches=None,
                            note=f"Provider unavailable: {e.code}")
    available = info.available_kobo or 0
    return ReconcileOut(
        ledger_balance_kobo=ledger_bal, provider_available_kobo=available,
        provider_in_transit_kobo=info.in_transit_kobo or 0, in_transit_kobo=transit,
        matches=available == ledger_bal,
        note="Ledger collection balance should equal the provider's available balance once transfers settle",
    )


# ---------------------------------------------------------------- savings wallets

@router.get("/wallets", response_model=list[WalletOut], tags=["Wallets"])
def list_wallets(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    rows = db.scalars(select(Wallet).where(Wallet.user_id == user.id, Wallet.kind == "savings",
                                           Wallet.archived_at.is_(None)).order_by(Wallet.created_at)).all()
    return [_wallet_out(db, w) for w in rows]


@router.post("/wallets", response_model=WalletOut, status_code=status.HTTP_201_CREATED, tags=["Wallets"])
def create_wallet(body: WalletIn, request: Request, user: User = Depends(get_current_user),
                  db: Session = Depends(get_db)):
    """Create a wallet, held at the payment provider. Before identity verification it is saved (status
    `pending`) and opened at the bank automatically once you're verified; it can be used in draft rules."""
    wallet_id = new_id()
    w = Wallet(id=wallet_id, user_id=user.id, kind="savings", name=body.name.strip(), target_kobo=body.target_kobo,
               provider_reference=f"sav.{wallet_id}")
    db.add(w)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise AppError(409, "wallet_exists", "You already have a wallet with this name")
    if user.kyc_tier >= 1:
        provision(db, payment_provider(), user, w)
    audit(db, "wallet.created", user_id=user.id, target_type="wallet", target_id=w.id, ip=client_ip(request))
    db.commit()
    return _wallet_out(db, w)


def _own_wallet(db: Session, user: User, wallet_id: str) -> Wallet:
    w = db.get(Wallet, wallet_id)
    if w is None or w.user_id != user.id or w.kind != "savings" or w.archived_at is not None:
        raise not_found("Wallet")
    return w


@router.get("/wallets/{wallet_id}", response_model=WalletOut, tags=["Wallets"])
def get_wallet(wallet_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return _wallet_out(db, _own_wallet(db, user, wallet_id))


@router.patch("/wallets/{wallet_id}", response_model=WalletOut, tags=["Wallets"])
def update_wallet(wallet_id: str, body: WalletUpdateIn, user: User = Depends(get_current_user),
                  db: Session = Depends(get_db)):
    w = _own_wallet(db, user, wallet_id)
    if body.name is not None:
        w.name = body.name.strip()
    if body.target_kobo is not None:
        w.target_kobo = body.target_kobo
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise AppError(409, "wallet_exists", "You already have a wallet with this name")
    return _wallet_out(db, w)


@router.post("/wallets/{wallet_id}/retry-provisioning", response_model=WalletOut, tags=["Wallets"])
def retry_wallet(wallet_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    w = _own_wallet(db, user, wallet_id)
    if w.provider_status == "active":
        return _wallet_out(db, w)
    if user.kyc_tier < 1:
        raise AppError(403, "kyc_required", "The wallet opens at the bank once your identity is verified")
    provision(db, payment_provider(), user, w)
    return _wallet_out(db, w)


@router.delete("/wallets/{wallet_id}", status_code=status.HTTP_204_NO_CONTENT, tags=["Wallets"])
def delete_wallet(wallet_id: str, request: Request, user: User = Depends(get_current_user),
                  db: Session = Depends(get_db)):
    """Archive an empty wallet that no active rule uses."""
    w = _own_wallet(db, user, wallet_id)
    if _wallet_out(db, w).balance_kobo != 0:
        raise AppError(409, "wallet_not_empty", "Only empty wallets can be deleted")
    if db.scalar(select(SplitRule.id).where(SplitRule.wallet_id == w.id, SplitRule.deleted_at.is_(None))):
        raise AppError(409, "wallet_in_use", "Delete or change the rules that use this wallet first")
    w.archived_at = utcnow()
    audit(db, "wallet.deleted", user_id=user.id, target_type="wallet", target_id=w.id, ip=client_ip(request))
    db.commit()


# ---------------------------------------------------------------- banks & beneficiaries

_bank_cache: dict = {"at": 0.0, "banks": []}


@router.get("/banks", response_model=list[BankOut], tags=["Beneficiaries"])
def list_banks(_: User = Depends(get_current_user)):
    """Nigerian banks and their codes (cached for a day)."""
    if not _bank_cache["banks"] or time.time() - _bank_cache["at"] > 86400:
        try:
            data = payment_provider().list_banks()
        except ProviderError as e:
            raise AppError(502, "provider_error", f"Could not load banks: {e.code}")
        _bank_cache.update(at=time.time(), banks=[BankOut(code=b["code"], name=b["name"]) for b in data])
    return _bank_cache["banks"]


@router.get("/beneficiaries", response_model=list[BeneficiaryOut], tags=["Beneficiaries"])
def list_beneficiaries(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return db.scalars(select(Beneficiary).where(Beneficiary.user_id == user.id, Beneficiary.deleted_at.is_(None))
                      .order_by(Beneficiary.created_at)).all()


@router.post("/beneficiaries", response_model=BeneficiaryOut, status_code=status.HTTP_201_CREATED,
             tags=["Beneficiaries"])
def create_beneficiary(body: BeneficiaryIn, request: Request, user: User = Depends(get_current_user),
                       db: Session = Depends(get_db)):
    """Add a bank account to pay. The account name is looked up at the bank (name enquiry)."""
    dup = db.scalar(select(Beneficiary).where(
        Beneficiary.user_id == user.id, Beneficiary.bank_code == body.bank_code,
        Beneficiary.account_number == body.account_number, Beneficiary.deleted_at.is_(None)))
    if dup:
        raise AppError(409, "beneficiary_exists", "This account is already a beneficiary", {"id": dup.id})
    s = get_settings()
    try:
        resolved = payment_provider().resolve_account(body.bank_code, body.account_number)
        account_name, bank_name, verified = resolved.account_name, resolved.bank_name, True
    except ProviderError as e:
        # The HePaid sandbox cannot look up NGN accounts at all, so test keys may fall back to a
        # client-supplied name (flagged name_verified=false). Live keys never do.
        test_mode = s.hepaid_secret_key.startswith("hp_test_")
        if not (test_mode and s.allow_unresolved_beneficiaries_in_test and body.account_name):
            if e.code == "invalid_recipient":
                raise AppError(422, "invalid_account", "That bank account could not be found"
                               + ("; in test mode pass account_name" if test_mode else ""))
            raise AppError(502, "name_enquiry_unavailable",
                           "Could not verify the account name right now" +
                           ("" if s.is_production else "; in test mode you may pass account_name"),
                           {"provider_code": e.code})
        account_name, bank_name, verified = body.account_name, None, False
    if not account_name:
        raise AppError(422, "invalid_account", "That bank account could not be verified")
    b = Beneficiary(user_id=user.id, label=body.label.strip(), bank_code=body.bank_code, bank_name=bank_name,
                    account_number=body.account_number, account_name=account_name, name_verified=verified)
    db.add(b)
    db.flush()
    audit(db, "beneficiary.created", user_id=user.id, target_type="beneficiary", target_id=b.id,
          ip=client_ip(request), details={"bank_code": b.bank_code, "account_last4": b.account_number[-4:],
                                          "name_verified": verified})
    db.commit()
    return b


def _own_beneficiary(db: Session, user: User, beneficiary_id: str) -> Beneficiary:
    b = db.get(Beneficiary, beneficiary_id)
    if b is None or b.user_id != user.id or b.deleted_at is not None:
        raise not_found("Beneficiary")
    return b


@router.get("/beneficiaries/{beneficiary_id}", response_model=BeneficiaryOut, tags=["Beneficiaries"])
def get_beneficiary(beneficiary_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return _own_beneficiary(db, user, beneficiary_id)


@router.patch("/beneficiaries/{beneficiary_id}", response_model=BeneficiaryOut, tags=["Beneficiaries"])
def update_beneficiary(beneficiary_id: str, body: BeneficiaryUpdateIn, user: User = Depends(get_current_user),
                       db: Session = Depends(get_db)):
    """Only the label can change; to pay a different account, add a new beneficiary."""
    b = _own_beneficiary(db, user, beneficiary_id)
    b.label = body.label.strip()
    db.commit()
    return b


@router.delete("/beneficiaries/{beneficiary_id}", status_code=status.HTTP_204_NO_CONTENT, tags=["Beneficiaries"])
def delete_beneficiary(beneficiary_id: str, request: Request, user: User = Depends(get_current_user),
                       db: Session = Depends(get_db)):
    b = _own_beneficiary(db, user, beneficiary_id)
    if db.scalar(select(SplitRule.id).where(SplitRule.beneficiary_id == b.id, SplitRule.deleted_at.is_(None))):
        raise AppError(409, "beneficiary_in_use", "Delete or change the rules that pay this beneficiary first")
    b.deleted_at = utcnow()
    audit(db, "beneficiary.deleted", user_id=user.id, target_type="beneficiary", target_id=b.id,
          ip=client_ip(request))
    db.commit()
