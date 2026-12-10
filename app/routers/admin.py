"""Admin endpoints: user overview and sandbox salary pay-ins.

An admin pay-in goes through the same process_payin() path as a provider
salary webhook, so the ledger, split engine and transfers behave identically.
"""

import re
import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.audit import log_action
from app.db import get_db
from app.deps import require_admin
from app.engine import SplitError
from app.limiter import limiter
from app.models import (
    KycStatus,
    Role,
    SalaryPayment,
    SplitExecution,
    User,
)
from app.payments import process_payin
from app.providers import get_provider
from app.providers.base import PaymentProvider

router = APIRouter(prefix="/admin", tags=["Admin"])

ADMIN_PAYIN_SOURCE = "admin_test"
MAX_PAYIN_KOBO = 10_000_000_00  # NGN 10,000,000 per test pay-in
KEY_PATTERN = re.compile(r"^[A-Za-z0-9_-]{8,64}$")


# ---------- schemas ----------

class PayinIn(BaseModel):
    user_id: str = Field(min_length=32, max_length=32)
    amount_kobo: int = Field(gt=0, le=MAX_PAYIN_KOBO)
    idempotency_key: str | None = Field(
        default=None,
        description=(
            "Optional. Re-sending the same key never creates a second "
            "pay-in or a second split."
        ),
    )


class ExecutionItemOut(BaseModel):
    sequence: int
    rule_name: str
    destination_type: str
    destination_name: str
    priority: int
    requested_kobo: int
    actual_kobo: int
    status: str
    reason: str | None


class ExecutionSummaryOut(BaseModel):
    id: str
    status: str
    salary_kobo: int
    wallet_total_kobo: int
    beneficiary_total_kobo: int
    remaining_kobo: int
    items: list[ExecutionItemOut]


class PayinOut(BaseModel):
    salary_payment_id: str
    user_id: str
    amount_kobo: int
    provider_reference: str
    admin_id: str | None
    received_at: datetime
    duplicate: bool
    execution: ExecutionSummaryOut | None
    note: str | None = None


class PayinPage(BaseModel):
    total: int
    items: list[PayinOut]


class AdminUserOut(BaseModel):
    id: str
    email: str
    first_name: str
    last_name: str
    email_verified: bool
    kyc_status: str
    has_salary_account: bool
    payin_eligible: bool
    payin_ineligible_reason: str | None


class AdminUserPage(BaseModel):
    total: int
    items: list[AdminUserOut]


# ---------- helpers ----------

def _ineligible_reason(user: User) -> str | None:
    if user.role != Role.USER.value:
        return "Not a customer account."
    if user.kyc_status != KycStatus.APPROVED.value:
        return "KYC is not approved."
    if user.salary_account_id is None:
        return "No salary account has been provisioned."
    return None


def _execution_out(execution: SplitExecution | None) -> ExecutionSummaryOut | None:
    if execution is None:
        return None
    return ExecutionSummaryOut(
        id=execution.id,
        status=execution.status,
        salary_kobo=execution.salary_kobo,
        wallet_total_kobo=execution.wallet_total_kobo,
        beneficiary_total_kobo=execution.beneficiary_total_kobo,
        remaining_kobo=execution.remaining_kobo,
        items=[
            ExecutionItemOut(
                sequence=i.sequence,
                rule_name=i.rule_name,
                destination_type=i.destination_type,
                destination_name=i.destination_name,
                priority=i.priority,
                requested_kobo=i.requested_kobo,
                actual_kobo=i.actual_kobo,
                status=i.status,
                reason=i.reason,
            )
            for i in execution.items
        ],
    )


def _payin_out(
    db: Session,
    payment: SalaryPayment,
    *,
    duplicate: bool,
    execution: SplitExecution | None = None,
) -> PayinOut:
    if execution is None:
        execution = db.scalar(
            select(SplitExecution).where(
                SplitExecution.salary_payment_id == payment.id
            )
        )
    note = None
    if execution is None:
        note = (
            "Salary was received but no split ran "
            "(for example, the user has no active rules)."
        )
    return PayinOut(
        salary_payment_id=payment.id,
        user_id=payment.user_id,
        amount_kobo=payment.amount_kobo,
        provider_reference=payment.provider_reference,
        admin_id=payment.admin_id,
        received_at=payment.received_at,
        duplicate=duplicate,
        execution=_execution_out(execution),
        note=note,
    )


# ---------- endpoints ----------

@router.get("/users", response_model=AdminUserPage)
def list_users(
    q: str | None = Query(default=None, max_length=100),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """List customers with KYC status and pay-in eligibility."""

    stmt = select(User).where(User.role == Role.USER.value)
    if q:
        like = f"%{q.strip().lower()}%"
        stmt = stmt.where(func.lower(User.email).like(like))

    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    users = db.scalars(
        stmt.order_by(User.created_at.desc()).limit(limit).offset(offset)
    ).all()

    items = []
    for u in users:
        reason = _ineligible_reason(u)
        items.append(
            AdminUserOut(
                id=u.id,
                email=u.email,
                first_name=u.first_name,
                last_name=u.last_name,
                email_verified=u.email_verified,
                kyc_status=u.kyc_status,
                has_salary_account=u.salary_account_id is not None,
                payin_eligible=reason is None,
                payin_ineligible_reason=reason,
            )
        )
    return AdminUserPage(total=total, items=items)


@router.post("/payins", response_model=PayinOut, status_code=201)
@limiter.limit("10/minute")
def create_payin(
    request: Request,
    body: PayinIn,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
    provider: PaymentProvider = Depends(get_provider),
):
    """Simulate a salary arriving, then run the user's active split rules.

    Only verified users with a salary account can be selected. Sending the
    same idempotency_key again returns the original result and never pays
    out twice.
    """

    if body.idempotency_key is not None and not KEY_PATTERN.fullmatch(
        body.idempotency_key
    ):
        raise HTTPException(
            status_code=422,
            detail=(
                "idempotency_key must be 8-64 characters: "
                "letters, digits, '-' or '_'."
            ),
        )

    user = db.get(User, body.user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="User not found.")

    reason = _ineligible_reason(user)
    if reason is not None:
        raise HTTPException(
            status_code=409,
            detail={"code": "user_not_eligible", "message": reason},
        )

    key = body.idempotency_key or uuid.uuid4().hex
    reference = f"admin-{key}"

    duplicate = (
        db.scalar(
            select(SalaryPayment.id).where(
                SalaryPayment.provider_reference == reference
            )
        )
        is not None
    )

    log_action(
        db,
        action="admin.payin_initiated",
        actor_id=admin.id,
        entity_type="user",
        entity_id=user.id,
        request=request,
        meta={"amount_kobo": body.amount_kobo, "reference": reference},
    )

    try:
        payment, execution = process_payin(
            db,
            provider,
            user=user,
            amount_kobo=body.amount_kobo,
            reference=reference,
            source=ADMIN_PAYIN_SOURCE,
            admin_id=admin.id,
        )
    except SplitError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    log_action(
        db,
        action="admin.payin_completed",
        actor_id=admin.id,
        entity_type="salary_payment",
        entity_id=payment.id,
        request=request,
        meta={
            "user_id": user.id,
            "amount_kobo": payment.amount_kobo,
            "execution_id": execution.id if execution else None,
            "duplicate": duplicate,
        },
    )
    db.commit()

    return _payin_out(db, payment, duplicate=duplicate, execution=execution)


@router.get("/payins", response_model=PayinPage)
def list_payins(
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """History of admin-initiated test pay-ins and their split outcomes."""

    base = select(SalaryPayment).where(
        SalaryPayment.source == ADMIN_PAYIN_SOURCE
    )
    total = db.scalar(select(func.count()).select_from(base.subquery())) or 0
    payments = db.scalars(
        base.order_by(SalaryPayment.received_at.desc())
        .limit(limit)
        .offset(offset)
    ).all()
    return PayinPage(
        total=total,
        items=[_payin_out(db, p, duplicate=False) for p in payments],
    )


@router.get("/payins/{salary_payment_id}", response_model=PayinOut)
def get_payin(
    salary_payment_id: str,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """Open one admin pay-in and inspect its split breakdown."""

    payment = db.get(SalaryPayment, salary_payment_id)
    if payment is None or payment.source != ADMIN_PAYIN_SOURCE:
        raise HTTPException(status_code=404, detail="Pay-in not found.")
    return _payin_out(db, payment, duplicate=False)