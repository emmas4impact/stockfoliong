import math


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
