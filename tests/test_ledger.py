import pytest
from sqlalchemy import select

from app.ledger import (
    InsufficientFunds,
    LedgerError,
    UnbalancedTransaction,
    credit,
    debit,
    ensure_system_accounts,
    get_balance,
    get_system_account,
    is_ledger_balanced,
    open_account,
    post_transaction,
)
from app.models import AccountType, ImmutableRecordError, LedgerEntry, User


def setup_accounts(db):
    ensure_system_accounts(db)
    user = User(email="a@test.com", password_hash="x", first_name="A", last_name="B")
    db.add(user)
    db.flush()
    salary = open_account(db, user_id=user.id, account_type=AccountType.SALARY)
    wallet = open_account(db, user_id=user.id, account_type=AccountType.WALLET)
    return user, salary, wallet


def fund(db, salary, amount, ref="payin-1"):
    external = get_system_account(db, AccountType.EXTERNAL)
    return post_transaction(
        db,
        reference=ref,
        kind="salary_payin",
        lines=[debit(external.id, amount), credit(salary.id, amount)],
    )


def test_payin_credits_salary_account(db):
    _, salary, _ = setup_accounts(db)
    fund(db, salary, 60_000_000)
    assert get_balance(db, salary.id) == 60_000_000
    assert is_ledger_balanced(db)


def test_unbalanced_transaction_rejected(db):
    _, salary, wallet = setup_accounts(db)
    with pytest.raises(UnbalancedTransaction):
        post_transaction(
            db,
            reference="bad-1",
            kind="allocation",
            lines=[debit(salary.id, 100), credit(wallet.id, 99)],
        )


def test_non_integer_amount_rejected(db):
    _, salary, wallet = setup_accounts(db)
    with pytest.raises(LedgerError):
        post_transaction(
            db,
            reference="float-1",
            kind="allocation",
            lines=[debit(salary.id, 10.5), credit(wallet.id, 10.5)],
        )


def test_overdraft_rejected_and_nothing_written(db):
    _, salary, wallet = setup_accounts(db)
    fund(db, salary, 1_000)
    with pytest.raises(InsufficientFunds):
        post_transaction(
            db,
            reference="alloc-too-big",
            kind="allocation",
            lines=[debit(salary.id, 5_000), credit(wallet.id, 5_000)],
        )
    assert get_balance(db, salary.id) == 1_000
    assert get_balance(db, wallet.id) == 0


def test_same_reference_is_idempotent(db):
    _, salary, _ = setup_accounts(db)
    first = fund(db, salary, 5_000, ref="payin-dup")
    second = fund(db, salary, 5_000, ref="payin-dup")
    assert first.id == second.id
    assert get_balance(db, salary.id) == 5_000


def test_ledger_entries_are_immutable(db):
    _, salary, _ = setup_accounts(db)
    fund(db, salary, 5_000)
    db.commit()
    entry = db.scalars(select(LedgerEntry)).first()
    entry.amount_kobo = 1
    with pytest.raises(ImmutableRecordError):
        db.flush()
    db.rollback()


def test_pending_payout_lifecycle_success(db):
    _, salary, _ = setup_accounts(db)
    pending = get_system_account(db, AccountType.PENDING_PAYOUT)
    external = get_system_account(db, AccountType.EXTERNAL)
    fund(db, salary, 100_000)

    # Transfer initiated: funds reserved immediately
    post_transaction(
        db,
        reference="transfer-1-hold",
        kind="transfer_hold",
        lines=[debit(salary.id, 40_000), credit(pending.id, 40_000)],
    )
    assert get_balance(db, salary.id) == 60_000
    assert get_balance(db, pending.id) == 40_000

    # Provider confirms success: money leaves PaySplit
    post_transaction(
        db,
        reference="transfer-1-settle",
        kind="transfer_settle",
        lines=[debit(pending.id, 40_000), credit(external.id, 40_000)],
    )
    assert get_balance(db, pending.id) == 0
    assert get_balance(db, external.id) == 60_000
    assert is_ledger_balanced(db)


def test_pending_payout_failure_returns_funds(db):
    _, salary, _ = setup_accounts(db)
    pending = get_system_account(db, AccountType.PENDING_PAYOUT)
    fund(db, salary, 100_000)
    post_transaction(
        db,
        reference="transfer-2-hold",
        kind="transfer_hold",
        lines=[debit(salary.id, 40_000), credit(pending.id, 40_000)],
    )
    # Provider reports failure: reverse with a NEW entry, history untouched
    post_transaction(
        db,
        reference="transfer-2-reversal",
        kind="transfer_reversal",
        lines=[debit(pending.id, 40_000), credit(salary.id, 40_000)],
    )
    assert get_balance(db, salary.id) == 100_000
    assert get_balance(db, pending.id) == 0
    assert is_ledger_balanced(db)