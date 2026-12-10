"""Provider-agnostic payment port. The engine and ledger never import a vendor SDK."""

from dataclasses import dataclass
from typing import Mapping, Protocol


class ProviderError(Exception):
    """The provider definitively refused the request."""


class ProviderUncertain(ProviderError):
    """Outcome unknown (timeout, network). Reconcile before retrying; never assume failure."""


@dataclass(frozen=True)
class VirtualAccount:
    account_number: str
    bank_name: str
    account_name: str
    provider_reference: str


@dataclass(frozen=True)
class TransferResult:
    status: str  # pending | success | failed
    provider_reference: str | None
    error: str | None = None


@dataclass(frozen=True)
class NormalizedEvent:
    kind: str  # salary_payin | transfer_update | ignored
    reference: str  # unique per provider event/payment (idempotency key)
    amount_kobo: int = 0
    status: str = ""
    user_id: str | None = None  # for salary_payin
    transfer_key: str | None = None  # for transfer_update (our idempotency key)


class PaymentProvider(Protocol):
    def list_banks(self) -> list[dict]: ...

    def resolve_account(self, bank_code: str, account_number: str) -> str: ...

    def create_virtual_account(
        self, *, user_id: str, email: str, first_name: str, last_name: str, bvn: str
    ) -> VirtualAccount: ...

    def transfer(
        self, *, reference: str, bank_code: str, account_number: str,
        amount_kobo: int, narration: str,
    ) -> TransferResult: ...

    def get_transfer_status(
        self, *, reference: str, provider_id: str | None = None
    ) -> TransferResult | None:
        """Ask the provider what happened to a transfer.

        Returns None when the provider has no record of the reference. Raises
        ProviderUncertain when the lookup itself could not be completed.
        """
        ...

    def verify_webhook(self, headers: Mapping[str, str], body: bytes) -> bool: ...

    def parse_event(self, payload: dict) -> NormalizedEvent: ...