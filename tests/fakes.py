from app.providers.base import ProviderError, ProviderUncertain, TransferResult, VirtualAccount
from app.providers.flutterwave import FlutterwaveProvider


class FakeProvider(FlutterwaveProvider):
    """Real webhook verification and parsing; only the outgoing calls are scripted."""

    def __init__(self, status: str = "pending", uncertain: bool = False):
        super().__init__()
        self.status = status
        self.uncertain = uncertain
        self.calls: list[dict] = []
        # Reconciliation lookups: our transfer reference -> TransferResult (or None = no record)
        self.lookup_results: dict[str, TransferResult | None] = {}
        self.lookup_uncertain = False
        self.lookups: list[tuple] = []
        # Virtual account creation
        self.va_error: str | None = None  # "uncertain" | "refused"
        self.va_calls: list[dict] = []

    def list_banks(self):
        return [
            {"code": "058", "name": "Test Bank"},
            {"code": "044", "name": "Access Bank"},
        ]

    def resolve_account(self, bank_code: str, account_number: str) -> str:
        if bank_code not in {"058", "044"}:
            raise ProviderError("Unknown bank")
        if account_number.endswith("0000"):
            raise ProviderError("Account not found")
        return "VERIFIED ACCOUNT NAME"

    def transfer(self, **kwargs):
        self.calls.append(kwargs)
        if self.uncertain:
            raise ProviderUncertain("timeout")
        if self.status == "failed":
            return TransferResult("failed", None, "Declined by bank")
        return TransferResult(self.status, "fake-ref")

    def get_transfer_status(self, *, reference, provider_id=None):
        self.lookups.append((reference, provider_id))
        if self.lookup_uncertain:
            raise ProviderUncertain("timeout")
        return self.lookup_results.get(reference)

    def create_virtual_account(self, **kwargs):
        self.va_calls.append(kwargs)
        if self.va_error == "uncertain":
            raise ProviderUncertain("timeout")
        if self.va_error == "refused":
            raise ProviderError("Provider refused")
        return VirtualAccount("0067100155", "Mock Bank", "Ada Obi", "MockFLWRef-1")
