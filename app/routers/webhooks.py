import json
import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_db
from app.engine import SplitError
from app.models import Transfer, User
from app.payments import process_payin, settle_transfer_failure, settle_transfer_success
from app.providers import get_provider
from app.providers.base import NormalizedEvent, PaymentProvider

log = logging.getLogger("paysplit.webhooks")
router = APIRouter(prefix="/webhooks", tags=["webhooks"])


def _handle(db: Session, provider: PaymentProvider, event: NormalizedEvent) -> None:
    if event.kind == "salary_payin":
        user = db.get(User, event.user_id) if event.user_id else None
        if user is None or event.amount_kobo <= 0:
            log.warning("Ignoring salary event %s: unknown user or amount", event.reference)
            return
        try:
            process_payin(db, provider, user=user, amount_kobo=event.amount_kobo, reference=event.reference)
        except SplitError as exc:
            db.rollback()
            log.warning("Could not process salary event %s: %s", event.reference, exc)
    elif event.kind == "transfer_update":
        transfer = db.scalar(select(Transfer).where(Transfer.idempotency_key == event.transfer_key))
        if transfer is None:
            return
        if event.status == "success":
            settle_transfer_success(db, transfer)
        else:
            settle_transfer_failure(db, transfer, "Provider reported the transfer as failed")
        db.commit()


@router.post("/flutterwave")
async def flutterwave_webhook(
    request: Request, db: Session = Depends(get_db), provider: PaymentProvider = Depends(get_provider)
):
    """Signed provider events. Idempotent: replayed events change nothing."""
    body = await request.body()
    if not provider.verify_webhook(request.headers, body):
        raise HTTPException(status_code=401, detail="Invalid signature")
    try:
        payload = json.loads(body)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid JSON")
    await run_in_threadpool(_handle, db, provider, provider.parse_event(payload))
    return {"received": True}