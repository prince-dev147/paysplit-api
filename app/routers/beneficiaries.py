from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api_utils import get_owned, mask_account
from app.audit import log_action
from app.db import get_db
from app.deps import get_current_user
from app.models import Beneficiary, RuleStatus, SplitRule, Transfer, TransferStatus, User

router = APIRouter(prefix="/beneficiaries", tags=["beneficiaries"])

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Category = Literal["Family", "Personal", "Rent", "Utilities", "Education", "Bills", "Other"]
AccountNumber = Annotated[str, StringConstraints(pattern=r"^\d{10}$")]
BankCode = Annotated[str, StringConstraints(pattern=r"^\d{2,6}$")]
BankName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]


class BeneficiaryCreate(BaseModel):
    name: Name
    category: Category
    bank_name: BankName
    bank_code: BankCode
    account_number: AccountNumber
    account_name: str | None = Field(default=None, max_length=200)
    narration: str | None = Field(default=None, max_length=255)


class BeneficiaryUpdate(BaseModel):
    name: Name | None = None
    category: Category | None = None
    bank_name: BankName | None = None
    bank_code: BankCode | None = None
    account_number: AccountNumber | None = None
    account_name: str | None = Field(default=None, max_length=200)
    narration: str | None = Field(default=None, max_length=255)


class BeneficiaryOut(BaseModel):
    id: str
    name: str
    category: str
    bank_name: str
    bank_code: str
    account_number_masked: str
    account_name: str | None
    narration: str | None
    has_rule: bool
    created_at: datetime


class BeneficiaryDetailOut(BeneficiaryOut):
    linked_rule: dict | None
    recent_transfers: list[dict]


def _rule(db: Session, beneficiary_id: str) -> SplitRule | None:
    return db.scalar(
        select(SplitRule).where(
            SplitRule.beneficiary_id == beneficiary_id,
            SplitRule.status != RuleStatus.DELETED.value,
        )
    )


def _dict(db: Session, b: Beneficiary) -> dict:
    return {
        "id": b.id, "name": b.name, "category": b.category, "bank_name": b.bank_name,
        "bank_code": b.bank_code, "account_number_masked": mask_account(b.account_number),
        "account_name": b.account_name, "narration": b.narration,
        "has_rule": _rule(db, b.id) is not None, "created_at": b.created_at,
    }


def _duplicate(db: Session, user_id: str, bank_code: str, number: str, exclude_id: str | None = None):
    stmt = select(Beneficiary.id).where(
        Beneficiary.user_id == user_id,
        Beneficiary.bank_code == bank_code,
        Beneficiary.account_number == number,
        Beneficiary.is_deleted.is_(False),
    )
    if exclude_id:
        stmt = stmt.where(Beneficiary.id != exclude_id)
    return db.scalar(stmt) is not None


@router.post("", response_model=BeneficiaryOut, status_code=201)
def create_beneficiary(
    request: Request,
    body: BeneficiaryCreate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Save a payout destination. Saving never moves money."""
    if _duplicate(db, user.id, body.bank_code, body.account_number):
        raise HTTPException(409, "This beneficiary is already saved")
    b = Beneficiary(user_id=user.id, **body.model_dump())
    db.add(b)
    db.flush()
    log_action(
        db, action="beneficiary.created", actor_id=user.id, entity_type="beneficiary",
        entity_id=b.id, request=request,
    )
    db.commit()
    return _dict(db, b)


@router.get("", response_model=list[BeneficiaryOut])
def list_beneficiaries(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    rows = db.scalars(
        select(Beneficiary)
        .where(Beneficiary.user_id == user.id, Beneficiary.is_deleted.is_(False))
        .order_by(Beneficiary.created_at, Beneficiary.id)
    )
    return [_dict(db, b) for b in rows]


@router.get("/{beneficiary_id}", response_model=BeneficiaryDetailOut)
def get_beneficiary(
    beneficiary_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    b = get_owned(db, Beneficiary, beneficiary_id, user)
    rule = _rule(db, b.id)
    transfers = db.scalars(
        select(Transfer)
        .where(Transfer.beneficiary_id == b.id)
        .order_by(Transfer.created_at.desc(), Transfer.id.desc())
        .limit(10)
    )
    return {
        **_dict(db, b),
        "linked_rule": (
            {"id": rule.id, "name": rule.name, "method": rule.method, "value": rule.value,
             "priority": rule.priority, "status": rule.status}
            if rule else None
        ),
        "recent_transfers": [
            {"reference": t.idempotency_key, "amount_kobo": t.amount_kobo, "status": t.status,
             "attempts": t.attempts, "created_at": t.created_at}
            for t in transfers
        ],
    }


@router.patch("/{beneficiary_id}", response_model=BeneficiaryOut)
def update_beneficiary(
    beneficiary_id: str,
    request: Request,
    body: BeneficiaryUpdate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    b = get_owned(db, Beneficiary, beneficiary_id, user)
    data = body.model_dump(exclude_unset=True)

    new_code = data.get("bank_code") or b.bank_code
    new_number = data.get("account_number") or b.account_number
    bank_changed = (new_code, new_number) != (b.bank_code, b.account_number)
    if bank_changed and _duplicate(db, user.id, new_code, new_number, exclude_id=b.id):
        raise HTTPException(409, "This beneficiary is already saved")

    for field in ("name", "category", "bank_name", "bank_code", "account_number"):
        if data.get(field) is not None:
            setattr(b, field, data[field])
    if "narration" in data:
        b.narration = data["narration"]
    if bank_changed:
        b.account_name = data.get("account_name")  # must be re-confirmed
        b.recipient_code = None  # provider recipient must be recreated
    elif "account_name" in data:
        b.account_name = data["account_name"]

    log_action(
        db,
        action="beneficiary.bank_details_changed" if bank_changed else "beneficiary.updated",
        actor_id=user.id, entity_type="beneficiary", entity_id=b.id, request=request,
        meta={"fields": sorted(data)},  # field names only, never account numbers
    )
    db.commit()
    return _dict(db, b)


@router.delete("/{beneficiary_id}", status_code=204)
def delete_beneficiary(
    beneficiary_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    b = get_owned(db, Beneficiary, beneficiary_id, user)
    if _rule(db, b.id) is not None:
        raise HTTPException(409, "Delete the beneficiary's split rule first")
    in_flight = db.scalar(
        select(Transfer.id).where(
            Transfer.beneficiary_id == b.id,
            Transfer.status.in_([TransferStatus.PENDING.value, TransferStatus.RETRYING.value]),
        )
    )
    if in_flight is not None:
        raise HTTPException(409, "This beneficiary has transfers in progress")
    b.is_deleted = True  # past transfers stay on record
    log_action(
        db, action="beneficiary.deleted", actor_id=user.id, entity_type="beneficiary",
        entity_id=b.id, request=request,
    )
    db.commit()
    return Response(status_code=204)