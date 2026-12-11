import time

from fastapi import APIRouter, BackgroundTasks, Depends, Header, Query, Request, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import get_db
from app.deps import client_ip, get_current_user
from app.errors import AppError, not_found
from app.models import (Beneficiary, JournalEntry, LedgerAccount, LedgerLine, Payout, SplitRule, User, Wallet,
                        WalletMovement, new_id, utcnow)
from app.schemas import (
    BankOut,
    BeneficiaryDetailOut,
    BeneficiaryIn,
    BeneficiaryOut,
    BeneficiaryUpdateIn,
    LinkedRule,
    MoveQuoteOut,
    PayInOut,
    PayoutOut,
    ReconcileOut,
    WalletDetailOut,
    WalletIn,
    WalletMovementIn,
    WalletMovementOut,
    WalletOut,
    WalletUpdateIn,
)
from app.services import ledger
from app.providers.base import ProviderError
from app.providers.registry import payment_provider
from app.services.engine import sync_collection_credits
from app.services.notify import audit, naira, notify
from app.services.wallets import apply_account_info, ensure_collection_wallet, get_collection_wallet, provision

router = APIRouter(prefix="/v1")


def _ledger_acct(db: Session, w: Wallet) -> LedgerAccount | None:
    key = f"user:{w.user_id}:collection" if w.kind == "collection" else f"wallet:{w.id}"
    return db.scalar(select(LedgerAccount).where(LedgerAccount.key == key))


def linked_rule(db: Session, user_id: str, *, wallet_id: str | None = None,
                beneficiary_id: str | None = None) -> LinkedRule | None:
    from app.routers.rules import rule_for_destination
    r = rule_for_destination(db, user_id, wallet_id=wallet_id, beneficiary_id=beneficiary_id)
    return LinkedRule(id=r.id, name=r.name, status=r.status, kind=r.kind, amount_kobo=r.amount_kobo,
                      basis_points=r.basis_points, priority=r.priority) if r else None


def _wallet_out(db: Session, w: Wallet) -> WalletOut:
    acct = _ledger_acct(db, w)
    bal = ledger.balance(db, acct) if acct else 0
    progress = round(min(100.0, 100 * bal / w.target_kobo), 1) if w.target_kobo else None
    rule = linked_rule(db, w.user_id, wallet_id=w.id) if w.kind == "savings" else None
    return WalletOut.model_validate(w).model_copy(update={"balance_kobo": bal, "target_progress_percent": progress,
                                                          "rule": rule})


def mask(account_number: str) -> str:
    return "******" + account_number[-4:]


def _ben_out(db: Session, b: Beneficiary, reveal: bool = False) -> BeneficiaryOut:
    return BeneficiaryOut.model_validate(b).model_copy(update={
        "account_number": b.account_number if reveal else mask(b.account_number),
        "rule": linked_rule(db, b.user_id, beneficiary_id=b.id)})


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
    w = Wallet(id=wallet_id, user_id=user.id, kind="savings", name=body.name.strip(), category=body.category,
               description=body.description, target_kobo=body.target_kobo, provider_reference=f"sav.{wallet_id}")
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


@router.get("/wallets/{wallet_id}", response_model=WalletDetailOut, tags=["Wallets"])
def get_wallet(wallet_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """The wallet's balance, category, target progress (informational), linked rule, totals allocated and
    moved back to the salary account, pending moves and recent activity."""
    from app.routers.money import _payout_statuses, _tx_out, _user_accounts
    w = _own_wallet(db, user, wallet_id)
    out = _wallet_out(db, w)
    acct = _ledger_acct(db, w)
    allocated, entries = 0, []
    if acct:
        allocated = int(db.scalar(select(func.coalesce(func.sum(LedgerLine.amount_kobo), 0))
                                  .join(JournalEntry, JournalEntry.id == LedgerLine.entry_id)
                                  .where(LedgerLine.account_id == acct.id, JournalEntry.kind == "payout_settled")))
        entries = db.scalars(select(JournalEntry).join(LedgerLine, LedgerLine.entry_id == JournalEntry.id)
                             .where(LedgerLine.account_id == acct.id)
                             .order_by(JournalEntry.created_at.desc()).limit(10)).all()
    moves = db.scalars(select(WalletMovement).where(WalletMovement.wallet_id == w.id)
                       .order_by(WalletMovement.created_at.desc()).limit(20)).all()
    pending = _pending_moves(db, w)
    mine = {a.id for a in _user_accounts(db, user.id)}
    return WalletDetailOut(
        **out.model_dump(), total_allocated_kobo=allocated, pending_kobo=pending,
        total_moved_to_salary_kobo=int(db.scalar(select(func.coalesce(func.sum(WalletMovement.amount_kobo), 0))
                                                 .where(WalletMovement.wallet_id == w.id,
                                                        WalletMovement.status == "success"))),
        available_kobo=out.balance_kobo - pending,
        recent_activity=[_tx_out(e, mine, _payout_statuses(db, entries)) for e in entries],
        movements=[WalletMovementOut.model_validate(m) for m in moves])


def _pending_moves(db: Session, w: Wallet) -> int:
    return int(db.scalar(select(func.coalesce(func.sum(WalletMovement.amount_kobo), 0))
                         .where(WalletMovement.wallet_id == w.id, WalletMovement.status == "pending")))


def _move_check(db: Session, user: User, w: Wallet, amount: int) -> tuple[int, str | None]:
    available = _wallet_out(db, w).balance_kobo - _pending_moves(db, w)
    col = get_collection_wallet(db, user.id)
    if user.kyc_tier < 1:
        return available, "Verify your identity first"
    if w.provider_status != "active" or col is None or col.provider_status != "active":
        return available, "The wallet or your salary account isn't open at the bank yet"
    if amount > available:
        return available, f"Only {naira(available)} is available in this wallet"
    return available, None


@router.get("/wallets/{wallet_id}/move-to-salary", response_model=MoveQuoteOut, tags=["Wallets"])
def move_quote(wallet_id: str, amount_kobo: int = Query(gt=0), user: User = Depends(get_current_user),
               db: Session = Depends(get_db)):
    """The confirmation screen for Move to Salary Account: source, destination, amount, fee and whether it is
    allowed. Nothing moves."""
    w = _own_wallet(db, user, wallet_id)
    available, reason = _move_check(db, user, w, amount_kobo)
    return MoveQuoteOut(source_wallet=w.name, destination="Your PaySplit salary account", amount_kobo=amount_kobo,
                        fee_kobo=0, available_kobo=available, allowed=reason is None, reason=reason)


@router.post("/wallets/{wallet_id}/move-to-salary", response_model=WalletMovementOut, tags=["Wallets"])
def move_to_salary(wallet_id: str, body: WalletMovementIn, request: Request,
                   idempotency_key: str = Header(..., alias="Idempotency-Key", min_length=8, max_length=100),
                   user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Move to Salary Account: an internal movement from a wallet back to your own salary account (no fee).
    Repeating the request with the same Idempotency-Key returns the same movement, and resends a pending one
    under the same provider reference, so the money can only move once. Balances change when the provider
    confirms."""
    w = _own_wallet(db, user, wallet_id)
    mv = db.scalar(select(WalletMovement).where(WalletMovement.user_id == user.id,
                                                WalletMovement.idempotency_key == idempotency_key))
    if mv is None:
        acct = ledger.savings_account(db, w)
        db.scalars(select(LedgerAccount).where(LedgerAccount.id == acct.id).with_for_update()).all()  # serialise
        _, reason = _move_check(db, user, w, body.amount_kobo)
        if reason:
            db.rollback()
            raise AppError(422 if "available" in reason else 403 if "identity" in reason else 409,
                           "move_not_allowed", reason)
        mv_id = new_id()
        mv = WalletMovement(id=mv_id, user_id=user.id, wallet_id=w.id, amount_kobo=body.amount_kobo,
                            reference=f"ps.mv.{mv_id}", idempotency_key=idempotency_key)
        db.add(mv)
        audit(db, "wallet.move_requested", user_id=user.id, target_type="wallet", target_id=w.id,
              ip=client_ip(request), details={"amount_kobo": body.amount_kobo, "movement_id": mv_id})
        db.commit()
    if mv.wallet_id != w.id:
        raise AppError(409, "idempotency_conflict", "This Idempotency-Key was used for another wallet")
    if mv.status == "pending":
        _send_move(db, user, w, mv)
    return mv


def _send_move(db: Session, user: User, w: Wallet, mv: WalletMovement) -> None:
    col = get_collection_wallet(db, user.id)
    mv.attempts += 1
    try:
        result = payment_provider().move_to_wallet(mv.reference, mv.amount_kobo, f"PaySplit from {w.name}",
                                                   w.provider_reference, col.provider_reference)
    except ProviderError as e:
        if e.retryable:  # outcome unknown: stays pending; resending with the same key is safe
            mv.failure_reason = f"awaiting confirmation: {e.code}"[:300]
        else:
            mv.status, mv.failure_reason, mv.completed_at = "failed", f"{e.code}: {e.message}"[:300], utcnow()
        db.commit()
        return
    if result.status != "success":
        if result.status == "failed":
            mv.status, mv.failure_reason, mv.completed_at = "failed", result.failure_reason, utcnow()
        db.commit()
        return
    ledger.post_entry(db, reference=f"move:{mv.id}", kind="wallet_to_salary",
                      description=f"Moved from {w.name} to your salary account",
                      lines=[(ledger.savings_account(db, w), -mv.amount_kobo),
                             (ledger.collection_account(db, user.id), mv.amount_kobo)], user_id=user.id)
    mv.status, mv.failure_reason, mv.completed_at = "success", None, utcnow()
    notify(db, user, "wallet.moved_to_salary", "Money moved to your salary account",
           f"{naira(mv.amount_kobo)} moved from {w.name} to your salary account. Reference {mv.reference}.",
           {"movement_id": mv.id}, email=False)
    db.commit()


@router.patch("/wallets/{wallet_id}", response_model=WalletOut, tags=["Wallets"])
def update_wallet(wallet_id: str, body: WalletUpdateIn, user: User = Depends(get_current_user),
                  db: Session = Depends(get_db)):
    """Edit name, category, description or target (send `target_kobo: null` to remove the target)."""
    w = _own_wallet(db, user, wallet_id)
    for field in body.model_fields_set:
        value = getattr(body, field)
        if field == "name" and value is not None:
            w.name = value.strip()
        elif field in ("category",) and value is not None:
            w.category = value
        elif field in ("target_kobo", "description"):
            setattr(w, field, value)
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
    if _wallet_out(db, w).balance_kobo != 0 or _pending_moves(db, w):
        raise AppError(409, "wallet_not_empty", "Move the money out first: only empty wallets with nothing "
                       "pending can be deleted")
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
def list_beneficiaries(category: str | None = None, user: User = Depends(get_current_user),
                       db: Session = Depends(get_db)):
    """Saved beneficiaries with masked account numbers and their linked rule."""
    q = select(Beneficiary).where(Beneficiary.user_id == user.id, Beneficiary.deleted_at.is_(None))
    if category:
        q = q.where(Beneficiary.category == category)
    return [_ben_out(db, b) for b in db.scalars(q.order_by(Beneficiary.created_at))]


def _resolve(bank_code: str, account_number: str, fallback_name: str | None) -> tuple[str, str | None, bool]:
    """Name enquiry at the bank: (account name, bank name, verified)."""
    s = get_settings()
    try:
        resolved = payment_provider().resolve_account(bank_code, account_number)
        account_name, bank_name, verified = resolved.account_name, resolved.bank_name, True
    except ProviderError as e:
        # The HePaid sandbox cannot look up NGN accounts at all, so test keys may fall back to a
        # client-supplied name (flagged name_verified=false). Live keys never do.
        test_mode = s.hepaid_secret_key.startswith("hp_test_")
        if not (test_mode and s.allow_unresolved_beneficiaries_in_test and fallback_name):
            if e.code == "invalid_recipient":
                raise AppError(422, "invalid_account", "That bank account could not be found"
                               + ("; in test mode pass account_name" if test_mode else ""))
            raise AppError(502, "name_enquiry_unavailable",
                           "Could not verify the account name right now" +
                           ("" if s.is_production else "; in test mode you may pass account_name"),
                           {"provider_code": e.code})
        account_name, bank_name, verified = fallback_name, None, False
    if not account_name:
        raise AppError(422, "invalid_account", "That bank account could not be verified")
    return account_name, bank_name, verified


@router.post("/beneficiaries", response_model=BeneficiaryOut, status_code=status.HTTP_201_CREATED,
             tags=["Beneficiaries"])
def create_beneficiary(body: BeneficiaryIn, request: Request, user: User = Depends(get_current_user),
                       db: Session = Depends(get_db)):
    """Save a beneficiary (name, category, bank, account number, optional narration). The account name is
    looked up at the bank (name enquiry) and returned for confirmation. No money moves. Allowed before
    identity verification."""
    dup = db.scalar(select(Beneficiary).where(
        Beneficiary.user_id == user.id, Beneficiary.bank_code == body.bank_code,
        Beneficiary.account_number == body.account_number, Beneficiary.deleted_at.is_(None)))
    if dup:
        raise AppError(409, "beneficiary_exists", "This account is already a beneficiary", {"id": dup.id})
    account_name, bank_name, verified = _resolve(body.bank_code, body.account_number, body.account_name)
    b = Beneficiary(user_id=user.id, label=body.label.strip(), category=body.category, narration=body.narration,
                    bank_code=body.bank_code, bank_name=bank_name, account_number=body.account_number,
                    account_name=account_name, name_verified=verified)
    db.add(b)
    db.flush()
    audit(db, "beneficiary.created", user_id=user.id, target_type="beneficiary", target_id=b.id,
          ip=client_ip(request), details={"bank_code": b.bank_code, "account_last4": b.account_number[-4:],
                                          "name_verified": verified})
    db.commit()
    return _ben_out(db, b)


def _own_beneficiary(db: Session, user: User, beneficiary_id: str) -> Beneficiary:
    b = db.get(Beneficiary, beneficiary_id)
    if b is None or b.user_id != user.id or b.deleted_at is not None:
        raise not_found("Beneficiary")
    return b


@router.get("/beneficiaries/{beneficiary_id}", response_model=BeneficiaryDetailOut, tags=["Beneficiaries"])
def get_beneficiary(beneficiary_id: str, request: Request,
                    reveal: bool = Query(False, description="Show the full account number (audited)"),
                    user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Details, linked rule and recent transfers (each opens at GET /v1/payouts/{id}/receipt)."""
    b = _own_beneficiary(db, user, beneficiary_id)
    if reveal:
        audit(db, "beneficiary.account_revealed", user_id=user.id, target_type="beneficiary", target_id=b.id,
              ip=client_ip(request))
        db.commit()
    transfers = db.scalars(select(Payout).where(Payout.beneficiary_id == b.id).order_by(Payout.created_at.desc())
                           .limit(20)).all()
    sent = int(db.scalar(select(func.coalesce(func.sum(Payout.amount_kobo), 0))
                         .where(Payout.beneficiary_id == b.id, Payout.status == "success")))
    return BeneficiaryDetailOut(**_ben_out(db, b, reveal).model_dump(), total_sent_kobo=sent,
                                transfers=[PayoutOut.model_validate(p) for p in transfers])


@router.patch("/beneficiaries/{beneficiary_id}", response_model=BeneficiaryOut, tags=["Beneficiaries"])
def update_beneficiary(beneficiary_id: str, body: BeneficiaryUpdateIn, request: Request,
                       user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Edit name, category or narration. Changing the bank or account number (send both) looks the new account
    up at the bank again. Past transfers keep the details they were sent with."""
    b = _own_beneficiary(db, user, beneficiary_id)
    if (body.bank_code is None) != (body.account_number is None):
        raise AppError(422, "bank_and_account_required", "Send bank_code and account_number together")
    if body.account_number and (body.bank_code, body.account_number) != (b.bank_code, b.account_number):
        b.account_name, b.bank_name, b.name_verified = _resolve(body.bank_code, body.account_number,
                                                                body.account_name)
        b.bank_code, b.account_number = body.bank_code, body.account_number
        audit(db, "beneficiary.account_changed", user_id=user.id, target_type="beneficiary", target_id=b.id,
              ip=client_ip(request), details={"bank_code": b.bank_code, "account_last4": b.account_number[-4:]})
    if body.label is not None:
        b.label = body.label.strip()
    if body.category is not None:
        b.category = body.category
    if "narration" in body.model_fields_set:
        b.narration = body.narration
    db.commit()
    return _ben_out(db, b)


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
