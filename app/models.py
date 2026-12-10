
import enum
import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    event,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base


DEBIT = "debit"
CREDIT = "credit"


class ImmutableRecordError(Exception):
    """Raised when code tries to modify or delete an immutable ledger record."""


def new_id() -> str:
    return uuid.uuid4().hex


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Role(str, enum.Enum):
    USER = "user"
    ADMIN = "admin"


class KycStatus(str, enum.Enum):
    NOT_STARTED = "not_started"
    IN_PROGRESS = "in_progress"
    PENDING_REVIEW = "pending_review"
    ACTION_REQUIRED = "action_required"
    APPROVED = "approved"
    REJECTED = "rejected"
    REVERIFICATION_REQUIRED = "reverification_required"


class AccountType(str, enum.Enum):
    SALARY = "salary"
    WALLET = "wallet"
    EXTERNAL = "external"
    PENDING_PAYOUT = "pending_payout"


class AllocationMethod(str, enum.Enum):
    FIXED = "fixed"
    PERCENTAGE = "percentage"


class RuleStatus(str, enum.Enum):
    DRAFT = "draft"
    ACTIVE = "active"
    PAUSED = "paused"
    DELETED = "deleted"


class ExecutionStatus(str, enum.Enum):
    SUCCESSFUL = "successful"
    PARTIALLY_COMPLETED = "partially_completed"
    FAILED = "failed"
    PENDING = "pending"


class ItemStatus(str, enum.Enum):
    SUCCESS = "success"
    PENDING = "pending"
    FAILED = "failed"
    SKIPPED_INSUFFICIENT_FUNDS = "skipped_insufficient_funds"


class TransferStatus(str, enum.Enum):
    PENDING = "pending"
    SUCCESS = "success"
    FAILED = "failed"
    RETRYING = "retrying"


class Trigger(str, enum.Enum):
    AUTOMATIC = "automatic"
    MANUAL = "manual"
    ADMIN_TEST = "admin_test"


class User(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(
        String(32), primary_key=True, default=new_id
    )
    email: Mapped[str] = mapped_column(
        String(255), unique=True, index=True
    )
    password_hash: Mapped[str] = mapped_column(String(255))
    first_name: Mapped[str] = mapped_column(String(100))
    last_name: Mapped[str] = mapped_column(String(100))
    role: Mapped[str] = mapped_column(
        String(20), default=Role.USER.value
    )
    email_verified: Mapped[bool] = mapped_column(Boolean, default=False)
    country: Mapped[str | None] = mapped_column(
        String(2), nullable=True
    )
    phone: Mapped[str | None] = mapped_column(
        String(32), nullable=True
    )
    kyc_status: Mapped[str] = mapped_column(
        String(30), default=KycStatus.NOT_STARTED.value
    )
    expected_salary_day: Mapped[int | None] = mapped_column(
        Integer, nullable=True
    )
    salary_account_id: Mapped[str | None] = mapped_column(
        ForeignKey("accounts.id"), nullable=True
    )

    # Provisioned virtual collection account details
    va_account_number: Mapped[str | None] = mapped_column(
        String(20), nullable=True
    )
    va_bank_name: Mapped[str | None] = mapped_column(
        String(100), nullable=True
    )
    va_account_name: Mapped[str | None] = mapped_column(
        String(200), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )


class Account(Base):
    """A ledger account. Balances are derived from entries."""

    __tablename__ = "accounts"

    id: Mapped[str] = mapped_column(
        String(32), primary_key=True, default=new_id
    )
    user_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.id", use_alter=True),
        nullable=True,
        index=True,
    )
    type: Mapped[str] = mapped_column(String(20))
    currency: Mapped[str] = mapped_column(
        String(3), default="NGN"
    )
    normal_side: Mapped[str] = mapped_column(String(6))
    allow_negative: Mapped[bool] = mapped_column(
        Boolean, default=False
    )
    label: Mapped[str] = mapped_column(
        String(100), default=""
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )


class LedgerTransaction(Base):
    __tablename__ = "ledger_transactions"

    id: Mapped[str] = mapped_column(
        String(32), primary_key=True, default=new_id
    )
    reference: Mapped[str] = mapped_column(
        String(128), unique=True, index=True
    )
    kind: Mapped[str] = mapped_column(String(40))
    description: Mapped[str] = mapped_column(
        String(255), default=""
    )
    user_id: Mapped[str | None] = mapped_column(
        String(32), nullable=True, index=True
    )
    meta: Mapped[dict | None] = mapped_column(
        JSON, nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )

    entries: Mapped[list["LedgerEntry"]] = relationship(
        back_populates="transaction"
    )


class LedgerEntry(Base):
    __tablename__ = "ledger_entries"

    __table_args__ = (
        CheckConstraint(
            "amount_kobo > 0",
            name="ck_entry_positive",
        ),
        CheckConstraint(
            "direction IN ('debit','credit')",
            name="ck_entry_direction",
        ),
    )

    id: Mapped[str] = mapped_column(
        String(32), primary_key=True, default=new_id
    )
    transaction_id: Mapped[str] = mapped_column(
        ForeignKey("ledger_transactions.id"), index=True
    )
    account_id: Mapped[str] = mapped_column(
        ForeignKey("accounts.id"), index=True
    )
    direction: Mapped[str] = mapped_column(String(6))
    amount_kobo: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )

    transaction: Mapped[LedgerTransaction] = relationship(
        back_populates="entries"
    )


class Wallet(Base):
    __tablename__ = "wallets"

    id: Mapped[str] = mapped_column(
        String(32), primary_key=True, default=new_id
    )
    user_id: Mapped[str] = mapped_column(
        ForeignKey("users.id"), index=True
    )
    account_id: Mapped[str] = mapped_column(
        ForeignKey("accounts.id"), unique=True
    )
    name: Mapped[str] = mapped_column(String(100))
    category: Mapped[str] = mapped_column(String(30))
    description: Mapped[str | None] = mapped_column(
        String(255), nullable=True
    )
    target_kobo: Mapped[int | None] = mapped_column(
        BigInteger, nullable=True
    )
    is_deleted: Mapped[bool] = mapped_column(
        Boolean, default=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )


class Beneficiary(Base):
    __tablename__ = "beneficiaries"

    id: Mapped[str] = mapped_column(
        String(32), primary_key=True, default=new_id
    )
    user_id: Mapped[str] = mapped_column(
        ForeignKey("users.id"), index=True
    )
    name: Mapped[str] = mapped_column(String(100))
    category: Mapped[str] = mapped_column(String(30))
    bank_name: Mapped[str] = mapped_column(String(100))
    bank_code: Mapped[str] = mapped_column(String(20))
    account_number: Mapped[str] = mapped_column(String(20))
    account_name: Mapped[str | None] = mapped_column(
        String(200), nullable=True
    )
    narration: Mapped[str | None] = mapped_column(
        String(255), nullable=True
    )
    recipient_code: Mapped[str | None] = mapped_column(
        String(64), nullable=True
    )
    is_deleted: Mapped[bool] = mapped_column(
        Boolean, default=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )


class SplitRule(Base):
    __tablename__ = "split_rules"

    __table_args__ = (
        CheckConstraint(
            "priority BETWEEN 1 AND 10",
            name="ck_rule_priority",
        ),
        CheckConstraint(
            "value > 0",
            name="ck_rule_value_positive",
        ),
        CheckConstraint(
            "(CASE WHEN wallet_id IS NULL THEN 0 ELSE 1 END) + "
            "(CASE WHEN beneficiary_id IS NULL THEN 0 ELSE 1 END) = 1",
            name="ck_rule_one_destination",
        ),
        Index(
            "uq_rule_wallet",
            "wallet_id",
            unique=True,
            sqlite_where=text("status != 'deleted'"),
            postgresql_where=text("status != 'deleted'"),
        ),
        Index(
            "uq_rule_beneficiary",
            "beneficiary_id",
            unique=True,
            sqlite_where=text("status != 'deleted'"),
            postgresql_where=text("status != 'deleted'"),
        ),
    )

    id: Mapped[str] = mapped_column(
        String(32), primary_key=True, default=new_id
    )
    user_id: Mapped[str] = mapped_column(
        ForeignKey("users.id"), index=True
    )
    name: Mapped[str] = mapped_column(String(100))
    wallet_id: Mapped[str | None] = mapped_column(
        ForeignKey("wallets.id"), nullable=True
    )
    beneficiary_id: Mapped[str | None] = mapped_column(
        ForeignKey("beneficiaries.id"), nullable=True
    )
    method: Mapped[str] = mapped_column(String(12))
    value: Mapped[int] = mapped_column(BigInteger)
    priority: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(
        String(10), default=RuleStatus.DRAFT.value
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )


class SalaryPayment(Base):
    __tablename__ = "salary_payments"

    id: Mapped[str] = mapped_column(
        String(32), primary_key=True, default=new_id
    )
    user_id: Mapped[str] = mapped_column(
        ForeignKey("users.id"), index=True
    )
    amount_kobo: Mapped[int] = mapped_column(BigInteger)
    provider_reference: Mapped[str] = mapped_column(
        String(128), unique=True
    )
    source: Mapped[str] = mapped_column(
        String(20), default="provider"
    )
    status: Mapped[str] = mapped_column(
        String(20), default="confirmed"
    )
    admin_id: Mapped[str | None] = mapped_column(
        String(32), nullable=True
    )
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )


class SplitExecution(Base):
    __tablename__ = "split_executions"

    id: Mapped[str] = mapped_column(
        String(32), primary_key=True, default=new_id
    )
    reference: Mapped[str] = mapped_column(
        String(128), unique=True
    )
    user_id: Mapped[str] = mapped_column(
        ForeignKey("users.id"), index=True
    )
    salary_payment_id: Mapped[str] = mapped_column(
        ForeignKey("salary_payments.id"), unique=True
    )
    trigger: Mapped[str] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(25))
    salary_kobo: Mapped[int] = mapped_column(BigInteger)
    wallet_total_kobo: Mapped[int] = mapped_column(
        BigInteger, default=0
    )
    beneficiary_total_kobo: Mapped[int] = mapped_column(
        BigInteger, default=0
    )
    remaining_kobo: Mapped[int] = mapped_column(
        BigInteger, default=0
    )
    admin_id: Mapped[str | None] = mapped_column(
        String(32), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )

    items: Mapped[list["SplitExecutionItem"]] = relationship(
        back_populates="execution",
        order_by="SplitExecutionItem.sequence",
    )


class SplitExecutionItem(Base):
    __tablename__ = "split_execution_items"

    id: Mapped[str] = mapped_column(
        String(32), primary_key=True, default=new_id
    )
    execution_id: Mapped[str] = mapped_column(
        ForeignKey("split_executions.id"), index=True
    )
    sequence: Mapped[int] = mapped_column(Integer)
    rule_id: Mapped[str | None] = mapped_column(
        String(32), nullable=True
    )
    rule_name: Mapped[str] = mapped_column(String(100))
    destination_type: Mapped[str] = mapped_column(String(12))
    destination_id: Mapped[str] = mapped_column(String(32))
    destination_name: Mapped[str] = mapped_column(String(100))
    priority: Mapped[int] = mapped_column(Integer)
    method: Mapped[str] = mapped_column(String(12))
    requested_kobo: Mapped[int] = mapped_column(BigInteger)
    actual_kobo: Mapped[int] = mapped_column(BigInteger, default=0)
    available_kobo: Mapped[int] = mapped_column(BigInteger, default=0)
    status: Mapped[str] = mapped_column(String(30))
    reason: Mapped[str | None] = mapped_column(
        String(255), nullable=True
    )
    ledger_reference: Mapped[str | None] = mapped_column(
        String(128), nullable=True
    )

    execution: Mapped[SplitExecution] = relationship(
        back_populates="items"
    )


class Transfer(Base):
    __tablename__ = "transfers"

    id: Mapped[str] = mapped_column(
        String(32), primary_key=True, default=new_id
    )
    user_id: Mapped[str] = mapped_column(
        ForeignKey("users.id"), index=True
    )
    beneficiary_id: Mapped[str] = mapped_column(
        ForeignKey("beneficiaries.id")
    )
    execution_item_id: Mapped[str | None] = mapped_column(
        ForeignKey("split_execution_items.id"),
        nullable=True,
        unique=True,
    )
    amount_kobo: Mapped[int] = mapped_column(BigInteger)
    idempotency_key: Mapped[str] = mapped_column(
        String(128), unique=True
    )
    status: Mapped[str] = mapped_column(
        String(10), default=TransferStatus.PENDING.value
    )
    provider_reference: Mapped[str | None] = mapped_column(
        String(128), nullable=True
    )
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(
        Text, nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id: Mapped[str] = mapped_column(
        String(32), primary_key=True, default=new_id
    )
    actor_id: Mapped[str | None] = mapped_column(
        String(32), nullable=True, index=True
    )
    action: Mapped[str] = mapped_column(String(60), index=True)
    entity_type: Mapped[str | None] = mapped_column(
        String(40), nullable=True
    )
    entity_id: Mapped[str | None] = mapped_column(
        String(32), nullable=True
    )
    ip: Mapped[str | None] = mapped_column(
        String(64), nullable=True
    )
    meta: Mapped[dict | None] = mapped_column(
        JSON, nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )


class Notification(Base):
    __tablename__ = "notifications"

    id: Mapped[str] = mapped_column(
        String(32), primary_key=True, default=new_id
    )
    user_id: Mapped[str] = mapped_column(
        ForeignKey("users.id"), index=True
    )
    type: Mapped[str] = mapped_column(String(40))
    title: Mapped[str] = mapped_column(String(150))
    body: Mapped[str] = mapped_column(String(500))
    is_read: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )


class KycVerification(Base):
    """Tracks identity and liveness verification attempts."""

    __tablename__ = "kyc_verifications"

    id: Mapped[str] = mapped_column(
        String(32), primary_key=True, default=new_id
    )
    user_id: Mapped[str] = mapped_column(
        ForeignKey("users.id"), index=True
    )

    identity_type: Mapped[str] = mapped_column(String(10))
    identity_status: Mapped[str] = mapped_column(
        String(20), default="pending"
    )
    liveness_status: Mapped[str] = mapped_column(
        String(20), default="not_started"
    )

    identity_provider_reference: Mapped[str | None] = mapped_column(
        String(128), nullable=True
    )
    liveness_provider_reference: Mapped[str | None] = mapped_column(
        String(128), nullable=True
    )

    review_status: Mapped[str] = mapped_column(
        String(20), default="pending"
    )
    reviewed_by: Mapped[str | None] = mapped_column(
        ForeignKey("users.id"), nullable=True
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


# --- Ledger immutability: entries and transactions can never be changed ---

def _block(mapper, connection, target):
    raise ImmutableRecordError(
        f"{type(target).__name__} is immutable; post a reversing entry instead."
    )


for _model in (LedgerEntry, LedgerTransaction):
    event.listen(_model, "before_update", _block)
    event.listen(_model, "before_delete", _block)
