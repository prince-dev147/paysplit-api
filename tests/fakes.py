from app.providers.base import ProviderUncertain, TransferResult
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
