from functools import lru_cache

from app.providers.base import PaymentProvider


@lru_cache(maxsize=1)
def get_provider() -> PaymentProvider:
    from app.providers.flutterwave import FlutterwaveProvider

    return FlutterwaveProvider()