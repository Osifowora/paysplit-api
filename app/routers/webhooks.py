import hmac
import json
import logging

from fastapi import APIRouter, BackgroundTasks, Depends, Header, Request
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import SessionLocal, get_db
from app.errors import AppError
from app.models import Payout, User, Wallet, WebhookEvent, utcnow
from app.services.engine import (
    apply_provider_state,
    lagos_now,
    period_key_for,
    record_payin,
    run_cycle,
    run_scheduled,
)
from app.services.hepaid import get_hepaid, verify_webhook_signature

log = logging.getLogger("paysplit.webhooks")
router = APIRouter(tags=["Webhooks & jobs"])


def _auto_split(user_id: str) -> None:
    """Runs after the webhook has answered. Its own DB session; never raises."""
    db = SessionLocal()
    try:
        user = db.get(User, user_id)
        if user and user.auto_split_on_credit:
            run_cycle(db, get_hepaid(), user, "credit", period_key_for(lagos_now()))
    except AppError as e:
        log.info("Auto split for %s not run: %s", user_id, e.code)
    except Exception:
        log.exception("Auto split for %s crashed", user_id)
    finally:
        db.close()


@router.post("/v1/webhooks/hepaid", include_in_schema=True)
async def hepaid_webhook(request: Request, background: BackgroundTasks,
                         signature: str | None = Header(None, alias="HePaid-Signature"),
                         db: Session = Depends(get_db)):
    """Receives HePaid events. Verifies the HMAC signature, ignores duplicates (same event id),
    and answers fast; splits run in the background."""
    raw = await request.body()
    if not verify_webhook_signature(raw, signature, get_settings().hepaid_webhook_secret):
        raise AppError(401, "invalid_signature", "Webhook signature is invalid")
    event = json.loads(raw)
    event_id, etype, data = str(event.get("id")), event.get("type", ""), event.get("data") or {}

    record = WebhookEvent(provider="hepaid", event_id=event_id, event_type=etype, payload=event)
    db.add(record)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        record = db.scalar(select(WebhookEvent).where(WebhookEvent.event_id == event_id))
        if record and record.processed_at:
            return {"received": True, "duplicate": True}

    try:
        split_for = _process(db, etype, data)
        record.processed_at = utcnow()
        record.error = None
        db.commit()
    except Exception as e:
        db.rollback()
        log.exception("Webhook %s (%s) failed", event_id, etype)
        record = db.scalar(select(WebhookEvent).where(WebhookEvent.event_id == event_id))
        record.error = str(e)[:500]
        db.commit()
        raise AppError(500, "webhook_failed", "Event could not be processed; it will be retried")
    if split_for:
        background.add_task(_auto_split, split_for)
    return {"received": True}


def _process(db: Session, etype: str, data: dict) -> str | None:
    """Apply one event. Returns a user id when a split should be attempted."""
    if etype in ("wallet.credited", "virtual_account.credited"):
        holder = data.get("wallet") or data.get("virtualAccount") or {}
        txn = data.get("transaction") or {}
        wallet = db.scalar(select(Wallet).where(Wallet.provider_reference == holder.get("reference")))
        if wallet is None or wallet.kind != "collection":
            return None  # savings wallet credits are our own transfers, already in the ledger
        payin = record_payin(db, wallet, txn)
        db.commit()
        return wallet.user_id if payin else None
    if etype in ("transfer.succeeded", "transfer.failed", "transfer.reversed"):
        payout = db.scalar(select(Payout).where(Payout.reference == data.get("reference")))
        if payout is not None:
            apply_provider_state(db, payout, data)
        return None
    log.info("Ignoring HePaid event %s", etype)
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
    return run_scheduled(db, get_hepaid())
