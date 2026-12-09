"""Split engine. Vendor-independent: it never imports a provider SDK."""

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.ledger import (
    InsufficientFunds,
    credit,
    debit,
    get_balance,
    get_system_account,
    post_transaction,
)
from app.models import (
    AccountType,
    AllocationMethod,
    Beneficiary,
    ExecutionStatus,
    ItemStatus,
    KycStatus,
    RuleStatus,
    SalaryPayment,
    SplitExecution,
    SplitExecutionItem,
    SplitRule,
    Transfer,
    TransferStatus,
    Trigger,
    User,
    Wallet,
)
from app.money import percent_of


class SplitError(Exception):
    pass


class NotEligible(SplitError):
    pass


class NoActiveRules(SplitError):
    pass


class NothingToSplit(SplitError):
    pass


# ---------- salary receipt ----------

def receive_salary(
    db: Session,
    *,
    user: User,
    amount_kobo: int,
    provider_reference: str,
    source: str = "provider",
    admin_id: str | None = None,
) -> tuple[SalaryPayment, bool]:
    """Record a confirmed salary payment. Idempotent on provider_reference.

    Returns (payment, created). Duplicate provider events return the original
    payment with created=False and change nothing.
    """
    if not isinstance(amount_kobo, int) or amount_kobo <= 0:
        raise SplitError("Salary amount must be a positive integer (kobo)")
    if user.salary_account_id is None:
        raise SplitError("User has no salary account")

    existing = db.scalar(
        select(SalaryPayment).where(SalaryPayment.provider_reference == provider_reference)
    )
    if existing is not None:
        return existing, False

    payment = SalaryPayment(
        user_id=user.id,
        amount_kobo=amount_kobo,
        provider_reference=provider_reference,
        source=source,
        admin_id=admin_id,
    )
    try:
        with db.begin_nested():
            db.add(payment)
            db.flush()
    except IntegrityError:
        existing = db.scalar(
            select(SalaryPayment).where(
                SalaryPayment.provider_reference == provider_reference
            )
        )
        if existing is not None:
            return existing, False
        raise

    external = get_system_account(db, AccountType.EXTERNAL)
    post_transaction(
        db,
        reference=f"payin:{provider_reference}",
        kind="salary_payin",
        description="Salary received",
        user_id=user.id,
        lines=[debit(external.id, amount_kobo), credit(user.salary_account_id, amount_kobo)],
        meta={"salary_payment_id": payment.id},
    )
    return payment, True


# ---------- split execution ----------

def _existing_execution(db: Session, salary_payment_id: str) -> SplitExecution | None:
    return db.scalar(
        select(SplitExecution).where(SplitExecution.salary_payment_id == salary_payment_id)
    )


def _active_rules(db: Session, user_id: str) -> list[SplitRule]:
    return list(
        db.scalars(
            select(SplitRule)
            .where(SplitRule.user_id == user_id, SplitRule.status == RuleStatus.ACTIVE.value)
            .order_by(SplitRule.priority, SplitRule.created_at, SplitRule.id)
        )
    )


def refresh_execution(db: Session, execution: SplitExecution) -> SplitExecution:
    """Recompute totals and overall status from the items (call after any item changes)."""
    items = list(
        db.scalars(
            select(SplitExecutionItem).where(SplitExecutionItem.execution_id == execution.id)
        )
    )
    success = [i for i in items if i.status == ItemStatus.SUCCESS.value]
    pending = [i for i in items if i.status == ItemStatus.PENDING.value]
    bad = [
        i
        for i in items
        if i.status in (ItemStatus.FAILED.value, ItemStatus.SKIPPED_INSUFFICIENT_FUNDS.value)
    ]

    committed = sum(i.actual_kobo for i in success + pending)
    execution.wallet_total_kobo = sum(i.actual_kobo for i in success if i.destination_type == "wallet")
    execution.beneficiary_total_kobo = sum(
        i.actual_kobo for i in success if i.destination_type == "beneficiary"
    )
    execution.remaining_kobo = execution.salary_kobo - committed

    if bad:
        execution.status = (
            ExecutionStatus.PARTIALLY_COMPLETED.value
            if (success or pending)
            else ExecutionStatus.FAILED.value
        )
    elif pending:
        execution.status = ExecutionStatus.PENDING.value
    else:
        execution.status = ExecutionStatus.SUCCESSFUL.value
    db.flush()
    return execution


def execute_split(
    db: Session,
    *,
    salary_payment_id: str,
    trigger: Trigger,
    admin_id: str | None = None,
) -> SplitExecution:
    """Split one confirmed salary payment across the user's active rules.

    Idempotent: a salary payment can only ever be split once. Does not commit;
    the caller owns the database transaction.
    """
    payment = db.get(SalaryPayment, salary_payment_id)
    if payment is None:
        raise SplitError("Unknown salary payment")

    existing = _existing_execution(db, payment.id)
    if existing is not None:
        return existing

    user = db.get(User, payment.user_id)
    if user.kyc_status != KycStatus.APPROVED.value or user.salary_account_id is None:
        raise NotEligible("KYC approval and a salary account are required to split salary")

    rules = _active_rules(db, user.id)
    if not rules:
        raise NoActiveRules("No active split rules")

    execution = SplitExecution(
        reference=f"split:{payment.id}",
        user_id=user.id,
        salary_payment_id=payment.id,
        trigger=trigger.value,
        status=ExecutionStatus.PENDING.value,
        salary_kobo=payment.amount_kobo,
        admin_id=admin_id,
    )
    try:
        with db.begin_nested():
            db.add(execution)
            db.flush()
    except IntegrityError:
        # A concurrent request created it first: return that one.
        existing = _existing_execution(db, payment.id)
        if existing is not None:
            return existing
        raise

    salary_account_id = user.salary_account_id
    pending_account = get_system_account(db, AccountType.PENDING_PAYOUT)
    # Never allocate more than this payment, nor more than the account really holds.
    remaining = min(payment.amount_kobo, get_balance(db, salary_account_id))

    for sequence, rule in enumerate(rules, start=1):
        if rule.wallet_id is not None:
            dest = db.get(Wallet, rule.wallet_id)
            dest_type = "wallet"
        else:
            dest = db.get(Beneficiary, rule.beneficiary_id)
            dest_type = "beneficiary"

        if rule.method == AllocationMethod.FIXED.value:
            requested = rule.value
        else:
            requested = percent_of(payment.amount_kobo, rule.value)  # of ORIGINAL salary, rounded down

        item = SplitExecutionItem(
            execution_id=execution.id,
            sequence=sequence,
            rule_id=rule.id,
            rule_name=rule.name,
            destination_type=dest_type,
            destination_id=dest.id,
            destination_name=dest.name,
            priority=rule.priority,
            method=rule.method,
            requested_kobo=requested,
            actual_kobo=0,
            available_kobo=remaining,
            status=ItemStatus.FAILED.value,
        )
        db.add(item)
        db.flush()

        if dest.is_deleted:
            item.reason = "Destination is no longer available"
            continue
        if requested <= 0:
            item.status = ItemStatus.SKIPPED_INSUFFICIENT_FUNDS.value
            item.reason = "Calculated amount is zero"
            continue
        if requested > remaining:
            item.status = ItemStatus.SKIPPED_INSUFFICIENT_FUNDS.value
            item.reason = "Insufficient funds"
            continue

        ledger_ref = f"split:{payment.id}:{rule.id}"
        try:
            if dest_type == "wallet":
                post_transaction(
                    db,
                    reference=ledger_ref,
                    kind="wallet_allocation",
                    description=f"Allocation to {dest.name}",
                    user_id=user.id,
                    lines=[debit(salary_account_id, requested), credit(dest.account_id, requested)],
                    meta={"execution_id": execution.id, "rule_id": rule.id},
                )
                item.status = ItemStatus.SUCCESS.value
            else:
                # Reserve the money now; the provider call settles or reverses it later.
                post_transaction(
                    db,
                    reference=ledger_ref,
                    kind="transfer_hold",
                    description=f"Transfer to {dest.name}",
                    user_id=user.id,
                    lines=[debit(salary_account_id, requested), credit(pending_account.id, requested)],
                    meta={"execution_id": execution.id, "rule_id": rule.id},
                )
                db.add(
                    Transfer(
                        user_id=user.id,
                        beneficiary_id=dest.id,
                        execution_item_id=item.id,
                        amount_kobo=requested,
                        idempotency_key=f"ps-{item.id}",
                        status=TransferStatus.PENDING.value,
                    )
                )
                item.status = ItemStatus.PENDING.value
        except InsufficientFunds:
            item.status = ItemStatus.SKIPPED_INSUFFICIENT_FUNDS.value
            item.reason = "Insufficient funds"
            continue

        item.actual_kobo = requested
        item.ledger_reference = ledger_ref
        remaining -= requested

    return refresh_execution(db, execution)


def run_now(db: Session, *, user_id: str) -> SplitExecution:
    """Manual trigger: split the user's oldest confirmed salary payment not yet split."""
    split_ids = select(SplitExecution.salary_payment_id).where(SplitExecution.user_id == user_id)
    payment = db.scalar(
        select(SalaryPayment)
        .where(SalaryPayment.user_id == user_id, SalaryPayment.id.not_in(split_ids))
        .order_by(SalaryPayment.received_at, SalaryPayment.id)
    )
    if payment is None:
        raise NothingToSplit("No unallocated salary funds")
    return execute_split(db, salary_payment_id=payment.id, trigger=Trigger.MANUAL)