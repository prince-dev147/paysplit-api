import re
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api_utils import next_expected_salary_date, require_kyc_approved, today_lagos
from app.audit import log_action
from app.db import get_db
from app.deps import get_current_user
from app.ledger import get_balance, open_account
from app.models import AccountType, KycStatus, User
from app.providers import get_provider
from app.providers.base import PaymentProvider, ProviderError, ProviderUncertain
from app.routers.auth import UserOut

router = APIRouter(prefix="/profile", tags=["profile"])


def normalize_phone(country: str, raw: str) -> str:
    cleaned = re.sub(r"[\s\-()]", "", raw)
    if country == "NG":
        if re.fullmatch(r"0[789][01]\d{8}", cleaned):
            return "+234" + cleaned[1:]
        if re.fullmatch(r"\+?234[789][01]\d{8}", cleaned):
            return "+" + cleaned.lstrip("+")
        raise ValueError("Enter a valid Nigerian phone number")
    if re.fullmatch(r"\+[1-9]\d{7,14}", cleaned):
        return cleaned
    raise ValueError("Enter the phone number in international format, e.g. +14155550123")


class ProfileIn(BaseModel):
    country: str = Field(description="ISO 3166-1 alpha-2 code, e.g. NG")
    phone: str = Field(max_length=32)

    @field_validator("country")
    @classmethod
    def _country(cls, v: str) -> str:
        v = v.strip().upper()
        if not re.fullmatch(r"[A-Z]{2}", v):
            raise ValueError("Country must be a 2-letter code")
        return v

    @model_validator(mode="after")
    def _phone(self):
        self.phone = normalize_phone(self.country, self.phone)
        return self


class SalaryDayIn(BaseModel):
    day: int = Field(ge=1, le=31, description="Day of the month salary is usually expected")


class SalaryAccountIn(BaseModel):
    bvn: str = Field(
        pattern=r"^\d{11}$",
        description="Needed by the bank partner to issue the account. Used once and never stored.",
    )


class SalaryDayOut(BaseModel):
    expected_salary_day: int
    next_expected_salary_date: date
    is_estimate: bool = True


def salary_account_info(db: Session, user: User) -> dict:
    if user.kyc_status != KycStatus.APPROVED.value:
        return {
            "status": "unavailable",
            "message": "Complete identity verification to get your salary account.",
            "account_number": None, "bank_name": None, "account_name": None, "balance_kobo": 0,
        }
    balance = get_balance(db, user.salary_account_id) if user.salary_account_id else 0
    if user.va_account_number is None:
        return {
            "status": "pending",
            "message": "Your salary account is being set up.",
            "account_number": None, "bank_name": None, "account_name": None,
            "balance_kobo": balance,
        }
    return {
        "status": "active",
        "message": None,
        "account_number": user.va_account_number,
        "bank_name": user.va_bank_name,
        "account_name": user.va_account_name,
        "balance_kobo": balance,
    }


@router.put("", response_model=UserOut)
def update_profile(
    request: Request,
    body: ProfileIn,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    locked = {KycStatus.APPROVED.value, KycStatus.PENDING_REVIEW.value}
    if user.country and body.country != user.country and user.kyc_status in locked:
        raise HTTPException(409, "Country cannot be changed once verification has started")
    user.country = body.country
    user.phone = body.phone
    log_action(
        db, action="profile.updated", actor_id=user.id, entity_type="user",
        entity_id=user.id, request=request, meta={"fields": ["country", "phone"]},
    )
    db.commit()
    return user


@router.put("/salary-day", response_model=SalaryDayOut)
def set_salary_day(
    request: Request,
    body: SalaryDayIn,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """The expected date is an estimate only. It never triggers a split by itself."""
    user.expected_salary_day = body.day
    log_action(
        db, action="salary_day.updated", actor_id=user.id, entity_type="user",
        entity_id=user.id, request=request, meta={"day": body.day},
    )
    db.commit()
    return SalaryDayOut(
        expected_salary_day=body.day,
        next_expected_salary_date=next_expected_salary_date(body.day, today_lagos()),
    )


@router.get("/salary-account")
def get_salary_account(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return salary_account_info(db, user)


@router.post("/salary-account")
def provision_salary_account(
    request: Request,
    body: SalaryAccountIn,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    provider: PaymentProvider = Depends(get_provider),
):
    """Get a dedicated salary account (KYC required). Safe to call again: it never issues a second one."""
    require_kyc_approved(user)
    db.execute(
        select(User).where(User.id == user.id).with_for_update().execution_options(populate_existing=True)
    )
    if user.va_account_number is not None:
        return salary_account_info(db, user)

    if user.salary_account_id is None:
        account = open_account(db, user_id=user.id, account_type=AccountType.SALARY, label="salary")
        user.salary_account_id = account.id
        db.flush()

    try:
        virtual = provider.create_virtual_account(
            user_id=user.id,
            email=user.email,
            first_name=user.first_name,
            last_name=user.last_name,
            bvn=body.bvn,  # forwarded once; deliberately never saved or logged
        )
    except ProviderUncertain:
        db.commit()  # keep the ledger account; the user can simply try again
        raise HTTPException(
            503, "The bank partner did not respond. Please try again in a few minutes."
        )
    except ProviderError:
        db.commit()
        raise HTTPException(
            502, "The bank partner could not create your account. Please try again later."
        )

    user.va_account_number = virtual.account_number
    user.va_bank_name = virtual.bank_name
    user.va_account_name = virtual.account_name
    log_action(
        db, action="salary_account.provisioned", actor_id=user.id,
        entity_type="user", entity_id=user.id, request=request,
        meta={"bank_name": virtual.bank_name},  # no account number, no BVN
    )
    db.commit()
    return salary_account_info(db, user)
