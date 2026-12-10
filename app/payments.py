"""Payment orchestration. Talks to providers only through the PaymentProvider port."""

import logging

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.engine import NoActiveRules, NotEligible, execute_split, receive_salary, refresh_execution
from app.ledger import credit, debit, get_system_account, post_transaction
from app.models import (
    AccountType, Beneficiary, ItemStatus, Notification, SalaryPayment, SplitExecution,
    SplitExecutionItem, Transfer, TransferStatus, Trigger, User,
)
from app.money import kobo_to_naira_str
from app.providers.base import PaymentProvider, ProviderUncertain

log = logging.getLogger("paysplit.payments")

FINAL = {TransferStatus.SUCCESS.value, TransferStatus.FAILED.value}
OPEN = [TransferStatus.PENDING.value, TransferStatus.RETRYING.value]


def notify(db: Session, user_id: str, type_: str, title: str, body: str) -> None:
    db.add(Notification(user_id=user_id, type=type_, title=title, body=body[:500]))


def _item_and_execution(db: Session, transfer: Transfer):
    if transfer.execution_item_id is None:
        return None, None
    item = db.get(SplitExecutionItem, transfer.execution_item_id)
    return item, db.get(SplitExecution, item.execution_id)


def settle_transfer_success(db: Session, transfer: Transfer, provider_reference: str | None = None) -> bool:
    """Money left PaySplit. Idempotent: a finalised transfer never changes state again."""
    if transfer.status in FINAL:
        return False
    pending = get_system_account(db, AccountType.PENDING_PAYOUT)
    external = get_system_account(db, AccountType.EXTERNAL)
    post_transaction(
        db,
        reference=f"transfer:{transfer.id}:settle",
        kind="transfer_settle",
        description="Transfer completed",
        user_id=transfer.user_id,
        lines=[debit(pending.id, transfer.amount_kobo), credit(external.id, transfer.amount_kobo)],
    )
    transfer.status = TransferStatus.SUCCESS.value
    if provider_reference:
        transfer.provider_reference = provider_reference
    item, execution = _item_and_execution(db, transfer)
    if item is not None:
        item.status = ItemStatus.SUCCESS.value
        refresh_execution(db, execution)
    return True


def settle_transfer_failure(db: Session, transfer: Transfer, reason: str | None) -> bool:
    """Transfer definitively failed: reverse the hold with a NEW entry (history is untouched)."""
    if transfer.status in FINAL:
        return False
    user = db.get(User, transfer.user_id)
    pending = get_system_account(db, AccountType.PENDING_PAYOUT)
    post_transaction(
        db,
        reference=f"transfer:{transfer.id}:reversal",
        kind="transfer_reversal",
        description="Transfer failed, funds returned",
        user_id=user.id,
        lines=[debit(pending.id, transfer.amount_kobo), credit(user.salary_account_id, transfer.amount_kobo)],
    )
    transfer.status = TransferStatus.FAILED.value
    transfer.last_error = (reason or "Transfer failed")[:500]
    item, execution = _item_and_execution(db, transfer)
    if item is not None:
        item.status = ItemStatus.FAILED.value
        item.actual_kobo = 0
        item.reason = (reason or "Transfer failed")[:255]
        refresh_execution(db, execution)
    notify(
        db, user.id, "transfer_failed", "Transfer failed",
        f"A transfer of NGN {kobo_to_naira_str(transfer.amount_kobo)} could not be completed. "
        "The money is back in your salary account.",
    )
    return True


def dispatch_transfer(db: Session, provider: PaymentProvider, transfer_id: str) -> Transfer:
    transfer = db.get(Transfer, transfer_id)
    if transfer.status not in OPEN or transfer.provider_reference:
        return transfer  # finished, or already submitted: wait for the webhook, never resubmit
    beneficiary = db.get(Beneficiary, transfer.beneficiary_id)
    transfer.attempts += 1

    if settings.payout_mode == "simulated":
        # DEMO ONLY: no provider call is made. Clearly marked in the reference.
        settle_transfer_success(db, transfer, f"SIMULATED-{transfer.id}")
        db.commit()
        return transfer

    try:
        result = provider.transfer(
            reference=transfer.idempotency_key,  # same key on every retry: cannot pay twice
            bank_code=beneficiary.bank_code,
            account_number=beneficiary.account_number,
            amount_kobo=transfer.amount_kobo,
            narration=beneficiary.narration or "PaySplit transfer",
        )
    except ProviderUncertain as exc:
        transfer.last_error = str(exc)[:500]  # outcome unknown: money stays held, never reversed
        db.commit()
        return transfer

    if result.status == "success":
        settle_transfer_success(db, transfer, result.provider_reference)
    elif result.status == "failed":
        settle_transfer_failure(db, transfer, result.error)
    else:
        transfer.provider_reference = result.provider_reference
    db.commit()
    return transfer


def dispatch_execution(db: Session, provider: PaymentProvider, execution: SplitExecution) -> None:
    item_ids = select(SplitExecutionItem.id).where(SplitExecutionItem.execution_id == execution.id)
    transfer_ids = list(
        db.scalars(select(Transfer.id).where(Transfer.execution_item_id.in_(item_ids), Transfer.status.in_(OPEN)))
    )
    for transfer_id in transfer_ids:
        dispatch_transfer(db, provider, transfer_id)
    db.refresh(execution)


def process_payin(
    db: Session,
    provider: PaymentProvider,
    *,
    user: User,
    amount_kobo: int,
    reference: str,
    source: str = "provider",
    admin_id: str | None = None,
) -> tuple[SalaryPayment, SplitExecution | None]:
    """Confirmed salary arrives: record it once, split it automatically, then send the transfers."""
    payment, created = receive_salary(
        db, user=user, amount_kobo=amount_kobo, provider_reference=reference,
        source=source, admin_id=admin_id,
    )
    execution = None
    if created:
        notify(
            db, user.id, "salary_received", "Salary received",
            f"NGN {kobo_to_naira_str(amount_kobo)} arrived in your salary account.",
        )
        try:
            execution = execute_split(
                db, salary_payment_id=payment.id,
                trigger=Trigger.ADMIN_TEST if admin_id else Trigger.AUTOMATIC, admin_id=admin_id,
            )
            notify(
                db, user.id, "split_executed", "Your salary was split",
                f"Split status: {execution.status.replace('_', ' ')}.",
            )
        except (NoActiveRules, NotEligible) as exc:
            log.info("Salary %s received but not split: %s", payment.id, exc)
    db.commit()
    if execution is not None:
        dispatch_execution(db, provider, execution)
    return payment, execution