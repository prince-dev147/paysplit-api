from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api_utils import oldest_unsplit_payment, require_kyc_approved
from app.audit import log_action
from app.db import get_db
from app.deps import get_current_user
from app.engine import NoActiveRules, NotEligible, NothingToSplit, _active_rules, run_now
from app.ledger import get_balance
from app.limiter import limiter
from app.models import (
    Beneficiary, KycStatus, SplitExecution, SplitExecutionItem, Transfer, User, Wallet,
)
from app.money import percent_of
from app.payments import dispatch_execution
from app.providers import get_provider
from app.providers.base import PaymentProvider

router = APIRouter(prefix="/splits", tags=["splits"])


class ExecutionOut(BaseModel):
    id: str
    reference: str
    salary_payment_id: str
    trigger: str
    status: str
    salary_kobo: int
    wallet_total_kobo: int
    beneficiary_total_kobo: int
    remaining_kobo: int
    created_at: datetime


class ExecutionDetailOut(ExecutionOut):
    items: list[dict]


class ExecutionPage(BaseModel):
    items: list[ExecutionOut]
    total: int
    limit: int
    offset: int


class PreviewOut(BaseModel):
    eligible: bool
    blockers: list[str]
    payment: dict | None
    items: list[dict]
    remaining_after_kobo: int


def _exec_dict(e: SplitExecution) -> dict:
    return {
        "id": e.id, "reference": e.reference, "salary_payment_id": e.salary_payment_id,
        "trigger": e.trigger, "status": e.status, "salary_kobo": e.salary_kobo,
        "wallet_total_kobo": e.wallet_total_kobo, "beneficiary_total_kobo": e.beneficiary_total_kobo,
        "remaining_kobo": e.remaining_kobo, "created_at": e.created_at,
    }


def _detail(db: Session, e: SplitExecution) -> dict:
    items = list(
        db.scalars(
            select(SplitExecutionItem)
            .where(SplitExecutionItem.execution_id == e.id)
            .order_by(SplitExecutionItem.sequence)
        )
    )
    ids = [i.id for i in items]
    transfers = (
        {t.execution_item_id: t for t in db.scalars(select(Transfer).where(Transfer.execution_item_id.in_(ids)))}
        if ids else {}
    )
    out = []
    for i in items:
        t = transfers.get(i.id)
        out.append({
            "sequence": i.sequence, "rule_name": i.rule_name, "destination_type": i.destination_type,
            "destination_name": i.destination_name, "priority": i.priority, "method": i.method,
            "requested_kobo": i.requested_kobo, "actual_kobo": i.actual_kobo,
            "available_kobo": i.available_kobo, "status": i.status, "reason": i.reason,
            "transaction_reference": i.ledger_reference,
            "transfer_reference": t.idempotency_key if t else None,
            "transfer_status": t.status if t else None,
        })
    return {**_exec_dict(e), "items": out}


def _get_execution(db: Session, execution_id: str, user: User) -> SplitExecution:
    e = db.get(SplitExecution, execution_id)
    if e is None or e.user_id != user.id:
        raise HTTPException(404, "Not found")
    return e


@router.get("/preview", response_model=PreviewOut)
def preview(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Review what Run Now would do. Changes nothing."""
    payment = oldest_unsplit_payment(db, user.id)
    rules = _active_rules(db, user.id)
    blockers = []
    if user.kyc_status != KycStatus.APPROVED.value:
        blockers.append("kyc_required")
    if payment is None:
        blockers.append("no_unallocated_funds")
    if not rules:
        blockers.append("no_active_rules")
    if payment is None:
        return {"eligible": False, "blockers": blockers, "payment": None, "items": [], "remaining_after_kobo": 0}

    remaining = min(payment.amount_kobo, get_balance(db, user.salary_account_id)) if user.salary_account_id else 0
    items = []
    for rule in rules:
        dest = db.get(Wallet, rule.wallet_id) if rule.wallet_id else db.get(Beneficiary, rule.beneficiary_id)
        requested = rule.value if rule.method == "fixed" else percent_of(payment.amount_kobo, rule.value)
        ok = dest is not None and not dest.is_deleted and 0 < requested <= remaining
        items.append({
            "rule_name": rule.name, "destination_name": dest.name if dest else "Unknown",
            "destination_type": "wallet" if rule.wallet_id else "beneficiary", "priority": rule.priority,
            "requested_kobo": requested, "available_kobo": remaining,
            "status": "would_succeed" if ok else "would_skip_insufficient_funds",
        })
        if ok:
            remaining -= requested
    return {
        "eligible": not blockers,
        "blockers": blockers,
        "payment": {"id": payment.id, "amount_kobo": payment.amount_kobo, "received_at": payment.received_at},
        "items": items,
        "remaining_after_kobo": remaining,
    }


@router.post("/run-now", response_model=ExecutionDetailOut, status_code=201)
@limiter.limit("10/minute")
def run_now_endpoint(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    provider: PaymentProvider = Depends(get_provider),
):
    """Split the oldest confirmed salary payment that has not been split yet."""
    require_kyc_approved(user)
    try:
        execution = run_now(db, user_id=user.id)
    except NothingToSplit:
        db.rollback()
        raise HTTPException(409, "There is no unallocated salary to split")
    except NoActiveRules:
        db.rollback()
        raise HTTPException(409, "You have no active split rules")
    except NotEligible:
        db.rollback()
        raise HTTPException(403, "You are not eligible to run a split yet")
    log_action(
        db, action="split.run_now", actor_id=user.id, entity_type="split_execution",
        entity_id=execution.id, request=request, meta={"status": execution.status},
    )
    db.commit()
    dispatch_execution(db, provider, execution)
    return _detail(db, execution)


@router.get("", response_model=ExecutionPage)
def list_executions(
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    total = db.scalar(select(func.count()).select_from(SplitExecution).where(SplitExecution.user_id == user.id))
    rows = db.scalars(
        select(SplitExecution)
        .where(SplitExecution.user_id == user.id)
        .order_by(SplitExecution.created_at.desc(), SplitExecution.id.desc())
        .limit(limit)
        .offset(offset)
    )
    return {"items": [_exec_dict(e) for e in rows], "total": total, "limit": limit, "offset": offset}


@router.get("/{execution_id}", response_model=ExecutionDetailOut)
def get_execution(execution_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return _detail(db, _get_execution(db, execution_id, user))