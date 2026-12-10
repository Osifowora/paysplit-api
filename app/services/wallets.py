"""Opening HePaid wallets for users (collection and savings)."""
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.errors import AppError
from app.models import User, Wallet
from app.security import decrypt_field
from app.services import ledger
from app.services.hepaid import HePaidClient, HePaidError


def apply_provider_data(wallet: Wallet, data: dict) -> None:
    wallet.provider_id = data.get("id") or wallet.provider_id
    wallet.provider_status = data.get("status") or wallet.provider_status
    wallet.failure_reason = data.get("failureReason")
    funding = data.get("fundingAccount") or {}
    accounts = funding.get("accounts") or []
    if accounts:
        acc = accounts[0]
        wallet.account_number = acc.get("accountNumber")
        wallet.bank_name = acc.get("bankName")
        wallet.bank_code = acc.get("bankCode")
        wallet.account_name = acc.get("accountName") or funding.get("accountName")


def provision(db: Session, hepaid: HePaidClient, user: User, wallet: Wallet) -> Wallet:
    """Create the wallet at HePaid. Safe to call again: the idempotency key is derived from the reference."""
    if user.kyc_tier < 1 or not user.kyc_id_encrypted:
        raise AppError(403, "kyc_required", "Verify your BVN or NIN before opening an account")
    try:
        data = hepaid.create_wallet(
            reference=wallet.provider_reference,
            email=user.email,
            # HePaid allows one open wallet per customer, so each savings wallet is its own customer record.
            external_id=user.id if wallet.kind == "collection" else f"{user.id}.sav.{wallet.id}",
            name=user.kyc_verified_name or user.full_name,
            identity_type="Bvn" if user.kyc_id_type == "bvn" else "Nin",
            identity_number=decrypt_field(user.kyc_id_encrypted),
            account_name=f"PaySplit {user.full_name}" if wallet.kind == "collection" else f"{wallet.name}",
            phone=user.phone,
        )
    except HePaidError as e:
        if e.code == "duplicate_reference":
            data = hepaid.get_wallet(wallet.provider_reference)
        else:
            wallet.provider_status = "Failed"
            wallet.failure_reason = f"{e.code}: {e.message}"[:300]
            db.commit()
            status = 502 if e.retryable else 422
            raise AppError(status, "provider_error", f"Payment provider refused the account: {e.message}",
                           {"provider_code": e.code})
    apply_provider_data(wallet, data or {})
    if wallet.kind == "savings":
        ledger.savings_account(db, wallet)
    db.commit()
    return wallet


def get_collection_wallet(db: Session, user_id: str) -> Wallet | None:
    return db.scalar(select(Wallet).where(Wallet.user_id == user_id, Wallet.kind == "collection"))


def ensure_collection_wallet(db: Session, hepaid: HePaidClient, user: User) -> Wallet:
    wallet = get_collection_wallet(db, user.id)
    if wallet is None:
        wallet = Wallet(user_id=user.id, kind="collection", name="Collection",
                        provider_reference=f"col.{user.id}")
        db.add(wallet)
        db.flush()
        ledger.collection_account(db, user.id)
        db.commit()
    if wallet.provider_status in ("Active",) and wallet.account_number:
        return wallet
    if wallet.provider_status == "Pending" and wallet.provider_id:
        try:
            apply_provider_data(wallet, hepaid.get_wallet(wallet.provider_reference) or {})
            db.commit()
            return wallet
        except HePaidError:
            pass
    return provision(db, hepaid, user, wallet)
