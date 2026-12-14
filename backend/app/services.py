import json
import logging
from collections.abc import Sequence
from contextlib import contextmanager, suppress
from datetime import date, datetime, timedelta, timezone
from threading import Lock
from time import monotonic

from sqlalchemy import delete, func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from .models import ApiCache, MarketStatus, PortfolioAlertState, PortfolioHolding, Stock, StockPrice, SyncLog, User
from .ngx_client import (
    NgxFetchError,
    active_offers,
    fetch_offer_snapshot,
    discover_stock_ngx_id,
    clear_runtime_caches,
    fetch_all_stocks_from_ngx,
    fetch_all_stocks_from_ngx_cached,
    fetch_kobo_fundamentals,
    fetch_company_news_cached,
    fetch_disclosure_feed,
    fetch_dividend_history_cached,
    fetch_historical_prices_cached,
    fetch_market_snapshot_from_ngx,
    fetch_market_status_from_ngx,
    fetch_market_news_cached,
    fetch_market_snapshot_cached,
    legacy_seed_stocks,
)
from .settings import get_settings
from .schemas import HoldingUpsert
from .analysis import record_observation, archive_sync_analysis, data_freshness, parse_timestamp


logger = logging.getLogger("uvicorn.error.sync")
_stock_sync_lock = Lock()
STOCK_SYNC_LOCK_ID = 73686501
SYNC_BUSY_MESSAGE = "A stock sync is already running. Check sync status before trying again."


class StockSyncError(RuntimeError):
    pass


@contextmanager
def _sync_stage(name):
    started = monotonic()
    logger.info("Stock sync stage=%s started", name)
    try:
        yield
    except Exception as exc:
        # Provider exceptions can contain credentials in URLs; do not log their text.
        logger.error("Stock sync stage=%s failed duration=%.2fs error_type=%s",
                     name, monotonic() - started, type(exc).__name__)
        raise
    else:
        logger.info("Stock sync stage=%s completed duration=%.2fs", name, monotonic() - started)


def _bound_sync_database_waits(db):
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SET LOCAL lock_timeout = '5s'"))
        db.execute(text("SET LOCAL statement_timeout = '60s'"))


def upsert_stock(db: Session, stock_data: dict) -> Stock:
    stock = db.get(Stock, stock_data["symbol"])
    if stock is None:
        stock = Stock(symbol=stock_data["symbol"])
        db.add(stock)

    # A new quote must not inherit yesterday's (possibly corrupted) comparison
    # prices or returns. Keep the existing carry-forward policy for metadata.
    quote_fields = {"previous_close", "open_price", "high_price", "low_price",
                    "change", "percent_change", "margin"}
    fresh_quote = stock_data.get("source") in {"ngx_doclib", "ngxpulse"} and stock_data.get("last_price") is not None
    for field, value in stock_data.items():
        if hasattr(stock, field) and (value is not None or (fresh_quote and field in quote_fields)):
            setattr(stock, field, value)
    db.flush()
    return stock


STALE_DATA_MESSAGE = "Issue with NGX server. Current data might not be up to date."
REFERENCE_CACHE_SYNC_SOURCE = "reference_cache_sync"
REFERENCE_CACHE_REFRESH_INTERVAL = timedelta(hours=24)
MARKET_SNAPSHOT_CACHE_KEY = "market_snapshot"
OFFERS_CACHE_KEY = "market_offers"


def market_news_cache_key(limit: int = 6) -> str:
    return f"market_news:{limit}"


def company_news_cache_key(symbol: str, limit: int = 6) -> str:
    return f"company_news:{symbol.strip().upper()}:{limit}"


def dividend_cache_key(symbol: str, limit: int = 10) -> str:
    return f"dividends:{symbol.strip().upper()}:{limit}"


DISCLOSURE_FEED_KEY = "kobo_disclosures"
FUNDAMENTALS_CACHE_KEY = "kobo_fundamentals:bulk"
FUNDAMENTALS_RETRY_KEY = "kobo_fundamentals:retry_after"
FUNDAMENTALS_REFRESH_INTERVAL = timedelta(hours=24)
FUNDAMENTALS_PARTIAL_REFRESH_INTERVAL = timedelta(hours=1)
FUNDAMENTALS_FAILURE_BACKOFF = timedelta(hours=1)


def fundamentals_batch_status(symbols, received, now):
    counts = {"current": 0, "stale": 0, "unknown": 0}
    for metrics in symbols.values():
        counts[data_freshness(received, metrics.get("updated_at"), now)] += 1
    mixed = counts["current"] > 0 and counts["stale"] > 0
    interval = FUNDAMENTALS_PARTIAL_REFRESH_INTERVAL if mixed else FUNDAMENTALS_REFRESH_INTERVAL
    return {**counts, "mixed_freshness": mixed, "refresh_interval_seconds": int(interval.total_seconds())}


def _fundamentals_for_sync(db):
    now = datetime.now(timezone.utc)
    batch = get_cached_dict_payload(db, FUNDAMENTALS_CACHE_KEY)
    if batch:
        batch_status = fundamentals_batch_status(batch["symbols"], batch["received_at"], now)
        interval = timedelta(seconds=batch_status["refresh_interval_seconds"])
        received_at = parse_timestamp(batch["received_at"])
        if received_at is not None and received_at <= now < received_at + interval:
            return batch["symbols"], batch["received_at"]

    retry = get_cached_dict_payload(db, FUNDAMENTALS_RETRY_KEY)
    if retry and datetime.fromisoformat(retry["retry_after"]) > now:
        raise NgxFetchError("Fundamentals refresh is in backoff; last saved valuations remain available.")
    try:
        symbols = fetch_kobo_fundamentals()
        if not symbols:
            raise NgxFetchError("Empty fundamentals feed; last saved valuations remain available.")
    except NgxFetchError:
        cache_api_payload(db, cache_key=FUNDAMENTALS_RETRY_KEY,
                          payload={"retry_after": (now + FUNDAMENTALS_FAILURE_BACKOFF).isoformat()},
                          source="kobo_fundamentals")
        raise
    received = now.isoformat()
    cache_api_payload(db, cache_key=FUNDAMENTALS_CACHE_KEY,
                      payload={"received_at": received, "symbols": symbols}, source="kobo_fundamentals")
    return symbols, received


def record_sync_log(
    db: Session,
    *,
    status: str,
    source: str,
    stocks_upserted: int = 0,
    history_rows_upserted: int = 0,
    message: str | None = None,
) -> SyncLog:
    log = SyncLog(
        status=status,
        source=source,
        stocks_upserted=stocks_upserted,
        history_rows_upserted=history_rows_upserted,
        message=message,
    )
    db.add(log)
    return log


def sync_stocks(db: Session, include_history: bool = False) -> tuple[str, int, int, str, str | None]:
    # A disconnected HTTP client does not stop a synchronous worker. Do not let
    # repeated clicks queue more writers behind a still-running sync.
    if not _stock_sync_lock.acquire(blocking=False):
        return "database_cache", 0, 0, "warning", SYNC_BUSY_MESSAGE
    try:
        with _sync_stage("database_guard"):
            _bound_sync_database_waits(db)
            if db.get_bind().dialect.name == "postgresql":
                acquired = db.scalar(select(func.pg_try_advisory_xact_lock(STOCK_SYNC_LOCK_ID)))
                if not acquired:
                    db.rollback()
                    return "database_cache", 0, 0, "warning", SYNC_BUSY_MESSAGE
        return _sync_stocks(db, include_history)
    except Exception as exc:
        db.rollback()
        message = f"Stock sync failed ({type(exc).__name__}). Previous saved prices were retained. Check Railway sync stage logs."
        with suppress(Exception):
            _bound_sync_database_waits(db)
            record_sync_log(db, status="failed", source="stock_sync", message=message)
            db.commit()
        db.rollback()
        raise StockSyncError(message) from None
    finally:
        _stock_sync_lock.release()


def _sync_stocks(db: Session, include_history: bool) -> tuple[str, int, int, str, str | None]:
    settings = get_settings()
    source = "ngxpulse" if settings.ngxpulse_enabled else "ngx_doclib"
    clear_runtime_caches(
        {
            "fetch_all_stocks_from_ngx_cached",
            "fetch_market_snapshot_cached",
            "fetch_market_news_cached",
        }
    )
    try:
        with _sync_stage("fetch_quotes"):
            stocks = fetch_all_stocks_from_ngx()
    except NgxFetchError as exc:
        existing_count = db.scalar(select(func.count()).select_from(Stock)) or 0
        message = f"{STALE_DATA_MESSAGE} {exc}"
        if existing_count:
            record_sync_log(db, status="warning", source=source, message=message)
            db.commit()
            return "database_cache", 0, 0, "warning", message

        stocks = legacy_seed_stocks()
        source = "legacy_stock_mapping"
        if not stocks:
            record_sync_log(db, status="failed", source="ngx_doclib", message=message)
            db.commit()
            return source, 0, 0, "failed", message
    else:
        if stocks:
            source = str(stocks[0].get("source") or source)
        if not stocks:
            message = "NGX returned no equities. Existing database rows were left unchanged."
            record_sync_log(db, status="warning", source=source, message=message)
            db.commit()
            return "database_cache", 0, 0, "warning", message

    enrichment_message = None
    # Quote fallback is independent of the fundamentals endpoint/cache. A
    # failed Kobo price request must not stop successful valuation refreshes.
    if settings.ngxpulse_enabled and source in {"ngxpulse", "ngx_doclib"}:
        try:
            with _sync_stage("fundamentals"):
                fundamentals, received = _fundamentals_for_sync(db)
        except NgxFetchError as exc:
            enrichment_message = f"{exc} Continuing with stock-list data."
            record_sync_log(db, status="warning", source="kobo_fundamentals", message=enrichment_message)
        else:
            matches = 0
            trailing_pe_count = 0
            # Never attach enrichment to the provider's potentially cached quote objects.
            stocks = [dict(quote) for quote in stocks]
            for quote in stocks:
                metrics = fundamentals.get(quote["symbol"])
                if metrics is None:
                    continue
                matches += 1
                quote["fundamentals"] = metrics
                quote["fundamentals_received_at"] = received
                if metrics["pe_ratio"] is not None:
                    quote["pe_ratio"] = metrics["pe_ratio"]
                    trailing_pe_count += 1
            enrichment_message = (f"Kobo fundamentals matched {matches}/{len(stocks)} stocks; "
                                  f"{trailing_pe_count} supplied a numeric trailing P/E.")
            batch_status = fundamentals_batch_status(fundamentals, received, datetime.now(timezone.utc))
            enrichment_message += (f" Batch timestamps: {batch_status['current']} current, "
                                   f"{batch_status['stale']} stale, {batch_status['unknown']} unknown; "
                                   f"refresh interval {batch_status['refresh_interval_seconds'] // 3600}h.")
            if batch_status["mixed_freshness"]:
                record_sync_log(db, status="warning", source="kobo_fundamentals", message=enrichment_message)

    history_count = 0
    with _sync_stage("save_prices"):
        for stock_data in stocks:
            stock = upsert_stock(db, stock_data)
            # Doclib omits sectors. Retain known classification metadata, but
            # never carry old quote prices or P/E into a new observation.
            observation_data = dict(stock_data)
            observation_data["sector"] = stock_data.get("sector") or stock.sector
            record_observation(db, observation_data)
            if include_history and (settings.ngxpulse_enabled or stock.ngx_id):
                history_count += upsert_stock_history(
                    db,
                    stock.symbol,
                    stock.ngx_id,
                    allow_legacy_fallback=not settings.ngxpulse_enabled,
                )
            history_count += upsert_daily_stock_snapshot(db, stock)

    with _sync_stage("archive_analysis"):
        archive_sync_analysis(db)
    record_sync_log(
        db,
        status="success",
        source=source,
        stocks_upserted=len(stocks),
        history_rows_upserted=history_count,
        message=enrichment_message,
    )
    with _sync_stage("commit_prices"):
        db.commit()
    clear_runtime_caches()
    return source, len(stocks), history_count, "success", enrichment_message


def refresh_market_overview(db: Session) -> None:
    """Refresh ancillary data after prices are committed, outside the admin request."""
    if not get_settings().ngxpulse_enabled:
        return
    try:
        payload = fetch_market_snapshot_from_ngx()
        cache_api_payload(db, cache_key=MARKET_SNAPSHOT_CACHE_KEY,
                          payload=payload, source="ngxpulse_market_snapshot")
    except NgxFetchError:
        record_sync_log(db, status="warning", source="market_overview",
                        message="Market overview refresh failed; saved prices are unaffected.")
    db.commit()


def refresh_offers_cache(db: Session) -> None:
    try:
        snapshot = fetch_offer_snapshot()
    except NgxFetchError:
        return
    cache_api_payload(db, cache_key=OFFERS_CACHE_KEY, payload=snapshot, source="market_offers")
    db.commit()


def get_cached_offers(db: Session) -> list[dict]:
    # Reapply expiry dates to the original snapshot even while the provider is down.
    snapshot = get_cached_dict_payload(db, OFFERS_CACHE_KEY)
    return active_offers(snapshot=snapshot) if snapshot is not None else []


def sync_status(db: Session) -> dict:
    last_attempt = db.scalar(select(SyncLog).order_by(SyncLog.created_at.desc(), SyncLog.id.desc()).limit(1))
    last_success = db.scalar(
        select(SyncLog).where(SyncLog.status == "success").order_by(SyncLog.created_at.desc(), SyncLog.id.desc()).limit(1)
    )
    stocks_count = db.scalar(select(func.count()).select_from(Stock)) or 0
    status = last_attempt.status if last_attempt else "never_synced"
    message = last_attempt.message if last_attempt else "Stock data has not synced yet."
    return {
        "status": status,
        "source": last_attempt.source if last_attempt else None,
        "message": message,
        "last_success_at": last_success.created_at if last_success else None,
        "last_attempt_at": last_attempt.created_at if last_attempt else None,
        "stocks_count": stocks_count,
    }


def sync_logs_query(db: Session, limit: int = 50) -> list[SyncLog]:
    return list(db.scalars(select(SyncLog).order_by(SyncLog.created_at.desc(), SyncLog.id.desc()).limit(limit)).all())


def cache_api_payload(
    db: Session,
    *,
    cache_key: str,
    payload: dict | list,
    source: str | None = None,
) -> ApiCache:
    entry = db.get(ApiCache, cache_key)
    if entry is None:
        entry = ApiCache(cache_key=cache_key, payload="null")
        db.add(entry)
    entry.source = source
    entry.payload = json.dumps(payload, default=str)
    return entry


def get_cached_payload(db: Session, cache_key: str) -> dict | list | None:
    entry = db.get(ApiCache, cache_key)
    if entry is None:
        return None
    try:
        payload = json.loads(entry.payload)
    except (TypeError, ValueError):
        return None
    if isinstance(payload, (dict, list)):
        return payload
    return None


def get_cached_list_payload(db: Session, cache_key: str) -> list[dict]:
    payload = get_cached_payload(db, cache_key)
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    return []


def get_cached_dict_payload(db: Session, cache_key: str) -> dict | None:
    payload = get_cached_payload(db, cache_key)
    if isinstance(payload, dict):
        return payload
    return None


def refresh_market_status(db: Session) -> dict:
    try:
        status_text, payload, source = fetch_market_status_from_ngx()
    except NgxFetchError as exc:
        cached = db.scalar(select(MarketStatus).order_by(MarketStatus.updated_at.desc(), MarketStatus.id.desc()).limit(1))
        message = f"{STALE_DATA_MESSAGE} {exc}"
        if cached:
            cached.message = message
            db.commit()
            db.refresh(cached)
            return market_status_to_dict(cached, stale=True)
        cached = MarketStatus(status="UNKNOWN", source="market_status_cache", message=message)
        db.add(cached)
        db.commit()
        db.refresh(cached)
        return market_status_to_dict(cached, stale=True)

    cached = db.scalar(select(MarketStatus).order_by(MarketStatus.updated_at.desc(), MarketStatus.id.desc()).limit(1))
    if cached is None:
        cached = MarketStatus(status=status_text, source=source)
        db.add(cached)
    cached.status = status_text
    cached.source = source
    cached.message = None
    cached.raw_payload = json.dumps(payload)
    db.commit()
    db.refresh(cached)
    return market_status_to_dict(cached, stale=False)


def market_status_to_dict(status: MarketStatus, stale: bool = False) -> dict:
    return {
        "status": status.status,
        "source": status.source,
        "message": status.message,
        "updated_at": status.updated_at,
        "stale": stale,
    }


def get_cached_market_status(db: Session) -> dict:
    cached = db.scalar(select(MarketStatus).order_by(MarketStatus.updated_at.desc(), MarketStatus.id.desc()).limit(1))
    if cached is None:
        return refresh_market_status(db)
    return market_status_to_dict(cached, stale=bool(cached.message))


def get_cached_market_snapshot(db: Session, *, refresh_if_missing: bool = True) -> dict | None:
    cached = get_cached_dict_payload(db, MARKET_SNAPSHOT_CACHE_KEY)
    if cached is not None or not refresh_if_missing:
        return cached
    try:
        snapshot = fetch_market_snapshot_cached()
    except NgxFetchError:
        return None
    cache_api_payload(db, cache_key=MARKET_SNAPSHOT_CACHE_KEY, payload=snapshot, source="ngxpulse_market_snapshot")
    db.commit()
    return snapshot


def get_cached_market_news(db: Session, limit: int = 6, *, refresh_if_missing: bool = True) -> list[dict]:
    cache_key = market_news_cache_key(limit)
    cached = get_cached_list_payload(db, cache_key)
    if cached or not refresh_if_missing:
        return cached
    try:
        stories = fetch_market_news_cached(limit)
    except NgxFetchError:
        return []
    cache_api_payload(db, cache_key=cache_key, payload=stories, source="ngxpulse_market_news")
    db.commit()
    return stories


def get_cached_company_news(
    db: Session,
    symbol: str,
    ngx_id: str | None,
    limit: int = 6,
    *,
    refresh_if_missing: bool = True,
) -> list[dict]:
    cache_key = company_news_cache_key(symbol, limit)
    cached = get_cached_list_payload(db, cache_key)
    if cached or not refresh_if_missing or not ngx_id:
        return cached
    try:
        stories = fetch_company_news_cached(ngx_id)[:limit]
    except NgxFetchError:
        return []
    cache_api_payload(db, cache_key=cache_key, payload=stories, source="ngx_company_news")
    db.commit()
    return stories


def get_cached_dividend_history(
    db: Session,
    symbol: str,
    limit: int = 10,
    *,
    refresh_if_missing: bool = True,
) -> list[dict]:
    cache_key = dividend_cache_key(symbol, limit)
    cached = get_cached_list_payload(db, cache_key)
    if cached or not refresh_if_missing:
        return cached
    try:
        history = fetch_dividend_history_cached(symbol, limit)
    except NgxFetchError:
        return []
    cache_api_payload(db, cache_key=cache_key, payload=history, source="ngxpulse_dividends")
    db.commit()
    return history


def get_cached_disclosures(
    db: Session,
    symbol: str,
    limit: int = 8,
) -> list[dict]:
    feed = get_cached_list_payload(db, DISCLOSURE_FEED_KEY)
    symbol = symbol.strip().upper()
    return [row for row in feed if row["symbol"] == symbol][:limit]


def upsert_stock_history(
    db: Session,
    symbol: str,
    ngx_id: str | None,
    *,
    since: date | None = None,
    allow_legacy_fallback: bool = True,
) -> int:
    symbol = symbol.strip().upper()
    if db.get(Stock, symbol) is None:
        record_sync_log(
            db,
            status="warning",
            source="stock_history_sync",
            message=f"Skipped history for {symbol}: stock master row is missing.",
        )
        return 0

    source = "ngxpulse_history" if get_settings().ngxpulse_enabled else "ngx_chart"
    try:
        rows = fetch_historical_prices_cached(
            symbol,
            ngx_id,
            from_date=since,
            to_date=date.today(),
            allow_legacy_fallback=allow_legacy_fallback,
        )
    except NgxFetchError as exc:
        record_sync_log(
            db,
            status="warning",
            source=source,
            message=f"{STALE_DATA_MESSAGE} {exc}",
        )
        return 0

    # Keep the last provider row for each date, matching the old sequential
    # updates. PostgreSQL cannot update the same conflict key twice in one batch.
    unique_rows = {row["trade_date"]: {"stock_symbol": symbol, **row} for row in rows}
    ordered_rows = [unique_rows[day] for day in sorted(unique_rows)]
    for offset in range(0, len(ordered_rows), 250):
        base_insert = insert(StockPrice).values(ordered_rows[offset:offset + 250])
        stmt = base_insert.on_conflict_do_update(
            constraint="uq_stock_prices_symbol_date",
            set_={
                "close_price": base_insert.excluded.close_price,
                "open_price": base_insert.excluded.open_price,
                "high_price": base_insert.excluded.high_price,
                "low_price": base_insert.excluded.low_price,
                "volume": base_insert.excluded.volume,
                "updated_at": func.now(),
            },
        )
        db.execute(stmt)
    return len(ordered_rows)


def upsert_daily_stock_snapshot(db: Session, stock: Stock) -> int:
    if stock.last_price is None:
        return 0
    db.flush()
    if db.get(Stock, stock.symbol) is None:
        record_sync_log(
            db,
            status="warning",
            source="daily_stock_snapshot",
            message=f"Skipped daily snapshot for {stock.symbol}: stock master row is missing.",
        )
        return 0

    snapshot_close = float(stock.last_price)
    snapshot_open = float(stock.open_price or stock.previous_close or stock.last_price)
    snapshot_high = float(stock.high_price) if stock.high_price is not None else snapshot_close
    snapshot_low = float(stock.low_price) if stock.low_price is not None else snapshot_close
    snapshot_volume = float(stock.volume) if stock.volume is not None else None

    base_insert = insert(StockPrice).values(
        stock_symbol=stock.symbol,
        trade_date=date.today(),
        open_price=snapshot_open,
        high_price=snapshot_high,
        low_price=snapshot_low,
        close_price=snapshot_close,
        volume=snapshot_volume,
    )
    stmt = base_insert.on_conflict_do_update(
        constraint="uq_stock_prices_symbol_date",
        set_={
            "open_price": base_insert.excluded.open_price,
            "high_price": base_insert.excluded.high_price,
            "low_price": base_insert.excluded.low_price,
            "close_price": base_insert.excluded.close_price,
            "volume": base_insert.excluded.volume,
            "updated_at": func.now(),
        },
    )
    db.execute(stmt)
    return 1


def holding_to_dict(holding: PortfolioHolding, *, fallback_price: float | None = None) -> dict:
    stock = holding.stock
    # Pre-fix Kobo rows may contain turnover; wait for a normalized price on resync.
    usable = stock and stock.last_price is not None and stock.last_price > 0 and (
        stock.source != "ngxpulse" or stock.unit_price_field is not None
    )
    current_price = float(stock.last_price) if usable else fallback_price
    quantity = float(holding.quantity)
    avg_price = float(holding.avg_purchase_price)
    total_cost = quantity * avg_price
    total_value = quantity * current_price if current_price is not None else None
    profit_loss = total_value - total_cost if total_value is not None else None
    profit_loss_percent = (profit_loss / total_cost * 100) if profit_loss is not None and total_cost else None

    return {
        "stock_symbol": holding.stock_symbol,
        "stock_name": holding.stock.name if holding.stock else holding.stock_symbol,
        "quantity": quantity,
        "avg_purchase_price": avg_price,
        "current_price": current_price,
        "total_value": total_value,
        "total_cost": total_cost,
        "profit_loss": profit_loss,
        "profit_loss_percent": profit_loss_percent,
        "notes": holding.notes,
    }


def price_holdings(holdings: Sequence[PortfolioHolding]) -> list[dict]:
    rows = [holding_to_dict(h) for h in holdings]
    missing = {h.stock_symbol for h, row in zip(holdings, rows)
               if row["current_price"] is None and h.stock and h.stock.source in {"ngxpulse", "ngx_doclib"}}
    if not missing:
        return rows

    # A corrected live quote can precede the next persisted sync. Only accept
    # the same per-share fields that the ingest parser has already verified.
    try:
        quotes = {q["symbol"]: q["last_price"] for q in fetch_all_stocks_from_ngx_cached()
                  if q["symbol"] in missing and q.get("unit_price_field") and q.get("last_price") is not None}
    except NgxFetchError:
        return rows
    return [holding_to_dict(h, fallback_price=quotes[h.stock_symbol]) if h.stock_symbol in quotes else row
            for h, row in zip(holdings, rows)]


def upsert_holding(db: Session, user: User, payload: HoldingUpsert) -> PortfolioHolding:
    symbol = payload.stock_symbol.strip().upper()
    stock = db.get(Stock, symbol)
    if stock is None:
        stock = Stock(symbol=symbol, name=payload.manual_name or symbol, source="manual")
        db.add(stock)

    if payload.manual_name:
        stock.name = payload.manual_name
    if payload.manual_current_price is not None:
        stock.last_price = payload.manual_current_price
        stock.unit_price_field = "manual"
        stock.source = "manual"

    holding = db.scalar(
        select(PortfolioHolding).where(PortfolioHolding.user_id == user.id, PortfolioHolding.stock_symbol == symbol)
    )
    if holding is None:
        holding = PortfolioHolding(user_id=user.id, stock_symbol=symbol)
        db.add(holding)
        holding.quantity = payload.quantity
        holding.avg_purchase_price = payload.avg_purchase_price
    elif payload.merge_with_existing:
        existing_quantity = float(holding.quantity)
        existing_avg_price = float(holding.avg_purchase_price)
        total_quantity = existing_quantity + payload.quantity
        total_cost = (existing_quantity * existing_avg_price) + (
            payload.quantity * payload.avg_purchase_price
        )
        holding.quantity = total_quantity
        holding.avg_purchase_price = total_cost / total_quantity if total_quantity > 0 else payload.avg_purchase_price
    else:
        holding.quantity = payload.quantity
        holding.avg_purchase_price = payload.avg_purchase_price
    holding.notes = payload.notes
    db.commit()
    db.refresh(holding)
    return holding


def delete_holding(db: Session, user: User, symbol: str) -> bool:
    normalized_symbol = symbol.strip().upper()
    db.execute(
        delete(PortfolioAlertState).where(
            PortfolioAlertState.user_id == user.id,
            PortfolioAlertState.stock_symbol == normalized_symbol,
        )
    )
    result = db.execute(
        delete(PortfolioHolding).where(
            PortfolioHolding.user_id == user.id,
            PortfolioHolding.stock_symbol == normalized_symbol,
        )
    )
    db.commit()
    return bool(result.rowcount)


def stock_history_query(
    db: Session,
    symbol: str,
    since: date | None = None,
    limit_trading_days: int | None = None,
):
    stmt = select(StockPrice).where(StockPrice.stock_symbol == symbol.strip().upper())
    if since is not None:
        stmt = stmt.where(StockPrice.trade_date >= since)
    if limit_trading_days is not None and limit_trading_days > 0:
        rows = list(db.scalars(stmt.order_by(StockPrice.trade_date.desc()).limit(limit_trading_days)).all())
        return list(reversed(rows))
    return list(db.scalars(stmt.order_by(StockPrice.trade_date)).all())


def reference_cache_refresh_due(db: Session) -> bool:
    last_success = db.scalar(
        select(SyncLog)
        .where(SyncLog.source == REFERENCE_CACHE_SYNC_SOURCE, SyncLog.status == "success")
        .order_by(SyncLog.created_at.desc(), SyncLog.id.desc())
        .limit(1)
    )
    if last_success is None:
        return True
    last_created = last_success.created_at
    if last_created.tzinfo is None:
        last_created = last_created.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - last_created >= REFERENCE_CACHE_REFRESH_INTERVAL


def refresh_reference_caches(db: Session) -> tuple[int, int]:
    stocks = [(stock.symbol, stock.ngx_id, stock.supports_history)
              for stock in db.scalars(select(Stock).order_by(Stock.symbol))]
    db.commit()
    history_rows = 0
    cache_entries = 0

    if get_settings().ngxpulse_enabled:
        try:
            snapshot = fetch_market_snapshot_cached()
            cache_api_payload(
                db,
                cache_key=MARKET_SNAPSHOT_CACHE_KEY,
                payload=snapshot,
                source="ngxpulse_market_snapshot",
            )
            cache_entries += 1
        except NgxFetchError as exc:
            record_sync_log(
                db,
                status="warning",
                source=REFERENCE_CACHE_SYNC_SOURCE,
                message=f"Market snapshot cache refresh failed: {exc}",
            )
        db.commit()
        try:
            stories = fetch_market_news_cached(6)
            cache_api_payload(
                db,
                cache_key=market_news_cache_key(6),
                payload=stories,
                source="ngxpulse_market_news",
            )
            cache_entries += 1
        except NgxFetchError as exc:
            record_sync_log(
                db,
                status="warning",
                source=REFERENCE_CACHE_SYNC_SOURCE,
                message=f"Market news cache refresh failed: {exc}",
            )
        db.commit()

    if get_settings().ngxpulse_enabled:
        try:
            feed = fetch_disclosure_feed()
            if not feed:
                raise NgxFetchError("Empty disclosure feed; keeping previously saved filings.")
            cache_api_payload(db, cache_key=DISCLOSURE_FEED_KEY, payload=feed,
                              source="kobo_disclosures")
            cache_entries += 1
        except NgxFetchError as exc:
            record_sync_log(db, status="warning", source=REFERENCE_CACHE_SYNC_SOURCE, message=str(exc))
        db.commit()

    for symbol, ngx_id, supports_history in stocks:
        if not ngx_id:
            try:
                ngx_id = discover_stock_ngx_id(symbol)
            except NgxFetchError:
                ngx_id = None
            if ngx_id:
                stock = db.get(Stock, symbol)
                if stock is not None:
                    stock.ngx_id = ngx_id
                    supports_history = True
                db.commit()
        if supports_history:
            with _sync_stage(f"reference_history:{symbol}"):
                _bound_sync_database_waits(db)
                history_rows += upsert_stock_history(
                    db,
                    symbol,
                    ngx_id,
                    since=None,
                    allow_legacy_fallback=not get_settings().ngxpulse_enabled,
                )
                # Do not hold price-row locks through hundreds of later network
                # requests. Each completed symbol is independently recoverable.
                db.commit()
        if not get_settings().ngxpulse_enabled:
            continue
        try:
            cache_api_payload(
                db,
                cache_key=dividend_cache_key(symbol, 10),
                payload=fetch_dividend_history_cached(symbol, 10),
                source="ngxpulse_dividends",
            )
            cache_entries += 1
        except NgxFetchError:
            pass
        db.commit()
        if ngx_id:
            try:
                cache_api_payload(
                    db,
                    cache_key=company_news_cache_key(symbol, 6),
                    payload=fetch_company_news_cached(ngx_id)[:6],
                    source="ngx_company_news",
                )
                cache_entries += 1
            except NgxFetchError:
                pass
            db.commit()

    record_sync_log(
        db,
        status="success",
        source=REFERENCE_CACHE_SYNC_SOURCE,
        stocks_upserted=len(stocks),
        history_rows_upserted=history_rows,
        message=f"Refreshed {cache_entries} cached API payloads.",
    )
    db.commit()
    return history_rows, cache_entries
