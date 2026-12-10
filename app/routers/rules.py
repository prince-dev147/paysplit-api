from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field, StringConstraints, model_validator
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from typing import Annotated

from app.api_utils import get_owned, require_kyc_approved
from app.audit import log_action
from app.db import get_db
from app.deps import get_current_user
from app.models import (
    Beneficiary, KycStatus, RuleStatus, SplitExecution, SplitExecutionItem, SplitRule, User, Wallet,
)
from app.money import kobo_to_naira_str

router = APIRouter(prefix="/rules", tags=["split-rules"])

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Method = Literal["fixed", "percentage"]
MAX_KOBO = 10**13


class RuleCreate(BaseModel):
    name: Name
    destination_type: Literal["wallet", "beneficiary"]
    destination_id: str = Field(min_length=1, max_length=32)
    method: Method
    value: int = Field(gt=0, le=MAX_KOBO, description="fixed: kobo. percentage: basis points (10% = 1000)")
    priority: int = Field(ge=1, le=10, description="1 = highest priority")

    @model_validator(mode="after")
    def _range(self):
        if self.method == "percentage" and not 1 <= self.value <= 10_000:
            raise ValueError("Percentage must be between 1 and 10000 basis points (0.01% to 100%)")
        return self


class RuleUpdate(BaseModel):
    name: Name | None = None
    method: Method | None = None
    value: int | None = Field(default=None, gt=0, le=MAX_KOBO)
    priority: int | None = Field(default=None, ge=1, le=10)


class RuleOut(BaseModel):
    id: str
    name: str
    destination_type: str
    destination_id: str
    destination_name: str
    method: str
    value: int
    value_display: str
    priority: int
    status: str
    operational: bool
    blocked_reason: str | None
    created_at: datetime


class RuleDetailOut(RuleOut):
    executions: list[dict]


def _validate_value(method: str, value: int) -> None:
    if method == "percentage" and not 1 <= value <= 10_000:
        raise HTTPException(422, "Percentage must be between 1 and 10000 basis points")
    if method == "fixed" and not 0 < value <= MAX_KOBO:
        raise HTTPException(422, "Fixed amount must be a positive number of kobo")


def _check_percentage_capacity(db: Session, user_id: str, rule_id: str | None, method: str, value: int):
    """Active percentage rules can never add up to more than 100% of salary."""
    if method != "percentage":
        return
    total = db.scalar(
        select(func.coalesce(func.sum(SplitRule.value), 0)).where(
            SplitRule.user_id == user_id,
            SplitRule.status == RuleStatus.ACTIVE.value,
            SplitRule.method == "percentage",
            SplitRule.id != (rule_id or ""),
        )
    )
    if int(total) + value > 10_000:
        raise HTTPException(
            422,
            f"Active percentage rules would total {(int(total) + value) / 100:.2f}%, which is more than 100%",
        )


def _get_rule(db: Session, rule_id: str, user: User) -> SplitRule:
    rule = db.get(SplitRule, rule_id)
    if rule is None or rule.user_id != user.id or rule.status == RuleStatus.DELETED.value:
        raise HTTPException(404, "Not found")
    return rule


def _destination(db: Session, rule: SplitRule):
    return db.get(Wallet, rule.wallet_id) if rule.wallet_id else db.get(Beneficiary, rule.beneficiary_id)


def _display(method: str, value: int) -> str:
    if method == "percentage":
        return f"{value // 100}.{value % 100:02d}%"
    return f"NGN {kobo_to_naira_str(value)}"


def _rule_dict(db: Session, rule: SplitRule, user: User) -> dict:
    dest = _destination(db, rule)
    blocked = None
    if rule.status == RuleStatus.ACTIVE.value and user.kyc_status != KycStatus.APPROVED.value:
        blocked = "kyc_required"
    return {
        "id": rule.id, "name": rule.name,
        "destination_type": "wallet" if rule.wallet_id else "beneficiary",
        "destination_id": rule.wallet_id or rule.beneficiary_id,
        "destination_name": dest.name if dest else "Unknown",
        "method": rule.method, "value": rule.value, "value_display": _display(rule.method, rule.value),
        "priority": rule.priority, "status": rule.status,
        "operational": rule.status == RuleStatus.ACTIVE.value and blocked is None,
        "blocked_reason": blocked, "created_at": rule.created_at,
    }


def _audit(db, request, user, action, rule):
    log_action(
        db, action=action, actor_id=user.id, entity_type="split_rule", entity_id=rule.id,
        request=request,
        meta={"method": rule.method, "value": rule.value, "priority": rule.priority, "status": rule.status},
    )


@router.post("", response_model=RuleOut, status_code=201)
def create_rule(
    request: Request,
    body: RuleCreate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Create a draft rule. Drafts never move money; activate it to make it live."""
    model = Wallet if body.destination_type == "wallet" else Beneficiary
    dest = get_owned(db, model, body.destination_id, user)
    column = SplitRule.wallet_id if body.destination_type == "wallet" else SplitRule.beneficiary_id
    existing = db.scalar(select(SplitRule).where(column == dest.id, SplitRule.status != RuleStatus.DELETED.value))
    conflict = {
        "code": "rule_exists",
        "message": "This destination already has a split rule. Reconfigure it instead.",
    }
    if existing is not None:
        raise HTTPException(409, detail={**conflict, "rule_id": existing.id})

    rule = SplitRule(
        user_id=user.id, name=body.name, method=body.method, value=body.value,
        priority=body.priority, status=RuleStatus.DRAFT.value,
        wallet_id=dest.id if body.destination_type == "wallet" else None,
        beneficiary_id=dest.id if body.destination_type == "beneficiary" else None,
    )
    db.add(rule)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, detail=conflict)
    _audit(db, request, user, "rule.created", rule)
    db.commit()
    return _rule_dict(db, rule, user)


@router.get("", response_model=list[RuleOut])
def list_rules(
    status: Literal["all", "active", "paused", "draft"] = Query("all"),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    stmt = select(SplitRule).where(SplitRule.user_id == user.id, SplitRule.status != RuleStatus.DELETED.value)
    if status != "all":
        stmt = stmt.where(SplitRule.status == status)
    rules = db.scalars(stmt.order_by(SplitRule.priority, SplitRule.created_at, SplitRule.id))
    return [_rule_dict(db, r, user) for r in rules]


@router.get("/{rule_id}", response_model=RuleDetailOut)
def get_rule(rule_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    rule = _get_rule(db, rule_id, user)
    rows = db.execute(
        select(SplitExecutionItem, SplitExecution.created_at, SplitExecution.trigger)
        .join(SplitExecution, SplitExecution.id == SplitExecutionItem.execution_id)
        .where(SplitExecutionItem.rule_id == rule.id)
        .order_by(SplitExecution.created_at.desc())
        .limit(20)
    ).all()
    executions = [
        {"execution_id": i.execution_id, "created_at": created, "trigger": trigger,
         "requested_kobo": i.requested_kobo, "actual_kobo": i.actual_kobo,
         "status": i.status, "reason": i.reason}
        for i, created, trigger in rows
    ]
    return {**_rule_dict(db, rule, user), "executions": executions}


@router.patch("/{rule_id}", response_model=RuleOut)
def update_rule(
    rule_id: str,
    request: Request,
    body: RuleUpdate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    rule = _get_rule(db, rule_id, user)
    data = body.model_dump(exclude_unset=True)
    method = data.get("method") or rule.method
    value = data["value"] if data.get("value") is not None else rule.value
    _validate_value(method, value)
    if rule.status == RuleStatus.ACTIVE.value:
        _check_percentage_capacity(db, user.id, rule.id, method, value)
    if data.get("name") is not None:
        rule.name = data["name"]
    if data.get("priority") is not None:
        rule.priority = data["priority"]
    rule.method, rule.value = method, value
    _audit(db, request, user, "rule.updated", rule)
    db.commit()
    return _rule_dict(db, rule, user)


def _activate(rule_id: str, request: Request, user: User, db: Session, action: str):
    require_kyc_approved(user)  # enforced by the backend, not just the UI
    rule = _get_rule(db, rule_id, user)
    dest = _destination(db, rule)
    if dest is None or dest.is_deleted:
        raise HTTPException(409, "The destination for this rule no longer exists")
    _check_percentage_capacity(db, user.id, rule.id, rule.method, rule.value)
    rule.status = RuleStatus.ACTIVE.value
    _audit(db, request, user, action, rule)
    db.commit()
    return _rule_dict(db, rule, user)


@router.post("/{rule_id}/activate", response_model=RuleOut)
def activate_rule(
    rule_id: str, request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    return _activate(rule_id, request, user, db, "rule.activated")


@router.post("/{rule_id}/resume", response_model=RuleOut)
def resume_rule(
    rule_id: str, request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    return _activate(rule_id, request, user, db, "rule.resumed")


@router.post("/{rule_id}/pause", response_model=RuleOut)
def pause_rule(
    rule_id: str, request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    rule = _get_rule(db, rule_id, user)
    if rule.status != RuleStatus.ACTIVE.value:
        raise HTTPException(409, "Only active rules can be paused")
    rule.status = RuleStatus.PAUSED.value
    _audit(db, request, user, "rule.paused", rule)
    db.commit()
    return _rule_dict(db, rule, user)


@router.delete("/{rule_id}", status_code=204)
def delete_rule(
    rule_id: str, request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    rule = _get_rule(db, rule_id, user)
    rule.status = RuleStatus.DELETED.value  # execution history keeps its own snapshots
    _audit(db, request, user, "rule.deleted", rule)
    db.commit()
    return Response(status_code=204)