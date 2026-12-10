import hmac
from decimal import ROUND_HALF_UP, Decimal
from typing import Mapping

import httpx

from app.config import settings
from app.providers.base import (
    NormalizedEvent, ProviderError, ProviderUncertain, TransferResult, VirtualAccount,
)

VA_PREFIX = "va-"  # tx_ref of a user's virtual account is "va-<user_id>"


def kobo_to_major(kobo: int) -> float:
    """Flutterwave takes amounts in naira. Conversion happens only at this boundary."""
    return float(Decimal(kobo) / 100)


def major_to_kobo(amount) -> int:
    return int((Decimal(str(amount)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


class FlutterwaveProvider:
    def __init__(self, client: httpx.Client | None = None):
        self.client = client or httpx.Client(
            base_url=settings.flutterwave_base_url,
            timeout=15,
            headers={"Authorization": f"Bearer {settings.flutterwave_secret_key}"},
        )

    def _call(self, method: str, path: str, **kwargs) -> dict:
        try:
            response = self.client.request(method, path, **kwargs)
        except httpx.TimeoutException as exc:
            raise ProviderUncertain("Provider timed out") from exc
        except httpx.HTTPError as exc:
            raise ProviderUncertain("Provider unreachable") from exc
        try:
            body = response.json()
        except ValueError:
            raise ProviderUncertain(f"Unreadable provider response (HTTP {response.status_code})")
        if response.status_code >= 500:
            raise ProviderUncertain(f"Provider error (HTTP {response.status_code})")
        if body.get("status") != "success":
            raise ProviderError(body.get("message") or "Provider refused the request")
        return body.get("data")

    def list_banks(self) -> list[dict]:
        data = self._call("GET", "/banks/NG")
        return [{"code": b["code"], "name": b["name"]} for b in data]

    def resolve_account(self, bank_code: str, account_number: str) -> str:
        data = self._call(
            "POST", "/accounts/resolve",
            json={"account_number": account_number, "account_bank": bank_code},
        )
        return data["account_name"]

    def create_virtual_account(
        self, *, user_id: str, email: str, first_name: str, last_name: str, bvn: str
    ) -> VirtualAccount:
        data = self._call(
            "POST", "/virtual-account-numbers",
            json={
                "email": email, "is_permanent": True, "bvn": bvn,
                "tx_ref": f"{VA_PREFIX}{user_id}", "firstname": first_name,
                "lastname": last_name, "narration": f"{first_name} {last_name} PaySplit",
            },
        )
        if not isinstance(data, dict) or not data.get("account_number") or not data.get("bank_name"):
            raise ProviderUncertain("Unexpected virtual account response")
        return VirtualAccount(
            account_number=data["account_number"],
            bank_name=data["bank_name"],
            account_name=f"{first_name} {last_name}",
            provider_reference=data.get("flw_ref") or data.get("order_ref") or "",
        )

    def transfer(
        self, *, reference: str, bank_code: str, account_number: str,
        amount_kobo: int, narration: str,
    ) -> TransferResult:
        """`reference` is our idempotency key: the provider rejects a reused reference,
        so a retry can never pay the same beneficiary twice."""
        try:
            data = self._call(
                "POST", "/transfers",
                json={
                    "account_bank": bank_code, "account_number": account_number,
                    "amount": kobo_to_major(amount_kobo), "narration": narration[:100],
                    "currency": "NGN", "reference": reference,
                },
            )
        except ProviderUncertain:
            raise
        except ProviderError as exc:
            return TransferResult(status="failed", provider_reference=None, error=str(exc))
        status = {"SUCCESSFUL": "success", "FAILED": "failed"}.get(
            str(data.get("status", "")).upper(), "pending"
        )
        return TransferResult(status=status, provider_reference=str(data.get("id", "")) or None)

    def get_transfer_status(
        self, *, reference: str, provider_id: str | None = None
    ) -> TransferResult | None:
        """Look a transfer up by Flutterwave id when we have it, otherwise by our reference."""
        if provider_id and str(provider_id).isdigit():
            record = self._call("GET", f"/transfers/{provider_id}")
            if not isinstance(record, dict):
                raise ProviderUncertain("Unreadable transfer record")
            if record.get("reference") and record["reference"] != reference:
                raise ProviderError("Provider record does not match this transfer")
        else:
            records = self._call("GET", "/transfers", params={"reference": reference})
            matches = [
                r for r in (records or [])
                if isinstance(r, dict) and r.get("reference") == reference
            ]
            if not matches:
                return None
            record = matches[0]

        status = {"SUCCESSFUL": "success", "FAILED": "failed"}.get(
            str(record.get("status", "")).upper(), "pending"
        )
        error = record.get("complete_message") if status == "failed" else None
        return TransferResult(
            status=status,
            provider_reference=str(record.get("id", "")) or None,
            error=error,
        )

    def verify_webhook(self, headers: Mapping[str, str], body: bytes) -> bool:
        expected = settings.flutterwave_webhook_hash
        received = headers.get("verif-hash", "")
        return bool(expected) and hmac.compare_digest(received, expected)

    def parse_event(self, payload: dict) -> NormalizedEvent:
        event = payload.get("event") or payload.get("event.type") or ""
        data = payload.get("data") or {}

        if event == "charge.completed" and str(data.get("status", "")).lower() == "successful":
            tx_ref = str(data.get("tx_ref", ""))
            if tx_ref.startswith(VA_PREFIX):
                return NormalizedEvent(
                    kind="salary_payin",
                    reference=f"flw-{data['id']}",
                    amount_kobo=major_to_kobo(data["amount"]),
                    status="success",
                    user_id=tx_ref[len(VA_PREFIX):],
                )
        if event == "transfer.completed" and data.get("reference"):
            status = "success" if str(data.get("status", "")).upper() == "SUCCESSFUL" else "failed"
            return NormalizedEvent(
                kind="transfer_update",
                reference=f"flw-transfer-{data.get('id', data['reference'])}",
                amount_kobo=major_to_kobo(data.get("amount", 0)),
                status=status,
                transfer_key=str(data["reference"]),
            )
        return NormalizedEvent(kind="ignored", reference="")