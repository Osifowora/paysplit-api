import hmac
import logging

from fastapi import APIRouter, BackgroundTasks, Depends, Header, Request
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import SessionLocal, get_db
from app.errors import AppError, not_found
from app.models import Payout, User, Wallet, WebhookEvent, utcnow
from app.providers.base import PaymentProvider, ProviderEvent
from app.providers.registry import payment_provider
from app.services.engine import (
    apply_transfer_result,
    lagos_now,
    period_key_for,
    record_payin,
    run_cycle,
    run_scheduled,
)

log = logging.getLogger("paysplit.webhooks")
router = APIRouter(tags=["Webhooks & jobs"])


def _auto_split(user_id: str) -> None:
    """Runs after the webhook has answered. Its own DB session; never raises."""
    db = SessionLocal()
    try:
        user = db.get(User, user_id)
        if user and user.auto_split_on_credit:
            run_cycle(db, payment_provider(), user, "credit", period_key_for(lagos_now()))
    except AppError as e:
        log.info("Auto split for %s not run: %s", user_id, e.code)
    except Exception:
        log.exception("Auto split for %s crashed", user_id)
    finally:
        db.close()


@router.post("/v1/webhooks/{provider}")
async def provider_webhook(provider: str, request: Request, background: BackgroundTasks,
                           db: Session = Depends(get_db)):
    """Receives payment-provider events (`/v1/webhooks/hepaid`). The adapter verifies the signature
    and normalises the event; duplicates (same event id) are ignored, and splits run in the background."""
    payments = payment_provider()
    if provider != payments.name:
        raise not_found("Webhook endpoint")
    raw = await request.body()
    if not payments.verify_webhook(raw, request.headers):
        raise AppError(401, "invalid_signature", "Webhook signature is invalid")
    event = payments.parse_webhook(raw)

    record = WebhookEvent(provider=payments.name, event_id=event.event_id, event_type=event.raw_type,
                          payload=event.payload)
    db.add(record)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        record = db.scalar(select(WebhookEvent).where(WebhookEvent.event_id == event.event_id))
        if record and record.processed_at:
            return {"received": True, "duplicate": True}

    try:
        split_for = _process(db, event)
        record.processed_at = utcnow()
        record.error = None
        db.commit()
    except Exception as e:
        db.rollback()
        log.exception("Webhook %s (%s) failed", event.event_id, event.raw_type)
        record = db.scalar(select(WebhookEvent).where(WebhookEvent.event_id == event.event_id))
        record.error = str(e)[:500]
        db.commit()
        raise AppError(500, "webhook_failed", "Event could not be processed; it will be retried")
    if split_for:
        background.add_task(_auto_split, split_for)
    return {"received": True}


def _process(db: Session, event: ProviderEvent) -> str | None:
    """Apply one normalised event. Returns a user id when a split should be attempted."""
    if event.kind == "credit":
        wallet = db.scalar(select(Wallet).where(Wallet.provider_reference == event.account_reference))
        if wallet is None or wallet.kind != "collection":
            return None  # savings credits are our own transfers, already in the ledger
        payin = record_payin(db, wallet, event.credit)
        db.commit()
        return wallet.user_id if payin else None
    if event.kind == "transfer":
        payout = db.scalar(select(Payout).where(Payout.reference == event.transfer.reference))
        if payout is not None:  # the sandbox is shared: other apps' transfers are ignored
            apply_transfer_result(db, payout, event.transfer)
        return None
    log.info("Ignoring %s event %s", event.raw_type, event.event_id)
    return None


@router.post("/v1/internal/cron", tags=["Webhooks & jobs"])
@router.get("/v1/internal/cron", include_in_schema=False)  # Vercel Cron uses GET
def cron(x_cron_secret: str | None = Header(None, alias="X-Cron-Secret"),
         authorization: str | None = Header(None), db: Session = Depends(get_db)):
    """Scheduled job (GitHub Actions every 30 min, plus Vercel Cron daily): runs due splits, retries
    pending payouts and polls transfers still processing. Send the shared secret as `X-Cron-Secret`
    or `Authorization: Bearer <secret>` (what Vercel Cron sends)."""
    expected = get_settings().cron_secret
    given = x_cron_secret or (authorization[7:] if authorization and authorization.startswith("Bearer ") else None)
    if not expected or not given or not hmac.compare_digest(expected, given):
        raise AppError(401, "unauthorized", "Invalid cron secret")
    return run_scheduled(db, payment_provider())
