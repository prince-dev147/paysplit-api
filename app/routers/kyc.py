"""Identity and liveness verification endpoints for PaySplit."""

import base64
import binascii
import re

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.audit import log_action
from app.db import get_db
from app.deps import get_current_user
from app.limiter import limiter
from app.models import KycStatus, KycVerification, User
from app.providers.base import ProviderError, ProviderUncertain
from app.providers.prembly import (
    PremblyServiceError,
    get_prembly_provider,
)

router = APIRouter(prefix="/kyc", tags=["KYC"])

# Provisional thresholds based on Prembly's guidance.
# Calibrate these against real capture conditions before production.
LIVENESS_PASS_THRESHOLD = 90.0
LIVENESS_REVIEW_THRESHOLD = 70.0

MAX_IMAGE_BYTES = 1_000_000


class KycVerificationIn(BaseModel):
    identity_type: str = Field(pattern=r"^(bvn|nin)$")
    identity_number: str = Field(
        min_length=11,
        max_length=11,
        pattern=r"^\d{11}$",
    )


class KycLivenessIn(BaseModel):
    verification_id: str = Field(
        min_length=32,
        max_length=32,
        pattern=r"^[0-9a-fA-F]{32}$",
    )
    image: str = Field(
        min_length=50,
        max_length=1_400_000,
    )


def validate_image(image: str) -> None:
    """Validate a JPEG or PNG Base64 data URI."""

    match = re.fullmatch(
        r"data:image/(jpeg|png);base64,([A-Za-z0-9+/]+={0,2})",
        image,
    )

    if not match:
        raise HTTPException(
            status_code=422,
            detail="A valid JPEG or PNG Base64 data URI is required.",
        )

    try:
        image_bytes = base64.b64decode(
            match.group(2),
            validate=True,
        )
    except (binascii.Error, ValueError) as exc:
        raise HTTPException(
            status_code=422,
            detail="The image contains invalid Base64 data.",
        ) from exc

    if not image_bytes or len(image_bytes) > MAX_IMAGE_BYTES:
        raise HTTPException(
            status_code=413,
            detail="The image must not exceed 1 MB.",
        )

    is_jpeg = image_bytes.startswith(b"\xff\xd8\xff")
    is_png = image_bytes.startswith(
        b"\x89PNG\r\n\x1a\n"
    )

    if not (is_jpeg or is_png):
        raise HTTPException(
            status_code=422,
            detail="The submitted data is not a valid JPEG or PNG image.",
        )


def record_verification(
    db: Session,
    request: Request,
    user: User,
    identity_type: str,
    identity_status: str,
    provider_reference: str | None = None,
):
    """Create a verification attempt without storing identity numbers."""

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
@limiter.limit("5/minute")
def verify_identity(
    request: Request,
    body: KycVerificationIn,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Verify a Nigerian identity number without storing it."""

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

    # IN_PROGRESS is allowed here on purpose: the user may have abandoned
    # liveness or hit a provider timeout. Re-checking identity is a read-only
    # lookup, so a fresh attempt is safe and avoids a stuck account.

    provider = get_prembly_provider()

    try:
        if body.identity_type == "bvn":
            result = provider.verify_bvn(body.identity_number)
        else:
            result = provider.verify_nin(body.identity_number)

    except PremblyServiceError as exc:
        record_verification(
            db, request, user, body.identity_type, "error"
        )
        raise HTTPException(
            status_code=503,
            detail="The identity verification service needs attention.",
        ) from exc

    except ProviderUncertain as exc:
        # Status is left unchanged so the user can simply try again.
        record_verification(
            db, request, user, body.identity_type, "unknown"
        )

        raise HTTPException(
            status_code=503,
            detail=(
                "The verification outcome is unknown. "
                "Please try again in a few minutes."
            ),
        ) from exc

    except ProviderError as exc:
        user.kyc_status = KycStatus.ACTION_REQUIRED.value

        record_verification(
            db, request, user, body.identity_type, "failed"
        )

        raise HTTPException(
            status_code=422,
            detail="The identity could not be verified.",
        ) from exc

    if not isinstance(result, dict) or result.get("verified") is not True:
        record_verification(
            db, request, user, body.identity_type, "unknown"
        )

        raise HTTPException(
            status_code=502,
            detail="The verification provider returned an invalid result.",
        )

    reference = result.get("reference")

    if reference is not None:
        reference = str(reference)[:128]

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
        "message": "Identity verification successful. Continue with liveness verification.",
        "kyc_status": user.kyc_status,
        "verification_id": verification.id,
        "identity_status": verification.identity_status,
        "liveness_status": verification.liveness_status,
    }


@router.post("/liveness")
@limiter.limit("5/minute")
def verify_liveness(
    request: Request,
    body: KycLivenessIn,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Perform passive liveness verification for an identity attempt."""

    if not user.email_verified:
        raise HTTPException(
            status_code=403,
            detail="Verify your email before continuing KYC.",
        )

    if user.kyc_status != KycStatus.IN_PROGRESS.value:
        raise HTTPException(
            status_code=409,
            detail="Your account is not awaiting liveness verification.",
        )

    verification = (
        db.query(KycVerification)
        .filter(
            KycVerification.id == body.verification_id,
            KycVerification.user_id == user.id,
        )
        .first()
    )

    if verification is None:
        raise HTTPException(
            status_code=404,
            detail="KYC verification record not found.",
        )

    if verification.identity_status != "verified":
        raise HTTPException(
            status_code=409,
            detail="Identity verification must succeed first.",
        )

    if verification.liveness_status != "not_started":
        raise HTTPException(
            status_code=409,
            detail="Liveness verification has already been attempted.",
        )

    validate_image(body.image)

    provider = get_prembly_provider()

    try:
        result = provider.verify_liveness(body.image)

    except ProviderUncertain as exc:
        verification.liveness_status = "unknown"
        verification.review_status = "pending"
        user.kyc_status = KycStatus.PENDING_REVIEW.value

        log_action(
            db,
            action="kyc.liveness_outcome_unknown",
            actor_id=user.id,
            entity_type="user",
            entity_id=user.id,
            request=request,
            meta={
                "verification_id": verification.id,
                "provider": "prembly",
            },
        )

        db.commit()

        raise HTTPException(
            status_code=503,
            detail=(
                "The liveness outcome is unknown. "
                "The verification has been held for review."
            ),
        ) from exc

    except PremblyServiceError as exc:
        verification.liveness_status = "error"
        user.kyc_status = KycStatus.ACTION_REQUIRED.value
        db.commit()

        raise HTTPException(
            status_code=503,
            detail="The liveness service needs attention.",
        ) from exc

    except ProviderError as exc:
        verification.liveness_status = "failed"
        verification.review_status = "not_ready"
        user.kyc_status = KycStatus.ACTION_REQUIRED.value

        log_action(
            db,
            action="kyc.liveness_failed",
            actor_id=user.id,
            entity_type="user",
            entity_id=user.id,
            request=request,
            meta={
                "verification_id": verification.id,
                "provider": "prembly",
            },
        )

        db.commit()

        raise HTTPException(
            status_code=422,
            detail="Liveness verification was unsuccessful.",
        ) from exc

    if not isinstance(result, dict):
        raise HTTPException(
            status_code=502,
            detail="The liveness provider returned an invalid result.",
        )

    confidence = result.get("confidence")

    if (
        isinstance(confidence, bool)
        or not isinstance(confidence, (int, float))
        or not 0 <= confidence <= 100
    ):
        raise HTTPException(
            status_code=502,
            detail="The provider returned an invalid confidence score.",
        )

    reference = result.get("reference")

    if reference is not None:
        reference = str(reference)[:128]

    if confidence >= LIVENESS_PASS_THRESHOLD:
        liveness_status = "passed"
        decision = "ready_for_review"
    elif confidence >= LIVENESS_REVIEW_THRESHOLD:
        liveness_status = "manual_review"
        decision = "manual_review"
    else:
        liveness_status = "failed"
        decision = "action_required"

    verification.liveness_status = liveness_status
    verification.liveness_provider_reference = reference

    if decision in ("ready_for_review", "manual_review"):
        verification.review_status = "pending"
        user.kyc_status = KycStatus.PENDING_REVIEW.value
    else:
        verification.review_status = "not_ready"
        user.kyc_status = KycStatus.ACTION_REQUIRED.value

    log_action(
        db,
        action="kyc.liveness_completed",
        actor_id=user.id,
        entity_type="user",
        entity_id=user.id,
        request=request,
        meta={
            "verification_id": verification.id,
            "provider": "prembly",
            "provider_reference": reference,
            "confidence_in_percentage": float(confidence),
            "liveness_status": liveness_status,
            "decision": decision,
        },
    )

    db.commit()

    return {
        "message": "Liveness verification processed.",
        "kyc_status": user.kyc_status,
        "liveness_status": verification.liveness_status,
        "confidence_in_percentage": float(confidence),
        "verification_id": verification.id,
        "review_status": verification.review_status,
    }