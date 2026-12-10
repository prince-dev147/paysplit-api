
"""Identity verification endpoints for PaySplit."""

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.audit import log_action
from app.db import get_db
from app.deps import get_current_user
from app.models import KycStatus, User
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

    provider = get_prembly_provider()

    try:
        if body.identity_type == "bvn":
            result = provider.verify_bvn(body.identity_number)
        else:
            result = provider.verify_nin(body.identity_number)

    except PremblyServiceError as exc:
        raise HTTPException(
            status_code=503,
            detail=(
                "The identity verification service needs attention. "
                "Please contact support."
            ),
        ) from exc

    except ProviderUncertain as exc:
        raise HTTPException(
            status_code=503,
            detail=(
                "The verification outcome is currently unknown. "
                "Please wait before trying again."
            ),
        ) from exc

    except ProviderError as exc:
        raise HTTPException(
            status_code=422,
            detail="The identity could not be verified.",
        ) from exc

    if not isinstance(result, dict) or result.get("verified") is not True:
        raise HTTPException(
            status_code=502,
            detail="The verification provider returned an invalid result.",
        )

    # A successful identity-number lookup does not independently prove
    # account ownership. Manual review is required before approval.
    user.kyc_status = KycStatus.PENDING_REVIEW.value

    log_action(
        db,
        action="kyc.verification_submitted",
        actor_id=user.id,
        entity_type="user",
        entity_id=user.id,
        request=request,
        meta={
            "identity_type": body.identity_type,
            "provider": "prembly",
            "provider_reference": result.get("reference"),
        },
    )

    db.commit()

    return {
        "message": "Identity check successful. Your details are awaiting review.",
        "kyc_status": user.kyc_status,
        "provider_reference": result.get("reference"),
    }
