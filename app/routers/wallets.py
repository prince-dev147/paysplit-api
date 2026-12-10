from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api_utils import get_owned
from app.audit import log_action
from app.db import get_db
from app.deps import get_current_user
from app.ledger import get_balance, open_account
from app.models import (
    AccountType, LedgerEntry, LedgerTransaction, RuleStatus, SplitRule, User, Wallet,
)

router = APIRouter(prefix="/wallets", tags=["wallets"])

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
WalletCategory = Literal[
    "Savings", "Emergency", "Rent", "Bills", "Education", "Travel", "Investment", "Other"
]
MAX_KOBO = 10**13


class WalletCreate(BaseModel):
    name: Name
    category: WalletCategory
    target_kobo: int | None = Field(default=None, gt=0, le=MAX_KOBO, description="Optional target, in kobo")
    description: str | None = Field(default=None, max_length=255)


class WalletUpdate(BaseModel):
    name: Name | None = None
    category: WalletCategory | None = None
    target_kobo: int | None = Field(default=None, gt=0, le=MAX_KOBO, description="Send null to remove the target")
    description: str | None = Field(default=None, max_length=255)


class WalletOut(BaseModel):
    id: str
    name: str
    category: str
    description: str | None
    target_kobo: int | None
    balance_kobo: int
    progress_percent: int | None
    has_rule: bool
    created_at: datetime


class WalletDetailOut(WalletOut):
    total_allocated_kobo: int
    total_moved_back_kobo: int
    pending_kobo: int
    linked_rule: dict | None
    recent_activity: list[dict]


def _linked_rule(db: Session, wallet_id: str) -> SplitRule | None:
    return db.scalar(
        select(SplitRule).where(
            SplitRule.wallet_id == wallet_id, SplitRule.status != RuleStatus.DELETED.value
        )
    )


def _wallet_dict(db: Session, w: Wallet) -> dict:
    balance = get_balance(db, w.account_id)
    progress = balance * 100 // w.target_kobo if w.target_kobo else None
    return {
        "id": w.id, "name": w.name, "category": w.category, "description": w.description,
        "target_kobo": w.target_kobo, "balance_kobo": balance, "progress_percent": progress,
        "has_rule": _linked_rule(db, w.id) is not None, "created_at": w.created_at,
    }


def _sum_entries(db: Session, account_id: str, direction: str, kind: str) -> int:
    return int(
        db.scalar(
            select(func.coalesce(func.sum(LedgerEntry.amount_kobo), 0))
            .join(LedgerTransaction, LedgerTransaction.id == LedgerEntry.transaction_id)
            .where(
                LedgerEntry.account_id == account_id,
                LedgerEntry.direction == direction,
                LedgerTransaction.kind == kind,
            )
        )
    )


@router.post("", response_model=WalletOut, status_code=201)
def create_wallet(
    request: Request,
    body: WalletCreate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    account = open_account(db, user_id=user.id, account_type=AccountType.WALLET, label=body.name)
    wallet = Wallet(
        user_id=user.id, account_id=account.id, name=body.name, category=body.category,
        description=body.description, target_kobo=body.target_kobo,
    )
    db.add(wallet)
    db.flush()
    log_action(
        db, action="wallet.created", actor_id=user.id, entity_type="wallet",
        entity_id=wallet.id, request=request,
    )
    db.commit()
    return _wallet_dict(db, wallet)


@router.get("", response_model=list[WalletOut])
def list_wallets(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    wallets = db.scalars(
        select(Wallet)
        .where(Wallet.user_id == user.id, Wallet.is_deleted.is_(False))
        .order_by(Wallet.created_at, Wallet.id)
    )
    return [_wallet_dict(db, w) for w in wallets]


@router.get("/{wallet_id}", response_model=WalletDetailOut)
def get_wallet(wallet_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    w = get_owned(db, Wallet, wallet_id, user)
    rule = _linked_rule(db, w.id)
    rows = db.execute(
        select(
            LedgerTransaction.reference, LedgerTransaction.kind, LedgerTransaction.description,
            LedgerEntry.direction, LedgerEntry.amount_kobo, LedgerEntry.created_at,
        )
        .join(LedgerEntry, LedgerEntry.transaction_id == LedgerTransaction.id)
        .where(LedgerEntry.account_id == w.account_id)
        .order_by(LedgerEntry.created_at.desc(), LedgerEntry.id.desc())
        .limit(10)
    ).all()
    return {
        **_wallet_dict(db, w),
        "total_allocated_kobo": _sum_entries(db, w.account_id, "credit", "wallet_allocation"),
        "total_moved_back_kobo": _sum_entries(db, w.account_id, "debit", "wallet_to_salary"),
        "pending_kobo": 0,
        "linked_rule": (
            {"id": rule.id, "name": rule.name, "method": rule.method, "value": rule.value,
             "priority": rule.priority, "status": rule.status}
            if rule else None
        ),
        "recent_activity": [
            {"reference": r.reference, "kind": r.kind, "description": r.description,
             "direction": r.direction, "amount_kobo": r.amount_kobo, "created_at": r.created_at}
            for r in rows
        ],
    }


@router.patch("/{wallet_id}", response_model=WalletOut)
def update_wallet(
    wallet_id: str,
    request: Request,
    body: WalletUpdate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    w = get_owned(db, Wallet, wallet_id, user)
    data = body.model_dump(exclude_unset=True)
    if data.get("name") is not None:
        w.name = data["name"]
    if data.get("category") is not None:
        w.category = data["category"]
    if "description" in data:
        w.description = data["description"]
    if "target_kobo" in data:
        w.target_kobo = data["target_kobo"]  # null removes the target
    log_action(
        db, action="wallet.updated", actor_id=user.id, entity_type="wallet",
        entity_id=w.id, request=request, meta={"fields": sorted(data)},
    )
    db.commit()
    return _wallet_dict(db, w)


@router.delete("/{wallet_id}", status_code=204)
def delete_wallet(
    wallet_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    w = get_owned(db, Wallet, wallet_id, user)
    if get_balance(db, w.account_id) != 0:
        raise HTTPException(409, "Move the remaining balance out before deleting this wallet")
    if _linked_rule(db, w.id) is not None:
        raise HTTPException(409, "Delete the wallet's split rule first")
    w.is_deleted = True  # history stays; the ledger account is never removed
    log_action(
        db, action="wallet.deleted", actor_id=user.id, entity_type="wallet",
        entity_id=w.id, request=request,
    )
    db.commit()
    return Response(status_code=204)