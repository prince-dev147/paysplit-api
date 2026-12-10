import calendar
from datetime import date, datetime, time, timezone
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import KycStatus, SalaryPayment, SplitExecution, User

LAGOS = ZoneInfo("Africa/Lagos")


def get_owned(db: Session, model, obj_id: str, user: User):
    """Fetch a record that belongs to the user, else 404 (never reveals other users' data)."""
    obj = db.get(model, obj_id)
    if obj is None or obj.user_id != user.id or getattr(obj, "is_deleted", False):
        raise HTTPException(status_code=404, detail="Not found")
    return obj


def require_kyc_approved(user: User) -> None:
    if user.kyc_status != KycStatus.APPROVED.value:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "kyc_required",
                "message": "Complete identity verification to use this feature.",
                "kyc_status": user.kyc_status,
            },
        )


def mask_account(number: str) -> str:
    return "******" + number[-4:] if len(number) > 4 else "****"


def start_of_day_utc(d: date) -> datetime:
    """Midnight in Lagos on date d, expressed in UTC."""
    return datetime.combine(d, time.min, tzinfo=LAGOS).astimezone(timezone.utc)


def today_lagos() -> date:
    return datetime.now(timezone.utc).astimezone(LAGOS).date()


def expected_date_for_month(year: int, month: int, day: int) -> date:
    """Day-of-month clamped to the last day of short months (31 -> 28 in February)."""
    last = calendar.monthrange(year, month)[1]
    return date(year, month, min(day, last))


def next_expected_salary_date(day: int, today: date) -> date:
    this_month = expected_date_for_month(today.year, today.month, day)
    if this_month >= today:
        return this_month
    year, month = (today.year + 1, 1) if today.month == 12 else (today.year, today.month + 1)
    return expected_date_for_month(year, month, day)


def oldest_unsplit_payment(db: Session, user_id: str) -> SalaryPayment | None:
    split_ids = select(SplitExecution.salary_payment_id).where(SplitExecution.user_id == user_id)
    return db.scalar(
        select(SalaryPayment)
        .where(SalaryPayment.user_id == user_id, SalaryPayment.id.not_in(split_ids))
        .order_by(SalaryPayment.received_at, SalaryPayment.id)
    )