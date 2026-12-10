
"""Prembly identity and passive liveness verification provider."""

import base64
import binascii
import re

import httpx

from app.config import settings
from app.providers.base import ProviderError, ProviderUncertain


class PremblyServiceError(ProviderError):
    """Raised when Prembly configuration or service is unavailable."""


class PremblyProvider:
    """Handles identity and passive liveness verification through Prembly."""

    def __init__(self):
        self.base_url = settings.prembly_base_url.rstrip("/")
        self.secret_key = settings.prembly_secret_key

    def _headers(self):
        return {
            "X-API-Key": self.secret_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def _post(self, endpoint: str, payload: dict) -> dict:
        """Send a request to Prembly with consistent error handling."""

        if not self.secret_key:
            raise PremblyServiceError(
                "Prembly API credentials are not configured."
            )

        try:
            response = httpx.post(
                f"{self.base_url}{endpoint}",
                headers=self._headers(),
                json=payload,
                timeout=30.0,
            )

        except (httpx.TimeoutException, httpx.NetworkError) as exc:
            raise ProviderUncertain(
                "Prembly verification outcome is unknown."
            ) from exc

        if response.status_code == 429 or response.status_code >= 500:
            raise ProviderUncertain(
                "Prembly is temporarily unavailable."
            )

        try:
            result = response.json()
        except ValueError as exc:
            raise ProviderUncertain(
                "Prembly returned an invalid response."
            ) from exc

        if not response.is_success:
            raise ProviderError(
                "Prembly could not process the verification request."
            )

        if not isinstance(result, dict):
            raise ProviderUncertain(
                "Prembly returned an invalid response structure."
            )

        return result

    def _verify_identity(
        self,
        endpoint: str,
        identity_number: str,
    ) -> dict:
        """Perform BVN or NIN verification."""

        if (
            not isinstance(identity_number, str)
            or not re.fullmatch(r"\d{11}", identity_number)
        ):
            raise ProviderError(
                "The identity number must contain exactly 11 digits."
            )

        result = self._post(
            endpoint,
            {"number": identity_number},
        )

        response_code = str(result.get("response_code", ""))

        if response_code in ("02", "99"):
            raise ProviderUncertain(
                "Prembly could not determine the verification outcome."
            )

        if response_code and response_code != "00":
            raise ProviderError(
                "The identity could not be verified."
            )

        if result.get("status") is False:
            raise ProviderError(
                "The identity could not be verified."
            )

        verification = (
            result.get("verification")
            or (result.get("data") or {}).get("verification")
            or {}
        )

        if not isinstance(verification, dict):
            raise ProviderUncertain(
                "Prembly returned an invalid identity result."
            )

        verification_status = str(
            verification.get("status", "")
        ).upper()

        if verification_status != "VERIFIED":
            raise ProviderError(
                "The identity could not be verified."
            )

        reference = verification.get("reference")

        return {
            "verified": True,
            "provider": "prembly",
            "reference": (
                str(reference)[:128]
                if reference is not None
                else None
            ),
            "verification_status": verification_status,
        }

    def verify_bvn(self, bvn: str) -> dict:
        """Verify a Nigerian Bank Verification Number."""

        return self._verify_identity(
            "/api/v1/verification/api/bvn/",
            bvn,
        )

    def verify_nin(self, nin: str) -> dict:
        """Verify a Nigerian National Identification Number."""

        return self._verify_identity(
            "/api/v1/verification/api/nin_level_2/",
            nin,
        )

    def verify_liveness(self, image: str) -> dict:
        """Perform passive liveness verification."""

        if not isinstance(image, str) or not image.strip():
            raise ProviderError("A valid image is required.")

        image = image.strip()

        match = re.fullmatch(
            r"data:image/(jpeg|png);base64,([A-Za-z0-9+/]+={0,2})",
            image,
        )

        if not match:
            raise ProviderError(
                "A JPEG or PNG Base64 data URI is required."
            )

        try:
            image_bytes = base64.b64decode(
                match.group(2),
                validate=True,
            )
        except (binascii.Error, ValueError) as exc:
            raise ProviderError(
                "The image contains invalid Base64 data."
            ) from exc

        if not image_bytes or len(image_bytes) > 1_000_000:
            raise ProviderError(
                "The image must not exceed 1 MB."
            )

        is_jpeg = image_bytes.startswith(b"\xff\xd8\xff")
        is_png = image_bytes.startswith(b"\x89PNG\r\n\x1a\n")

        if not (is_jpeg or is_png):
            raise ProviderError(
                "The submitted data is not a valid JPEG or PNG image."
            )

        result = self._post(
            "/api/v1/verification/api/liveliness_check/",
            {"image": image},
        )

        if result.get("status") is not True:
            raise ProviderError(
                "Prembly could not verify the submitted image."
            )

        if str(result.get("response_code", "")) != "00":
            raise ProviderError(
                "Prembly liveness verification was unsuccessful."
            )

        verification = result.get("verification")

        if (
            not isinstance(verification, dict)
            or str(verification.get("status", "")).upper() != "VERIFIED"
        ):
            raise ProviderError(
                "Prembly did not confirm the liveness check."
            )

        data = result.get("data")

        if not isinstance(data, dict):
            raise ProviderUncertain(
                "Prembly returned an incomplete liveness result."
            )

        confidence = data.get("confidence_in_percentage")

        try:
            confidence = float(confidence)
        except (TypeError, ValueError) as exc:
            raise ProviderUncertain(
                "Prembly returned an invalid confidence score."
            ) from exc

        if not 0 <= confidence <= 100:
            raise ProviderUncertain(
                "Prembly returned an out-of-range confidence score."
            )

        reference = verification.get("reference")

        return {
            "provider": "prembly",
            "confidence": confidence,
            "reference": (
                str(reference)[:128]
                if reference is not None
                else None
            ),
        }


def get_prembly_provider() -> PremblyProvider:
    """Return the configured Prembly provider."""

    return PremblyProvider()
