import math

STANDARD_DAILY_LIMIT_PERCENT = 10.0
DAILY_ROUNDING_TOLERANCE = 0.005


def daily_price_change(current_price, previous_close) -> tuple[float, float] | None:
    """Return (naira change, percent change) against a usable previous close."""
    if isinstance(current_price, bool) or isinstance(previous_close, bool):
        return None
    try:
        current = float(current_price)
        previous = float(previous_close)
    except (TypeError, ValueError, OverflowError):
        return None
    if not all(math.isfinite(price) and price > 0 for price in (current, previous)):
        return None
    change = current - previous
    percent = change / previous * 100
    if not math.isfinite(percent):
        return None
    return change, percent


def standard_daily_price_change(current_price, previous_close) -> tuple[float, float] | None:
    """Exclude unverified exceptional moves from ordinary daily screens/alerts."""
    result = daily_price_change(current_price, previous_close)
    if result is None or abs(result[1]) > STANDARD_DAILY_LIMIT_PERCENT + DAILY_ROUNDING_TOLERANCE:
        return None
    return result
