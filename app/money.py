"""All money is integer minor units (kobo). No floats anywhere."""

from decimal import Decimal, InvalidOperation

CURRENCY = "NGN"
BPS_DENOMINATOR = 10_000  # 100% = 10_000 basis points


def naira_to_kobo(value: str | int | Decimal) -> int:
    """Convert a naira amount like '1500.50' to 150050 kobo."""
    try:
        amount = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("Invalid amount") from exc
    kobo = amount * 100
    if kobo != kobo.to_integral_value():
        raise ValueError("Amount cannot have more than 2 decimal places")
    return int(kobo)


def kobo_to_naira_str(kobo: int) -> str:
    sign = "-" if kobo < 0 else ""
    kobo = abs(kobo)
    return f"{sign}{kobo // 100}.{kobo % 100:02d}"


def percent_of(amount_kobo: int, basis_points: int) -> int:
    """Percentage of an amount, rounded DOWN so allocations can never exceed funds."""
    if amount_kobo < 0 or not 0 < basis_points <= BPS_DENOMINATOR:
        raise ValueError("Invalid amount or percentage")
    return amount_kobo * basis_points // BPS_DENOMINATOR