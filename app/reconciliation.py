"""Reconcile PaySplit's records against the payment provider's record of truth.

Rules this module follows:
- Only a definitive provider answer moves money (settle or reverse).
- An unknown or missing answer never reverses a transfer: it is flagged for review.
- Every step is idempotent, so running it twice (or from two workers) is safe.
"""

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit import log_action
from app.models import AuditLog, Transfer, TransferStatus
from app.payments import OPEN, settle_transfer_failure, settle_transfer_success
from app.providers.base import PaymentProvider, ProviderError, ProviderUncertain

log = logging.getLogger("paysplit.reconciliation")

GRACE_SECONDS = 120  # leave brand-new transfers to the webhook first
SIMULATED_PREFIX = "SIMULATED-"

NEEDS_REVIEW = "reconciliation.needs_review"
MISMATCH = "reconciliation.mismatch"


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _flag(db: Session, action: str, transfer: Transfer, meta: dict) -> bool:
    """Record a review flag once per transfer. Returns True if it was newly raised."""
    already = db.scalar(
        select(AuditLog.id).where(
            AuditLog.action == action, AuditLog.entity_id == transfer.id
        )
    )
    if already is not None:
        return False
    log_action(
        db, action=action, entity_type="transfer", entity_id=transfer.id,
        meta={"amount_kobo": transfer.amount_kobo, **meta},
    )
    log.warning("%s: transfer %s %s", action, transfer.id, meta)
    return True


def reconcile_transfer(db: Session, provider: PaymentProvider, transfer: Transfer) -> str:
    """Resolve one open transfer. Returns an outcome label."""
    if transfer.status not in OPEN:
        return "skipped"
    if (transfer.provider_reference or "").startswith(SIMULATED_PREFIX):
        return "skipped"

    try:
        result = provider.get_transfer_status(
            reference=transfer.idempotency_key,
            provider_id=transfer.provider_reference,
        )
    except ProviderUncertain as exc:
        transfer.last_error = f"Reconciliation lookup failed: {exc}"[:500]
        db.commit()
        return "provider_unavailable"
    except ProviderError as exc:
        _flag(db, NEEDS_REVIEW, transfer, {"reason": f"lookup refused: {exc}"[:200]})
        db.commit()
        return "needs_review"

    if result is None:
        # No record at the provider. We cannot tell "never sent" from "not indexed yet",
        # so we never reverse or resend automatically: a person decides.
        transfer.last_error = "Awaiting review: provider has no record of this transfer"
        _flag(db, NEEDS_REVIEW, transfer, {"reason": "provider has no record"})
        db.commit()
        return "needs_review"

    if result.status == "success":
        settle_transfer_success(db, transfer, result.provider_reference)
        db.commit()
        return "settled_success"
    if result.status == "failed":
        settle_transfer_failure(db, transfer, result.error or "Transfer failed at provider")
        db.commit()
        return "settled_failed"

    if result.provider_reference and not transfer.provider_reference:
        transfer.provider_reference = result.provider_reference
    transfer.last_error = None
    db.commit()
    return "still_pending"


def reconcile_open_transfers(
    db: Session,
    provider: PaymentProvider,
    *,
    grace_seconds: int = GRACE_SECONDS,
    limit: int = 50,
    now: datetime | None = None,
) -> dict:
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(seconds=grace_seconds)
    candidates = db.scalars(
        select(Transfer)
        .where(Transfer.status.in_(OPEN))
        .order_by(Transfer.updated_at.asc())
        .limit(limit * 4)
    ).all()
    due = [t for t in candidates if _aware(t.updated_at) <= cutoff][:limit]

    summary = {
        "checked": 0, "settled_success": 0, "settled_failed": 0,
        "still_pending": 0, "needs_review": 0, "provider_unavailable": 0, "skipped": 0,
    }
    for transfer in due:
        try:
            outcome = reconcile_transfer(db, provider, transfer)
        except Exception:  # one bad transfer must not stop the rest
            db.rollback()
            log.exception("Reconciliation failed for transfer %s", transfer.id)
            continue
        summary["checked"] += 1
        summary[outcome] += 1
    return summary


def check_recent_mismatches(
    db: Session, provider: PaymentProvider, *, hours: int = 24, limit: int = 50
) -> dict:
    """Compare recently finalised transfers with the provider and flag disagreements."""
    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    finals = db.scalars(
        select(Transfer)
        .where(
            Transfer.status.in_([TransferStatus.SUCCESS.value, TransferStatus.FAILED.value]),
            Transfer.provider_reference.is_not(None),
            Transfer.updated_at >= since,
        )
        .order_by(Transfer.updated_at.desc())
        .limit(limit)
    ).all()

    checked = mismatches = 0
    for transfer in finals:
        if (transfer.provider_reference or "").startswith(SIMULATED_PREFIX):
            continue
        try:
            result = provider.get_transfer_status(
                reference=transfer.idempotency_key, provider_id=transfer.provider_reference
            )
        except ProviderError:
            continue
        checked += 1
        if result is None or result.status == "pending" or result.status == transfer.status:
            continue
        if _flag(
            db, MISMATCH, transfer,
            {"local_status": transfer.status, "provider_status": result.status},
        ):
            mismatches += 1
    db.commit()
    return {"checked": checked, "mismatches": mismatches}


def run_reconciliation(db: Session, provider: PaymentProvider) -> dict:
    return {
        "open_transfers": reconcile_open_transfers(db, provider),
        "recent_final_transfers": check_recent_mismatches(db, provider),
    }
