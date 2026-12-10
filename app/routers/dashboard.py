from datetime import date

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api_utils import (
    expected_date_for_month, next_expected_salary_date, oldest_unsplit_payment,
    start_of_day_utc, today_lagos,
)
from app.db import get_db
from app.deps import get_current_user
from app.ledger import get_balance
from app.models import (
    ItemStatus, KycStatus, RuleStatus, SalaryPayment, SplitExecution, SplitExecutionItem,
    SplitRule, User, Wallet,
)
from app.routers.profile import salary_account_info
from app.routers.splits import _exec_dict
from app.routers.transactions import query_transactions

router = APIRouter(prefix="/dashboard", tags=["dashboard"])


class DashboardOut(BaseModel):
    period_label: str
    salary_account: dict
    salary_received_kobo: int
    total_allocated_kobo: int
    total_wallet_balance_kobo: int
    salary_remaining_kobo: int
    salary_status: str
    next_expected_salary_date: date | None
    next_expected_split_date: date | None
    next_dates_are_estimates: bool
    wallets: list[dict]
    recent_executions: list[dict]
    recent_transactions: list[dict]
    prompts: list[dict]
    run_now_available: bool


@router.get("", response_model=DashboardOut)
def dashboard(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    today = today_lagos()
    first = date(today.year, today.month, 1)
    nxt = date(today.year + (today.month == 12), today.month % 12 + 1, 1)
    start, end = start_of_day_utc(first), start_of_day_utc(nxt)

    received, received_count = db.execute(
        select(func.coalesce(func.sum(SalaryPayment.amount_kobo), 0), func.count(SalaryPayment.id)).where(
            SalaryPayment.user_id == user.id,
            SalaryPayment.received_at >= start,
            SalaryPayment.received_at < end,
        )
    ).one()
    allocated = db.scalar(
        select(func.coalesce(func.sum(SplitExecutionItem.actual_kobo), 0))
        .join(SplitExecution, SplitExecution.id == SplitExecutionItem.execution_id)
        .where(
            SplitExecution.user_id == user.id,
            SplitExecution.created_at >= start,
            SplitExecution.created_at < end,
            SplitExecutionItem.status == ItemStatus.SUCCESS.value,
        )
    )

    wallets = [
        {"id": w.id, "name": w.name, "category": w.category, "balance_kobo": get_balance(db, w.account_id)}
        for w in db.scalars(
            select(Wallet).where(Wallet.user_id == user.id, Wallet.is_deleted.is_(False)).order_by(Wallet.created_at)
        )
    ]
    salary_balance = get_balance(db, user.salary_account_id) if user.salary_account_id else 0

    day = user.expected_salary_day
    if day is None:
        salary_status, next_date = "not_configured", None
    elif received_count > 0:
        salary_status = "received"
        next_date = expected_date_for_month(nxt.year, nxt.month, day)
    elif today >= expected_date_for_month(today.year, today.month, day):
        salary_status = "awaited"  # expected date passed, salary not confirmed yet
        next_date = expected_date_for_month(today.year, today.month, day)
    else:
        salary_status = "upcoming"
        next_date = next_expected_salary_date(day, today)

    prompts = []
    if not (user.country and user.phone):
        prompts.append({"code": "complete_profile", "message": "Add your country and phone number."})
    if user.kyc_status != KycStatus.APPROVED.value:
        prompts.append({"code": "complete_kyc", "message": "Complete identity verification to unlock transfers.",
                        "kyc_status": user.kyc_status})
    elif user.va_account_number is None:
        prompts.append({"code": "salary_account_pending", "message": "Your salary account is being set up."})
    if day is None:
        prompts.append({"code": "set_salary_date", "message": "Set the day your salary usually arrives."})

    has_active_rule = db.scalar(
        select(SplitRule.id).where(SplitRule.user_id == user.id, SplitRule.status == RuleStatus.ACTIVE.value)
    ) is not None
    run_now_available = (
        user.kyc_status == KycStatus.APPROVED.value
        and has_active_rule
        and oldest_unsplit_payment(db, user.id) is not None
    )

    executions = db.scalars(
        select(SplitExecution).where(SplitExecution.user_id == user.id)
        .order_by(SplitExecution.created_at.desc()).limit(5)
    )
    recent, _ = query_transactions(db, user, limit=5)

    return {
        "period_label": f"{today:%B %Y}",
        "salary_account": salary_account_info(db, user),
        "salary_received_kobo": int(received),
        "total_allocated_kobo": int(allocated),
        "total_wallet_balance_kobo": sum(w["balance_kobo"] for w in wallets),
        "salary_remaining_kobo": salary_balance,
        "salary_status": salary_status,
        "next_expected_salary_date": next_date,
        "next_expected_split_date": next_date,
        "next_dates_are_estimates": True,
        "wallets": wallets,
        "recent_executions": [_exec_dict(e) for e in executions],
        "recent_transactions": recent,
        "prompts": prompts,
        "run_now_available": run_now_available,
    }