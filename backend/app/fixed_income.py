"""Database-backed fixed-income feeds. User reads never contact the provider."""

import logging
from datetime import date, datetime, timedelta, timezone

from pydantic import BaseModel, Field, FiniteFloat, HttpUrl, ValidationError, field_validator
from sqlalchemy import text

from .analysis import parse_timestamp
from .ngx_client import NgxFetchError, _get_session, _ngxpulse_headers
from .services import cache_api_payload, get_cached_dict_payload
from .settings import get_settings

logger = logging.getLogger(__name__)
REFRESH_SECONDS = 1800


class Bond(BaseModel):
    ticker: str = Field(min_length=1)
    name: str = Field(min_length=1)
    issuer: str = ""
    issuer_type: str = "unknown"
    bond_type: str = "unknown"
    currency: str
    coupon_rate: FiniteFloat | None = None
    maturity_date: date | None = None
    listing_exchange: str | None = None
    source_url: HttpUrl | None = None
    latest_quote_date: date | None = None
    clean_price: FiniteFloat | None = None
    change_pct: FiniteFloat | None = None
    yield_to_maturity: FiniteFloat | None = None


class Auction(BaseModel):
    country: str
    instrument_type: str
    tenor_days: int = Field(gt=0)
    tenor_label: str
    auction_date: date
    settlement_date: date | None = None
    maturity_date: date | None = None
    stop_rate: FiniteFloat | None = None
    average_yield: FiniteFloat | None = None
    high_rate: FiniteFloat | None = None
    low_rate: FiniteFloat | None = None
    subscription_rate: FiniteFloat | None = None
    currency: str
    # Amount units are not specified by this feed; do not present them as naira.

    @field_validator("instrument_type")
    @classmethod
    def normalized_type(cls, value):
        return value.strip().lower()


FEEDS = {"bonds": ("bonds", Bond), "auctions": ("bonds/auctions", Auction)}


def fetch_fixed_income(kind):
    path, model = FEEDS[kind]
    try:
        response = _get_session().get(
            f"https://koboterminal.com/api/ngxdata/{path}",
            headers=_ngxpulse_headers(), timeout=20, allow_redirects=False,
        )
        if response.status_code != 200:
            raise NgxFetchError(f"Fixed-income {kind} returned HTTP {response.status_code}.")
        payload = response.json()
        if (not isinstance(payload, dict) or payload.get("success") is not True
                or not isinstance(payload.get("data"), list)):
            raise ValueError("Invalid feed envelope")
        updated = parse_timestamp(payload.get("updated_at"))
        if updated is None or updated > datetime.now(timezone.utc) + timedelta(minutes=5):
            raise ValueError("Invalid publication time")
        rows = [model.model_validate(row).model_dump(mode="json") for row in payload["data"]]
        return {"data": rows, "updated_at": updated.isoformat(),
                "source": "NGX" if kind == "bonds" else "CBN"}
    except (ValueError, ValidationError) as exc:
        raise NgxFetchError(f"Fixed-income {kind} returned invalid data.") from exc
    except Exception as exc:
        # Do not log request headers, API keys, or upstream response bodies.
        if isinstance(exc, NgxFetchError):
            raise
        raise NgxFetchError(f"Fixed-income {kind} request failed.") from None


def refresh_fixed_income(db):
    if not get_settings().ngxpulse_enabled:
        return
    for kind in FEEDS:
        try:
            # Prevent concurrent replicas from spending quota on the same refresh.
            if db.bind.dialect.name == "postgresql":
                if not db.scalar(text("SELECT pg_try_advisory_xact_lock(hashtext(:key))"),
                                 {"key": f"fixed_income:{kind}"}):
                    db.rollback()
                    continue
            now = datetime.now(timezone.utc)
            key = f"fixed_income:{kind}"
            attempt = get_cached_dict_payload(db, f"{key}:attempt") or {}
            attempted_at = parse_timestamp(attempt.get("at"))
            if attempted_at and now - attempted_at < timedelta(seconds=REFRESH_SECONDS):
                db.rollback()
                continue
            try:
                snapshot = fetch_fixed_income(kind)
                existing = get_cached_dict_payload(db, key) or {}
                previous = parse_timestamp(existing.get("updated_at"))
                if previous is None or parse_timestamp(snapshot["updated_at"]) >= previous:
                    snapshot["fetched_at"] = now.isoformat()
                    cache_api_payload(db, cache_key=key, payload=snapshot, source=snapshot["source"])
            except NgxFetchError:
                logger.warning("Fixed-income %s refresh failed; retaining saved data", kind)
            cache_api_payload(db, cache_key=f"{key}:attempt", payload={"at": now.isoformat()})
            db.commit()
        except Exception:
            db.rollback()
            logger.exception("Fixed-income %s cache update failed", kind)


def fixed_income_snapshot(db, now=None):
    now = now or datetime.now(timezone.utc)
    result = {}
    for kind in FEEDS:
        snapshot = get_cached_dict_payload(db, f"fixed_income:{kind}")
        if snapshot is None:
            result[kind] = {"status": "unavailable", "data": [], "updated_at": None,
                            "fetched_at": None, "source": "NGX" if kind == "bonds" else "CBN"}
            continue
        updated = parse_timestamp(snapshot.get("updated_at"))
        fetched = parse_timestamp(snapshot.get("fetched_at"))
        fresh = all(t and timedelta(0) <= now - t <= timedelta(seconds=REFRESH_SECONDS)
                    for t in (updated, fetched))
        result[kind] = {**snapshot, "status": "current" if fresh else "stale"}
    return result
