from datetime import date, datetime, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import Session

from app.api_utils import get_owned, start_of_day_utc
from app.db import get_db
from app.deps import get_current_user
from app.models import (
    Beneficiary, LedgerEntry, LedgerTransaction, SplitExecutionItem, Transfer, User, Wallet,
)

router = APIRouter(prefix="/transactions", tags=["transactions"])

KIND_TO_TYPE = {
    "salary_payin": "salary_received",
    "wallet_allocation": "wallet_allocation",
    "wallet_to_salary": "wallet_to_salary",
}
FLOW = {
    "salary_received": "in",
    "wallet_allocation": "internal",
    "wallet_to_salary": "internal",
    "beneficiary_transfer": "out",
}
TxType = Literal["salary_received", "wallet_allocation", "beneficiary_transfer", "wallet_to_salary"]
TxStatus = Literal["success", "pending", "failed", "retrying"]
MAX_SCAN = 2000  # per source; documented trade-off to keep the merge simple


class TransactionOut(BaseModel):
    reference: str
    type: str
    flow: str
    description: str
    amount_kobo: int
    fee_kobo: int = 0
    currency: str = "NGN"
    status: str
    created_at: datetime
    source: str
    destination: str
    provider_reference: str | None = None
    execution_id: str | None = None
    rule_id: str | None = None
    attempts: int | None = None
    failure_reason: str | None = None


class TransactionPage(BaseModel):
    items: list[TransactionOut]
    total: int
    limit: int
    offset: int


def _like(q: str) -> str:
    escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _ledger_stmt(user_id: str, kinds: list[str]):
    amount = func.sum(case((LedgerEntry.direction == "credit", LedgerEntry.amount_kobo), else_=0))
    return (
        select(LedgerTransaction, amount)
        .join(LedgerEntry, LedgerEntry.transaction_id == LedgerTransaction.id)
        .where(LedgerTransaction.user_id == user_id, LedgerTransaction.kind.in_(kinds))
        .group_by(LedgerTransaction.id)
    )


def _ledger_dicts(db: Session, rows) -> list[dict]:
    refs = [t.reference for t, _ in rows if t.kind == "wallet_allocation"]
    dest = {}
    if refs:
        for ref, name in db.execute(
            select(SplitExecutionItem.ledger_reference, SplitExecutionItem.destination_name).where(
                SplitExecutionItem.ledger_reference.in_(refs)
            )
        ):
            dest[ref] = name
    out = []
    for t, amount in rows:
        ttype = KIND_TO_TYPE[t.kind]
        meta = t.meta or {}
        if ttype == "salary_received":
            source, destination = "Salary payer", "Salary account"
        elif ttype == "wallet_allocation":
            source, destination = "Salary account", dest.get(t.reference, "Wallet")
        else:
            source, destination = meta.get("wallet_name", "Wallet"), "Salary account"
        out.append({
            "reference": t.reference, "type": ttype, "flow": FLOW[ttype],
            "description": t.description or ttype.replace("_", " ").title(),
            "amount_kobo": int(amount), "status": "success", "created_at": t.created_at,
            "source": source, "destination": destination, "provider_reference": None,
            "execution_id": meta.get("execution_id"), "rule_id": meta.get("rule_id"),
        })
    return out


def _transfer_stmt(user_id: str):
    return (
        select(Transfer, Beneficiary.name, SplitExecutionItem.execution_id, SplitExecutionItem.rule_id)
        .join(Beneficiary, Beneficiary.id == Transfer.beneficiary_id)
        .outerjoin(SplitExecutionItem, SplitExecutionItem.id == Transfer.execution_item_id)
        .where(Transfer.user_id == user_id)
    )


def _transfer_dict(t: Transfer, name: str, execution_id: str | None, rule_id: str | None) -> dict:
    return {
        "reference": t.idempotency_key, "type": "beneficiary_transfer", "flow": "out",
        "description": f"Transfer to {name}", "amount_kobo": t.amount_kobo, "status": t.status,
        "created_at": t.created_at, "source": "Salary account", "destination": name,
        "provider_reference": t.provider_reference, "execution_id": execution_id,
        "rule_id": rule_id, "attempts": t.attempts,
        "failure_reason": (t.last_error or "Transfer failed")[:200] if t.status == "failed" else None,
    }


def query_transactions(
    db: Session, user: User, *, type_=None, status_=None, wallet_id=None, beneficiary_id=None,
    date_from: date | None = None, date_to: date | None = None, q: str | None = None,
    limit: int = 20, offset: int = 0,
) -> tuple[list[dict], int]:
    wallet = get_owned(db, Wallet, wallet_id, user) if wallet_id else None
    if beneficiary_id:
        get_owned(db, Beneficiary, beneficiary_id, user)
    start = start_of_day_utc(date_from) if date_from else None
    end = start_of_day_utc(date_to + timedelta(days=1)) if date_to else None
    items: list[dict] = []

    kinds = [k for k, v in KIND_TO_TYPE.items() if type_ in (None, v)]
    if kinds and beneficiary_id is None and status_ in (None, "success"):
        stmt = _ledger_stmt(user.id, kinds)
        if wallet:
            stmt = stmt.where(
                LedgerTransaction.id.in_(
                    select(LedgerEntry.transaction_id).where(LedgerEntry.account_id == wallet.account_id)
                )
            )
        if start:
            stmt = stmt.where(LedgerTransaction.created_at >= start)
        if end:
            stmt = stmt.where(LedgerTransaction.created_at < end)
        if q:
            pattern = _like(q)
            stmt = stmt.where(or_(
                LedgerTransaction.reference.ilike(pattern, escape="\\"),
                LedgerTransaction.description.ilike(pattern, escape="\\"),
            ))
        stmt = stmt.order_by(LedgerTransaction.created_at.desc()).limit(MAX_SCAN)
        items.extend(_ledger_dicts(db, db.execute(stmt).all()))

    if wallet is None and type_ in (None, "beneficiary_transfer"):
        stmt = _transfer_stmt(user.id)
        if status_:
            stmt = stmt.where(Transfer.status == status_)
        if beneficiary_id:
            stmt = stmt.where(Transfer.beneficiary_id == beneficiary_id)
        if start:
            stmt = stmt.where(Transfer.created_at >= start)
        if end:
            stmt = stmt.where(Transfer.created_at < end)
        if q:
            pattern = _like(q)
            stmt = stmt.where(or_(
                Transfer.idempotency_key.ilike(pattern, escape="\\"),
                Transfer.provider_reference.ilike(pattern, escape="\\"),
                Beneficiary.name.ilike(pattern, escape="\\"),
            ))
        stmt = stmt.order_by(Transfer.created_at.desc()).limit(MAX_SCAN)
        items.extend(_transfer_dict(*row) for row in db.execute(stmt).all())

    items.sort(key=lambda i: (i["created_at"], i["reference"]), reverse=True)
    return items[offset: offset + limit], len(items)


@router.get("", response_model=TransactionPage)
def list_transactions(
    type_: TxType | None = Query(None, alias="type"),
    status_: TxStatus | None = Query(None, alias="status"),
    wallet_id: str | None = None,
    beneficiary_id: str | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    q: str | None = Query(None, max_length=100),
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    items, total = query_transactions(
        db, user, type_=type_, status_=status_, wallet_id=wallet_id, beneficiary_id=beneficiary_id,
        date_from=date_from, date_to=date_to, q=q, limit=limit, offset=offset,
    )
    return {"items": items, "total": total, "limit": limit, "offset": offset}


@router.get("/{reference}", response_model=TransactionOut)
def get_transaction(reference: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    rows = db.execute(
        _ledger_stmt(user.id, list(KIND_TO_TYPE)).where(LedgerTransaction.reference == reference)
    ).all()
    if rows:
        return _ledger_dicts(db, rows)[0]
    row = db.execute(_transfer_stmt(user.id).where(Transfer.idempotency_key == reference)).first()
    if row is None:
        raise HTTPException(404, "Not found")
    return _transfer_dict(*row)