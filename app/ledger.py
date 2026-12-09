"""Double-entry ledger. All amounts are integer kobo. Entries are append-only."""

from dataclasses import dataclass

from sqlalchemy import case, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import (
    CREDIT,
    DEBIT,
    Account,
    AccountType,
    LedgerEntry,
    LedgerTransaction,
)


class LedgerError(Exception):
    pass


class UnbalancedTransaction(LedgerError):
    pass


class InsufficientFunds(LedgerError):
    def __init__(self, account_id: str, available: int, required: int):
        super().__init__(
            f"Insufficient funds: available {available}, required {required}"
        )
        self.account_id = account_id
        self.available = available
        self.required = required


@dataclass(frozen=True)
class Line:
    account_id: str
    direction: str
    amount_kobo: int


def debit(account_id: str, amount_kobo: int) -> Line:
    return Line(account_id, DEBIT, amount_kobo)


def credit(account_id: str, amount_kobo: int) -> Line:
    return Line(account_id, CREDIT, amount_kobo)


# ---------- accounts ----------

_ACCOUNT_RULES = {
    # type: (normal_side, allow_negative)
    AccountType.SALARY: (CREDIT, False),
    AccountType.WALLET: (CREDIT, False),
    AccountType.PENDING_PAYOUT: (CREDIT, False),
    AccountType.EXTERNAL: (DEBIT, True),
}


def open_account(
    db: Session, *, user_id: str | None, account_type: AccountType, label: str = ""
) -> Account:
    normal_side, allow_negative = _ACCOUNT_RULES[account_type]
    account = Account(
        user_id=user_id,
        type=account_type.value,
        normal_side=normal_side,
        allow_negative=allow_negative,
        label=label,
    )
    db.add(account)
    db.flush()
    return account


def get_system_account(db: Session, account_type: AccountType) -> Account:
    account = db.scalar(
        select(Account).where(
            Account.user_id.is_(None), Account.type == account_type.value
        )
    )
    if account is None:
        raise LedgerError(f"System account {account_type.value} is missing")
    return account


def ensure_system_accounts(db: Session) -> None:
    for account_type in (AccountType.EXTERNAL, AccountType.PENDING_PAYOUT):
        exists = db.scalar(
            select(Account.id).where(
                Account.user_id.is_(None), Account.type == account_type.value
            )
        )
        if exists is None:
            open_account(
                db, user_id=None, account_type=account_type, label="system"
            )


# ---------- balances (always derived from entries) ----------

def get_balance(db: Session, account_id: str) -> int:
    account = db.get(Account, account_id)
    if account is None:
        raise LedgerError("Unknown account")
    credits = func.coalesce(
        func.sum(case((LedgerEntry.direction == CREDIT, LedgerEntry.amount_kobo), else_=0)),
        0,
    )
    debits = func.coalesce(
        func.sum(case((LedgerEntry.direction == DEBIT, LedgerEntry.amount_kobo), else_=0)),
        0,
    )
    row = db.execute(
        select(credits, debits).where(LedgerEntry.account_id == account_id)
    ).one()
    total_credits, total_debits = int(row[0]), int(row[1])
    if account.normal_side == CREDIT:
        return total_credits - total_debits
    return total_debits - total_credits


def is_ledger_balanced(db: Session) -> bool:
    """Trial balance: across the whole ledger, total debits must equal total credits."""
    credits = db.scalar(
        select(func.coalesce(func.sum(LedgerEntry.amount_kobo), 0)).where(
            LedgerEntry.direction == CREDIT
        )
    )
    debits = db.scalar(
        select(func.coalesce(func.sum(LedgerEntry.amount_kobo), 0)).where(
            LedgerEntry.direction == DEBIT
        )
    )
    return int(credits) == int(debits)


# ---------- posting ----------

def _validate_lines(lines: list[Line]) -> None:
    if len(lines) < 2:
        raise UnbalancedTransaction("A transaction needs at least two lines")
    for line in lines:
        if line.direction not in (DEBIT, CREDIT):
            raise LedgerError("Invalid direction")
        if (
            not isinstance(line.amount_kobo, int)
            or isinstance(line.amount_kobo, bool)
            or line.amount_kobo <= 0
        ):
            raise LedgerError("Amounts must be positive integers (kobo)")
    total_debits = sum(l.amount_kobo for l in lines if l.direction == DEBIT)
    total_credits = sum(l.amount_kobo for l in lines if l.direction == CREDIT)
    if total_debits != total_credits:
        raise UnbalancedTransaction(
            f"Debits ({total_debits}) must equal credits ({total_credits})"
        )


def _find(db: Session, reference: str) -> LedgerTransaction | None:
    return db.scalar(
        select(LedgerTransaction).where(LedgerTransaction.reference == reference)
    )


def post_transaction(
    db: Session,
    *,
    reference: str,
    kind: str,
    lines: list[Line],
    description: str = "",
    user_id: str | None = None,
    meta: dict | None = None,
) -> LedgerTransaction:
    """Post a balanced transaction. Idempotent on `reference`.

    Does NOT commit: the caller owns the database transaction, so a split
    execution and its ledger entries succeed or fail together.
    """
    _validate_lines(lines)

    existing = _find(db, reference)
    if existing is not None:
        return existing

    # Lock accounts in a stable order (prevents deadlocks and double-spend races
    # on Postgres; SQLite ignores row locks).
    account_ids = sorted({l.account_id for l in lines})
    accounts = {
        a.id: a
        for a in db.scalars(
            select(Account)
            .where(Account.id.in_(account_ids))
            .order_by(Account.id)
            .with_for_update()
        )
    }
    if len(accounts) != len(account_ids):
        raise LedgerError("Unknown account in transaction")
    if len({a.currency for a in accounts.values()}) != 1:
        raise LedgerError("All lines in a transaction must share one currency")

    # Overdraft protection
    for account_id, account in accounts.items():
        if account.allow_negative:
            continue
        own = [l for l in lines if l.account_id == account_id]
        credits = sum(l.amount_kobo for l in own if l.direction == CREDIT)
        debits = sum(l.amount_kobo for l in own if l.direction == DEBIT)
        delta = credits - debits if account.normal_side == CREDIT else debits - credits
        if delta < 0:
            available = get_balance(db, account_id)
            if available + delta < 0:
                raise InsufficientFunds(account_id, available, -delta)

    txn = LedgerTransaction(
        reference=reference,
        kind=kind,
        description=description,
        user_id=user_id,
        meta=meta,
    )
    try:
        with db.begin_nested():
            db.add(txn)
            db.flush()
            db.add_all(
                LedgerEntry(
                    transaction_id=txn.id,
                    account_id=l.account_id,
                    direction=l.direction,
                    amount_kobo=l.amount_kobo,
                )
                for l in lines
            )
            db.flush()
    except IntegrityError:
        # A concurrent request posted the same reference first: return that one.
        existing = _find(db, reference)
        if existing is not None:
            return existing
        raise
    return txn