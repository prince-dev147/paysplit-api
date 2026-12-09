from datetime import datetime, timezone

import pytest

from app.engine import (
    NoActiveRules,
    NotEligible,
    NothingToSplit,
    execute_split,
    receive_salary,
    run_now,
)
from app.ledger import (
    ensure_system_accounts,
    get_balance,
    get_system_account,
    is_ledger_balanced,
    open_account,
)
from app.models import (
    AccountType,
    Beneficiary,
    ItemStatus,
    KycStatus,
    SplitExecutionItem,
    SplitRule,
    Trigger,
    User,
    Wallet,
)


def N(naira: int) -> int:
    return naira * 100


def make_user(db, kyc=KycStatus.APPROVED.value):
    ensure_system_accounts(db)
    user = User(email=f"u{id(db)}{datetime.now().timestamp()}@t.com", password_hash="x",
                first_name="A", last_name="B", kyc_status=kyc)
    db.add(user)
    db.flush()
    salary = open_account(db, user_id=user.id, account_type=AccountType.SALARY)
    user.salary_account_id = salary.id
    db.flush()
    return user


def make_wallet(db, user, name):
    account = open_account(db, user_id=user.id, account_type=AccountType.WALLET)
    wallet = Wallet(user_id=user.id, account_id=account.id, name=name, category="Savings")
    db.add(wallet)
    db.flush()
    return wallet


def make_beneficiary(db, user, name):
    b = Beneficiary(user_id=user.id, name=name, category="Family", bank_name="Test Bank",
                    bank_code="058", account_number="0123456789")
    db.add(b)
    db.flush()
    return b


def add_rule(db, user, dest, method, value, priority, status="active", created_at=None):
    kwargs = {"wallet_id": dest.id} if isinstance(dest, Wallet) else {"beneficiary_id": dest.id}
    rule = SplitRule(user_id=user.id, name=f"rule-{dest.name}", method=method, value=value,
                     priority=priority, status=status, **kwargs)
    if created_at:
        rule.created_at = created_at
    db.add(rule)
    db.flush()
    return rule


def pay(db, user, amount, ref="pay-1"):
    payment, _ = receive_salary(db, user=user, amount_kobo=amount, provider_reference=ref)
    return payment


def items_by_name(db, execution):
    rows = db.query(SplitExecutionItem).filter_by(execution_id=execution.id).all()
    return {r.destination_name: r for r in rows}


def test_worked_example_from_the_brief(db):
    user = make_user(db)
    tithe, savings = make_wallet(db, user, "Tithe"), make_wallet(db, user, "Savings")
    mother, brother = make_beneficiary(db, user, "Mother"), make_beneficiary(db, user, "Brother")
    add_rule(db, user, tithe, "percentage", 1000, 1)       # 10%
    add_rule(db, user, mother, "fixed", N(100_000), 2)
    add_rule(db, user, brother, "fixed", N(50_000), 3)
    add_rule(db, user, savings, "fixed", N(200_000), 4)
    payment = pay(db, user, N(600_000))

    ex = execute_split(db, salary_payment_id=payment.id, trigger=Trigger.AUTOMATIC)

    assert get_balance(db, tithe.account_id) == N(60_000)
    assert get_balance(db, savings.account_id) == N(200_000)
    assert get_balance(db, get_system_account(db, AccountType.PENDING_PAYOUT).id) == N(150_000)
    assert get_balance(db, user.salary_account_id) == N(190_000)
    assert ex.remaining_kobo == N(190_000)
    assert ex.status == "pending"  # beneficiary transfers await the provider
    assert is_ledger_balanced(db)


def test_insufficient_funds_skips_instead_of_partial_fill(db):
    user = make_user(db)
    a, b, c = (make_wallet(db, user, n) for n in "ABC")
    add_rule(db, user, a, "fixed", N(80_000), 1)
    add_rule(db, user, b, "fixed", N(50_000), 2)   # only 20,000 left -> skipped
    add_rule(db, user, c, "fixed", N(15_000), 3)   # still evaluated afterwards
    payment = pay(db, user, N(100_000))

    ex = execute_split(db, salary_payment_id=payment.id, trigger=Trigger.AUTOMATIC)
    items = items_by_name(db, ex)

    assert items["A"].status == ItemStatus.SUCCESS.value
    assert items["B"].status == ItemStatus.SKIPPED_INSUFFICIENT_FUNDS.value
    assert items["B"].requested_kobo == N(50_000) and items["B"].available_kobo == N(20_000)
    assert items["C"].status == ItemStatus.SUCCESS.value
    assert get_balance(db, b.account_id) == 0
    assert ex.status == "partially_completed"
    assert get_balance(db, user.salary_account_id) == N(5_000)


def test_percentage_uses_original_salary_not_remaining(db):
    user = make_user(db)
    a, b, c = (make_wallet(db, user, n) for n in "ABC")
    add_rule(db, user, a, "fixed", N(50_000), 1)
    add_rule(db, user, b, "percentage", 6000, 2)   # 60% of 100,000 = 60,000 > 50,000 left
    add_rule(db, user, c, "percentage", 4000, 3)   # 40% of 100,000 = 40,000
    payment = pay(db, user, N(100_000))

    ex = execute_split(db, salary_payment_id=payment.id, trigger=Trigger.AUTOMATIC)
    items = items_by_name(db, ex)

    assert items["B"].requested_kobo == N(60_000)
    assert items["B"].status == ItemStatus.SKIPPED_INSUFFICIENT_FUNDS.value
    assert items["C"].requested_kobo == N(40_000)
    assert items["C"].status == ItemStatus.SUCCESS.value
    assert get_balance(db, user.salary_account_id) == N(10_000)


def test_same_payment_is_never_split_twice(db):
    user = make_user(db)
    w = make_wallet(db, user, "A")
    add_rule(db, user, w, "fixed", N(1_000), 1)
    payment = pay(db, user, N(10_000))

    first = execute_split(db, salary_payment_id=payment.id, trigger=Trigger.AUTOMATIC)
    second = execute_split(db, salary_payment_id=payment.id, trigger=Trigger.MANUAL)

    assert first.id == second.id
    assert get_balance(db, w.account_id) == N(1_000)
    assert db.query(SplitExecutionItem).count() == 1


def test_duplicate_provider_event_creates_one_payment(db):
    user = make_user(db)
    first, created_first = receive_salary(db, user=user, amount_kobo=N(5_000), provider_reference="evt-1")
    second, created_second = receive_salary(db, user=user, amount_kobo=N(5_000), provider_reference="evt-1")

    assert created_first and not created_second
    assert first.id == second.id
    assert get_balance(db, user.salary_account_id) == N(5_000)


def test_unverified_user_cannot_split(db):
    user = make_user(db, kyc=KycStatus.NOT_STARTED.value)
    w = make_wallet(db, user, "A")
    add_rule(db, user, w, "fixed", N(1_000), 1)
    payment = pay(db, user, N(10_000))

    with pytest.raises(NotEligible):
        execute_split(db, salary_payment_id=payment.id, trigger=Trigger.AUTOMATIC)
    assert get_balance(db, w.account_id) == 0
    assert get_balance(db, user.salary_account_id) == N(10_000)


def test_equal_priority_earlier_created_rule_goes_first(db):
    user = make_user(db)
    a, b = make_wallet(db, user, "A"), make_wallet(db, user, "B")
    # Insert B first but give A the earlier created_at
    add_rule(db, user, b, "fixed", N(70_000), 1, created_at=datetime(2026, 2, 1, tzinfo=timezone.utc))
    add_rule(db, user, a, "fixed", N(70_000), 1, created_at=datetime(2026, 1, 1, tzinfo=timezone.utc))
    payment = pay(db, user, N(100_000))

    ex = execute_split(db, salary_payment_id=payment.id, trigger=Trigger.AUTOMATIC)
    items = items_by_name(db, ex)

    assert items["A"].status == ItemStatus.SUCCESS.value
    assert items["B"].status == ItemStatus.SKIPPED_INSUFFICIENT_FUNDS.value


def test_rounding_never_exceeds_funds(db):
    user = make_user(db)
    wallets = [make_wallet(db, user, n) for n in "ABC"]
    for i, w in enumerate(wallets, start=1):
        add_rule(db, user, w, "percentage", 3333, i)
    payment = pay(db, user, 100)  # 100 kobo

    execute_split(db, salary_payment_id=payment.id, trigger=Trigger.AUTOMATIC)

    assert [get_balance(db, w.account_id) for w in wallets] == [33, 33, 33]
    assert get_balance(db, user.salary_account_id) == 1
    assert is_ledger_balanced(db)


def test_no_active_rules_raises_and_paused_rules_are_ignored(db):
    user = make_user(db)
    w = make_wallet(db, user, "A")
    payment = pay(db, user, N(10_000))
    with pytest.raises(NoActiveRules):
        execute_split(db, salary_payment_id=payment.id, trigger=Trigger.AUTOMATIC)

    add_rule(db, user, w, "fixed", N(1_000), 1, status="paused")
    with pytest.raises(NoActiveRules):
        execute_split(db, salary_payment_id=payment.id, trigger=Trigger.AUTOMATIC)


def test_run_now_splits_each_unallocated_payment_once(db):
    user = make_user(db)
    w = make_wallet(db, user, "A")
    add_rule(db, user, w, "percentage", 1000, 1)
    p1 = pay(db, user, N(10_000), ref="pay-a")
    p2 = pay(db, user, N(20_000), ref="pay-b")

    e1 = run_now(db, user_id=user.id)
    e2 = run_now(db, user_id=user.id)

    assert {e1.salary_payment_id, e2.salary_payment_id} == {p1.id, p2.id}
    assert e1.trigger == "manual"
    assert get_balance(db, w.account_id) == N(1_000) + N(2_000)
    with pytest.raises(NothingToSplit):
        run_now(db, user_id=user.id)