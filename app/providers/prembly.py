
"""Prembly identity-verification adapter.

All identity verification requests are made server-side.
Identity numbers and identity-record data are never logged or persisted here.
"""

import re

import httpx

from app.config import settings
from app.providers.base import ProviderError, ProviderUncertain


class PremblyServiceError(ProviderError):
    """Prembly credentials, billing, or service configuration needs attention."""


class PremblyProvider:
    def __init__(self):
        self.base_url = settings.prembly_base_url.rstrip("/")
        self.secret_key = settings.prembly_secret_key

    def _verify(self, endpoint: str, id_number: str) -> dict:
        if not self.secret_key:
            raise PremblyServiceError(
                "Prembly secret key is not configured."
            )

        if not isinstance(id_number, str) or not re.fullmatch(r"\d{11}", id_number):
            raise ProviderError("Identity number must contain exactly 11 digits.")

        headers = {
            "X-API-Key": self.secret_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

        try:
            response = httpx.post(
                f"{self.base_url}{endpoint}",
                headers=headers,
                json={"number": id_number},
                timeout=15.0,
            )
        except httpx.HTTPError as exc:
            raise ProviderUncertain(
                "Prembly could not be reached. The outcome is unknown."
            ) from exc

        # These responses indicate a temporary or uncertain provider outcome.
        if response.status_code in {408, 425, 429, 500, 502, 503, 504}:
            raise ProviderUncertain(
                f"Prembly temporarily returned HTTP {response.status_code}."
            )

        # These responses indicate an integration, credential, or billing issue.
        if not response.is_success:
            raise PremblyServiceError(
                f"Prembly rejected the integration request with HTTP "
                f"{response.status_code}."
            )

        try:
            result = response.json()
        except ValueError as exc:
            raise ProviderUncertain(
                "Prembly returned an unreadable response."
            ) from exc

        if not isinstance(result, dict):
            raise ProviderUncertain(
                "Prembly returned an unexpected response format."
            )

        response_code = result.get("response_code")

        if response_code is None:
            raise ProviderUncertain(
                "Prembly response did not contain a response code."
            )

        response_code = str(response_code).strip()

        # Prembly's verification response codes.
        if response_code in {"02", "99"}:
            raise ProviderUncertain(
                "Prembly could not complete verification."
            )

        if response_code in {"03", "04", "05", "06", "08"}:
            raise PremblyServiceError(
                "Prembly requires service, billing, or request attention."
            )

        if response_code in {"01", "07"}:
            raise ProviderError(
                "The identity could not be verified."
            )

        if response_code != "00":
            raise ProviderUncertain(
                "Prembly returned an unrecognised response code."
            )

        # A successful verification response must also have status=True.
        if result.get("status") is not True:
            raise ProviderUncertain(
                "Prembly returned an inconsistent verification response."
            )

        verification = result.get("verification")

        if verification is not None and not isinstance(verification, dict):
            raise ProviderUncertain(
                "Prembly returned an invalid verification object."
            )

        verification = verification or {}
        verification_status = verification.get("status")

        # Some endpoint examples omit this object. If present, however,
        # its status must agree with the successful response code.
        if verification_status is not None:
            if verification_status != "VERIFIED":
                raise ProviderError(
                    "Prembly did not confirm this identity as verified."
                )

        # The documented verification endpoints return a data object.
        # We inspect its type but deliberately do not return or store it.
        if not isinstance(result.get("data"), dict):
            raise ProviderUncertain(
                "Prembly returned an incomplete verification response."
            )

        reference = verification.get("reference") or result.get("reference_id")

        if not isinstance(reference, str):
            reference = None

        return {
            "verified": True,
            "provider": "prembly",
            "reference": reference,
            "verification_status": "VERIFIED",
        }

    def verify_bvn(self, bvn: str) -> dict:
        """Verify an 11-digit BVN."""
        return self._verify(
            "/api/v1/verification/api/bvn/",
            bvn,
        )

    def verify_nin(self, nin: str) -> dict:
        """Verify an 11-digit NIN using NIN Level 2."""
        return self._verify(
            "/api/v1/verification/api/nin_level_2/",
            nin,
        )


def get_prembly_provider() -> PremblyProvider:
    return PremblyProvider()
