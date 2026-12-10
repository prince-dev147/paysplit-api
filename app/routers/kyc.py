
"""Identity verification endpoints for PaySplit."""

import re
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.audit import log_action
from app.db import get_db
from app.deps import get_current_user
from app.models import KycStatus, User
from app.providers.base import ProviderError, ProviderUncertain
from app.providers.prembly import get_prembly_provider

router = APIRouter(prefix="/kyc", tags=["KYC"])


class KycVerificationIn(BaseModel):
    identity_type: Literal["bvn", "nin"]
    identity_number: str = Field(min_length=11, max_length=11)

    def validate_identity_number(self):
        if not re.fullmatch(r"\d{11}", self.identity_number):
            raise ValueError("Identity number must contain exactly 11 digits")


@router.post("/verify")
def verify_identity(
    request: Request,
    body: KycVerificationIn,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Verify an identity number without storing it."""

    if not user.email_verified:
        raise HTTPException(403, "Verify your email before starting KYC")

    if user.country != "NG":
        raise HTTPException(400, "This verification service currently supports Nigeria only")

    if user.kyc_status == KycStatus.APPROVED.value:
        raise HTTPException(409, "Your identity is already verified")

    if user.kyc_status == KycStatus.PENDING_REVIEW.value:
        raise HTTPException(409, "Your verification is awaiting review")

    if not re.fullmatch(r"\d{11}", body.identity_number):
        raise HTTPException(422, "Identity number must contain exactly 11 digits")

    provider = get_prembly_provider()

    try:
        if body.identity_type == "bvn":
            result = provider.verify_bvn(body.identity_number)
        else:
            result = provider.verify_nin(body.identity_number)

    except ProviderUncertain:
        raise HTTPException(
            503,
            "The verification service is temporarily unavailable. Please try again later.",
        )
    except ProviderError:
        raise HTTPException(
            422,
            "The identity verification could not be completed. Check the details or contact support.",
        )

    if result.get("verified") is not True:
        raise HTTPException(422, "Identity verification was not successful")

    # A successful number lookup is not enough to approve account ownership.
    # Keep the account pending until the identity details are reviewed.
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
