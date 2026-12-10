
"""Identity verification endpoints for PaySplit."""

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.audit import log_action
from app.db import get_db
from app.deps import get_current_user
from app.models import KycStatus, KycVerification, User
from app.providers.base import ProviderError, ProviderUncertain
from app.providers.prembly import (
    PremblyServiceError,
    get_prembly_provider,
)

router = APIRouter(prefix="/kyc", tags=["KYC"])


class KycVerificationIn(BaseModel):
    identity_type: Literal["bvn", "nin"]
    identity_number: str = Field(
        min_length=11,
        max_length=11,
        pattern=r"^\d{11}$",
    )


def record_verification(
    db: Session,
    request: Request,
    user: User,
    identity_type: str,
    identity_status: str,
    provider_reference: str | None = None,
):
    """Save a KYC attempt without storing the identity number."""

    verification = KycVerification(
        user_id=user.id,
        identity_type=identity_type,
        identity_status=identity_status,
        liveness_status="not_started",
        identity_provider_reference=provider_reference,
        review_status="not_ready",
    )

    db.add(verification)

    log_action(
        db,
        action="kyc.identity_verification",
        actor_id=user.id,
        entity_type="user",
        entity_id=user.id,
        request=request,
        meta={
            "identity_type": identity_type,
            "identity_status": identity_status,
            "provider": "prembly",
            "provider_reference": provider_reference,
        },
    )

    db.commit()
    db.refresh(verification)

    return verification


@router.post("/verify")
def verify_identity(
    request: Request,
    body: KycVerificationIn,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Verify an identity number without storing it."""

    if not user.email_verified:
        raise HTTPException(
            status_code=403,
            detail="Verify your email before starting KYC.",
        )

    if user.country != "NG":
        raise HTTPException(
            status_code=400,
            detail="This verification service currently supports Nigeria only.",
        )

    if user.kyc_status == KycStatus.APPROVED.value:
        raise HTTPException(
            status_code=409,
            detail="Your identity is already verified.",
        )

    if user.kyc_status == KycStatus.PENDING_REVIEW.value:
        raise HTTPException(
            status_code=409,
            detail="Your verification is awaiting review.",
        )

    if user.kyc_status == KycStatus.IN_PROGRESS.value:
        raise HTTPException(
            status_code=409,
            detail=(
                "A verification process is already in progress. "
                "Complete the outstanding verification step first."
            ),
        )

    provider = get_prembly_provider()

    try:
        if body.identity_type == "bvn":
            result = provider.verify_bvn(body.identity_number)
        else:
            result = provider.verify_nin(body.identity_number)

    except PremblyServiceError as exc:
        record_verification(
            db,
            request,
            user,
            body.identity_type,
            "error",
        )

        raise HTTPException(
            status_code=503,
            detail=(
                "The identity verification service needs attention. "
                "Please contact support."
            ),
        ) from exc

    except ProviderUncertain as exc:
        user.kyc_status = KycStatus.IN_PROGRESS.value

        record_verification(
            db,
            request,
            user,
            body.identity_type,
            "unknown",
        )

        raise HTTPException(
            status_code=503,
            detail=(
                "The verification outcome is currently unknown. "
                "Please wait before trying again."
            ),
        ) from exc

    except ProviderError as exc:
        user.kyc_status = KycStatus.ACTION_REQUIRED.value

        record_verification(
            db,
            request,
            user,
            body.identity_type,
            "failed",
        )

        raise HTTPException(
            status_code=422,
            detail="The identity could not be verified.",
        ) from exc

    if not isinstance(result, dict) or result.get("verified") is not True:
        user.kyc_status = KycStatus.IN_PROGRESS.value

        record_verification(
            db,
            request,
            user,
            body.identity_type,
            "unknown",
        )

        raise HTTPException(
            status_code=502,
            detail="The verification provider returned an invalid result.",
        )

    reference = result.get("reference")

    if reference is not None:
        reference = str(reference)[:128]

    # Identity verification is not the same as liveness verification.
    # The account must not be approved at this stage.
    user.kyc_status = KycStatus.IN_PROGRESS.value

    verification = record_verification(
        db,
        request,
        user,
        body.identity_type,
        "verified",
        reference,
    )

    return {
        "message": (
            "Identity verification successful. "
            "Complete the remaining verification steps."
        ),
        "kyc_status": user.kyc_status,
        "identity_status": verification.identity_status,
        "liveness_status": verification.liveness_status,
        "verification_id": verification.id,
        "provider_reference": verification.identity_provider_reference,
    }
