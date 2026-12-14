import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

os.environ["DATABASE_URL"] = "sqlite://"
os.environ["JWT_SECRET_KEY"] = "test-only-not-a-deployment-secret"

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from backend.app.database import Base
from backend.app.models import Stock, StockPrice
from backend.app.ngx_client import NgxFetchError, normalize_stock
from backend.app.quote_math import daily_price_change
from backend.app.services import holding_to_dict, price_holdings, upsert_daily_stock_snapshot, upsert_stock


class QuotePriceTests(unittest.TestCase):
    @patch("backend.app.services.fetch_all_stocks_from_ngx_cached")
    def test_portfolio_recovers_waiting_quotes_in_one_lookup(self, fetch):
        def holding(symbol, qty, cost, saved_price, field=None):
            return SimpleNamespace(stock_symbol=symbol, quantity=qty, avg_purchase_price=cost,
                                   notes=None, stock=Stock(symbol=symbol, last_price=saved_price,
                                                           source="ngxpulse", unit_price_field=field))

        access = holding("ACCESSCORP", 166350, 21.959, 158940297.10)
        fidelity = holding("FIDELITYBK", 20390, 11.16, None)
        gtco = holding("GTCO", 14600, 43.12, 119.5, "current_price")
        fetch.return_value = [normalize_stock({"symbol": "ACCESSCORP", "current_price": 27,
                                               "value": 158940297.10}, "ngxpulse")]
        rows = price_holdings([access, fidelity, gtco])
        fetch.assert_called_once_with()
        self.assertEqual(rows[0]["current_price"], 27)
        self.assertEqual(rows[0]["total_value"], 4491450)
        self.assertAlmostEqual(rows[0]["profit_loss"], 4491450 - 166350 * 21.959)
        self.assertIsNone(rows[1]["total_value"])
        self.assertIsNone(rows[1]["profit_loss_percent"])
        self.assertEqual(rows[2]["total_value"], 1744700)
        fetch.reset_mock()
        self.assertEqual(price_holdings([gtco])[0], rows[2])
        fetch.assert_not_called()
        fetch.side_effect = NgxFetchError("provider unavailable")
        self.assertIsNone(price_holdings([access])[0]["current_price"])

    def test_dangcem_kobo_equities_record(self):
        raw = {
            "symbol": "DANGCEM", "name": "Dangote Cement Plc",
            "current_price": 1469.9, "previous_close": 1469.9,
            "change_percent": 0, "official_change_percent": None, "pct_change_7d": -1.35,
            "open_price": 1469.9, "high_price": None, "low_price": None,
            "value": 7257978, "trades": 91, "volume": 5486,
            "market_cap": 24802444743044.902, "shares_outstanding": 16873559251,
            "sector": "INDUSTRIAL GOODS", "market": "Premium Board",
            "trade_date": "2026-11-12T00:00:00",
        }
        quote = normalize_stock(raw, "ngxpulse")
        for field in ("symbol", "name", "previous_close", "open_price", "high_price",
                      "low_price", "volume", "market_cap", "shares_outstanding", "sector"):
            with self.subTest(field=field):
                self.assertEqual(quote[field], raw[field])
        self.assertEqual(quote["last_price"], 1469.9)
        self.assertEqual(quote["change"], 0)
        self.assertEqual(quote["percent_change"], 0)

    def test_corrected_quote_repairs_existing_holding_and_daily_snapshot(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine, tables=[Stock.__table__, StockPrice.__table__])
        with Session(engine) as db:
            turnover = 158940297.10
            bad = upsert_stock(db, {"symbol": "ACCESSCORP", "last_price": turnover,
                                    "open_price": turnover, "source": "ngxpulse"})
            upsert_daily_stock_snapshot(db, bad)
            # Illustrative unit prices; turnover is the implied price in the report.
            raw = {"symbol": "ACCESSCORP", "value": turnover, "current_price": "33.00",
                   "previous_close": 32, "shares_outstanding": 1000}
            quote = normalize_stock(raw, "ngxpulse")
            stock = upsert_stock(db, quote)
            upsert_daily_stock_snapshot(db, stock)
            daily = db.query(StockPrice).one()
            self.assertEqual(float(daily.close_price), 33)
            self.assertEqual(float(daily.open_price), 32)
            self.assertEqual(quote["change"], 1)
            self.assertEqual(quote["percent_change"], 3.125)
            self.assertEqual(quote["market_cap"], 33000)
            row = holding_to_dict(SimpleNamespace(stock=stock, stock_symbol=stock.symbol,
                                  quantity=166350, avg_purchase_price=22, notes=None))
            self.assertEqual(row["total_value"], 5489550)
            self.assertEqual(row["total_cost"], 3659700)
            self.assertEqual(row["profit_loss_percent"], 50)
            # No previous close or opening price in the next quote: don't keep
            # the old baseline and report that as today's move.
            stock = upsert_stock(db, normalize_stock({"symbol": stock.symbol, "price": 34}, "ngxpulse"))
            self.assertIsNone(stock.open_price)
            self.assertIsNone(stock.percent_change)

    def test_turnover_is_never_a_kobo_quote_even_when_price_is_missing(self):
        for invalid in (None, "", "NaN", "inf", True, 0, -1):
            with self.subTest(invalid=invalid):
                raw = {"symbol": "CHAMS", "current_price": invalid, "Value": 2074723.86}
                self.assertIsNone(normalize_stock(raw, "ngxpulse"))
                raw["close_price"] = 4.2
                self.assertEqual(normalize_stock(raw, "ngxpulse")["last_price"], 4.2)

    def test_doclib_ticker_value_remains_a_unit_price(self):
        quote = normalize_stock({"SYMBOL": "CUTIX", "Value": "3.00", "PercChange": "2"},
                                "ngx_doclib")
        self.assertEqual(quote["last_price"], 3)
        self.assertEqual(quote["change"], 2)
        self.assertEqual(quote["previous_close"], 1)
        self.assertAlmostEqual(quote["percent_change"], 200)

    def test_doclib_percchange_is_naira_not_percentage(self):
        # Public statistics/ticker response observed 2026-12-11.
        for symbol, price, delta, previous in [
            ("NGXGROUP", 152, -16.8, 168.8),
            ("JAIZBANK", 7.15, .65, 6.5),
            ("CONHALLPLC", 6.98, .21, 6.77),
        ]:
            with self.subTest(symbol=symbol):
                quote = normalize_stock({"SYMBOL": symbol, "Value": price,
                                         "PercChange": delta}, "ngx_doclib")
                self.assertAlmostEqual(quote["previous_close"], previous)
                self.assertAlmostEqual(quote["change"], delta)
                self.assertAlmostEqual(quote["percent_change"], delta / previous * 100)
        kobo = normalize_stock({"symbol": "NGXGROUP", "current_price": 152,
                                "previous_close": 168.8, "change_percent": -16.8}, "ngxpulse")
        self.assertAlmostEqual(kobo["percent_change"], -9.952606635)

    def test_currency_deltas_cannot_override_price_based_percentages(self):
        # Illustrative previous closes, not verified historical market quotes.
        cases = [("DANGCEM", 1190.7, 1323, -132.3),
                 ("BUACEMENT", 270, 298, -28),
                 ("DANGREF", 532, 555, -23),
                 ("HBMNG", 329, 335, -6)]
        for symbol, current, previous, bad_percent in cases:
            with self.subTest(symbol=symbol):
                quote = normalize_stock({"symbol": symbol, "current_price": current,
                                         "previous_close": previous, "change_percent": bad_percent,
                                         "official_change_percent": bad_percent,
                                         "change": 999, "open_price": current}, "ngxpulse")
                self.assertAlmostEqual(quote["change"], current - previous)
                self.assertAlmostEqual(quote["percent_change"], (current - previous) / previous * 100)
                self.assertLessEqual(abs(quote["percent_change"]), 10)

    def test_absolute_change_precedes_official_percent_when_close_missing(self):
        quote = normalize_stock({"symbol": "DANGCEM", "current_price": 1190.7,
                                 "change": -132.3, "change_percent": -132.3,
                                 "official_change_percent": -6}, "ngxpulse")
        self.assertAlmostEqual(quote["previous_close"], 1323)
        self.assertAlmostEqual(quote["percent_change"], -10)

    def test_only_explicit_official_percentage_can_supply_missing_baseline(self):
        for percent in (-132.3, -28, -6, 6, 28):
            quote = normalize_stock({"symbol": "TEST", "price": 94,
                                     "change_percent": percent, "open_price": 90}, "ngxpulse")
            self.assertIsNone(quote["previous_close"])
            self.assertIsNone(quote["change"])
            self.assertIsNone(quote["percent_change"])
        quote = normalize_stock({"symbol": "TEST", "price": 94,
                                 "official_change_percent": -6, "change_percent": 100}, "ngxpulse")
        self.assertAlmostEqual(quote["previous_close"], 100)
        self.assertAlmostEqual(quote["percent_change"], -6)

    def test_invalid_baselines_and_official_percentages_are_not_daily_returns(self):
        for invalid in (None, "", "NaN", "inf", "-inf", True, False, 0, -1):
            with self.subTest(invalid=invalid):
                quote = normalize_stock({"symbol": "TEST", "price": 100,
                                         "previous_close": invalid, "open_price": invalid}, "ngxpulse")
                self.assertIsNone(quote["previous_close"])
                self.assertIsNone(quote["percent_change"])
                self.assertIsNone(daily_price_change(100, invalid))
                self.assertIsNone(daily_price_change(invalid, 100))
        for invalid in (-100, -132.3, "NaN", "inf", True):
            quote = normalize_stock({"symbol": "TEST", "price": 100,
                                     "official_change_percent": invalid}, "ngxpulse")
            self.assertIsNone(quote["previous_close"])
            self.assertIsNone(quote["percent_change"])
        self.assertIsNone(daily_price_change(1e308, 1e-308))

    def test_price_based_returns_are_not_clamped(self):
        quote = normalize_stock({"symbol": "TEST", "price": 150,
                                 "previous_close": 100, "change_percent": 10}, "ngxpulse")
        self.assertEqual(quote["percent_change"], 50)

    def test_sync_repairs_stored_percentage_without_changing_holdings_return(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine, tables=[Stock.__table__])
        with Session(engine) as db:
            upsert_stock(db, {"symbol": "DANGCEM", "last_price": 1190.7,
                              "previous_close": 1323, "percent_change": -132.3})
            stock = upsert_stock(db, normalize_stock({"symbol": "DANGCEM", "price": 1190.7,
                                 "previous_close": 1323, "change_percent": -132.3}, "ngxpulse"))
            db.refresh(stock)
            self.assertAlmostEqual(float(stock.percent_change), -10)
            holding = holding_to_dict(SimpleNamespace(stock=stock, stock_symbol=stock.symbol,
                                      quantity=10, avg_purchase_price=500, notes=None))
            self.assertAlmostEqual(holding["profit_loss_percent"], 138.14)
