
"""Prembly identity-verification adapter.

This module communicates with Prembly from the backend.
It does not store identity numbers or log them.
"""

import re

import httpx

from app.config import settings
from app.providers.base import ProviderError, ProviderUncertain


class PremblyProvider:
    def __init__(self):
        self.base_url = settings.prembly_base_url.rstrip("/")
        self.secret_key = settings.prembly_secret_key

    def _verify(self, endpoint: str, id_number: str) -> dict:
        if not self.secret_key:
            raise ProviderError("Prembly secret key is not configured")

        if not re.fullmatch(r"\d{11}", id_number):
            raise ProviderError("Identity number must contain exactly 11 digits")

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
        except (httpx.TimeoutException, httpx.NetworkError) as exc:
            raise ProviderUncertain(
                "Prembly could not be reached. Verification outcome is unknown."
            ) from exc

        if response.status_code in (429, 500, 502, 503, 504):
            raise ProviderUncertain(
                f"Prembly temporarily returned HTTP {response.status_code}"
            )

        try:
            result = response.json()
        except ValueError as exc:
            raise ProviderUncertain(
                "Prembly returned an unreadable response."
            ) from exc

        if not response.is_success:
            message = result.get("message", "Prembly rejected the request")
            raise ProviderError(message)

        response_code = str(result.get("response_code", ""))

        if response_code in ("02", "99"):
            raise ProviderUncertain(
                result.get("message", "Prembly could not complete verification")
            )

        if response_code != "00":
            raise ProviderError(
                result.get("message", "Identity verification was not successful")
            )

        verification = result.get("verification") or {}
        verification_status = verification.get("status")

        if verification_status != "VERIFIED":
            raise ProviderError("Prembly did not confirm this identity as verified")

        return {
            "verified": True,
            "provider": "prembly",
            "reference": verification.get("reference"),
            "verification_status": verification_status,
            "message": result.get("message", "Verification successful"),
        }

    def verify_bvn(self, bvn: str) -> dict:
        """Verify an 11-digit BVN using Prembly."""
        return self._verify(
            "/api/v1/verification/api/bvn/",
            bvn,
        )

    def verify_nin(self, nin: str) -> dict:
        """Verify an 11-digit NIN using Prembly NIN Level 2."""
        return self._verify(
            "/api/v1/verification/api/nin_level_2/",
            nin,
        )


def get_prembly_provider() -> PremblyProvider:
    return PremblyProvider()
