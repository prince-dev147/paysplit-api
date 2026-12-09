import html
from datetime import datetime, timedelta, timezone
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, status
from pydantic import (
    BaseModel,
    ConfigDict,
    EmailStr,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit import log_action
from app.config import settings
from app.db import get_db
from app.deps import get_current_user
from app.email_service import send_email
from app.limiter import limiter
from app.models import User, utcnow
from app.models_auth import EmailToken
from app.security import (
    DUMMY_HASH,
    create_access_token,
    generate_token,
    hash_password,
    hash_token,
    validate_password_strength,
    verify_password,
)

router = APIRouter(prefix="/auth", tags=["auth"])

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
GENERIC_REGISTER = "If this email can be registered, a verification message has been sent."
GENERIC_RESEND = "If the account exists and is not yet verified, a new message has been sent."
GENERIC_RESET = "If the account exists, password reset instructions have been sent."

PASSWORD_RULES = (
    "Password rules: at least 8 characters, with an uppercase letter, "
    "a lowercase letter and a number."
)


# ---------- schemas ----------

class RegisterIn(BaseModel):
    first_name: Name
    last_name: Name
    email: EmailStr
    password: str = Field(description=PASSWORD_RULES)
    confirm_password: str

    @field_validator("email")
    @classmethod
    def _lower_email(cls, v: str) -> str:
        return v.lower()

    @field_validator("password")
    @classmethod
    def _strong(cls, v: str) -> str:
        return validate_password_strength(v)

    @model_validator(mode="after")
    def _match(self):
        if self.password != self.confirm_password:
            raise ValueError("Password and confirm password do not match")
        return self


class TokenIn(BaseModel):
    token: str = Field(min_length=10, max_length=200)


class EmailIn(BaseModel):
    email: EmailStr

    @field_validator("email")
    @classmethod
    def _lower_email(cls, v: str) -> str:
        return v.lower()


class LoginIn(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=128)

    @field_validator("email")
    @classmethod
    def _lower_email(cls, v: str) -> str:
        return v.lower()


class ResetPasswordIn(BaseModel):
    token: str = Field(min_length=10, max_length=200)
    password: str = Field(description=PASSWORD_RULES)
    confirm_password: str

    @field_validator("password")
    @classmethod
    def _strong(cls, v: str) -> str:
        return validate_password_strength(v)

    @model_validator(mode="after")
    def _match(self):
        if self.password != self.confirm_password:
            raise ValueError("Password and confirm password do not match")
        return self


class MessageOut(BaseModel):
    message: str


class TokenOut(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    email: str
    first_name: str
    last_name: str
    role: str
    email_verified: bool
    country: str | None
    phone: str | None
    kyc_status: str
    expected_salary_day: int | None


# ---------- helpers ----------

def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _issue_token(db: Session, user: User, purpose: str, minutes: int) -> str:
    # Only the newest token for a purpose is valid.
    db.execute(
        update(EmailToken)
        .where(
            EmailToken.user_id == user.id,
            EmailToken.purpose == purpose,
            EmailToken.used_at.is_(None),
        )
        .values(used_at=utcnow())
    )
    raw, digest = generate_token()
    db.add(
        EmailToken(
            user_id=user.id,
            purpose=purpose,
            token_hash=digest,
            expires_at=utcnow() + timedelta(minutes=minutes),
        )
    )
    return raw


def _consume_token(db: Session, raw: str, purpose: str) -> EmailToken | None:
    row = db.scalar(
        select(EmailToken).where(
            EmailToken.token_hash == hash_token(raw), EmailToken.purpose == purpose
        )
    )
    if row is None or row.used_at is not None or _aware(row.expires_at) < utcnow():
        return None
    row.used_at = utcnow()
    return row


def _verification_email(user: User, token: str) -> tuple[str, str, str]:
    link = f"{settings.frontend_base_url}/verify-email?token={token}"
    name = html.escape(user.first_name)
    body = (
        f"<p>Hi {name},</p><p>Welcome to PaySplit. Confirm your email to continue:</p>"
        f'<p><a href="{link}">Verify my email</a></p>'
        f"<p>This link expires in {settings.verify_token_minutes // 60} hours.</p>"
    )
    return user.email, "Verify your PaySplit email", body


def _reset_email(user: User, token: str) -> tuple[str, str, str]:
    link = f"{settings.frontend_base_url}/reset-password?token={token}"
    name = html.escape(user.first_name)
    body = (
        f"<p>Hi {name},</p><p>We received a request to reset your password:</p>"
        f'<p><a href="{link}">Reset my password</a></p>'
        f"<p>This link expires in {settings.reset_token_minutes} minutes. "
        "If you did not ask for this, you can ignore this email.</p>"
    )
    return user.email, "Reset your PaySplit password", body


# ---------- endpoints ----------

@router.post("/register", response_model=MessageOut, status_code=status.HTTP_202_ACCEPTED)
@limiter.limit("5/minute")
def register(
    request: Request, body: RegisterIn, background: BackgroundTasks, db: Session = Depends(get_db)
):
    """Create an account and send a verification email.

    The response is identical whether or not the email is already registered,
    so account existence is never revealed.
    """
    if db.scalar(select(User.id).where(User.email == body.email)) is None:
        user = User(
            email=body.email,
            password_hash=hash_password(body.password),
            first_name=body.first_name,
            last_name=body.last_name,
        )
        db.add(user)
        try:
            db.flush()
            token = _issue_token(db, user, "verify_email", settings.verify_token_minutes)
            log_action(
                db, action="user.registered", actor_id=user.id,
                entity_type="user", entity_id=user.id, request=request,
            )
            db.commit()
            background.add_task(send_email, *_verification_email(user, token))
        except IntegrityError:
            db.rollback()  # a concurrent duplicate registration won the race
    return MessageOut(message=GENERIC_REGISTER)


@router.post("/verify-email", response_model=MessageOut)
@limiter.limit("10/minute")
def verify_email(
    request: Request, body: TokenIn, background: BackgroundTasks, db: Session = Depends(get_db)
):
    row = _consume_token(db, body.token, "verify_email")
    if row is None:
        raise HTTPException(status_code=400, detail="Invalid or expired token")
    user = db.get(User, row.user_id)
    user.email_verified = True
    log_action(
        db, action="email.verified", actor_id=user.id,
        entity_type="user", entity_id=user.id, request=request,
    )
    db.commit()
    background.add_task(
        send_email,
        user.email,
        "Welcome to PaySplit",
        f"<p>Hi {html.escape(user.first_name)}, your email is verified. "
        "Next, complete your profile and identity verification.</p>",
    )
    return MessageOut(message="Email verified")


@router.post("/resend-verification", response_model=MessageOut, status_code=202)
@limiter.limit("3/minute")
def resend_verification(
    request: Request, body: EmailIn, background: BackgroundTasks, db: Session = Depends(get_db)
):
    user = db.scalar(select(User).where(User.email == body.email))
    if user is not None and not user.email_verified:
        token = _issue_token(db, user, "verify_email", settings.verify_token_minutes)
        db.commit()
        background.add_task(send_email, *_verification_email(user, token))
    return MessageOut(message=GENERIC_RESEND)


@router.post("/login", response_model=TokenOut)
@limiter.limit("10/minute")
def login(request: Request, body: LoginIn, db: Session = Depends(get_db)):
    user = db.scalar(select(User).where(User.email == body.email))
    # Always run a hash check so timing does not reveal whether the email exists.
    password_ok = verify_password(body.password, user.password_hash if user else DUMMY_HASH)

    if user is None or not password_ok:
        log_action(db, action="login.failed", request=request)
        db.commit()
        raise HTTPException(status_code=401, detail="Invalid email or password")

    if not user.email_verified:
        raise HTTPException(status_code=403, detail="Email not verified")

    log_action(
        db, action="login.success", actor_id=user.id,
        entity_type="user", entity_id=user.id, request=request,
    )
    db.commit()
    return TokenOut(
        access_token=create_access_token(user),
        expires_in=settings.access_token_minutes * 60,
    )


@router.post("/forgot-password", response_model=MessageOut, status_code=202)
@limiter.limit("3/minute")
def forgot_password(
    request: Request, body: EmailIn, background: BackgroundTasks, db: Session = Depends(get_db)
):
    user = db.scalar(select(User).where(User.email == body.email))
    if user is not None and user.email_verified:
        token = _issue_token(db, user, "reset_password", settings.reset_token_minutes)
        log_action(
            db, action="password.reset_requested", actor_id=user.id,
            entity_type="user", entity_id=user.id, request=request,
        )
        db.commit()
        background.add_task(send_email, *_reset_email(user, token))
    return MessageOut(message=GENERIC_RESET)


@router.post("/reset-password", response_model=MessageOut)
@limiter.limit("5/minute")
def reset_password(request: Request, body: ResetPasswordIn, db: Session = Depends(get_db)):
    row = _consume_token(db, body.token, "reset_password")
    if row is None:
        raise HTTPException(status_code=400, detail="Invalid or expired token")
    user = db.get(User, row.user_id)
    user.password_hash = hash_password(body.password)  # also invalidates existing access tokens
    log_action(
        db, action="password.reset", actor_id=user.id,
        entity_type="user", entity_id=user.id, request=request,
    )
    db.commit()
    return MessageOut(message="Password updated. Please sign in.")


@router.get("/me", response_model=UserOut)
def me(user: User = Depends(get_current_user)):
    return user