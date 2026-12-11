"""Opening provider accounts for users (collection and savings), through the payment port."""
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.errors import AppError
from app.models import User, Wallet
from app.providers.base import AccountHolder, AccountInfo, PaymentProvider, ProviderError
from app.security import decrypt_field
from app.services import ledger


def apply_account_info(wallet: Wallet, info: AccountInfo) -> None:
    wallet.provider_id = info.provider_id or wallet.provider_id
    wallet.provider_status = info.status
    wallet.failure_reason = info.failure_reason
    if info.account_number:
        wallet.account_number = info.account_number
        wallet.bank_name = info.bank_name
        wallet.bank_code = info.bank_code
        wallet.account_name = info.account_name


def provision(db: Session, payments: PaymentProvider, user: User, wallet: Wallet) -> Wallet:
    """Open the account at the provider. Safe to call again: the provider reference is fixed."""
    if user.kyc_tier < 1 or not user.kyc_id_encrypted:
        raise AppError(403, "kyc_required", "Verify your BVN or NIN before opening an account")
    holder = AccountHolder(
        email=user.email,
        # One open account per customer at the provider, so each savings wallet is its own customer record.
        external_id=user.id if wallet.kind == "collection" else f"{user.id}.sav.{wallet.id}",
        name=user.kyc_verified_name or user.full_name,
        id_type=user.kyc_id_type,
        id_number=decrypt_field(user.kyc_id_encrypted),
        account_name=f"PaySplit {user.full_name}" if wallet.kind == "collection" else wallet.name,
        phone=user.phone,
    )
    try:
        info = payments.open_account(wallet.provider_reference, holder)
    except ProviderError as e:
        wallet.provider_status = "failed"
        wallet.failure_reason = f"{e.code}: {e.message}"[:300]
        db.commit()
        raise AppError(502 if e.retryable else 422, "provider_error",
                       f"Payment provider refused the account: {e.message}", {"provider_code": e.code})
    apply_account_info(wallet, info)
    if wallet.kind == "savings":
        ledger.savings_account(db, wallet)
    db.commit()
    return wallet


def open_pending_wallets(db: Session, payments: PaymentProvider, user: User) -> None:
    """Open, at the bank, the wallets a user set up before verification. Failures stay visible on the wallet
    (provider_status failed) and can be retried with POST /v1/wallets/{id}/retry-provisioning."""
    for w in db.scalars(select(Wallet).where(Wallet.user_id == user.id, Wallet.kind == "savings",
                                             Wallet.archived_at.is_(None), Wallet.provider_status == "pending",
                                             Wallet.provider_id.is_(None))).all():
        try:
            provision(db, payments, user, w)
        except AppError:
            pass


def get_collection_wallet(db: Session, user_id: str) -> Wallet | None:
    return db.scalar(select(Wallet).where(Wallet.user_id == user_id, Wallet.kind == "collection"))


def ensure_collection_wallet(db: Session, payments: PaymentProvider, user: User) -> Wallet:
    wallet = get_collection_wallet(db, user.id)
    if wallet is None:
        wallet = Wallet(user_id=user.id, kind="collection", name="Collection",
                        provider_reference=f"col.{user.id}")
        db.add(wallet)
        db.flush()
        ledger.collection_account(db, user.id)
        db.commit()
    if wallet.provider_status == "active" and wallet.account_number:
        return wallet
    if wallet.provider_status == "pending" and wallet.provider_id:
        try:
            apply_account_info(wallet, payments.get_account(wallet.provider_reference))
            db.commit()
            return wallet
        except ProviderError:
            pass
    return provision(db, payments, user, wallet)
