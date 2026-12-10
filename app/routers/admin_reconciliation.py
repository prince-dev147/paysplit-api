"""Admin tools to run reconciliation on demand and see what needs a human decision."""

from datetime import datetime

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit import log_action
from app.db import get_db
from app.deps import require_admin
from app.limiter import limiter
from app.models import AuditLog, User
from app.providers import get_provider
from app.providers.base import PaymentProvider
from app.reconciliation import MISMATCH, NEEDS_REVIEW, run_reconciliation

router = APIRouter(prefix="/admin/reconciliation", tags=["Admin"])


class FlagOut(BaseModel):
    transfer_id: str | None
    kind: str
    detail: dict | None
    created_at: datetime


@router.post("/run")
@limiter.limit("6/minute")
def run_now(
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
    provider: PaymentProvider = Depends(get_provider),
):
    """Reconcile open transfers against the provider and check recent ones for mismatches."""
    summary = run_reconciliation(db, provider)
    log_action(
        db, action="admin.reconciliation_run", actor_id=admin.id,
        request=request, meta=summary,
    )
    db.commit()
    return summary


@router.get("/flags", response_model=list[FlagOut])
def list_flags(
    limit: int = Query(default=50, ge=1, le=200),
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """Transfers that need a human decision: no provider record, or a status mismatch."""
    rows = db.scalars(
        select(AuditLog)
        .where(AuditLog.action.in_([NEEDS_REVIEW, MISMATCH]))
        .order_by(AuditLog.created_at.desc())
        .limit(limit)
    ).all()
    return [
        FlagOut(
            transfer_id=r.entity_id,
            kind="needs_review" if r.action == NEEDS_REVIEW else "mismatch",
            detail=r.meta,
            created_at=r.created_at,
        )
        for r in rows
    ]
