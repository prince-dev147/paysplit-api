
"""Admin endpoints for reviewing KYC submissions."""

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.db import get_db
from app.deps import get_current_user
from app.models import (
    AuditLog,
    KycStatus,
    KycVerification,
    Role,
    User,
)
from app.notification_service import create_notification

router = APIRouter(
    prefix="/admin/kyc",
    tags=["Admin KYC"],
)


class KycRejectionIn(BaseModel):
    reason: str = Field(
        min_length=5,
        max_length=500,
    )


def require_admin(
    admin: User = Depends(get_current_user),
) -> User:
    """Allow access only to authenticated administrators."""

    if admin.role != Role.ADMIN.value:
        raise HTTPException(
            status_code=403,
            detail="Administrator access required.",
        )

    return admin


def get_pending_verification(
    verification_id: str,
    db: Session,
) -> tuple[KycVerification, User]:
    """Load a pending KYC record and its owner."""

    verification = (
        db.query(KycVerification)
        .filter(KycVerification.id == verification_id)
        .with_for_update()
        .first()
    )

    if verification is None:
        raise HTTPException(
            status_code=404,
            detail="KYC record not found.",
        )

    user = (
        db.query(User)
        .filter(User.id == verification.user_id)
        .first()
    )

    if user is None:
        raise HTTPException(
            status_code=404,
            detail="KYC user not found.",
        )

    if user.kyc_status != KycStatus.PENDING_REVIEW.value:
        raise HTTPException(
            status_code=409,
            detail="This KYC submission is not awaiting review.",
        )

    if verification.review_status not in (
        "pending",
        "not_ready",
    ):
        raise HTTPException(
            status_code=409,
            detail=(
                "This KYC record has already been reviewed "
                "or is not reviewable."
            ),
        )

    return verification, user


@router.get("/pending")
def list_pending_kyc(
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """List KYC submissions awaiting administrator review."""

    records = (
        db.query(KycVerification, User)
        .join(
            User,
            User.id == KycVerification.user_id,
        )
        .filter(
            User.kyc_status == KycStatus.PENDING_REVIEW.value
        )
        .order_by(KycVerification.created_at.asc())
        .all()
    )

    return {
        "count": len(records),
        "items": [
            {
                "verification_id": verification.id,
                "user_id": user.id,
                "email": user.email,
                "first_name": user.first_name,
                "last_name": user.last_name,
                "identity_type": verification.identity_type,
                "identity_status": verification.identity_status,
                "liveness_status": verification.liveness_status,
                "review_status": verification.review_status,
                "submitted_at": verification.created_at,
            }
            for verification, user in records
        ],
    }


@router.post("/{verification_id}/approve")
def approve_kyc(
    verification_id: str,
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """Approve a KYC submission after required checks."""

    verification, user = get_pending_verification(
        verification_id,
        db,
    )

    identity_status = str(
        verification.identity_status
    ).lower()

    liveness_status = str(
        verification.liveness_status
    ).lower()

    if identity_status != "verified":
        raise HTTPException(
            status_code=409,
            detail=(
                "Identity verification has not been "
                "completed successfully."
            ),
        )

    if liveness_status not in (
        "passed",
        "manual_review",
    ):
        raise HTTPException(
            status_code=409,
            detail=(
                "A completed liveness check is required "
                "before approval."
            ),
        )

    now = datetime.now(timezone.utc)

    verification.review_status = "approved"
    verification.reviewed_by = admin.id
    verification.reviewed_at = now

    user.kyc_status = KycStatus.APPROVED.value

    db.add(
        AuditLog(
            actor_id=admin.id,
            action="kyc.admin_approved",
            entity_type="kyc_verification",
            entity_id=verification.id,
            ip=(
                request.client.host
                if request.client
                else None
            ),
            meta={
                "user_id": user.id,
                "identity_status": identity_status,
                "liveness_status": liveness_status,
            },
        )
    )

    create_notification(
        db,
        user=user,
        event_key=f"kyc-approved:{verification.id}",
        type_="kyc_approved",
        title="Identity verification approved",
        body=(
            "Your identity verification has been approved. "
            "Your account is now verified."
        ),
    )

    db.commit()

    return {
        "message": "KYC verification approved.",
        "verification_id": verification.id,
        "user_id": user.id,
        "kyc_status": user.kyc_status,
        "reviewed_by": admin.id,
        "reviewed_at": now,
    }


@router.post("/{verification_id}/reject")
def reject_kyc(
    verification_id: str,
    payload: KycRejectionIn,
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """Reject a KYC submission and record the reason."""

    verification, user = get_pending_verification(
        verification_id,
        db,
    )

    now = datetime.now(timezone.utc)

    verification.review_status = "rejected"
    verification.reviewed_by = admin.id
    verification.reviewed_at = now

    user.kyc_status = KycStatus.REJECTED.value

    db.add(
        AuditLog(
            actor_id=admin.id,
            action="kyc.admin_rejected",
            entity_type="kyc_verification",
            entity_id=verification.id,
            ip=(
                request.client.host
                if request.client
                else None
            ),
            meta={
                "user_id": user.id,
                "reason": payload.reason,
            },
        )
    )

    create_notification(
        db,
        user=user,
        event_key=f"kyc-rejected:{verification.id}",
        type_="kyc_rejected",
        title="Identity verification requires attention",
        body=(
            "Your verification was not approved. "
            f"Reason: {payload.reason}"
        ),
    )

    db.commit()

    return {
        "message": "KYC verification rejected.",
        "verification_id": verification.id,
        "user_id": user.id,
        "kyc_status": user.kyc_status,
        "reason": payload.reason,
        "reviewed_by": admin.id,
        "reviewed_at": now,
    }
