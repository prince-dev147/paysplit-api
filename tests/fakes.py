from app.providers.base import ProviderUncertain, TransferResult
from app.providers.flutterwave import FlutterwaveProvider


class FakeProvider(FlutterwaveProvider):
    """Real webhook verification and parsing; only the outgoing transfer is scripted."""

    def __init__(self, status: str = "pending", uncertain: bool = False):
        super().__init__()
        self.status = status
        self.uncertain = uncertain
        self.calls: list[dict] = []

    def transfer(self, **kwargs):
        self.calls.append(kwargs)
        if self.uncertain:
            raise ProviderUncertain("timeout")
        if self.status == "failed":
            return TransferResult("failed", None, "Declined by bank")
        return TransferResult(self.status, "fake-ref")